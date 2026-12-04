"""Two computers on one dive whose clocks are apart: one dive by its depth lines, each computer's
`clock_ahead`, the dive's time, and the merge list that sets the clocks aside.

The profile rule itself is pure and tested without a database; everything a stored row decides -
what an import attaches, what a dive's recordings settle to, what the merge list places - is tested
against real rows, so it skips where Postgres is unreachable.
"""

import json
import math
import shutil
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from uuid6 import uuid7

from src.app.api.v1 import dives as dives_module
from src.app.api.v1.dives import _cached_read_dive, merge_dives
from src.app.core.utils.datetime_offset import split_local_start_time
from src.app.models.dive import Dive
from src.app.models.dive_profile import DiveProfile
from src.app.models.dive_recording import DiveRecording
from src.app.models.user import User
from src.app.schemas.dive import DiveMergeRequest
from src.app.schemas.logbook_import import ImportNoteCode
from src.app.services import libdivecomputer, recording_clocks
from src.app.services.dive_merge_candidates import find_merge_candidates, keep_separate
from src.app.services.dive_profiles import ProfileSeries, derive_depth_outline
from src.app.services.dive_recordings import (
    DeviceIdentity,
    RecordingFacts,
    clock_ahead_by_profile,
    corrected,
    get_recordings_for_dives,
    is_featureless,
    same_dive_by_profile,
)
from src.app.services.logbook_import.planner import spoken_duration
from src.app.services.recording_clocks import settle_clocks
from tests.conftest import db_available
from tests.helpers.import_parts import load_one
from tests.test_logbook_import import _apply

FIXTURES = Path(__file__).parent / "fixtures" / "dive_files"
needs_postgres = pytest.mark.skipif(not db_available(), reason="Postgres is not reachable")

# 15:17:38 at UTC+3.
START = datetime(2026, 9, 8, 12, 17, 38, tzinfo=UTC)
OFFSET = 180

OCEAN = {"brand": "Suunto", "model": "Ocean", "serial": "253810000400"}
PERDIX = {"brand": "Shearwater Research, Inc", "model": "Perdix 3", "serial": "D9772626"}
GARMIN = {"brand": "Garmin", "model": "Descent Mk3", "serial": "3456789012"}

# A dive's depth line by its turning points, (seconds, centimetres): down to 30 m, along a wall, a
# stop at 15 m and one at 5 m, then minutes at the surface before the computer stops.
SHAPE = (
    (0, 0),
    (180, 3000),
    (600, 2900),
    (1080, 2950),
    (1500, 1800),
    (2100, 1500),
    (2400, 500),
    (2700, 500),
    (2880, 0),
    (3060, 0),
)
# The same dive stretched to two hours.
LONG = tuple((round(at * 2.4), depth) for at, depth in SHAPE)
# Three metres from the descent to the ascent: a pool session.
FLAT = ((0, 0), (60, 300), (2700, 300), (2760, 0), (3060, 0))


def _depth(points: tuple[tuple[int, int], ...], at: float) -> float:
    for (left, low), (right, high) in zip(points, points[1:], strict=False):
        if left <= at <= right:
            return low + (high - low) * (at - left) / (right - left)
    return 0.0


def _line(
    points: tuple[tuple[int, int], ...] = SHAPE,
    *,
    step: int = 10,
    phase: int = 0,
    late: int = 0,
    scale: float = 1.0,
    cut_end: int = 0,
) -> ProfileSeries:
    """The line `points` draws as one computer read it: every `step` seconds from `phase`, having
    woken `late` seconds into the dive, reading `scale` times as deep, and stopped `cut_end`
    seconds before the end. Its own axis counts from when it woke."""
    seconds = range(late + phase, points[-1][0] - cut_end + 1, step)
    return ProfileSeries(
        t=[(second - late) * 1000 for second in seconds],
        v=[round(_depth(points, second) * scale) for second in seconds],
    )


# The second computer: woke 32 seconds after the first, samples off its phase, reads 2 % deeper.
def _second(points: tuple[tuple[int, int], ...] = SHAPE, *, late: int = 32) -> ProfileSeries:
    return _line(points, phase=3, late=late, scale=1.02)


def _facts(device: dict[str, str], start: datetime, offset: int | None, line: ProfileSeries) -> RecordingFacts:
    return RecordingFacts(
        device=DeviceIdentity(brand=device["brand"], model=device["model"], serial=device["serial"]),
        start_time=start,
        utc_offset_minutes=offset,
        duration=round(line.t[-1] / 1000),
        max_depth=max(line.v) / 100,
    )


def _wall(start: datetime, offset: int) -> datetime:
    """The clock face of an instant at an offset, as an offset-less column holds it."""
    return start + timedelta(minutes=offset)


# ----------------------------------------------------------------- the rule, pure


async def _the_pair() -> tuple[tuple[RecordingFacts, ProfileSeries], tuple[RecordingFacts, ProfileSeries]]:
    """`two-computers.ssrf`'s two records of one dive: the Ocean's and the Perdix's, 32 s late."""
    with await load_one((FIXTURES / "two-computers.ssrf").read_bytes(), "two-computers.ssrf") as loaded:
        dive = loaded.document.dives[0]
        pair = []
        for recording in dive.recordings:
            assert recording.profile is not None and recording.profile.depth is not None
            line = ProfileSeries(t=list(recording.profile.depth.times), v=list(recording.profile.depth.values))
            started = recording.started_at or dive.started_at
            assert isinstance(started, datetime)
            start, offset = split_local_start_time(started)
            device = recording.device
            assert device is not None
            facts = RecordingFacts(
                device=DeviceIdentity(brand=device.brand, model=device.model, serial=device.serial),
                start_time=start,
                utc_offset_minutes=offset,
                duration=round(line.t[-1] / 1000),
                max_depth=max(line.v) / 100,
            )
            pair.append((facts, line))
        return pair[0], pair[1]


def _moved(facts: RecordingFacts, seconds: float) -> RecordingFacts:
    assert facts.start_time is not None
    return RecordingFacts(
        device=facts.device,
        start_time=facts.start_time + timedelta(seconds=seconds),
        utc_offset_minutes=facts.utc_offset_minutes,
        duration=facts.duration,
        max_depth=facts.max_depth,
    )


def _cut_start(line: ProfileSeries, seconds: int) -> ProfileSeries:
    """The line from `seconds` on, as a computer that woke that late recorded it."""
    cut = seconds * 1000
    kept = [(at - cut, value) for at, value in zip(line.t, line.v, strict=True) if at > cut]
    before = max(index for index, at in enumerate(line.t) if at <= cut)
    after = before + 1
    woke = line.v[before] + (line.v[after] - line.v[before]) * (cut - line.t[before]) / (line.t[after] - line.t[before])
    return ProfileSeries(t=[0, *(at for at, _ in kept)], v=[round(woke), *(value for _, value in kept)])


class TestOneDiveByItsProfile:
    @pytest.mark.asyncio
    async def test_the_pair_as_recorded_is_laid_where_its_clocks_put_it(self) -> None:
        """The clocks agree, so the profiles put the Perdix 32 s in, where its start does."""
        (ocean, ocean_line), (perdix, perdix_line) = await _the_pair()

        shift = same_dive_by_profile(ocean, ocean_line, perdix, perdix_line)

        assert shift is not None and abs(shift - 32) <= 2
        assert corrected(clock_ahead_by_profile(ocean, perdix, shift)) == 0

    @pytest.mark.parametrize(
        "seconds",
        [3600, 7 * 3600, 3 * 86400 + 2 * 3600 + 7 * 60],
        ids=["an hour", "seven hours", "three days, two hours and seven minutes"],
    )
    @pytest.mark.asyncio
    async def test_a_start_moved_however_far_is_still_one_dive(self, seconds: int) -> None:
        (ocean, ocean_line), (perdix, perdix_line) = await _the_pair()

        shift = same_dive_by_profile(ocean, ocean_line, _moved(perdix, seconds), perdix_line)

        assert shift is not None and abs(shift - 32) <= 2
        assert abs(corrected(clock_ahead_by_profile(ocean, _moved(perdix, seconds), shift)) - seconds) <= 2

    def test_a_line_read_backwards_is_never_the_same_dive(self) -> None:
        line = _line()
        backwards = ProfileSeries(t=line.t, v=line.v[::-1])
        facts = _facts(OCEAN, START, OFFSET, line)

        for moved in (0, 3600, -7200):
            assert (
                same_dive_by_profile(
                    facts, line, _facts(PERDIX, START + timedelta(seconds=moved), None, backwards), backwards
                )
                is None
            )

    def test_a_flat_line_is_featureless_and_matches_nothing(self) -> None:
        flat = _line(FLAT)

        assert is_featureless(flat)
        assert (
            same_dive_by_profile(
                _facts(OCEAN, START, OFFSET, flat), flat, _facts(PERDIX, START, None, _second(FLAT)), _second(FLAT)
            )
            is None
        )

    @pytest.mark.asyncio
    async def test_eleven_minutes_cut_from_the_end_is_not_one_dive(self) -> None:
        (ocean, ocean_line), (perdix, perdix_line) = await _the_pair()
        cut = [(at, value) for at, value in zip(perdix_line.t, perdix_line.v, strict=True) if at < 2_359_000]
        short = ProfileSeries(t=[*(at for at, _ in cut), 2_359_000], v=[*(value for _, value in cut), 0])

        assert same_dive_by_profile(ocean, ocean_line, perdix, short) is None

    @pytest.mark.asyncio
    async def test_nine_minutes_cut_from_the_start_is_laid_where_the_part_both_hold_agrees(self) -> None:
        """The computer woke late: its own 0 is nine minutes into the dive, and so on the axis."""
        (ocean, ocean_line), (perdix, perdix_line) = await _the_pair()

        shift = same_dive_by_profile(ocean, ocean_line, perdix, _cut_start(perdix_line, 540))

        assert shift is not None and abs(shift - (32 + 540)) <= 2

    def test_a_recording_with_no_samples_matches_nothing(self) -> None:
        line = _line()

        assert (
            same_dive_by_profile(_facts(OCEAN, START, OFFSET, line), line, _facts(PERDIX, START, None, line), None)
            is None
        )

    def test_one_computer_twice_is_never_one_dive_by_its_profile(self) -> None:
        line = _line()

        assert (
            same_dive_by_profile(_facts(OCEAN, START, OFFSET, line), line, _facts(OCEAN, START, OFFSET, line), line)
            is None
        )

    @pytest.mark.skipif(
        shutil.which(libdivecomputer.CLI) is None or sys.platform != "linux",
        reason="no divejson-raw on PATH, or no Linux address-space ceiling to run it under",
    )
    def test_the_two_computers_originals_are_one_dive_three_hours_apart(self) -> None:
        """Downloaded from a Perdix 3 and a Suunto Ocean worn together: the Ocean's clock reads
        UTC and the Perdix's the local time, and the lines agree 85 s into the Ocean's record."""
        lines = {}
        for name, descriptor in (
            ("suunto-ocean_253810000400_2026-10-26T1501.bin", libdivecomputer.Descriptor("Suunto", "Ocean", 1)),
            (
                "shearwater-perdix-3_D9772626_2026-10-26T1503.bin",
                libdivecomputer.Descriptor("Shearwater", "Perdix 3", 14),
            ),
        ):
            document = libdivecomputer.convert(
                (FIXTURES / name).read_bytes(),
                descriptor=descriptor,
                fallback_start=None,
                exported_at=datetime(2026, 11, 3, tzinfo=UTC),
            )
            dive = document["dives"][0]
            depth = dive["recordings"][0]["profile"]["depth"]
            start, offset = split_local_start_time(datetime.fromisoformat(dive["started_at"]))
            line = ProfileSeries(t=depth["times"], v=depth["values"])
            lines[descriptor.vendor] = (descriptor, start, offset, line)
        facts = {
            vendor: RecordingFacts(
                device=DeviceIdentity(brand=descriptor.vendor, model=descriptor.product),
                start_time=start,
                utc_offset_minutes=offset,
                duration=round(line.t[-1] / 1000),
                max_depth=max(line.v) / 100,
            )
            for vendor, (descriptor, start, offset, line) in lines.items()
        }

        shift = same_dive_by_profile(facts["Suunto"], lines["Suunto"][3], facts["Shearwater"], lines["Shearwater"][3])

        assert shift is not None and abs(shift - 85) <= 5
        ahead = clock_ahead_by_profile(facts["Suunto"], facts["Shearwater"], shift)
        assert ahead is not None and abs(ahead - (3 * 3600 + 9)) <= 5


class TestTheSentence:
    @pytest.mark.parametrize(
        ("seconds", "spoken"),
        [
            (3600, "an hour"),
            (3601, "an hour"),
            (45 * 60, "45 minutes"),
            (2 * 3600, "2 hours"),
            (3 * 86400 + 2 * 3600 + 7 * 60, "3 days, 2 hours and 7 minutes"),
            (86400 + 60, "1 day and 1 minute"),
        ],
    )
    def test_a_clock_difference_is_said_in_whole_minutes_hours_and_days(self, seconds: int, spoken: str) -> None:
        assert spoken_duration(seconds) == spoken


# ----------------------------------------------------------------- against Postgres


def _stored(
    db: Session,
    user: User,
    *,
    device: dict[str, str],
    start: datetime,
    offset: int | None,
    line: ProfileSeries,
    dive: Dive | None = None,
    ordinal: int = 0,
) -> tuple[Dive, DiveRecording]:
    """A recording with samples, as a file attached through the form leaves one, on `dive` or on a
    dive of its own whose time is the recording's."""
    if dive is None:
        dive = Dive(
            user_id=user.id,
            dive_number=1,
            start_time=start,
            submerged_time=round(line.t[-1] / 1000),
            max_depth=max(line.v) / 100,
            notes="",
        )
        db.add(dive)
        db.commit()
        db.execute(update(Dive).where(Dive.id == dive.id).values(utc_offset_minutes=offset))
        db.commit()
        db.refresh(dive)
    recording = DiveRecording(
        dive_id=dive.id,
        user_id=user.id,
        ordinal=ordinal,
        device_brand=device["brand"],
        device_model=device["model"],
        device_serial=device["serial"],
        start_time=start,
        utc_offset_minutes=offset,
        duration=round(line.t[-1] / 1000),
        max_depth=max(line.v) / 100,
    )
    db.add(recording)
    db.commit()
    outline = derive_depth_outline(line)
    db.add(
        DiveProfile(
            recording_id=recording.id,
            dive_id=dive.id,
            source_sha256="d" * 64,
            parser_key="divejson_import",
            extractor_version=3,
            duration=line.t[-1],
            depth_sample_count=len(line.t),
            max_depth_cm=max(line.v),
            data={"depth": {"t": line.t, "v": line.v}},
            depth_outline=None if outline is None else outline.model_dump(),
        )
    )
    db.commit()
    return dive, recording


def _document(device: dict[str, str], started_at: str, line: ProfileSeries) -> bytes:
    """A DiveJSON document of one dive, one computer's recording of it and nothing else."""
    return json.dumps(
        {
            "format": "divejson",
            "version": "1.0",
            "exported_at": "2026-09-09T10:00:00+00:00",
            "dives": [
                {
                    "uuid": str(uuid7()),
                    "started_at": started_at,
                    "recordings": [
                        {
                            "device": device,
                            "started_at": started_at,
                            "profile": {"duration": line.t[-1], "depth": {"times": line.t, "values": line.v}},
                        }
                    ],
                }
            ],
        }
    ).encode()


# The Ocean's record, carrying its offset, and the Perdix's an hour late with none.
OCEAN_DOCUMENT = _document(OCEAN, "2026-09-08T15:17:38+03:00", _line())
LATE_PERDIX = _document(PERDIX, "2026-09-08T16:18:10", _second())


async def _dives(db: AsyncSession, user: User) -> list[Dive]:
    rows = await db.execute(select(Dive).where(Dive.user_id == user.id).order_by(Dive.start_time, Dive.id))
    return list(rows.scalars())


async def _recordings(db: AsyncSession, dive_id: int) -> list[DiveRecording]:
    rows = await db.execute(
        select(DiveRecording).where(DiveRecording.dive_id == dive_id).order_by(DiveRecording.ordinal)
    )
    return list(rows.scalars())


def _ahead_by_serial(recordings: list[DiveRecording]) -> dict[str | None, int]:
    return {recording.device_serial: recording.clock_ahead for recording in recordings}


def _about(value: int, expected: int) -> bool:
    return math.isclose(value, expected, abs_tol=5)


@needs_postgres
class TestTheImport:
    @pytest.mark.asyncio
    async def test_the_zoned_computer_first_then_the_hour_late_one_is_one_dive_on_its_time(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        user = User(
            name="Diver", username=f"u{uuid7().hex[:12]}", email=f"{uuid7().hex[:12]}@example.com", uuid=uuid7()
        )
        db.add(user)
        db.commit()
        await _apply(async_db, user.id, OCEAN_DOCUMENT)

        plan = await _apply(async_db, user.id, LATE_PERDIX)

        [dive] = await _dives(async_db, user)
        assert (dive.start_time, dive.utc_offset_minutes) == (START, OFFSET)
        ahead = _ahead_by_serial(await _recordings(async_db, dive.id))
        assert ahead["253810000400"] == 0 and _about(ahead["D9772626"], 3600)
        [note] = [note.message for note in plan.notes if note.code is ImportNoteCode.RECORDING_ATTACHED]
        assert "its depth profile is the one" in note
        assert note.endswith("This computer's clock read an hour ahead of that dive's time.")

    @pytest.mark.asyncio
    async def test_the_pair_as_recorded_is_one_dive_drawn_as_its_clocks_say(
        self, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        await _apply(async_db, diver.id, (FIXTURES / "two-computers.ssrf").read_bytes(), "two-computers.ssrf")

        [dive] = await _dives(async_db, diver)
        assert [recording.clock_ahead for recording in await _recordings(async_db, dive.id)] == [0, 0]

    @pytest.mark.asyncio
    async def test_a_document_dive_of_two_computers_an_hour_apart_is_created_on_the_zoned_clock(
        self, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        """Its time is the hour-late computer's, which is listed first; the dive it creates takes
        the time of the one that knows its time zone."""
        late, zoned = json.loads(LATE_PERDIX), json.loads(OCEAN_DOCUMENT)
        late["dives"][0]["recordings"].append(zoned["dives"][0]["recordings"][0])

        await _apply(async_db, diver.id, json.dumps(late).encode())

        [dive] = await _dives(async_db, diver)
        assert dive.utc_offset_minutes == OFFSET
        assert abs((dive.start_time - (START + timedelta(seconds=32))).total_seconds()) <= 5
        ahead = _ahead_by_serial(await _recordings(async_db, dive.id))
        assert ahead["253810000400"] == 0 and _about(ahead["D9772626"], 3600)

    @pytest.mark.asyncio
    async def test_the_hour_late_one_first_then_the_zoned_one_moves_the_dive_onto_the_zoned_clock(
        self, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        await _apply(async_db, diver.id, LATE_PERDIX)

        await _apply(async_db, diver.id, OCEAN_DOCUMENT)

        [dive] = await _dives(async_db, diver)
        # The moment the Perdix began, 32 s into the Ocean's record, by the Ocean's clock.
        assert dive.utc_offset_minutes == OFFSET
        assert abs((dive.start_time - (START + timedelta(seconds=32))).total_seconds()) <= 5
        ahead = _ahead_by_serial(await _recordings(async_db, dive.id))
        assert ahead["253810000400"] == 0 and _about(ahead["D9772626"], 3600)

    @pytest.mark.asyncio
    async def test_two_days_apart_is_not_attached_and_the_dives_page_suggests_it(
        self, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        await _apply(async_db, diver.id, OCEAN_DOCUMENT)

        await _apply(async_db, diver.id, _document(PERDIX, "2026-09-10T15:18:10", _second()))

        ocean, perdix = await _dives(async_db, diver)
        answer = await find_merge_candidates(async_db, user_id=diver.id, dive_id=ocean.id)
        assert [row.uuid for row in answer.dives] == [ocean.uuid, perdix.uuid]
        assert answer.merge_suggested and all(row.likely_same_dive for row in answer.dives)
        assert answer.dives[0].clock_ahead == 0 and _about(answer.dives[1].clock_ahead, 2 * 86400)
        # Laid over the Ocean's dive, where its line agrees.
        assert abs(answer.dives[1].start_on_axis - 32_000) <= 5_000

    @pytest.mark.asyncio
    async def test_of_two_dives_a_profile_matches_the_nearer_is_taken(
        self, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        farther, _ = _stored(db, diver, device=OCEAN, start=START - timedelta(hours=20), offset=OFFSET, line=_line())
        nearer, _ = _stored(db, diver, device=OCEAN, start=START, offset=OFFSET, line=_line())

        await _apply(async_db, diver.id, LATE_PERDIX)

        assert len(await _recordings(async_db, farther.id)) == 1
        assert [recording.device_serial for recording in await _recordings(async_db, nearer.id)] == [
            "253810000400",
            "D9772626",
        ]

    @pytest.mark.asyncio
    async def test_no_samples_are_read_for_a_recording_whose_outline_plainly_differs(
        self, db: Session, async_db: AsyncSession, diver: User, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Their spans and deepest readings pass the database's comparison, and their outlines do
        not: the Ocean's line read backwards."""
        line = _line()
        backwards = ProfileSeries(t=line.t, v=line.v[::-1])
        seeded = {
            _stored(db, diver, device=OCEAN, start=START + timedelta(minutes=minutes), offset=OFFSET, line=backwards)[
                1
            ].id
            for minutes in (0, 90, 180)
        }
        read: set[int] = set()
        loader = recording_clocks.load_depth_lines

        async def counted(db: AsyncSession, *, recording_ids: Any) -> Any:
            wanted = set(recording_ids)
            read.update(wanted)
            return await loader(db, recording_ids=wanted)

        monkeypatch.setattr(recording_clocks, "load_depth_lines", counted)

        await _apply(async_db, diver.id, LATE_PERDIX)

        assert len(await _dives(async_db, diver)) == 4
        assert not read & seeded


@needs_postgres
class TestTheClocks:
    @pytest.mark.asyncio
    async def test_a_dive_whose_time_the_diver_typed_keeps_it(
        self, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        typed = START + timedelta(minutes=5)
        dive, _ = _stored(db, diver, device=OCEAN, start=START, offset=OFFSET, line=_line())
        dive.start_time = typed
        db.commit()
        _stored(
            db,
            diver,
            device=PERDIX,
            start=_wall(START, OFFSET) + timedelta(seconds=3632),
            offset=None,
            line=_second(),
            dive=dive,
            ordinal=1,
        )

        await settle_clocks(async_db, dive_id=dive.id)
        await async_db.commit()

        [stored] = await _dives(async_db, diver)
        assert (stored.start_time, stored.utc_offset_minutes) == (typed, OFFSET)
        assert _about(_ahead_by_serial(await _recordings(async_db, dive.id))["D9772626"], 3600)

    @pytest.mark.parametrize(("apart", "corrected_to"), [(3600, 3600), (180, 0)], ids=["an hour", "three minutes"])
    @pytest.mark.asyncio
    async def test_on_a_dive_of_two_hours_an_hour_off_is_corrected_and_three_minutes_is_not(
        self, db: Session, async_db: AsyncSession, diver: User, apart: int, corrected_to: int
    ) -> None:
        dive, _ = _stored(db, diver, device=OCEAN, start=START, offset=OFFSET, line=_line(LONG))
        _stored(
            db,
            diver,
            device=PERDIX,
            start=_wall(START, OFFSET) + timedelta(seconds=apart + 32),
            offset=None,
            line=_second(LONG),
            dive=dive,
            ordinal=1,
        )

        await settle_clocks(async_db, dive_id=dive.id)
        await async_db.commit()

        assert _about(_ahead_by_serial(await _recordings(async_db, dive.id))["D9772626"], corrected_to)
        [recording] = [
            one for one in (await get_recordings_for_dives(async_db, dive_ids=[dive.id]))[dive.id] if one.ordinal == 1
        ]
        # On the axis where its line agrees, whatever its clock read.
        assert recording.start_on_dive_axis is not None
        assert abs(recording.start_on_dive_axis - (32_000 if corrected_to else (apart + 32) * 1000)) <= 5_000

    @pytest.mark.parametrize("garmin_first", [False, True], ids=["the Ocean first", "the Garmin first"])
    @pytest.mark.asyncio
    async def test_of_two_zoned_computers_the_one_first_in_the_accounts_order_gives_the_time(
        self, db: Session, async_db: AsyncSession, diver: User, garmin_first: bool
    ) -> None:
        """Both carry an offset and their clocks read an hour apart; the order of dive computers
        says whose is the dive's."""
        diver.dive_computer_order = ["3456789012", "253810000400"] if garmin_first else ["253810000400", "3456789012"]
        db.commit()
        dive, _ = _stored(db, diver, device=OCEAN, start=START, offset=OFFSET, line=_line())
        _stored(
            db,
            diver,
            device=GARMIN,
            start=START + timedelta(seconds=3632),
            offset=OFFSET,
            line=_second(),
            dive=dive,
            ordinal=1,
        )

        await settle_clocks(async_db, dive_id=dive.id)
        await async_db.commit()

        ahead = _ahead_by_serial(await _recordings(async_db, dive.id))
        [stored] = await _dives(async_db, diver)
        if garmin_first:
            assert _about(ahead["253810000400"], -3600) and ahead["3456789012"] == 0
            # The dive's time was the Ocean's, so it moves onto the Garmin's clock.
            assert abs((stored.start_time - (START + timedelta(seconds=3600))).total_seconds()) <= 5
        else:
            assert ahead["253810000400"] == 0 and _about(ahead["3456789012"], 3600)
            assert stored.start_time == START

        await settle_clocks(async_db, dive_id=dive.id)
        await async_db.commit()
        assert _ahead_by_serial(await _recordings(async_db, dive.id)) == ahead
        assert (await _dives(async_db, diver))[0].start_time == stored.start_time


def _pair(db: Session, diver: User, *, late: int = 32) -> tuple[Dive, Dive]:
    """The Ocean's dive and the Perdix's, an hour late on its clock, as two dives: the form offers
    no attach for a file an hour off."""
    ocean, _ = _stored(db, diver, device=OCEAN, start=START, offset=OFFSET, line=_line())
    perdix, _ = _stored(
        db,
        diver,
        device=PERDIX,
        start=_wall(START, OFFSET) + timedelta(seconds=3600 + late),
        offset=None,
        line=_second(late=max(late, 0)),
    )
    if late < 0:
        # Woke before the Ocean did: its own 0 is that much ahead of the Ocean's.
        db.execute(
            update(DiveProfile)
            .where(DiveProfile.dive_id == perdix.id)
            .values(data=_shifted(_line(phase=3, scale=1.02), -late))
        )
        db.commit()
    return ocean, perdix


def _shifted(line: ProfileSeries, seconds: int) -> dict[str, Any]:
    """The line with `seconds` more of surface before it."""
    return {"depth": {"t": [0, *(at + seconds * 1000 for at in line.t)], "v": [0, *line.v]}}


@pytest.fixture
def merging(monkeypatch: pytest.MonkeyPatch) -> None:
    """The merge route with Redis out of the way, as `test_dive_merge_rows.py` drives it."""
    for name in (
        "invalidate_dive_caches",
        "invalidate_gear_caches",
        "invalidate_trip_caches",
        "invalidate_dive_site_caches",
        "invalidate_contact_caches",
        "invalidate_course_caches",
    ):
        monkeypatch.setattr(dives_module, name, AsyncMock())
    monkeypatch.setattr(dives_module, "_cached_read_dive", _cached_read_dive.__wrapped__)  # type: ignore[attr-defined]


async def _merge(db: AsyncSession, diver: User, *dives: Dive) -> Any:
    return await merge_dives(
        request=Mock(),
        values=DiveMergeRequest(dive_uuids=[dive.uuid for dive in dives]),
        current_user={"id": diver.id, "uuid": diver.uuid, "is_superuser": False},
        db=db,
    )


@needs_postgres
class TestTheMergeList:
    @pytest.mark.asyncio
    async def test_the_pair_is_suggested_from_either_dives_page_and_merges_onto_one_axis(
        self, db: Session, async_db: AsyncSession, diver: User, merging: None
    ) -> None:
        ocean, perdix = _pair(db, diver)

        from_ocean = await find_merge_candidates(async_db, user_id=diver.id, dive_id=ocean.id)
        from_perdix = await find_merge_candidates(async_db, user_id=diver.id, dive_id=perdix.id)

        for answer, ahead in ((from_ocean, 3600), (from_perdix, -3600)):
            assert [row.uuid for row in answer.dives] == [ocean.uuid, perdix.uuid]
            assert answer.merge_suggested and all(row.likely_same_dive for row in answer.dives)
            placed = answer.dives[1] if ahead > 0 else answer.dives[0]
            assert _about(placed.clock_ahead, ahead)
        assert abs(from_ocean.dives[1].start_on_axis - 32_000) <= 5_000

        # Named the other way round, the dive the list shows first still survives.
        await _merge(async_db, diver, perdix, ocean)

        [merged] = await _dives(async_db, diver)
        assert merged.id == ocean.id and (merged.start_time, merged.utc_offset_minutes) == (START, OFFSET)
        recordings = {
            one.device.serial if one.device else None: one
            for one in (await get_recordings_for_dives(async_db, dive_ids=[merged.id]))[merged.id]
        }
        assert _about(recordings["D9772626"].clock_ahead, 3600)
        assert recordings["253810000400"].start_on_dive_axis == 0
        assert abs((recordings["D9772626"].start_on_dive_axis or 0) - 32_000) <= 5_000

    @pytest.mark.asyncio
    async def test_a_computer_that_woke_first_survives_and_its_time_moves_onto_the_zoned_clock(
        self, db: Session, async_db: AsyncSession, diver: User, merging: None
    ) -> None:
        ocean, perdix = _pair(db, diver, late=-40)

        answer = await find_merge_candidates(async_db, user_id=diver.id, dive_id=ocean.id)
        assert [row.uuid for row in answer.dives] == [perdix.uuid, ocean.uuid]

        await _merge(async_db, diver, ocean, perdix)

        [merged] = await _dives(async_db, diver)
        assert merged.id == perdix.id and merged.utc_offset_minutes == OFFSET
        assert abs((merged.start_time - (START - timedelta(seconds=40))).total_seconds()) <= 5

    @pytest.mark.asyncio
    async def test_a_dive_holding_a_computer_an_hour_ahead_does_not_draw_in_the_dive_after_it(
        self, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        """The next dive starts 70 minutes after this one ended, and 10 after the end its
        hour-ahead computer's clock gives it."""
        dive, _ = _stored(db, diver, device=OCEAN, start=START, offset=OFFSET, line=_line())
        _stored(
            db,
            diver,
            device=PERDIX,
            start=_wall(START, OFFSET) + timedelta(seconds=3632),
            offset=None,
            line=_second(),
            dive=dive,
            ordinal=1,
        )
        after, _ = _stored(
            db, diver, device=OCEAN, start=START + timedelta(seconds=3060 + 70 * 60), offset=OFFSET, line=_line(FLAT)
        )
        await settle_clocks(async_db, dive_id=dive.id)
        await async_db.commit()

        answer = await find_merge_candidates(async_db, user_id=diver.id, dive_id=dive.id)

        assert [row.uuid for row in answer.dives] == [dive.uuid]
        assert after.uuid not in {row.uuid for row in answer.dives}

    @pytest.mark.asyncio
    async def test_of_two_dives_of_one_computer_only_the_nearest_is_placed(
        self, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        ocean, _ = _stored(db, diver, device=OCEAN, start=START, offset=OFFSET, line=_line())
        nearer, _ = _stored(
            db,
            diver,
            device=PERDIX,
            start=_wall(START, OFFSET) + timedelta(days=2, seconds=32),
            offset=None,
            line=_second(),
        )
        _stored(
            db,
            diver,
            device=PERDIX,
            start=_wall(START, OFFSET) + timedelta(days=5, seconds=32),
            offset=None,
            line=_second(),
        )

        answer = await find_merge_candidates(async_db, user_id=diver.id, dive_id=ocean.id)

        assert [row.uuid for row in answer.dives] == [ocean.uuid, nearer.uuid]

    @pytest.mark.asyncio
    async def test_keeping_them_separate_is_written_on_the_dive_its_line_placed(
        self, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        ocean, perdix = _pair(db, diver)

        await keep_separate(async_db, user_id=diver.id, dive_id=ocean.id)
        await async_db.commit()

        kept = {dive.id: dive.kept_separate_at for dive in await _dives(async_db, diver)}
        assert kept[ocean.id] is not None and kept[perdix.id] is not None
        assert not (await find_merge_candidates(async_db, user_id=diver.id, dive_id=ocean.id)).merge_suggested
