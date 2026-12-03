"""What a merge does to the rows: which recordings survive, where the files end up, and what
the surviving dive comes out claiming.

`test_dive_merge.py` pins the arithmetic, which is pure. This pins the writes, and every one
of them needs a real database to be true at all: the ordinal's unique index as recordings
move between dives, the `ON DELETE CASCADE` that takes a folded recording's profile with it,
the `(dive_id, x_id)` uniqueness that decides which links can move, and the soft delete on
the dive that goes.

Same skip-if-unreachable guard and same write-real-rows-and-leave-them convention as
`test_dive_recordings_rows.py`; see the note there.
"""

import hashlib
import io
import uuid as uuid_pkg
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import UploadFile
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from src.app.api.v1 import dives as dives_module
from src.app.api.v1.dives import _cached_read_dive, merge_dives
from src.app.core.exceptions.http_exceptions import NotFoundException, UnprocessableEntityException
from src.app.core.security import create_dive_file_token
from src.app.models.dive import Dive
from src.app.models.dive_dive_site import DiveDiveSite
from src.app.models.dive_file import DiveFile
from src.app.models.dive_gear_item import DiveGearItem
from src.app.models.dive_mixture import DiveMixture
from src.app.models.dive_person import DivePerson
from src.app.models.dive_profile import DiveProfile
from src.app.models.dive_recording import DiveRecording
from src.app.models.dive_species import DiveSpecies
from src.app.models.dive_tag import DiveTag
from src.app.models.gear_item import GearItem
from src.app.models.user import User
from src.app.schemas.dive import DiveMergeRequest
from src.app.services import blob_store
from src.app.services.dive_files import store_recording_file
from src.app.services.dive_profiles import MERGE_PARSER_KEY, load_stored_profile
from src.app.services.fold_backfill import backfill_folds
from src.app.services.recording_shape import in_water_of
from tests.conftest import db_available
from tests.helpers.dive_files import suunto_json
from tests.helpers.generators import (
    create_dive,
    create_dive_site,
    create_gear_item,
    create_person,
    create_species,
    create_tag,
    create_user,
)

pytestmark = pytest.mark.skipif(not db_available(), reason="No database connection available")

# The two halves of the interrupted Perdix dive, as numbers rather than as the file: what
# these pin is the fold, and an inline Suunto app JSON export (`tests/helpers/dive_files.py`)
# is the cheapest file that states a start with its offset.
FIRST_START = "2026-09-08T15:17:38.000+03:00"
SECOND_START = "2026-09-08T15:21:21.000+03:00"  # 223 s later
RESTART_DELTA = 223
FIRST_PART_SAMPLES = 19
SECOND_PART_SAMPLES = 295


def _samples(
    count: int, *, step: int = 10, depth_cm: int = 500, pressure_mbar: int | None = None
) -> tuple[tuple[float, float] | tuple[float, float, int, int], ...]:
    return tuple(
        (index * step, depth_cm / 100)
        if pressure_mbar is None
        else (index * step, depth_cm / 100, 0, pressure_mbar * 100)
        for index in range(count)
    )


def _export(
    *,
    start: str,
    serial: str = "253810000400",
    duration: int = 1800,
    max_depth: str = "19.04",
    samples: tuple[tuple[float, float] | tuple[float, float, int, int], ...] = (),
    cns_end: float | None = None,
    heart_rates: tuple[tuple[float, int], ...] = (),
) -> bytes:
    return suunto_json(
        start=start,
        serial=serial,
        duration=duration,
        max_depth=float(max_depth),
        samples=samples,
        cns_end=cns_end,
        heart_rates=heart_rates,
    )


@pytest.fixture
def volume(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(blob_store.settings, "FILE_STORAGE_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def diver(db: Session) -> User:
    return create_user(db)


@pytest.fixture
def merging(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drive the real handler with Redis out of the way.

    The route itself is thin - two ownership checks, the service, the recalculations - but
    it ends by dropping the caches and reading the survivor back through a `@cache`d helper,
    neither of which has a Redis to talk to here. `__wrapped__` is the undecorated read, the
    same idiom `test_owned_read_scoping.py` uses, so what comes back is the real response
    body rather than a stub.
    """
    monkeypatch.setattr(dives_module, "invalidate_dive_caches", AsyncMock())
    monkeypatch.setattr(dives_module, "invalidate_gear_caches", AsyncMock())
    monkeypatch.setattr(dives_module, "invalidate_trip_caches", AsyncMock())
    monkeypatch.setattr(dives_module, "invalidate_dive_site_caches", AsyncMock())
    monkeypatch.setattr(dives_module, "invalidate_contact_caches", AsyncMock())
    monkeypatch.setattr(dives_module, "invalidate_course_caches", AsyncMock())
    monkeypatch.setattr(dives_module, "_cached_read_dive", _cached_read_dive.__wrapped__)  # type: ignore[attr-defined]


def _dive_at(db: Session, diver: User, when: datetime, *, number: int = 1, **columns: Any) -> Dive:
    """A dive at a chosen instant. `create_dive` fixes one, and which of two dives is earlier
    is the whole question here."""
    dive = create_dive(db, diver)
    dive.dive_number = number
    dive.start_time = when
    dive.utc_offset_minutes = 180
    for name, value in columns.items():
        setattr(dive, name, value)
    db.commit()
    return dive


async def _attach(db: AsyncSession, diver: User, dive: Dive, content: bytes, *, filename: str) -> Any:
    return await store_recording_file(
        db,
        user_id=diver.id,
        user_uuid=diver.uuid,
        dive_id=dive.id,
        upload=UploadFile(filename=filename, file=io.BytesIO(content)),
        file_token=create_dive_file_token(
            user_uuid=diver.uuid, sha256=hashlib.sha256(content).hexdigest(), parser_key="suunto_json"
        ),
    )


async def _merge(db: AsyncSession, diver: User, *dives: Dive) -> Any:
    return await merge_dives(
        request=Mock(),
        values=DiveMergeRequest(dive_uuids=[dive.uuid for dive in dives]),
        current_user={"id": diver.id, "uuid": diver.uuid, "is_superuser": False},
        db=db,
    )


async def _recordings(db: AsyncSession, dive: Dive) -> list[DiveRecording]:
    rows = await db.execute(
        select(DiveRecording).where(DiveRecording.dive_id == dive.id).order_by(DiveRecording.ordinal)
    )
    return list(rows.scalars().all())


async def _profile(db: AsyncSession, recording_id: int) -> Any:
    """Explicit columns, `data` included. The payload is `deferred` on the model, so reading
    it off an entity lazy-loads - which in an async session is a `MissingGreenlet` rather
    than a query."""
    return (
        await db.execute(
            select(
                DiveProfile.parser_key,
                DiveProfile.duration,
                DiveProfile.depth_sample_count,
                DiveProfile.dive_id,
                DiveProfile.data,
            ).where(DiveProfile.recording_id == recording_id)
        )
    ).one()


async def _row(db: AsyncSession, dive: Dive) -> Any:
    return (
        await db.execute(
            select(Dive.submerged_time, Dive.avg_depth, Dive.max_depth, Dive.notes, Dive.is_deleted).where(
                Dive.id == dive.id
            )
        )
    ).one()


async def _two_halves(
    db: AsyncSession, sync_db: Session, diver: User, *, cns_ends: tuple[float | None, float | None] = (None, None)
) -> tuple[Dive, Dive]:
    """One computer's two records of one dive, as two dives - which is how they reach the app.

    The second dive is logged four minutes after the first, which is the diver's own entry;
    the two *recordings* are 223 seconds apart, which is what the fold uses. The two numbers
    are deliberately different, because using the dives' delta is the mistake this feature
    can make silently.
    """
    first = _dive_at(sync_db, diver, datetime(2026, 9, 8, 12, 17, 38, tzinfo=UTC), number=214)
    second = _dive_at(sync_db, diver, datetime(2026, 9, 8, 12, 21, 38, tzinfo=UTC), number=215)
    await _attach(
        db,
        diver,
        first,
        _export(
            start=FIRST_START,
            duration=180,
            max_depth="5.0",
            samples=_samples(FIRST_PART_SAMPLES, depth_cm=500),
            cns_end=cns_ends[0],
        ),
        filename="part-one.json",
    )
    await _attach(
        db,
        diver,
        second,
        _export(
            start=SECOND_START,
            duration=2921,
            max_depth="19.04",
            samples=_samples(SECOND_PART_SAMPLES, depth_cm=1904),
            cns_end=cns_ends[1],
        ),
        filename="part-two.json",
    )
    return first, second


class TestOneComputersTwoRecordsFoldIntoOne:
    @pytest.mark.asyncio
    async def test_the_two_recordings_become_one(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        first, second = await _two_halves(async_db, db, diver)

        result = await _merge(async_db, diver, first, second)

        assert result.removed_dive_uuids == [second.uuid]
        assert [row.ordinal for row in await _recordings(async_db, first)] == [0]

    @pytest.mark.asyncio
    async def test_the_samples_land_on_one_axis_with_the_gap_intact(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """The whole point, end to end: 19 samples then 295, offset by the **recordings'**
        223-second delta and not by the dives' 240, with the 43 seconds the computer was off
        left empty.
        """
        first, second = await _two_halves(async_db, db, diver)

        await _merge(async_db, diver, first, second)

        recording = (await _recordings(async_db, first))[0]
        profile = await _profile(async_db, recording.id)
        times = profile.data["depth"]["t"]
        assert len(times) == FIRST_PART_SAMPLES + SECOND_PART_SAMPLES == 314
        assert times[FIRST_PART_SAMPLES] == RESTART_DELTA * 1000
        assert times[FIRST_PART_SAMPLES] - times[FIRST_PART_SAMPLES - 1] == 43_000
        assert profile.duration == 3_163_000

    @pytest.mark.asyncio
    async def test_the_dive_starts_on_the_earlier_records_readouts_and_ends_on_the_later_records(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """The two records run one after the other, so the first half's end is the restart's
        reading, not the dive's. A start or end only one half recorded comes from that half."""
        first, second = await _two_halves(async_db, db, diver)
        await async_db.execute(
            update(DiveRecording)
            .where(DiveRecording.dive_id == first.id)
            .values(cns_start=3.0, cns_end=5.0, otu_start=1.0, surface_pressure_bar=1.01)
        )
        await async_db.execute(
            update(DiveRecording)
            .where(DiveRecording.dive_id == second.id)
            .values(cns_start=5.0, cns_end=11.0, otu_end=22.0, surface_pressure_bar=1.02)
        )
        await async_db.commit()

        await _merge(async_db, diver, first, second)

        [recording] = await _recordings(async_db, first)
        assert (
            recording.cns_start,
            recording.cns_end,
            recording.otu_start,
            recording.otu_end,
            recording.surface_pressure_bar,
        ) == (3.0, 11.0, 1.0, 22.0, 1.01)

    @pytest.mark.asyncio
    async def test_a_tank_both_halves_recorded_ends_on_the_later_records_pressure(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """Otherwise the merged dive breathes 80 bar over both halves' time, half its real
        rate."""
        first, second = await _two_halves(async_db, db, diver)
        db.add_all(
            [
                DiveMixture(
                    dive_id=first.id, gas_number=0, oxygen=21.0, helium=0.0, start_pressure=200.0, end_pressure=120.0
                ),
                DiveMixture(
                    dive_id=second.id, gas_number=0, oxygen=21.0, helium=0.0, start_pressure=120.0, end_pressure=50.0
                ),
            ]
        )
        db.commit()

        await _merge(async_db, diver, first, second)

        rows = (
            await async_db.execute(
                select(DiveMixture.start_pressure, DiveMixture.end_pressure).where(DiveMixture.dive_id == first.id)
            )
        ).all()
        assert [tuple(row) for row in rows] == [(200.0, 50.0)]

    @pytest.mark.asyncio
    async def test_the_absorbed_records_device_and_settings_fill_the_survivors_blanks(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """What a second file of one recording fills, the fold fills too: the firmware and the
        deco model only the second half's export named, beside the mode the first half's did."""
        first, second = await _two_halves(async_db, db, diver)
        await async_db.execute(
            update(DiveRecording)
            .where(DiveRecording.dive_id == first.id)
            .values(device_firmware=None, mode="open_circuit", deco_algorithm=None, deco_gf_low=None, deco_gf_high=None)
        )
        await async_db.execute(
            update(DiveRecording)
            .where(DiveRecording.dive_id == second.id)
            .values(device_firmware="2.1.4", mode="ccr", deco_algorithm="buhlmann", deco_gf_low=40, deco_gf_high=85)
        )
        await async_db.commit()

        await _merge(async_db, diver, first, second)

        [recording] = await _recordings(async_db, first)
        assert (
            recording.device_firmware,
            recording.mode,
            recording.deco_algorithm,
            recording.deco_gf_low,
            recording.deco_gf_high,
        ) == ("2.1.4", "open_circuit", "buhlmann", 40, 85)

    @pytest.mark.asyncio
    async def test_the_folded_samples_are_marked_as_a_merge(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """`merge` is what stops `backfill_profiles` overwriting the fold with one half of
        itself, read back off the very files the merge kept - which is exactly the case that
        made the provenance live on the profile rather than on a file.
        """
        first, second = await _two_halves(async_db, db, diver)

        await _merge(async_db, diver, first, second)

        recording = (await _recordings(async_db, first))[0]
        assert (await _profile(async_db, recording.id)).parser_key == MERGE_PARSER_KEY

    @pytest.mark.asyncio
    async def test_the_average_heart_rate_is_over_the_two_halves_stored_readings(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """A merge folds two stored profiles, each already capped, and nothing re-reads the
        files - so its figure is the mean of what the halves kept, which on the second half's
        2 900 lopsided readings is not the mean of the readings themselves."""
        readings = [150 if index % 100 == 0 else 60 for index in range(2_900)]
        first = _dive_at(db, diver, datetime(2026, 9, 8, 12, 17, 38, tzinfo=UTC), number=214)
        second = _dive_at(db, diver, datetime(2026, 9, 8, 12, 21, 38, tzinfo=UTC), number=215)
        halves = (
            (first, FIRST_START, 180, ((5.5, 80), (95.5, 90)), "part-one.json"),
            (
                second,
                SECOND_START,
                2921,
                tuple((index + 0.5, bpm) for index, bpm in enumerate(readings)),
                "part-two.json",
            ),
        )
        for dive, start, duration, heart_rates, filename in halves:
            content = _export(
                start=start,
                duration=duration,
                samples=_samples(duration // 10, depth_cm=1000),
                heart_rates=heart_rates,
            )
            await _attach(async_db, diver, dive, content, filename=filename)
        kept = [
            value
            for dive in (first, second)
            for value in (await _profile(async_db, (await _recordings(async_db, dive))[0].id)).data["heart_rate"]["v"]
        ]
        assert len(kept) < 2 + len(readings)

        await _merge(async_db, diver, first, second)

        recording = (await _recordings(async_db, first))[0]
        summary = (
            await async_db.execute(
                select(DiveProfile.max_heart_rate_bpm, DiveProfile.avg_heart_rate_bpm).where(
                    DiveProfile.recording_id == recording.id
                )
            )
        ).one()
        assert summary.max_heart_rate_bpm == 150
        assert summary.avg_heart_rate_bpm == round(sum(kept) / len(kept))
        assert summary.avg_heart_rate_bpm != round(sum([80, 90, *readings]) / (2 + len(readings)))

    @pytest.mark.asyncio
    async def test_both_halves_files_stay_downloadable_on_the_one_recording(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """Nothing on this server can produce folded samples again, so the files either half
        held are the only evidence left of what the computer wrote."""
        first, second = await _two_halves(async_db, db, diver)

        await _merge(async_db, diver, first, second)

        recording = (await _recordings(async_db, first))[0]
        files = (await async_db.execute(select(DiveFile).where(DiveFile.recording_id == recording.id))).scalars().all()
        assert sorted(row.original_filename for row in files) == ["part-one.json", "part-two.json"]
        assert all(row.dive_id == first.id for row in files)
        assert all((volume / row.storage_key).exists() for row in files)

    @pytest.mark.asyncio
    async def test_the_surviving_recordings_own_gate_figures_are_recomputed(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """`duration` and `max_depth` on the recording are the match gates' columns. After a
        fold the recording describes both records, so leaving them at the first half's 180
        and 5.0 would have every later gate comparing an incoming file against half a dive.
        """
        first, second = await _two_halves(async_db, db, diver)

        await _merge(async_db, diver, first, second)

        recording = (await _recordings(async_db, first))[0]
        assert recording.duration == 3163
        assert recording.max_depth == 19.04
        # The axis origin, which is the earlier of the two *records*.
        assert recording.start_time == datetime(2026, 9, 8, 12, 17, 38, tzinfo=UTC)

    @pytest.mark.asyncio
    async def test_the_dives_figures_are_its_time_in_the_water_over_the_merged_profile(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """The computer went off 5 m down, so the 43 seconds it was off count: 223 plus the
        second record's 2 940 in the water. The average is over the same 3 163 seconds."""
        first, second = await _two_halves(async_db, db, diver)

        await _merge(async_db, diver, first, second)

        row = await _row(async_db, first)
        assert row.submerged_time == 3163
        assert row.avg_depth == round((180 * 5.0 + 43 * (5.0 + 19.04) / 2 + 2940 * 19.04) / 3163, 2)
        assert row.max_depth == 19.04

    @pytest.mark.asyncio
    async def test_the_stretch_after_the_diver_surfaced_is_not_time_in_the_water(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """A diver who surfaced to reposition the boat: the first record ends at the surface,
        so the 43 seconds before the second began are left out where the sampled span would
        count them."""
        first = _dive_at(db, diver, datetime(2026, 9, 8, 12, 17, 38, tzinfo=UTC), number=214)
        second = _dive_at(db, diver, datetime(2026, 9, 8, 12, 21, 38, tzinfo=UTC), number=215)
        surfaced = (*_samples(FIRST_PART_SAMPLES - 1, depth_cm=500), (180.0, 0.0))
        await _attach(async_db, diver, first, _export(start=FIRST_START, samples=surfaced), filename="one.json")
        await _attach(
            async_db,
            diver,
            second,
            _export(start=SECOND_START, samples=_samples(SECOND_PART_SAMPLES, depth_cm=1904)),
            filename="two.json",
        )

        await _merge(async_db, diver, first, second)

        assert (await _row(async_db, first)).submerged_time == 180 + 2940

    @pytest.mark.asyncio
    async def test_the_later_dive_is_soft_deleted(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        first, second = await _two_halves(async_db, db, diver)

        await _merge(async_db, diver, first, second)

        assert (await _row(async_db, second)).is_deleted is True
        assert await _recordings(async_db, second) == []

    @pytest.mark.asyncio
    async def test_naming_the_two_dives_the_other_way_round_merges_the_same_way(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """The earlier dive survives, and which one that is is the server's answer rather
        than a property of the request body's order."""
        first, second = await _two_halves(async_db, db, diver)

        result = await _merge(async_db, diver, second, first)

        assert result.dive.uuid == first.uuid
        assert result.removed_dive_uuids == [second.uuid]


class TestTwoDifferentComputers:
    @pytest.mark.asyncio
    async def test_the_recordings_are_appended_rather_than_folded(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """Subsurface's *join*. Both machines were recording the whole time, so there is
        nothing to fold - their samples describe the same seconds from two wrists."""
        first = _dive_at(db, diver, datetime(2026, 9, 8, 12, 17, 38, tzinfo=UTC), number=214)
        second = _dive_at(db, diver, datetime(2026, 9, 8, 12, 18, 10, tzinfo=UTC), number=215)
        await _attach(async_db, diver, first, _export(start=FIRST_START, samples=_samples(5)), filename="suunto.json")
        await _attach(
            async_db,
            diver,
            second,
            _export(start="2026-09-08T15:18:10.000+03:00", serial="D9772626", samples=_samples(5)),
            filename="perdix.json",
        )

        result = await _merge(async_db, diver, first, second)

        assert len(result.dive.recordings) == 2
        recordings = await _recordings(async_db, first)
        assert [row.ordinal for row in recordings] == [0, 1]
        assert [row.device_serial for row in recordings] == ["253810000400", "D9772626"]

    @pytest.mark.asyncio
    async def test_the_surviving_dive_keeps_its_own_time_and_average(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """Both computers recorded the same time in the water, so the survivor's figures are
        its primary computer's and no span across the two replaces them. The maximum is still
        the deepest either reached."""
        first = _dive_at(
            db, diver, datetime(2026, 9, 8, 12, 17, 38, tzinfo=UTC), number=214, submerged_time=2400, avg_depth=4.0
        )
        second = _dive_at(db, diver, datetime(2026, 9, 8, 12, 18, 10, tzinfo=UTC), number=215)
        await _attach(async_db, diver, first, _export(start=FIRST_START, samples=_samples(5)), filename="a.json")
        await _attach(
            async_db,
            diver,
            second,
            _export(start="2026-09-08T15:18:10.000+03:00", serial="D9772626", samples=_samples(5, depth_cm=900)),
            filename="b.json",
        )

        await _merge(async_db, diver, first, second)

        row = await _row(async_db, first)
        assert (row.submerged_time, row.avg_depth, row.max_depth) == (2400, 4.0, 9.0)

    @pytest.mark.asyncio
    async def test_the_appended_recording_keeps_its_own_samples_and_start(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """A recording's `times` are elapsed from its own start, which moves with it, so
        nothing about its profile changes when it changes dive."""
        first = _dive_at(db, diver, datetime(2026, 9, 8, 12, 17, 38, tzinfo=UTC), number=214)
        second = _dive_at(db, diver, datetime(2026, 9, 8, 12, 18, 10, tzinfo=UTC), number=215)
        await _attach(async_db, diver, first, _export(start=FIRST_START, samples=_samples(5)), filename="a.json")
        await _attach(
            async_db,
            diver,
            second,
            _export(start="2026-09-08T15:18:10.000+03:00", serial="D9772626", samples=_samples(5)),
            filename="b.json",
        )

        await _merge(async_db, diver, first, second)

        appended = (await _recordings(async_db, first))[1]
        assert appended.start_time == datetime(2026, 9, 8, 12, 18, 10, tzinfo=UTC)
        profile = await _profile(async_db, appended.id)
        assert profile.data["depth"]["t"] == [0, 10_000, 20_000, 30_000, 40_000]
        assert profile.dive_id == first.id


class TestWhatTheMergeRefuses:
    @pytest.mark.asyncio
    async def test_a_hand_entered_dive_is_refused_by_number(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """A dive with no recording has nothing this could fold, and the message says which
        of the two it was - the diver is looking at both."""
        recorded = _dive_at(db, diver, datetime(2026, 9, 8, 12, 17, 38, tzinfo=UTC), number=214)
        by_hand = _dive_at(db, diver, datetime(2026, 9, 8, 12, 21, 38, tzinfo=UTC), number=215)
        await _attach(async_db, diver, recorded, _export(start=FIRST_START), filename="a.json")

        with pytest.raises(UnprocessableEntityException, match="Dive 215"):
            await _merge(async_db, diver, recorded, by_hand)

    @pytest.mark.asyncio
    async def test_neither_dive_is_touched_by_a_refusal(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        recorded = _dive_at(db, diver, datetime(2026, 9, 8, 12, 17, 38, tzinfo=UTC), number=214)
        by_hand = _dive_at(db, diver, datetime(2026, 9, 8, 12, 21, 38, tzinfo=UTC), number=215)
        await _attach(async_db, diver, recorded, _export(start=FIRST_START), filename="a.json")

        with pytest.raises(UnprocessableEntityException):
            await _merge(async_db, diver, recorded, by_hand)

        assert (await _row(async_db, by_hand)).is_deleted is False
        assert len(await _recordings(async_db, recorded)) == 1

    @pytest.mark.asyncio
    async def test_another_divers_dive_is_a_404(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """Indistinguishable from a dive that does not exist, so someone else's uuid stays
        unprobeable - and it is refused before anything is read off either dive."""
        stranger = create_user(db)
        mine = _dive_at(db, diver, datetime(2026, 9, 8, 12, 17, 38, tzinfo=UTC), number=214)
        theirs = _dive_at(db, stranger, datetime(2026, 9, 8, 12, 21, 38, tzinfo=UTC), number=1)
        await _attach(async_db, diver, mine, _export(start=FIRST_START), filename="a.json")

        with pytest.raises(NotFoundException, match="Dive not found"):
            await _merge(async_db, diver, mine, theirs)

    @pytest.mark.asyncio
    async def test_a_deeper_average_than_the_recordings_reached_is_refused(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """`ck_dive_avg_depth_within_max` would otherwise refuse the write from inside the
        transaction, where an `IntegrityError` is a 500 rather than anything a diver can act
        on. The number to change is the average, which is theirs and on a form they can
        reach.
        """
        first = _dive_at(
            db, diver, datetime(2026, 9, 8, 12, 17, 38, tzinfo=UTC), number=214, avg_depth=30.0, max_depth=45.0
        )
        second = _dive_at(db, diver, datetime(2026, 9, 8, 12, 18, 10, tzinfo=UTC), number=215)
        await _attach(async_db, diver, first, _export(start=FIRST_START, samples=_samples(5)), filename="a.json")
        await _attach(
            async_db,
            diver,
            second,
            _export(start="2026-09-08T15:18:10.000+03:00", serial="D9772626", samples=_samples(5)),
            filename="b.json",
        )

        with pytest.raises(UnprocessableEntityException, match="average depth"):
            await _merge(async_db, diver, first, second)

    @pytest.mark.asyncio
    async def test_a_fold_replaces_the_average_rather_than_refusing_it(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """A fold writes the average over its own samples, which cannot be deeper than their
        deepest, so the average the dive held is no reason to refuse it."""
        first, second = await _two_halves(async_db, db, diver)
        first.avg_depth = 30.0
        first.max_depth = 45.0
        db.commit()

        await _merge(async_db, diver, first, second)

        row = await _row(async_db, first)
        assert row.avg_depth is not None and row.avg_depth <= row.max_depth == 19.04

    def test_merging_a_dive_with_itself_is_refused_by_the_schema(self) -> None:
        """Before the route is entered at all: one uuid twice would soft-delete the dive it
        had just merged into."""
        one = uuid_pkg.uuid4()

        with pytest.raises(ValueError, match="cannot be merged with itself"):
            DiveMergeRequest(dive_uuids=[one, one])


class TestWhatElseMoves:
    @pytest.mark.asyncio
    async def test_sites_gear_and_species_arrive_without_duplicating_what_is_there(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """Each of the three carries a `(dive_id, x_id)` uniqueness constraint, and two halves
        of one dive name the same site and the same wing by construction - so the shared rows
        stay where they are and go down with the dive, and only what is new moves.
        """
        first, second = await _two_halves(async_db, db, diver)
        shared_site, other_site = create_dive_site(db, diver), create_dive_site(db, diver)
        shared_wing = create_gear_item(db, diver)
        fish = create_species(db)
        db.add_all(
            [
                DiveDiveSite(dive_id=first.id, dive_site_id=shared_site.id, position=0),
                DiveDiveSite(dive_id=second.id, dive_site_id=shared_site.id, position=0),
                DiveDiveSite(dive_id=second.id, dive_site_id=other_site.id, position=1),
                DiveGearItem(dive_id=first.id, gear_item_id=shared_wing.id, position=0),
                DiveGearItem(dive_id=second.id, gear_item_id=shared_wing.id, position=0),
                DiveSpecies(dive_id=second.id, species_id=fish.id, position=0),
            ]
        )
        db.commit()

        await _merge(async_db, diver, first, second)

        sites = (
            (
                await async_db.execute(
                    select(DiveDiveSite.dive_site_id)
                    .where(DiveDiveSite.dive_id == first.id)
                    .order_by(DiveDiveSite.position)
                )
            )
            .scalars()
            .all()
        )
        assert list(sites) == [shared_site.id, other_site.id]
        gear = (
            (await async_db.execute(select(DiveGearItem.gear_item_id).where(DiveGearItem.dive_id == first.id)))
            .scalars()
            .all()
        )
        assert list(gear) == [shared_wing.id]
        species = (
            (await async_db.execute(select(DiveSpecies.species_id).where(DiveSpecies.dive_id == first.id)))
            .scalars()
            .all()
        )
        assert list(species) == [fish.id]

    @pytest.mark.asyncio
    async def test_a_sighting_both_dives_record_keeps_this_dives_count_and_gains_the_others_blanks(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """Two records of one dive counted the same animals, so nothing is summed: the
        surviving dive's count stands, the other's fills one it lacks, and the other's note
        joins under its dive's number as the dives' own notes do. A sighting only the other
        dive has arrives whole."""
        first, second = await _two_halves(async_db, db, diver)
        lionfish, turtle, octopus = create_species(db), create_species(db), create_species(db)
        db.add_all(
            [
                DiveSpecies(dive_id=first.id, species_id=lionfish.id, position=0, notes="Under the bow."),
                DiveSpecies(dive_id=first.id, species_id=turtle.id, position=1, count=2),
                DiveSpecies(dive_id=second.id, species_id=lionfish.id, position=0, count=4, notes="Hunting."),
                DiveSpecies(dive_id=second.id, species_id=turtle.id, position=1, count=5),
                DiveSpecies(dive_id=second.id, species_id=octopus.id, position=2, count=1, notes="In a bottle."),
            ]
        )
        db.commit()

        await _merge(async_db, diver, first, second)

        rows = (
            await async_db.execute(
                select(DiveSpecies.species_id, DiveSpecies.count, DiveSpecies.notes)
                .where(DiveSpecies.dive_id == first.id)
                .order_by(DiveSpecies.position)
            )
        ).all()
        assert [tuple(row) for row in rows] == [
            (lionfish.id, 4, "Under the bow.\n\nNotes from dive 215, merged into this one:\nHunting."),
            (turtle.id, 2, ""),
            (octopus.id, 1, "In a bottle."),
        ]

    @pytest.mark.asyncio
    async def test_a_sighting_keeps_this_dives_band_or_count_and_takes_the_others_only_where_it_has_neither(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """The surviving dive's quantity stands whichever member it is, so a band is never
        overwritten by the other dive's count nor a count by its band; a sighting with
        neither takes the other's band."""
        first, second = await _two_halves(async_db, db, diver)
        grouper, jack, wrasse = create_species(db), create_species(db), create_species(db)
        db.add_all(
            [
                DiveSpecies(dive_id=first.id, species_id=grouper.id, position=0, abundance="abundant"),
                DiveSpecies(dive_id=first.id, species_id=jack.id, position=1),
                DiveSpecies(dive_id=first.id, species_id=wrasse.id, position=2, count=6),
                DiveSpecies(dive_id=second.id, species_id=grouper.id, position=0, count=40),
                DiveSpecies(dive_id=second.id, species_id=jack.id, position=1, abundance="many"),
                DiveSpecies(dive_id=second.id, species_id=wrasse.id, position=2, abundance="few"),
            ]
        )
        db.commit()

        await _merge(async_db, diver, first, second)

        rows = (
            await async_db.execute(
                select(DiveSpecies.species_id, DiveSpecies.count, DiveSpecies.abundance)
                .where(DiveSpecies.dive_id == first.id)
                .order_by(DiveSpecies.position)
            )
        ).all()
        assert [tuple(row) for row in rows] == [
            (grouper.id, None, "abundant"),
            (jack.id, None, "many"),
            (wrasse.id, 6, None),
        ]

    @pytest.mark.asyncio
    async def test_the_other_dives_people_arrive_and_a_shared_one_keeps_this_dives_role(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """A dive's people are links like its sites, so the absorbed dive's move and are
        appended after the surviving dive's own - and a person both halves name stays once,
        in the role the surviving dive gave them."""
        first, second = await _two_halves(async_db, db, diver)
        buddy, guide = create_person(db, diver), create_person(db, diver)
        db.add_all(
            [
                DivePerson(dive_id=first.id, person_id=buddy.id, position=0, role="buddy"),
                DivePerson(dive_id=second.id, person_id=guide.id, position=0, role="guide"),
                DivePerson(dive_id=second.id, person_id=buddy.id, position=1, role="companion"),
            ]
        )
        db.commit()

        await _merge(async_db, diver, first, second)

        rows = (
            await async_db.execute(
                select(DivePerson.person_id, DivePerson.role)
                .where(DivePerson.dive_id == first.id)
                .order_by(DivePerson.position)
            )
        ).all()
        assert [(row.person_id, row.role) for row in rows] == [(buddy.id, "buddy"), (guide.id, "guide")]

    @pytest.mark.asyncio
    async def test_the_other_dives_tags_arrive_and_its_rating_does_not(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """Tags are links, so they move as people do, a tag both halves carry kept once; a
        rating is a value the diver typed on the surviving dive, which stands - its own, or
        none."""
        first, second = await _two_halves(async_db, db, diver)
        night, wreck = create_tag(db, diver), create_tag(db, diver)
        second.rating = 5
        db.add_all(
            [
                DiveTag(dive_id=first.id, tag_id=night.id, position=0),
                DiveTag(dive_id=second.id, tag_id=wreck.id, position=0),
                DiveTag(dive_id=second.id, tag_id=night.id, position=1),
            ]
        )
        db.commit()

        await _merge(async_db, diver, first, second)

        rows = (
            await async_db.execute(select(DiveTag.tag_id).where(DiveTag.dive_id == first.id).order_by(DiveTag.position))
        ).scalars()
        assert list(rows) == [night.id, wreck.id]
        assert (await async_db.execute(select(Dive.rating).where(Dive.id == first.id))).scalar_one() is None

    @pytest.mark.asyncio
    async def test_the_other_dives_notes_arrive_under_a_heading(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        first, second = await _two_halves(async_db, db, diver)
        first.notes = "Dropped on the mooring."
        second.notes = "Computer died, restarted on the reef."
        db.commit()

        await _merge(async_db, diver, first, second)

        notes = (await _row(async_db, first)).notes
        assert notes.startswith("Dropped on the mooring.")
        assert "Notes from dive 215, merged into this one:" in notes
        assert notes.endswith("Computer died, restarted on the reef.")

    @pytest.mark.asyncio
    async def test_a_cylinder_the_other_dive_had_and_this_one_did_not_is_appended(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """`gas_number` is dive-scoped, so a cylinder arriving from the other dive takes the
        next free label rather than its own - and one the two dives agree on by mix is the
        same tank and is not duplicated.
        """
        first, second = await _two_halves(async_db, db, diver)
        db.add_all(
            [
                DiveMixture(dive_id=first.id, gas_number=0, oxygen=21.0, helium=0.0, start_pressure=200.0),
                DiveMixture(dive_id=second.id, gas_number=0, oxygen=21.0, helium=0.0, start_pressure=120.0),
                DiveMixture(dive_id=second.id, gas_number=1, oxygen=50.0, helium=0.0, start_pressure=200.0),
            ]
        )
        db.commit()

        await _merge(async_db, diver, first, second)

        rows = (
            (
                await async_db.execute(
                    select(DiveMixture).where(DiveMixture.dive_id == first.id).order_by(DiveMixture.id)
                )
            )
            .scalars()
            .all()
        )
        assert [(row.oxygen, row.gas_number) for row in rows] == [(21.0, 0), (50.0, 1)]

    @staticmethod
    def _vessel(db: Session, diver: User) -> GearItem:
        vessel = create_gear_item(db, diver)
        vessel.type = "cylinder"
        db.commit()
        return vessel

    @staticmethod
    async def _tanks(async_db: AsyncSession, dive: Dive) -> list[tuple[Any, ...]]:
        rows = await async_db.execute(
            select(DiveMixture.oxygen, DiveMixture.gear_item_id)
            .where(DiveMixture.dive_id == dive.id)
            .order_by(DiveMixture.id)
        )
        return [tuple(row) for row in rows]

    @pytest.mark.asyncio
    async def test_the_other_dives_vessel_fills_a_blank_link(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """A vessel picked on the absorbed half reaches the survivor's paired tank, which has
        none - otherwise the absorbed half's soft-delete would take the dive off its count."""
        first, second = await _two_halves(async_db, db, diver)
        vessel = self._vessel(db, diver)
        db.add_all(
            [
                DiveMixture(dive_id=first.id, gas_number=0, oxygen=21.0, helium=0.0, start_pressure=200.0),
                DiveMixture(
                    dive_id=second.id,
                    gas_number=0,
                    oxygen=21.0,
                    helium=0.0,
                    start_pressure=120.0,
                    gear_item_id=vessel.id,
                ),
            ]
        )
        db.commit()
        vessel_id = vessel.id

        await _merge(async_db, diver, first, second)

        assert await self._tanks(async_db, first) == [(21.0, vessel_id)]
        item = await async_db.get(GearItem, vessel_id, populate_existing=True)
        assert item is not None and item.dive_count == 1

    @pytest.mark.asyncio
    async def test_an_appended_tank_naming_a_vessel_the_dive_has_keeps_its_gas_alone(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """Two records of one dive linking one vessel on unpaired tanks: the appended one
        keeps its gas and loses the link rather than the unique index refusing the merge."""
        first, second = await _two_halves(async_db, db, diver)
        vessel = self._vessel(db, diver)
        db.add_all(
            [
                DiveMixture(dive_id=first.id, gas_number=0, oxygen=21.0, helium=0.0, gear_item_id=vessel.id),
                DiveMixture(dive_id=second.id, gas_number=0, oxygen=21.0, helium=0.0),
                DiveMixture(dive_id=second.id, gas_number=1, oxygen=50.0, helium=0.0, gear_item_id=vessel.id),
            ]
        )
        db.commit()
        vessel_id = vessel.id

        await _merge(async_db, diver, first, second)

        assert await self._tanks(async_db, first) == [(21.0, vessel_id), (50.0, None)]

    @pytest.mark.asyncio
    async def test_the_other_dives_tank_fills_this_ones_blanks_and_an_empty_one_is_not_appended(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """The other dive goes, so a tank the two agree on by mix would lose the values only
        that dive recorded; and a row carrying nothing is no tank either dive saw."""
        first, second = await _two_halves(async_db, db, diver)
        db.add_all(
            [
                DiveMixture(dive_id=first.id, gas_number=0, oxygen=21.0, helium=0.0),
                DiveMixture(
                    dive_id=second.id,
                    gas_number=0,
                    oxygen=21.0,
                    helium=0.0,
                    volume=12.0,
                    start_pressure=200.0,
                    end_pressure=50.0,
                ),
                DiveMixture(dive_id=second.id, gas_number=None),
            ]
        )
        db.commit()

        await _merge(async_db, diver, first, second)

        rows = (
            await async_db.execute(
                select(
                    DiveMixture.oxygen,
                    DiveMixture.volume,
                    DiveMixture.start_pressure,
                    DiveMixture.end_pressure,
                    DiveMixture.gas_number,
                )
                .where(DiveMixture.dive_id == first.id)
                .order_by(DiveMixture.id)
            )
        ).all()
        assert [tuple(row) for row in rows] == [(21.0, 12.0, 200.0, 50.0, 0)]

    @pytest.mark.asyncio
    async def test_a_second_computers_pressure_channels_are_relabelled_as_they_move(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """The appended branch, where the labelling genuinely differs: this dive calls its
        back gas 7 and the arriving computer calls its own tank 0, so the channel has to be
        renumbered or the chart reads that tank's pressure off nothing.
        """
        first = _dive_at(db, diver, datetime(2026, 9, 8, 12, 17, 38, tzinfo=UTC), number=214)
        second = _dive_at(db, diver, datetime(2026, 9, 8, 12, 18, 10, tzinfo=UTC), number=215)
        db.add_all(
            [
                DiveMixture(dive_id=first.id, gas_number=7, oxygen=21.0, helium=0.0),
                # The second dive's own label, which is what its stored profile's pressure
                # channel names: the reader labels the one transmitting slot 0.
                DiveMixture(dive_id=second.id, gas_number=0, oxygen=21.0, helium=0.0),
            ]
        )
        db.commit()
        await _attach(async_db, diver, first, _export(start=FIRST_START, samples=_samples(5)), filename="a.json")
        await _attach(
            async_db,
            diver,
            second,
            _export(
                start="2026-09-08T15:18:10.000+03:00",
                serial="D9772626",
                samples=_samples(5, pressure_mbar=200000),
            ),
            filename="b.json",
        )
        before = await _profile(async_db, (await _recordings(async_db, second))[0].id)
        assert [series["gas_number"] for series in before.data["pressure"]] == [0]

        await _merge(async_db, diver, first, second)

        appended = (await _recordings(async_db, first))[1]
        profile = await _profile(async_db, appended.id)
        assert [series["gas_number"] for series in profile.data["pressure"]] == [7]

    @pytest.mark.asyncio
    async def test_a_channel_matching_an_unlabelled_cylinder_names_it_after_the_move(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """The surviving dive's back gas carries no label - a FIT alone labels nothing it has
        no channel for - so the arriving computer's channel matches a row with nothing to map
        onto, and the row has to take a label for the channel to name it.
        """
        first = _dive_at(db, diver, datetime(2026, 9, 8, 12, 17, 38, tzinfo=UTC), number=214)
        second = _dive_at(db, diver, datetime(2026, 9, 8, 12, 18, 10, tzinfo=UTC), number=215)
        db.add_all(
            [
                DiveMixture(dive_id=first.id, gas_number=None, oxygen=21.0, helium=0.0),
                DiveMixture(dive_id=first.id, gas_number=0, oxygen=50.0, helium=0.0),
                DiveMixture(dive_id=second.id, gas_number=0, oxygen=21.0, helium=0.0),
            ]
        )
        db.commit()
        await _attach(async_db, diver, first, _export(start=FIRST_START, samples=_samples(5)), filename="a.json")
        await _attach(
            async_db,
            diver,
            second,
            _export(
                start="2026-09-08T15:18:10.000+03:00",
                serial="D9772626",
                samples=_samples(5, pressure_mbar=200000),
            ),
            filename="b.json",
        )

        await _merge(async_db, diver, first, second)

        rows = (
            await async_db.execute(
                select(DiveMixture.oxygen, DiveMixture.gas_number)
                .where(DiveMixture.dive_id == first.id)
                .order_by(DiveMixture.id)
            )
        ).all()
        assert [(row.oxygen, row.gas_number) for row in rows] == [(21.0, 1), (50.0, 0)]
        appended = (await _recordings(async_db, first))[1]
        profile = await _profile(async_db, appended.id)
        assert [series["gas_number"] for series in profile.data["pressure"]] == [1]


class TestTheSurvivingDiveReadsBackWhole:
    @pytest.mark.asyncio
    async def test_the_response_is_the_merged_dive(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """The route answers with the survivor read back rather than with the row it wrote,
        so a client renders the merged dive without a second round trip."""
        first, second = await _two_halves(async_db, db, diver)

        result = await _merge(async_db, diver, first, second)

        assert result.dive.uuid == first.uuid
        assert result.dive.submerged_time == 3163
        assert len(result.dive.recordings) == 1
        assert result.dive.recordings[0].profile is not None
        assert result.dive.recordings[0].profile.duration == 3_163_000
        assert result.dive.recordings[0].profile.depth_sample_count == 314
        assert [file.original_filename for file in result.dive.recordings[0].files] == [
            "part-one.json",
            "part-two.json",
        ]


class TestWhenTheSurvivingDivesOwnRecordStartedLater:
    @pytest.mark.asyncio
    async def test_the_axis_is_the_earlier_record_whichever_dive_holds_it(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """A dive's start is the diver's logbook entry and a recording's is the device's own
        stamp, so the two can disagree about which half came first. Offsetting by the dives'
        delta - or assuming the surviving dive holds the earlier record - would put the
        folded samples at negative seconds.
        """
        earlier_logged = _dive_at(db, diver, datetime(2026, 9, 8, 12, 17, 0, tzinfo=UTC), number=214)
        later_logged = _dive_at(db, diver, datetime(2026, 9, 8, 12, 30, 0, tzinfo=UTC), number=215)
        # The surviving dive's own record is the *later* of the two records.
        await _attach(
            async_db, diver, earlier_logged, _export(start=SECOND_START, samples=_samples(3)), filename="late.json"
        )
        await _attach(
            async_db, diver, later_logged, _export(start=FIRST_START, samples=_samples(3)), filename="early.json"
        )

        await _merge(async_db, diver, earlier_logged, later_logged)

        recording = (await _recordings(async_db, earlier_logged))[0]
        assert recording.start_time == datetime(2026, 9, 8, 12, 17, 38, tzinfo=UTC)
        times = (await _profile(async_db, recording.id)).data["depth"]["t"]
        assert min(times) == 0
        assert max(times) == (RESTART_DELTA + 20) * 1000

    @pytest.mark.asyncio
    async def test_the_readouts_follow_the_records_rather_than_the_dives(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        earlier_logged = _dive_at(db, diver, datetime(2026, 9, 8, 12, 17, 0, tzinfo=UTC), number=214)
        later_logged = _dive_at(db, diver, datetime(2026, 9, 8, 12, 30, 0, tzinfo=UTC), number=215)
        await _attach(
            async_db, diver, earlier_logged, _export(start=SECOND_START, samples=_samples(3)), filename="late.json"
        )
        await _attach(
            async_db, diver, later_logged, _export(start=FIRST_START, samples=_samples(3)), filename="early.json"
        )
        await async_db.execute(
            update(DiveRecording).where(DiveRecording.dive_id == earlier_logged.id).values(cns_start=5.0, cns_end=11.0)
        )
        await async_db.execute(
            update(DiveRecording).where(DiveRecording.dive_id == later_logged.id).values(cns_start=3.0, cns_end=5.0)
        )
        await async_db.commit()

        await _merge(async_db, diver, earlier_logged, later_logged)

        recording = (await _recordings(async_db, earlier_logged))[0]
        assert (recording.cns_start, recording.cns_end) == (3.0, 11.0)


class TestASameDeviceParedWithNoStartToPlaceIt:
    @pytest.mark.asyncio
    async def test_it_is_appended_rather_than_refused(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """A header-only export with no timestamp gets a recording with a NULL start, and two
        of those read as the same device by the absent rule. There is no delta to fold them
        by, so they go side by side: nothing is lost, both records keep their samples, and
        the sites, gear and notes still merge - where refusing would block all of that over a
        clock reading nobody can supply.
        """
        first = _dive_at(db, diver, datetime(2026, 9, 8, 12, 17, 38, tzinfo=UTC), number=214)
        second = _dive_at(db, diver, datetime(2026, 9, 8, 12, 21, 38, tzinfo=UTC), number=215)
        await _attach(async_db, diver, first, _export(start=FIRST_START), filename="a.json")
        await _attach(async_db, diver, second, _export(start=SECOND_START, max_depth="19.05"), filename="b.json")
        # Both records lose their start, which is what a timestamp-less export produces.
        for dive in (first, second):
            recording = (await _recordings(async_db, dive))[0]
            recording_row = await async_db.get(DiveRecording, recording.id)
            assert recording_row is not None
            recording_row.start_time = None
            recording_row.utc_offset_minutes = None
        await async_db.commit()

        result = await _merge(async_db, diver, first, second)

        assert len(result.dive.recordings) == 2
        assert [row.ordinal for row in await _recordings(async_db, first)] == [0, 1]


ENTRY_FIRST, EXIT_FIRST = (27.1, 34.1), (27.2, 34.2)
ENTRY_SECOND, EXIT_SECOND = (27.3, 34.3), (27.4, 34.4)


async def _set_fixes(db: AsyncSession, dive: Dive, entry: tuple[float, float], exit_: tuple[float, float]) -> None:
    await db.execute(
        update(Dive)
        .where(Dive.id == dive.id)
        .values(entry_latitude=entry[0], entry_longitude=entry[1], exit_latitude=exit_[0], exit_longitude=exit_[1])
    )
    await db.commit()


async def _fixes(db: AsyncSession, dive: Dive) -> tuple[tuple[float | None, float | None], ...]:
    row = (
        await db.execute(
            select(Dive.entry_latitude, Dive.entry_longitude, Dive.exit_latitude, Dive.exit_longitude).where(
                Dive.id == dive.id
            )
        )
    ).one()
    return (row[0], row[1]), (row[2], row[3])


async def _set_file_fixes(
    db: AsyncSession, dive: Dive, entry: tuple[float, float] | None, exit_: tuple[float, float] | None
) -> None:
    await db.execute(
        update(DiveFile)
        .where(DiveFile.dive_id == dive.id)
        .values(
            entry_latitude=None if entry is None else entry[0],
            entry_longitude=None if entry is None else entry[1],
            exit_latitude=None if exit_ is None else exit_[0],
            exit_longitude=None if exit_ is None else exit_[1],
        )
    )
    await db.commit()


class TestAFoldsFixes:
    @pytest.mark.asyncio
    async def test_each_fix_is_the_first_of_the_merged_files_that_has_one(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """The rule every change to a dive's files follows, over the files the fold put on one
        recording in attach order: the first half's file has an exit and no entry."""
        first, second = await _two_halves(async_db, db, diver)
        await _set_file_fixes(async_db, first, None, EXIT_FIRST)
        await _set_file_fixes(async_db, second, ENTRY_SECOND, EXIT_SECOND)
        await _set_fixes(async_db, first, ENTRY_FIRST, EXIT_FIRST)

        await _merge(async_db, diver, first, second)

        assert await _fixes(async_db, first) == (ENTRY_SECOND, EXIT_FIRST)

    @pytest.mark.asyncio
    async def test_a_fix_no_file_has_stays_the_surviving_dives(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """No file came or went, so nothing clears a position only a logbook document gave."""
        first, second = await _two_halves(async_db, db, diver)
        await _set_fixes(async_db, first, ENTRY_FIRST, EXIT_FIRST)
        await _set_fixes(async_db, second, ENTRY_SECOND, EXIT_SECOND)

        await _merge(async_db, diver, first, second)

        assert await _fixes(async_db, first) == (ENTRY_FIRST, EXIT_FIRST)

    @pytest.mark.asyncio
    async def test_two_computers_side_by_side_keep_the_surviving_dives_fixes(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        first = _dive_at(db, diver, datetime(2026, 9, 8, 12, 17, 38, tzinfo=UTC), number=214)
        second = _dive_at(db, diver, datetime(2026, 9, 8, 12, 18, 0, tzinfo=UTC), number=215)
        await _attach(async_db, diver, first, _export(start=FIRST_START, samples=_samples(3)), filename="a.json")
        await _attach(
            async_db,
            diver,
            second,
            _export(start=FIRST_START, serial="999999999999", samples=_samples(3)),
            filename="b.json",
        )
        await _set_fixes(async_db, first, ENTRY_FIRST, EXIT_FIRST)
        await _set_fixes(async_db, second, ENTRY_SECOND, EXIT_SECOND)

        await _merge(async_db, diver, first, second)

        assert await _fixes(async_db, first) == (ENTRY_FIRST, EXIT_FIRST)


class TestASideBySideMergesFixes:
    @pytest.mark.asyncio
    async def test_the_merged_files_keep_their_attach_order(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """The absorbed dive's files are not appended after the surviving dive's: each keeps
        the place its upload gave it, so the earlier upload gives the fix whichever dive held it."""
        first = _dive_at(db, diver, datetime(2026, 9, 8, 12, 17, 38, tzinfo=UTC), number=214)
        second = _dive_at(db, diver, datetime(2026, 9, 8, 12, 18, 0, tzinfo=UTC), number=215)
        await _attach(
            async_db,
            diver,
            second,
            _export(start=FIRST_START, serial="999999999999", samples=_samples(3)),
            filename="b.json",
        )
        await _attach(async_db, diver, first, _export(start=FIRST_START, samples=_samples(3)), filename="a.json")
        await _set_file_fixes(async_db, second, ENTRY_SECOND, EXIT_SECOND)
        await _set_file_fixes(async_db, first, ENTRY_FIRST, EXIT_FIRST)

        await _merge(async_db, diver, first, second)

        assert await _fixes(async_db, first) == (ENTRY_SECOND, EXIT_SECOND)


class TestBackfillingAFoldMergedBefore:
    """A fold merged under the fill-only rule, stood in for by merging under the current one and
    putting back what the old rule left: the first half's end values."""

    async def _merged_the_old_way(self, async_db: AsyncSession, db: Session, diver: User) -> tuple[Dive, int]:
        first, second = await _two_halves(async_db, db, diver, cns_ends=(5.0, 11.0))
        await _set_fixes(async_db, first, ENTRY_FIRST, EXIT_FIRST)
        await _set_fixes(async_db, second, ENTRY_SECOND, EXIT_SECOND)
        db.add_all(
            [
                DiveMixture(
                    dive_id=first.id, gas_number=0, oxygen=21.0, helium=0.0, start_pressure=200.0, end_pressure=120.0
                ),
                DiveMixture(
                    dive_id=second.id, gas_number=0, oxygen=21.0, helium=0.0, start_pressure=120.0, end_pressure=50.0
                ),
            ]
        )
        db.commit()
        await _merge(async_db, diver, first, second)

        [recording] = await _recordings(async_db, first)
        await async_db.execute(update(DiveRecording).where(DiveRecording.id == recording.id).values(cns_end=5.0))
        await async_db.execute(update(DiveMixture).where(DiveMixture.dive_id == first.id).values(end_pressure=120.0))
        await _set_fixes(async_db, first, ENTRY_FIRST, EXIT_FIRST)
        return first, recording.id

    @staticmethod
    async def _state(async_db: AsyncSession, dive: Dive, recording_id: int) -> tuple[Any, ...]:
        cns_end = (
            await async_db.execute(select(DiveRecording.cns_end).where(DiveRecording.id == recording_id))
        ).scalar_one()
        pressures = (
            await async_db.execute(
                select(DiveMixture.start_pressure, DiveMixture.end_pressure).where(DiveMixture.dive_id == dive.id)
            )
        ).one()
        return cns_end, tuple(pressures), await _fixes(async_db, dive)

    @pytest.mark.asyncio
    async def test_it_ends_the_dive_on_the_later_records_values(
        self,
        volume: Any,
        merging: None,
        monkeypatch: pytest.MonkeyPatch,
        async_db: AsyncSession,
        db: Session,
        diver: User,
    ) -> None:
        monkeypatch.setattr("src.app.services.fold_backfill.invalidate_dive_caches", AsyncMock())
        dive, recording_id = await self._merged_the_old_way(async_db, db, diver)

        report = await backfill_folds(async_db, user_id=diver.id)

        assert (report.examined, report.dives_updated, report.absorbed_not_found) == (1, 1, 0)
        # The fixes are not the replay's: they are the files', as any merge now leaves them.
        assert await self._state(async_db, dive, recording_id) == (11.0, (200.0, 50.0), (ENTRY_FIRST, EXIT_FIRST))

    @pytest.mark.asyncio
    async def test_a_dry_run_lists_the_changes_and_writes_none(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        dive, recording_id = await self._merged_the_old_way(async_db, db, diver)

        report = await backfill_folds(async_db, user_id=diver.id, dry_run=True)

        assert len(report.changes) == 2
        assert await self._state(async_db, dive, recording_id) == (5.0, (200.0, 120.0), (ENTRY_FIRST, EXIT_FIRST))

    @pytest.mark.asyncio
    async def test_a_second_run_changes_nothing(
        self,
        volume: Any,
        merging: None,
        monkeypatch: pytest.MonkeyPatch,
        async_db: AsyncSession,
        db: Session,
        diver: User,
    ) -> None:
        monkeypatch.setattr("src.app.services.fold_backfill.invalidate_dive_caches", AsyncMock())
        await self._merged_the_old_way(async_db, db, diver)
        await backfill_folds(async_db, user_id=diver.id)

        report = await backfill_folds(async_db, user_id=diver.id)

        assert (report.examined, report.dives_updated, report.changes) == (1, 0, [])

    @pytest.mark.asyncio
    async def test_a_fold_a_later_merge_moved_onto_another_computers_dive_leaves_that_dives_tanks(
        self,
        volume: Any,
        merging: None,
        monkeypatch: pytest.MonkeyPatch,
        async_db: AsyncSession,
        db: Session,
        diver: User,
    ) -> None:
        """Side by side, the surviving dive's tanks are its own computer's account and only
        fill; the fold's absorbed dive is no evidence about them."""
        monkeypatch.setattr("src.app.services.fold_backfill.invalidate_dive_caches", AsyncMock())
        folded, recording_id = await self._merged_the_old_way(async_db, db, diver)
        # The first merge a day back, so the second merge's deletion is outside its window.
        day = timedelta(days=1)
        await async_db.execute(
            update(DiveProfile)
            .where(DiveProfile.recording_id == recording_id)
            .values(created_at=DiveProfile.created_at - day)
        )
        await async_db.execute(
            update(Dive)
            .where(Dive.user_id == diver.id, Dive.is_deleted.is_(True))
            .values(deleted_at=Dive.deleted_at - day)
        )
        await async_db.commit()
        other = _dive_at(db, diver, datetime(2026, 9, 8, 12, 17, 0, tzinfo=UTC), number=213)
        await _attach(
            async_db,
            diver,
            other,
            _export(start="2026-09-08T15:17:00.000+03:00", serial="999999999999", samples=_samples(3)),
            filename="other.json",
        )
        db.add(
            DiveMixture(
                dive_id=other.id, gas_number=0, oxygen=21.0, helium=0.0, start_pressure=210.0, end_pressure=60.0
            )
        )
        db.commit()
        await _merge(async_db, diver, other, folded)

        report = await backfill_folds(async_db, user_id=diver.id)

        assert (report.examined, report.absorbed_not_found, report.beside_another_recording) == (1, 0, 1)
        pressures = (
            await async_db.execute(
                select(DiveMixture.start_pressure, DiveMixture.end_pressure).where(DiveMixture.dive_id == other.id)
            )
        ).all()
        assert [tuple(row) for row in pressures] == [(210.0, 60.0)]
        cns_end = (
            await async_db.execute(select(DiveRecording.cns_end).where(DiveRecording.id == recording_id))
        ).scalar_one()
        assert cns_end == 11.0

    @pytest.mark.asyncio
    async def test_a_fold_whose_absorbed_dive_is_ambiguous_still_has_its_readouts_repaired(
        self,
        volume: Any,
        merging: None,
        monkeypatch: pytest.MonkeyPatch,
        async_db: AsyncSession,
        db: Session,
        diver: User,
    ) -> None:
        """Another dive deleted in the same minute could be either; the cylinders, which only the
        absorbed dive holds, are left rather than guessed."""
        monkeypatch.setattr("src.app.services.fold_backfill.invalidate_dive_caches", AsyncMock())
        dive, recording_id = await self._merged_the_old_way(async_db, db, diver)
        other = _dive_at(db, diver, datetime(2026, 9, 1, 9, 0, tzinfo=UTC), number=99)
        other.is_deleted = True
        other.deleted_at = datetime.now(UTC)
        db.commit()

        report = await backfill_folds(async_db, user_id=diver.id)

        assert report.absorbed_not_found == 1
        assert await self._state(async_db, dive, recording_id) == (11.0, (200.0, 120.0), (ENTRY_FIRST, EXIT_FIRST))


class TestTheDivesOwnStartIsLeftAlone:
    @pytest.mark.asyncio
    async def test_the_surviving_dive_keeps_the_start_the_diver_logged(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """What stays on the dive is the diver's logbook entry. The recordings carry the
        devices' own stamps, and the merge moves those - never this."""
        first, second = await _two_halves(async_db, db, diver)
        logged = (await async_db.execute(select(Dive.start_time).where(Dive.id == first.id))).scalar_one()

        await _merge(async_db, diver, first, second)

        assert (await async_db.execute(select(Dive.start_time).where(Dive.id == first.id))).scalar_one() == logged


class TestADiveWithNothingToReSeedFrom:
    @pytest.mark.asyncio
    async def test_a_merge_of_two_sample_less_records_leaves_the_diver_figures_alone(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """`ck_dive_submerged_time_positive` is one reason and the diver is the other: a merge that
        found no samples has nothing to say about how long the dive was, and writing a zero
        would be the row refusing the write rather than the merge admitting it learned
        nothing.
        """
        first = _dive_at(db, diver, datetime(2026, 9, 8, 12, 17, 38, tzinfo=UTC), number=214, submerged_time=2400)
        second = _dive_at(db, diver, datetime(2026, 9, 8, 12, 21, 38, tzinfo=UTC), number=215)
        await _attach(async_db, diver, first, _export(start=FIRST_START), filename="a.json")
        await _attach(async_db, diver, second, _export(start=SECOND_START), filename="b.json")

        await _merge(async_db, diver, first, second)

        row = await _row(async_db, first)
        assert row.submerged_time == 2400
        recording = (await _recordings(async_db, first))[0]
        assert await async_db.scalar(select(DiveProfile.id).where(DiveProfile.recording_id == recording.id)) is None


class TestTheStatsAndCachesFollow:
    @pytest.mark.asyncio
    async def test_the_dive_caches_are_dropped_for_the_owner(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User, monkeypatch: Any
    ) -> None:
        """One dive fewer and one dive rewritten, so both the list pages and the two dives'
        own entries are stale - and the gear items' `dive_count` with them, the counts of the
        trips the two were on, the summaries of their sites, and the contact and course lookups
        that rank by dives."""
        dropped = AsyncMock()
        gear_dropped = AsyncMock()
        trips_dropped = AsyncMock()
        sites_dropped = AsyncMock()
        contacts_dropped = AsyncMock()
        courses_dropped = AsyncMock()
        monkeypatch.setattr(dives_module, "invalidate_dive_caches", dropped)
        monkeypatch.setattr(dives_module, "invalidate_gear_caches", gear_dropped)
        monkeypatch.setattr(dives_module, "invalidate_trip_caches", trips_dropped)
        monkeypatch.setattr(dives_module, "invalidate_dive_site_caches", sites_dropped)
        monkeypatch.setattr(dives_module, "invalidate_contact_caches", contacts_dropped)
        monkeypatch.setattr(dives_module, "invalidate_course_caches", courses_dropped)
        first, second = await _two_halves(async_db, db, diver)

        await _merge(async_db, diver, first, second)

        dropped.assert_awaited_once_with(diver.id)
        gear_dropped.assert_awaited_once_with(diver.id)
        trips_dropped.assert_awaited_once_with(diver.id)
        sites_dropped.assert_awaited_once_with(diver.id)
        contacts_dropped.assert_awaited_once_with(diver.id)
        courses_dropped.assert_awaited_once_with(diver.id)


class TestTheTimeSpanWhenTheGapIsLonger:
    @pytest.mark.asyncio
    async def test_a_long_surface_interval_between_the_records_still_holds(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        """Not a dive a diver would merge, but the arithmetic must not depend on the gap
        being small: the offset is a delta in seconds and nothing here bounds it."""
        first = _dive_at(db, diver, datetime(2026, 9, 8, 12, 17, 38, tzinfo=UTC), number=214)
        second = _dive_at(db, diver, datetime(2026, 9, 8, 12, 40, 0, tzinfo=UTC), number=215)
        await _attach(async_db, diver, first, _export(start=FIRST_START, samples=_samples(3)), filename="a.json")
        later = (datetime(2026, 9, 8, 15, 17, 38) + timedelta(minutes=30)).isoformat() + "+03:00"
        await _attach(async_db, diver, second, _export(start=later, samples=_samples(3)), filename="b.json")

        await _merge(async_db, diver, first, second)

        recording = (await _recordings(async_db, first))[0]
        times = (await _profile(async_db, recording.id)).data["depth"]["t"]
        assert times[3] == 30 * 60 * 1000
        assert (await _row(async_db, first)).submerged_time == 30 * 60 + 20


# ---------------------------------------------------------------- any number of dives

# A training dive one computer cut into six by surfacing: minutes after the first start, and
# minutes long. Samples every 30 seconds, few enough that no record and no fold reaches the cap.
SESSION_START = datetime.fromisoformat("2026-09-08T10:41:00.000+03:00")
SESSION = ((0, 6), (8, 4), (13, 9), (25, 3), (32, 11), (45, 5))
SAMPLE_STEP = 30
P_SERIAL = "253810000400"
O_SERIAL = "D9772626"


def _piece(after: int, length: int, *, serial: str = P_SERIAL, depth_cm: int = 500) -> tuple[datetime, bytes]:
    start = SESSION_START + timedelta(minutes=after)
    content = _export(
        start=start.isoformat(timespec="milliseconds"),
        serial=serial,
        duration=length * 60,
        max_depth=str(depth_cm / 100),
        samples=_samples(length * 60 // SAMPLE_STEP, step=SAMPLE_STEP, depth_cm=depth_cm),
    )
    return start, content


async def _session(
    async_db: AsyncSession,
    db: Session,
    diver: User,
    pieces: tuple[tuple[int, int], ...] = SESSION,
    *,
    serial: str = P_SERIAL,
    number: int = 210,
    depth_cm: int = 500,
) -> list[tuple[Dive, bytes]]:
    """One dive per piece, each with its record attached, as an import of the computer leaves them."""
    dives: list[tuple[Dive, bytes]] = []
    for index, (after, length) in enumerate(pieces):
        start, content = _piece(after, length, serial=serial, depth_cm=depth_cm + 100 * index)
        dive = _dive_at(db, diver, start.astimezone(UTC), number=number + index)
        await _attach(async_db, diver, dive, content, filename=f"{serial}-{index}.json")
        dives.append((dive, content))
    return dives


def _times(pieces: tuple[tuple[int, int], ...], *, origin: int = 0) -> list[int]:
    """Each piece's sample times on the axis of the piece starting `origin` minutes in."""
    return [
        (after - origin) * 60_000 + step * SAMPLE_STEP * 1000
        for after, length in pieces
        for step in range(length * 60 // SAMPLE_STEP)
    ]


class TestManyRecordsOfOneComputer:
    @pytest.mark.parametrize("count", [3, 6])
    @pytest.mark.asyncio
    async def test_they_fold_into_one_recording_each_record_at_its_own_offset(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User, count: int
    ) -> None:
        pieces = SESSION[:count]
        dives = [dive for dive, _ in await _session(async_db, db, diver, pieces)]

        result = await _merge(async_db, diver, *reversed(dives))

        first = dives[0]
        assert result.dive.uuid == first.uuid
        assert result.removed_dive_uuids == [dive.uuid for dive in dives[1:]]
        [recording] = await _recordings(async_db, first)
        profile = await _profile(async_db, recording.id)
        # Every record's samples where the computer took them, and nothing in the gaps between.
        assert profile.data["depth"]["t"] == _times(pieces)
        assert profile.data["depth"]["v"] == [
            500 + 100 * index for index, (_, length) in enumerate(pieces) for _ in range(length * 60 // SAMPLE_STEP)
        ]
        assert profile.parser_key == MERGE_PARSER_KEY
        files = (await async_db.execute(select(DiveFile).where(DiveFile.recording_id == recording.id))).scalars().all()
        assert sorted(row.original_filename for row in files) == [f"{P_SERIAL}-{index}.json" for index in range(count)]
        assert all(row.dive_id == first.id and (volume / row.storage_key).exists() for row in files)
        for dive in dives[1:]:
            assert (await _row(async_db, dive)).is_deleted is True

    @pytest.mark.asyncio
    async def test_one_request_and_a_pair_at_a_time_hold_the_same_samples(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session
    ) -> None:
        """With every record under the cap, folding pair by pair and folding the request at once
        put the same depths at the same times; what the request saves is the re-cap at every
        step, which only a record over the cap can show."""
        at_once, pair_by_pair = create_user(db), create_user(db)
        together = [dive for dive, _ in await _session(async_db, db, at_once)]
        apart = [dive for dive, _ in await _session(async_db, db, pair_by_pair)]

        await _merge(async_db, at_once, *together)
        for dive in apart[1:]:
            await _merge(async_db, pair_by_pair, apart[0], dive)

        [one] = await _recordings(async_db, together[0])
        [other] = await _recordings(async_db, apart[0])
        merged, chained = await _profile(async_db, one.id), await _profile(async_db, other.id)
        assert merged.data["depth"] == chained.data["depth"]
        assert merged.depth_sample_count == len(_times(SESSION))

    @pytest.mark.asyncio
    async def test_each_absorbed_dives_notes_sit_under_a_heading_of_their_own_in_order(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        dives = [dive for dive, _ in await _session(async_db, db, diver, SESSION[:4])]
        for dive, notes in zip(dives, ("Skills at 5 m.", "Mask clear.", "", "Ascent."), strict=True):
            dive.notes = notes
        db.commit()

        await _merge(async_db, diver, *dives)

        assert (await _row(async_db, dives[0])).notes == (
            "Skills at 5 m.\n\n"
            "Notes from dive 211, merged into this one:\nMask clear.\n\n"
            "Notes from dive 213, merged into this one:\nAscent."
        )

    @pytest.mark.asyncio
    async def test_a_tank_starts_on_the_first_records_pressure_and_ends_on_the_last(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        dives = [dive for dive, _ in await _session(async_db, db, diver, SESSION[:3])]
        db.add_all(
            [
                DiveMixture(
                    dive_id=dive.id, gas_number=0, oxygen=21.0, helium=0.0, start_pressure=start, end_pressure=end
                )
                for dive, (start, end) in zip(dives, ((200.0, 150.0), (150.0, 100.0), (100.0, 60.0)), strict=True)
            ]
        )
        db.commit()

        await _merge(async_db, diver, *dives)

        rows = (
            await async_db.execute(
                select(DiveMixture.start_pressure, DiveMixture.end_pressure).where(DiveMixture.dive_id == dives[0].id)
            )
        ).all()
        assert [tuple(row) for row in rows] == [(200.0, 60.0)]

    @pytest.mark.asyncio
    async def test_a_refusal_on_the_last_dive_leaves_the_first_ones_as_they_were(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        dives = [dive for dive, _ in await _session(async_db, db, diver, SESSION[:2])]
        by_hand = _dive_at(db, diver, (SESSION_START + timedelta(minutes=30)).astimezone(UTC), number=230)

        with pytest.raises(UnprocessableEntityException, match="Dive 230"):
            await _merge(async_db, diver, *dives, by_hand)

        for dive in (*dives, by_hand):
            assert (await _row(async_db, dive)).is_deleted is False
        for dive in dives:
            [recording] = await _recordings(async_db, dive)
            assert (await _profile(async_db, recording.id)).parser_key != MERGE_PARSER_KEY


class TestTwoComputersCutApart:
    # The second computer cut the same session at other places, and started half a minute late.
    O_PIECES = ((0, 10), (11, 11))

    async def _both(self, async_db: AsyncSession, db: Session, diver: User) -> tuple[list[Dive], list[Dive]]:
        primary = [dive for dive, _ in await _session(async_db, db, diver, SESSION[:3])]
        second = [
            dive
            for dive, _ in await _session(
                async_db,
                db,
                diver,
                tuple((after, length) for after, length in self.O_PIECES),
                serial=O_SERIAL,
                number=310,
                depth_cm=1500,
            )
        ]
        return primary, second

    @pytest.mark.asyncio
    async def test_each_computer_ends_as_one_recording_the_primary_first(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        primary, second = await self._both(async_db, db, diver)

        result = await _merge(async_db, diver, *second, *primary)

        survivor = primary[0]
        assert result.dive.uuid == survivor.uuid
        recordings = await _recordings(async_db, survivor)
        assert [(row.ordinal, row.device_serial) for row in recordings] == [(0, P_SERIAL), (1, O_SERIAL)]
        p_profile = await _profile(async_db, recordings[0].id)
        o_profile = await _profile(async_db, recordings[1].id)
        assert p_profile.data["depth"]["t"] == _times(SESSION[:3])
        assert o_profile.data["depth"]["t"] == _times(self.O_PIECES)

    @pytest.mark.asyncio
    async def test_the_dives_figures_are_the_primarys(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        primary, second = await self._both(async_db, db, diver)

        await _merge(async_db, diver, *primary, *second)

        survivor = primary[0]
        [p_recording, _] = await _recordings(async_db, survivor)
        stored = await load_stored_profile(async_db, recording_id=p_recording.id)
        assert stored is not None
        in_water = in_water_of(stored.profile)
        assert in_water is not None
        row = await _row(async_db, survivor)
        assert row.submerged_time == in_water.submerged_time
        assert row.avg_depth == float(in_water.avg_depth)
        # The deepest reading of either computer, which is the second's.
        assert row.max_depth == 16.0

    @pytest.mark.asyncio
    async def test_a_tank_both_computers_fold_keeps_the_primary_folds_pressures(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        primary, second = await self._both(async_db, db, diver)
        readings = {
            primary[0].id: (200.0, 170.0),
            primary[1].id: (170.0, 150.0),
            primary[2].id: (150.0, 120.0),
            second[0].id: (210.0, 160.0),
            second[1].id: (160.0, 130.0),
        }
        db.add_all(
            [
                DiveMixture(
                    dive_id=dive_id, gas_number=0, oxygen=21.0, helium=0.0, start_pressure=start, end_pressure=end
                )
                for dive_id, (start, end) in readings.items()
            ]
        )
        db.commit()

        await _merge(async_db, diver, *second, *primary)

        rows = (
            await async_db.execute(
                select(DiveMixture.start_pressure, DiveMixture.end_pressure).where(DiveMixture.dive_id == primary[0].id)
            )
        ).all()
        assert [tuple(row) for row in rows] == [(200.0, 120.0)]


class TestWhatIsAppended:
    @pytest.mark.asyncio
    async def test_a_record_with_no_start_and_a_device_nothing_matches_sit_beside_the_others(
        self, volume: Any, merging: None, async_db: AsyncSession, db: Session, diver: User
    ) -> None:
        first, unplaced = [dive for dive, _ in await _session(async_db, db, diver, SESSION[:2])]
        [(other, _)] = await _session(async_db, db, diver, ((20, 5),), serial=O_SERIAL, number=310)
        [recording] = await _recordings(async_db, unplaced)
        await async_db.execute(
            update(DiveRecording)
            .where(DiveRecording.id == recording.id)
            .values(start_time=None, utc_offset_minutes=None)
        )
        await async_db.commit()

        await _merge(async_db, diver, first, unplaced, other)

        recordings = await _recordings(async_db, first)
        assert [(row.ordinal, row.device_serial, row.start_time is None) for row in recordings] == [
            (0, P_SERIAL, False),
            (1, P_SERIAL, True),
            (2, O_SERIAL, False),
        ]
        assert (await _profile(async_db, recordings[0].id)).parser_key != MERGE_PARSER_KEY


class TestTheRequestsBounds:
    def test_a_uuid_twice_among_several_is_refused(self) -> None:
        one, other = uuid_pkg.uuid4(), uuid_pkg.uuid4()

        with pytest.raises(ValueError, match="cannot be merged with itself"):
            DiveMergeRequest(dive_uuids=[one, other, one])

    def test_a_hundred_dives_is_the_most(self) -> None:
        DiveMergeRequest(dive_uuids=[uuid_pkg.uuid4() for _ in range(100)])

        with pytest.raises(ValueError, match="at most 100"):
            DiveMergeRequest(dive_uuids=[uuid_pkg.uuid4() for _ in range(101)])
