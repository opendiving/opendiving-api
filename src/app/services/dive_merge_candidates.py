"""Which of a diver's dives a merge is offered over, and which of them are likely one dive.

A dive computer ends a dive once its diver has been at the surface longer than a delay, so a dive
with time at the surface reaches the log as a run of short dives minutes apart. This reads the
caller's dives that hold a recording, places each on one clock by its recordings, and answers with
the run around one dive: every dive with less than an hour at the surface before it, and the group
inside it with no more than twenty minutes, which is what the app suggests merging.

**Two halves, on `dive_recordings.py`'s idiom.** The rules are pure over the dives' spans and are
tested without a database (`merge_candidates`); the bottom half reads the rows and builds the answer.

**The gaps are measured between recordings, not between the dives' logged figures.** A dive's span
runs from its recordings' earliest start to their latest end, so the surface time stated between two
pieces is the gap the merged profile then shows. The dive's logged start and time in the water are
the diver's to edit and leave out the surface time inside a dive.

**A freedive is never likely the same dive as another.** A freediving session's dives are minutes
apart by nature, and suggesting a merge on every one of them would be noise; such a dive is still
listed, and the diver can still pick it.

**A dive another computer recorded is listed whatever its clock says.** Where the depth lines say a
dive is the one asked about on another computer (`recording_clocks.placed_by_profile`), it is likely
the same dive, a freedive too - the ruling above is about pieces minutes apart - and where its clock
reads seven and a half minutes or more from the asked dive's it is laid on the asked dive's clock,
which puts it over that dive.
"""

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import ValidationError
from sqlalchemy import Row, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.utils.datetime_offset import combine_dive_start_time
from ..models.dive import Dive
from ..models.dive_profile import DiveProfile
from ..models.dive_recording import DiveRecording
from ..schemas.dive import (
    MERGE_MAX_DIVES,
    DiveMergeCandidate,
    DiveMergeCandidates,
    DiveMode,
    RecordingDevice,
)
from ..schemas.dive_profile import MILLISECONDS_PER_SECOND, DepthOutline
from .dive_merge import merge_order
from .dive_recordings import DEVICE_COLUMNS, seconds_on_one_clock
from .recording_clocks import placed_by_profile

logger = logging.getLogger(__name__)

# A dive this long or longer after the end of the dives before it starts a new run, and is not
# offered beside them.
RUN_BREAK_SECONDS = 3600
# A dive no more than this long after the end of the dives before it is likely the same dive.
LIKELY_SAME_SECONDS = 1200


@dataclass(frozen=True, slots=True)
class SpanRecording:
    """What one recording says about where its dive lies in time."""

    start_time: datetime | None
    utc_offset_minutes: int | None
    # The span of its samples in seconds; `None` where it has none.
    duration: int | None
    mode: str | None
    # How far its computer's clock read ahead of its dive's time, which its start is placed less.
    clock_ahead: int = 0


@dataclass(frozen=True, slots=True)
class SpanDive:
    """One of the caller's dives, as the rules read it."""

    id: int
    start_time: datetime
    utc_offset_minutes: int | None
    submerged_time: int
    recordings: tuple[SpanRecording, ...]
    # How far this dive's time reads ahead of the asked dive's, where the depth lines place it.
    clock_ahead: int = 0

    @property
    def is_freedive(self) -> bool:
        return all(recording.mode == DiveMode.FREEDIVE for recording in self.recordings)


@dataclass(frozen=True, slots=True)
class CandidateRow:
    """A row of the answer, before it is read back as a dive."""

    dive_id: int
    likely_same_dive: bool
    surface_time_before: int | None
    start_on_axis: int
    end_on_axis: int
    clock_ahead: int = 0


@dataclass(frozen=True, slots=True)
class Candidates:
    """The rows offered beside one dive, and every dive of the group it is likely the same dive as."""

    rows: tuple[CandidateRow, ...]
    # The whole group, this dive included, where the rows hold only the nearest of a long run.
    group: tuple[int, ...]


# ---------------------------------------------------------------- pure, DB-free


def merge_candidates(dives: Sequence[SpanDive], dive_id: int, placed: Mapping[int, int] | None = None) -> Candidates:
    """The run of dives holding `dive_id`, and the group in it likely the same dive.

    `dives` are the caller's dives; one with no recording counts for nothing, so it is in no run
    and ends none. Every span is placed on one clock for the dives that count, the dives are taken
    in the order a merge keeps its survivor by, and the surface time before a dive is its span's
    start less the latest end among the dives ahead of it, in whole seconds and never below 0 - two
    computers on one dive overlap. A run breaks at an hour or more; a group breaks inside it at more
    than twenty minutes, and on both sides of a freedive.

    `placed` are the dives the depth lines say are `dive_id` on another computer, each with how far
    its time reads ahead of that dive's: each is placed less that, and is in the group whatever its
    surface time or mode, with `dive_id` beside it.

    A run longer than `MERGE_MAX_DIVES` keeps the dives nearest this one, the later at a tie, and
    the rows are measured against each other: the first row states no surface time.
    """
    by_profile = placed or {}
    counting = [
        replace(dive, clock_ahead=by_profile[dive.id]) if dive.id in by_profile else dive
        for dive in dives
        if dive.recordings
    ]
    ordered = merge_order(counting, ahead={dive.id: dive.clock_ahead for dive in counting if dive.clock_ahead})
    index = next((position for position, dive in enumerate(ordered) if dive.id == dive_id), None)
    if index is None:
        return Candidates(rows=(), group=())

    spans = _spans(ordered)
    before = _surface_times(spans)
    run_start, run_end = _bounds(index, len(ordered), lambda at: before[at] >= RUN_BREAK_SECONDS)
    group_start, group_end = _bounds(
        index,
        len(ordered),
        lambda at: before[at] > LIKELY_SAME_SECONDS or ordered[at].is_freedive or ordered[at - 1].is_freedive,
    )
    first, last = _nearest(index, run_start, run_end)
    likely = {dive.id for dive in ordered[group_start:group_end]}
    if by_profile:
        likely |= {dive_id, *(dive.id for dive in ordered if dive.id in by_profile)}

    window = spans[first:last]
    rows_before = _surface_times(window)
    origin = min(start for start, _ in window)
    rows = tuple(
        CandidateRow(
            dive_id=ordered[at].id,
            likely_same_dive=ordered[at].id in likely,
            surface_time_before=None if at == first else rows_before[at - first],
            start_on_axis=round((spans[at][0] - origin) * MILLISECONDS_PER_SECOND),
            end_on_axis=round((spans[at][1] - origin) * MILLISECONDS_PER_SECOND),
            clock_ahead=ordered[at].clock_ahead,
        )
        for at in range(first, last)
    )
    return Candidates(rows=rows, group=tuple(dive.id for dive in ordered if dive.id in likely))


def _spans(ordered: Sequence[SpanDive]) -> list[tuple[float, float]]:
    """Each dive's span as `(start, end)` in seconds on one clock.

    Each recording starts at its own start less its `clock_ahead` and its dive's, so a computer
    whose clock read ahead neither stretches its dive's span nor sits apart from the dive it
    recorded. A recording with no start stands at its dive's start, and one with no samples ends
    the dive's time in the water after its start.
    """
    placed = [
        (
            dive_index,
            (recording.start_time if recording.start_time is not None else dive.start_time)
            - timedelta(seconds=dive.clock_ahead + (recording.clock_ahead if recording.start_time is not None else 0)),
            recording.utc_offset_minutes if recording.start_time is not None else dive.utc_offset_minutes,
            recording.duration if recording.duration is not None else dive.submerged_time,
        )
        for dive_index, dive in enumerate(ordered)
        for recording in dive.recordings
    ]
    seconds = seconds_on_one_clock([(start, offset) for _, start, offset, _ in placed])
    spans: list[tuple[float, float] | None] = [None] * len(ordered)
    for (dive_index, _, _, length), start in zip(placed, seconds, strict=True):
        end = start + length
        current = spans[dive_index]
        spans[dive_index] = (start, end) if current is None else (min(current[0], start), max(current[1], end))
    return [span for span in spans if span is not None]


def _surface_times(spans: Sequence[tuple[float, float]]) -> list[int]:
    """The surface time before each span, against the latest end of the spans ahead of it; 0 for
    the first, which nothing is ahead of."""
    before: list[int] = []
    latest_end: float | None = None
    for start, end in spans:
        before.append(0 if latest_end is None else max(0, round(start - latest_end)))
        latest_end = end if latest_end is None else max(latest_end, end)
    return before


def _bounds(index: int, count: int, starts_anew: Callable[[int], bool]) -> tuple[int, int]:
    """The half-open range of positions around `index` that no break falls inside, `starts_anew`
    saying of a position after the first whether a new range begins there."""
    start = index
    while start > 0 and not starts_anew(start):
        start -= 1
    end = index + 1
    while end < count and not starts_anew(end):
        end += 1
    return start, end


def _nearest(index: int, start: int, end: int) -> tuple[int, int]:
    """The `MERGE_MAX_DIVES` positions of `start..end` nearest `index`, the later kept at a tie."""
    first, last = index, index + 1
    while last - first < MERGE_MAX_DIVES and (first > start or last < end):
        later = last - index if last < end else None
        earlier = index - first + 1 if first > start else None
        if earlier is None or (later is not None and later <= earlier):
            last += 1
        else:
            first -= 1
    return first, last


# ---------------------------------------------------------------- persistence


async def find_merge_candidates(db: AsyncSession, *, user_id: int, dive_id: int) -> DiveMergeCandidates:
    """`GET /dive/{uuid}/merge-candidates`' answer for one of the caller's dives.

    Reads every dive of the caller's that counts, since the clock the spans are placed on is
    chosen over all of them: one recording with no UTC offset puts the whole log on wall clocks.
    Two narrow queries for that, the profile rule's own reads for the dives it places, and two
    more for the rows the answer holds.
    """
    dives, kept_separate = await _span_dives(db, user_id=user_id)
    candidates = merge_candidates(dives, dive_id, await placed_by_profile(db, user_id=user_id, dive_id=dive_id))
    rows = await _read_rows(db, candidates.rows)
    likely = sum(1 for row in rows if row.likely_same_dive)
    return DiveMergeCandidates(dives=rows, merge_suggested=likely >= 2 and dive_id not in kept_separate)


async def keep_separate(db: AsyncSession, *, user_id: int, dive_id: int) -> None:
    """Record on every dive of the group holding this one that the diver keeps them separate.

    Does **not** commit. The group is read as the candidates read it, so the dives the suggestion
    named are the dives it is withdrawn from; this dive is written even where it is in no group, so
    a repeat call finds it already kept.
    """
    dives, _ = await _span_dives(db, user_id=user_id)
    placed = await placed_by_profile(db, user_id=user_id, dive_id=dive_id)
    group = set(merge_candidates(dives, dive_id, placed).group) | {dive_id}
    await db.execute(
        update(Dive).where(Dive.user_id == user_id, Dive.id.in_(group)).values(kept_separate_at=datetime.now(UTC))
    )


async def _span_dives(db: AsyncSession, *, user_id: int) -> tuple[list[SpanDive], set[int]]:
    """The caller's live dives with their recordings' spans, and the ids of those kept separate.

    An inner join, so a dive entered by hand is not read at all.
    """
    stmt = (
        select(
            Dive.id,
            Dive.start_time,
            Dive.utc_offset_minutes,
            Dive.submerged_time,
            Dive.kept_separate_at,
            DiveRecording.start_time.label("recording_start_time"),
            DiveRecording.utc_offset_minutes.label("recording_utc_offset_minutes"),
            DiveRecording.duration,
            DiveRecording.mode,
            DiveRecording.clock_ahead,
        )
        .join(DiveRecording, DiveRecording.dive_id == Dive.id)
        .where(Dive.user_id == user_id)
    )
    heads: dict[int, tuple[datetime, int | None, int]] = {}
    recordings: dict[int, list[SpanRecording]] = {}
    kept_separate: set[int] = set()
    for row in await db.execute(stmt):
        heads[row.id] = (row.start_time, row.utc_offset_minutes, row.submerged_time)
        recordings.setdefault(row.id, []).append(
            SpanRecording(
                start_time=row.recording_start_time,
                utc_offset_minutes=row.recording_utc_offset_minutes,
                duration=row.duration,
                mode=row.mode,
                clock_ahead=row.clock_ahead,
            )
        )
        if row.kept_separate_at is not None:
            kept_separate.add(row.id)
    dives = [
        SpanDive(
            id=dive_id,
            start_time=start_time,
            utc_offset_minutes=offset,
            submerged_time=submerged_time,
            recordings=tuple(recordings[dive_id]),
        )
        for dive_id, (start_time, offset, submerged_time) in heads.items()
    ]
    return dives, kept_separate


async def _read_rows(db: AsyncSession, rows: Sequence[CandidateRow]) -> list[DiveMergeCandidate]:
    """The rows read back as dives, each with the device and outline a `GET /dives` row draws.

    The outline is the first recording's by ordinal that has a profile, as `get_card_profiles_for_dives`
    picks it, and the device is that recording's; where none has a profile, the primary's.
    """
    if not rows:
        return []
    dive_ids = [row.dive_id for row in rows]
    heads = {
        row.id: row
        for row in await db.execute(
            select(
                Dive.id,
                Dive.uuid,
                Dive.dive_number,
                Dive.start_time,
                Dive.utc_offset_minutes,
                Dive.start_date_only,
                Dive.max_depth,
                Dive.submerged_time,
            ).where(Dive.id.in_(dive_ids))
        )
    }
    recordings = (
        await db.execute(
            select(
                DiveRecording.id,
                DiveRecording.dive_id,
                DiveProfile.depth_outline,
                DiveProfile.id.label("profile_id"),
                *(getattr(DiveRecording, column) for column in DEVICE_COLUMNS.values()),
            )
            .outerjoin(DiveProfile, DiveProfile.recording_id == DiveRecording.id)
            .where(DiveRecording.dive_id.in_(dive_ids))
            .order_by(DiveRecording.dive_id, DiveRecording.ordinal)
        )
    ).all()
    charted: dict[int, Row[Any]] = {}
    for recording in recordings:
        current = charted.get(recording.dive_id)
        if current is None or (current.profile_id is None and recording.profile_id is not None):
            charted[recording.dive_id] = recording

    answer: list[DiveMergeCandidate] = []
    for row in rows:
        head = heads[row.dive_id]
        recording = charted[row.dive_id]
        answer.append(
            DiveMergeCandidate(
                uuid=head.uuid,
                dive_number=head.dive_number,
                start_time=combine_dive_start_time(head.start_time, head.utc_offset_minutes, head.start_date_only),
                max_depth=head.max_depth,
                submerged_time=head.submerged_time,
                likely_same_dive=row.likely_same_dive,
                surface_time_before=row.surface_time_before,
                start_on_axis=row.start_on_axis,
                end_on_axis=row.end_on_axis,
                clock_ahead=row.clock_ahead,
                device=_device(recording),
                depth_outline=_outline(recording),
            )
        )
    return answer


def _device(row: Row[Any]) -> RecordingDevice | None:
    """The six columns as a device, or `None` where the files named nothing, as a recording's
    own read gives it."""
    members = {member: getattr(row, column) for member, column in DEVICE_COLUMNS.items()}
    if all(value is None for value in members.values()):
        return None
    return RecordingDevice(**members)


def _outline(row: Row[Any]) -> DepthOutline | None:
    """The stored outline, dropped with a warning where it no longer validates, as a `GET /dives`
    row drops one."""
    if row.depth_outline is None:
        return None
    try:
        return DepthOutline.model_validate(row.depth_outline)
    except ValidationError:
        logger.warning("Ignoring an unreadable depth outline stored for dive %s", row.dive_id, exc_info=True)
        return None
