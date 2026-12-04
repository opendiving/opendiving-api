"""Tests for `GET /dive/{uuid}/merge-candidates` and `POST /dive/{uuid}/keep-separate`.

The rules are pure over the dives' spans (`merge_candidates`) and are pinned without a database;
reading them back as rows, and the column the write keeps, run against Postgres and skip without
one; the routes' order of ownership and cache needs neither.
"""

from datetime import UTC, datetime, timedelta, timezone
from fnmatch import fnmatch
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from uuid6 import uuid7

from src.app.api.v1 import dives as dives_module
from src.app.core.exceptions.http_exceptions import NotFoundException
from src.app.core.utils import cache as cache_module
from src.app.core.utils.cache import across_builds, namespaced
from src.app.models.dive import Dive
from src.app.models.dive_profile import DiveProfile
from src.app.models.dive_recording import DiveRecording
from src.app.models.user import User
from src.app.schemas.dive import DiveMergeCandidates
from src.app.services.dive_merge_candidates import (
    SpanDive,
    SpanRecording,
    find_merge_candidates,
    keep_separate,
    merge_candidates,
)
from tests.conftest import db_available
from tests.helpers.generators import create_dive, create_user

# The worked case: one computer's dives on one morning, at an offset of +03:00.
DAY = datetime(2026, 9, 8, tzinfo=UTC)
WORKED = (
    ("10:41", 6),
    ("10:49", 4),
    ("10:54", 9),
    ("11:06", 3),
    ("11:13", 11),
    ("11:26", 5),
    ("12:06", 24),
    ("14:40", 52),
)


def _at(clock: str, *, offset: int | None = 180) -> datetime:
    """A wall clock on `DAY`, as the column stores it: the instant where the offset is known, the
    wall clock labelled UTC where it is not."""
    hours, minutes = (int(part) for part in clock.split(":"))
    wall = DAY + timedelta(hours=hours, minutes=minutes)
    return wall if offset is None else wall - timedelta(minutes=offset)


def _dive(
    dive_id: int,
    clock: str,
    minutes: int,
    *,
    offset: int | None = 180,
    mode: str | None = "open_circuit",
    recordings: tuple[SpanRecording, ...] | None = None,
    logged: str | None = None,
) -> SpanDive:
    start = _at(clock, offset=offset)
    return SpanDive(
        id=dive_id,
        start_time=_at(logged, offset=offset) if logged is not None else start,
        utc_offset_minutes=offset,
        submerged_time=minutes * 60,
        recordings=(
            (SpanRecording(start_time=start, utc_offset_minutes=offset, duration=minutes * 60, mode=mode),)
            if recordings is None
            else recordings
        ),
    )


def _worked() -> list[SpanDive]:
    return [_dive(index + 1, clock, minutes) for index, (clock, minutes) in enumerate(WORKED)]


def _row_ids(dives: list[SpanDive], dive_id: int) -> list[int]:
    return [row.dive_id for row in merge_candidates(dives, dive_id).rows]


def _likely(dives: list[SpanDive], dive_id: int) -> list[int]:
    return [row.dive_id for row in merge_candidates(dives, dive_id).rows if row.likely_same_dive]


class TestTheWorkedCase:
    def test_the_run_is_the_first_seven_and_the_group_the_first_six(self) -> None:
        """The 14:40 dive lies 130 minutes after the 12:06 dive ends, and the 12:06 dive 35
        minutes after the sixth."""
        dives = _worked()

        assert _row_ids(dives, 3) == [1, 2, 3, 4, 5, 6, 7]
        assert _likely(dives, 3) == [1, 2, 3, 4, 5, 6]
        assert merge_candidates(dives, 3).group == (1, 2, 3, 4, 5, 6)

    def test_the_surface_times_are_measured_between_the_rows(self) -> None:
        rows = merge_candidates(_worked(), 3).rows

        assert [row.surface_time_before for row in rows] == [None, 120, 60, 180, 240, 120, 2100]

    def test_each_row_lies_on_one_axis_from_the_first_start(self) -> None:
        rows = merge_candidates(_worked(), 3).rows

        assert [(row.start_on_axis, row.end_on_axis) for row in rows][:3] == [
            (0, 360_000),
            (480_000, 720_000),
            (780_000, 1_320_000),
        ]
        assert rows[-1].start_on_axis == 85 * 60_000

    def test_the_dive_after_the_break_is_in_a_run_of_its_own(self) -> None:
        dives = _worked()

        assert _row_ids(dives, 8) == [8]
        assert _likely(dives, 8) == [8]

    def test_the_seventh_dive_is_listed_with_the_others_and_likely_the_same_as_none(self) -> None:
        dives = _worked()

        assert _row_ids(dives, 7) == [1, 2, 3, 4, 5, 6, 7]
        assert _likely(dives, 7) == [7]


class TestTwoComputers:
    def test_overlapping_pieces_are_one_group_with_no_surface_time_between_them(self) -> None:
        dives = [
            _dive(1, "09:30", 7),
            _dive(2, "09:30", 19),
            _dive(3, "09:39", 5),
            _dive(4, "09:46", 3),
            _dive(5, "09:55", 14),
            _dive(6, "09:56", 13),
        ]

        rows = merge_candidates(dives, 4).rows

        assert [row.dive_id for row in rows] == [1, 2, 3, 4, 5, 6]
        assert all(row.likely_same_dive for row in rows)
        # The 09:55 piece starts six minutes after the latest end above it, the 09:30 one's 09:49.
        assert [row.surface_time_before for row in rows] == [None, 0, 0, 0, 360, 0]

    def test_one_with_no_utc_offset_puts_every_span_on_wall_clocks(self) -> None:
        """On instants the offset-less piece would sit three hours away; on wall clocks it starts
        a minute after the other computer's."""
        dives = [_dive(1, "10:30", 10), _dive(2, "10:31", 12, offset=None), _dive(3, "10:50", 5)]

        rows = merge_candidates(dives, 1).rows

        assert [row.dive_id for row in rows] == [1, 2, 3]
        assert [row.surface_time_before for row in rows] == [None, 0, 420]
        assert [row.start_on_axis for row in rows] == [0, 60_000, 20 * 60_000]
        assert all(row.likely_same_dive for row in rows)


class TestSpansAndOrder:
    def test_a_dive_whose_recording_starts_before_the_dives_ahead_of_it_counts_from_their_end(self) -> None:
        """Ordered by its logged start, after the 10:00 dive; spanned by its recording, from 09:50
        to 10:20. Nothing ahead of it ends after it starts, so no surface time is negative."""
        dives = [_dive(1, "10:00", 5), _dive(2, "09:50", 30, logged="10:02"), _dive(3, "10:30", 5)]

        rows = merge_candidates(dives, 3).rows

        assert [row.dive_id for row in rows] == [1, 2, 3]
        assert [row.surface_time_before for row in rows] == [None, 0, 600]
        assert [row.start_on_axis for row in rows] == [10 * 60_000, 0, 40 * 60_000]

    def test_a_recording_with_no_start_stands_at_its_dive_and_one_with_no_samples_lasts_its_time(self) -> None:
        unplaced = SpanRecording(start_time=None, utc_offset_minutes=None, duration=None, mode=None)
        dives = [_dive(1, "10:00", 5), _dive(2, "10:10", 20, recordings=(unplaced,)), _dive(3, "10:45", 5)]

        rows = merge_candidates(dives, 2).rows

        assert [row.surface_time_before for row in rows] == [None, 300, 900]

    def test_a_dive_entered_by_hand_between_two_pieces_is_not_listed_and_breaks_nothing(self) -> None:
        dives = [_dive(1, "10:00", 5), _dive(2, "10:06", 50, recordings=()), _dive(3, "10:10", 5)]

        assert _row_ids(dives, 1) == [1, 3]
        assert _likely(dives, 1) == [1, 3]
        assert merge_candidates(dives, 2).rows == ()


class TestFreedives:
    def test_a_freedive_between_two_scuba_dives_is_a_group_of_its_own(self) -> None:
        dives = [_dive(1, "10:00", 5), _dive(2, "10:07", 1, mode="freedive"), _dive(3, "10:10", 5)]

        assert _row_ids(dives, 1) == [1, 2, 3]
        assert _likely(dives, 1) == [1]
        assert _likely(dives, 2) == [2]
        assert _likely(dives, 3) == [3]

    def test_a_dive_with_one_freedive_recording_beside_another_mode_is_not_a_freedive(self) -> None:
        recordings = (
            SpanRecording(start_time=_at("10:07"), utc_offset_minutes=180, duration=60, mode="freedive"),
            SpanRecording(start_time=_at("10:07"), utc_offset_minutes=180, duration=60, mode="gauge"),
        )
        dives = [_dive(1, "10:00", 5), _dive(2, "10:07", 1, recordings=recordings)]

        assert _likely(dives, 1) == [1, 2]


class TestALongRun:
    def test_more_than_a_hundred_keeps_the_nearest_the_later_at_a_tie(self) -> None:
        dives = [_dive(index, f"{8 + (2 * index) // 60:02d}:{(2 * index) % 60:02d}", 1) for index in range(150)]

        rows = merge_candidates(dives, 75).rows

        assert [row.dive_id for row in rows] == list(range(26, 126))
        assert rows[0].surface_time_before is None
        assert rows[0].start_on_axis == 0

    def test_near_the_start_of_the_run_the_rows_are_its_first_hundred(self) -> None:
        dives = [_dive(index, f"{8 + (2 * index) // 60:02d}:{(2 * index) % 60:02d}", 1) for index in range(150)]

        assert _row_ids(dives, 10) == list(range(100))
        # The whole group is still kept separate, the rows aside.
        assert len(merge_candidates(dives, 10).group) == 150


# ------------------------------------------------------------------ against Postgres


def _logged(db: Session, diver: User, clock: str, minutes: int, *, number: int, recorded: bool = True) -> Dive:
    dive = create_dive(db, diver)
    dive.dive_number = number
    dive.start_time = _at(clock)
    dive.utc_offset_minutes = 180
    dive.submerged_time = minutes * 60
    dive.max_depth = 5.0 + number
    db.commit()
    if recorded:
        db.add(
            DiveRecording(
                dive_id=dive.id,
                user_id=diver.id,
                ordinal=0,
                start_time=dive.start_time,
                utc_offset_minutes=180,
                duration=minutes * 60,
                device_brand="Suunto",
                device_serial="253810000400",
            )
        )
        db.commit()
    return dive


def _log(db: Session, diver: User) -> list[Dive]:
    return [_logged(db, diver, clock, minutes, number=200 + index) for index, (clock, minutes) in enumerate(WORKED[:7])]


@pytest.mark.skipif(not db_available(), reason="No database connection available")
class TestFindMergeCandidates:
    @pytest.mark.asyncio
    async def test_the_rows_read_back_as_the_dives_they_are(
        self, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        dives = _log(db, diver)

        answer = await find_merge_candidates(async_db, user_id=diver.id, dive_id=dives[2].id)

        assert [row.uuid for row in answer.dives] == [dive.uuid for dive in dives]
        assert [row.dive_number for row in answer.dives] == list(range(200, 207))
        assert answer.dives[0].max_depth == 205.0
        assert answer.dives[2].submerged_time == 9 * 60
        assert answer.dives[0].start_time == datetime(2026, 9, 8, 10, 41, tzinfo=timezone(timedelta(hours=3)))
        assert answer.dives[0].device is not None and answer.dives[0].device.serial == "253810000400"
        assert answer.dives[0].depth_outline is None
        assert answer.merge_suggested is True

    @pytest.mark.asyncio
    async def test_the_outline_and_device_are_the_first_recordings_with_a_profile(
        self, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        first, second = _logged(db, diver, "10:00", 5, number=1), _logged(db, diver, "10:08", 5, number=2)
        charted = DiveRecording(
            dive_id=first.id, user_id=diver.id, ordinal=1, start_time=first.start_time, device_serial="D9772626"
        )
        db.add(charted)
        db.commit()
        outline = {"span": 300_000, "values": [0, 500, 0]}
        db.add(
            DiveProfile(
                recording_id=charted.id,
                dive_id=first.id,
                data={},
                source_sha256="0" * 64,
                parser_key="suunto_json",
                duration=300_000,
                depth_sample_count=3,
                event_count=0,
                extractor_version=1,
                depth_outline=outline,
            )
        )
        db.commit()

        answer = await find_merge_candidates(async_db, user_id=diver.id, dive_id=second.id)

        row = answer.dives[0]
        assert row.device is not None and row.device.serial == "D9772626"
        assert row.depth_outline is not None and row.depth_outline.model_dump() == outline
        assert answer.dives[1].device is not None and answer.dives[1].device.serial == "253810000400"

    @pytest.mark.asyncio
    async def test_a_dive_entered_by_hand_has_no_rows_and_no_suggestion(
        self, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        _log(db, diver)
        by_hand = _logged(db, diver, "10:50", 10, number=300, recorded=False)

        answer = await find_merge_candidates(async_db, user_id=diver.id, dive_id=by_hand.id)

        assert answer == DiveMergeCandidates(dives=[], merge_suggested=False)

    @pytest.mark.asyncio
    async def test_only_the_callers_dives_are_listed(self, db: Session, async_db: AsyncSession, diver: User) -> None:
        dives = _log(db, diver)
        kept = [dive.uuid for dive in dives if dive is not dives[1]]
        stranger = create_user(db)
        _logged(db, stranger, "10:45", 3, number=1)
        db.execute(delete(Dive).where(Dive.id == dives[1].id))
        db.commit()

        answer = await find_merge_candidates(async_db, user_id=diver.id, dive_id=dives[0].id)

        assert [row.uuid for row in answer.dives] == kept


@pytest.mark.skipif(not db_available(), reason="No database connection available")
class TestKeepSeparate:
    @pytest.mark.asyncio
    async def test_it_writes_every_dive_of_the_group_and_withdraws_the_suggestion(
        self, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        dives = _log(db, diver)

        await keep_separate(async_db, user_id=diver.id, dive_id=dives[2].id)
        await async_db.commit()

        kept = (
            await async_db.execute(
                select(Dive.id).where(Dive.user_id == diver.id, Dive.kept_separate_at.is_not(None)).order_by(Dive.id)
            )
        ).scalars()
        assert list(kept) == [dive.id for dive in dives[:6]]
        for dive in dives[:6]:
            answer = await find_merge_candidates(async_db, user_id=diver.id, dive_id=dive.id)
            assert answer.merge_suggested is False
            assert [row.likely_same_dive for row in answer.dives] == [True] * 6 + [False]

    @pytest.mark.asyncio
    async def test_a_second_call_changes_no_answer(self, db: Session, async_db: AsyncSession, diver: User) -> None:
        dives = _log(db, diver)
        await keep_separate(async_db, user_id=diver.id, dive_id=dives[0].id)
        await async_db.commit()
        before = await find_merge_candidates(async_db, user_id=diver.id, dive_id=dives[0].id)

        await keep_separate(async_db, user_id=diver.id, dive_id=dives[0].id)
        await async_db.commit()

        assert await find_merge_candidates(async_db, user_id=diver.id, dive_id=dives[0].id) == before

    @pytest.mark.asyncio
    async def test_a_dive_that_arrives_later_beside_them_suggests_the_merge_again(
        self, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        dives = _log(db, diver)
        await keep_separate(async_db, user_id=diver.id, dive_id=dives[0].id)
        await async_db.commit()

        arrived = _logged(db, diver, "11:32", 2, number=250)

        answer = await find_merge_candidates(async_db, user_id=diver.id, dive_id=arrived.id)
        assert answer.merge_suggested is True
        assert sum(row.likely_same_dive for row in answer.dives) == 7
        assert (await find_merge_candidates(async_db, user_id=diver.id, dive_id=dives[0].id)).merge_suggested is False


class TestTheRoutes:
    """Ownership before the cached read, on both routes: `@cache` serves a hit without running the
    function it wraps, so a check inside it would not run on a hit."""

    @staticmethod
    def _dive() -> MagicMock:
        dive = MagicMock()
        dive.id = 11
        dive.user_id = 1
        return dive

    @pytest.mark.asyncio
    async def test_the_read_passes_the_owned_dives_id(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cached: Any = AsyncMock(return_value=MagicMock())
        monkeypatch.setattr(dives_module, "_get_owned_dive", AsyncMock(return_value=self._dive()))
        monkeypatch.setattr(dives_module, "_cached_read_dive_merge_candidates", cached)
        uuid = uuid7()

        await dives_module.read_dive_merge_candidates(
            request=MagicMock(), uuid=uuid, current_user={"id": 1, "uuid": uuid7()}, db=MagicMock()
        )

        kwargs = cached.await_args.kwargs
        assert (kwargs["user_id"], kwargs["uuid"], kwargs["dive_id"]) == (1, uuid, 11)

    @pytest.mark.parametrize("route", ["read_dive_merge_candidates", "keep_dives_separate"])
    @pytest.mark.asyncio
    async def test_an_unowned_dive_never_reaches_the_cache_or_the_write(
        self, monkeypatch: pytest.MonkeyPatch, route: str
    ) -> None:
        cached, kept = AsyncMock(), AsyncMock()
        monkeypatch.setattr(dives_module, "_get_owned_dive", AsyncMock(side_effect=NotFoundException("Dive not found")))
        monkeypatch.setattr(dives_module, "_hold_dive", AsyncMock())
        monkeypatch.setattr(dives_module, "_cached_read_dive_merge_candidates", cached)
        monkeypatch.setattr(dives_module, "keep_separate", kept)

        with pytest.raises(NotFoundException):
            await getattr(dives_module, route)(
                request=MagicMock(), uuid=uuid7(), current_user={"id": 1, "uuid": uuid7()}, db=MagicMock()
            )

        cached.assert_not_awaited()
        kept.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_keeping_separate_drops_the_dive_caches_before_reading_back(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[str] = []
        db = MagicMock()
        db.commit = AsyncMock(side_effect=lambda: calls.append("commit"))
        monkeypatch.setattr(dives_module, "_get_owned_dive", AsyncMock(return_value=self._dive()))
        monkeypatch.setattr(dives_module, "_hold_dive", AsyncMock())
        monkeypatch.setattr(dives_module, "keep_separate", AsyncMock(side_effect=lambda *a, **k: calls.append("write")))
        monkeypatch.setattr(
            dives_module, "invalidate_dive_caches", AsyncMock(side_effect=lambda user_id: calls.append("drop"))
        )
        monkeypatch.setattr(
            dives_module,
            "_cached_read_dive_merge_candidates",
            AsyncMock(side_effect=lambda *a, **k: calls.append("read")),
        )

        await dives_module.keep_dives_separate(
            request=MagicMock(), uuid=uuid7(), current_user={"id": 1, "uuid": uuid7()}, db=db
        )

        assert calls == ["write", "commit", "drop", "read"]

    @pytest.mark.asyncio
    async def test_the_key_sits_under_the_prefix_every_dive_write_sweeps(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            dives_module,
            "find_merge_candidates",
            AsyncMock(return_value=DiveMergeCandidates(dives=[], merge_suggested=False)),
        )
        redis = MagicMock()
        redis.get = AsyncMock(return_value=None)
        redis.set = AsyncMock(return_value=True)
        redis.expire = AsyncMock(return_value=True)
        request = MagicMock()
        request.method = "GET"
        uuid = uuid7()

        with patch.object(cache_module, "client", redis):
            await dives_module._cached_read_dive_merge_candidates(
                request, user_id=7, uuid=uuid, dive_id=11, db=MagicMock()
            )

        key = redis.set.call_args[0][0]
        assert key == namespaced(f"user_7_dives:merge_candidates:{uuid}")
        assert fnmatch(key, across_builds("user_7_dives:*"))
