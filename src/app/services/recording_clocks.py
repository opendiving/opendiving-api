"""Each computer's clock on a dive, as the depth lines put it, and the dives the lines join.

Two computers on one wrist record one dive whatever their clocks say: one switched to winter time
and the other not, one never set. Their depth lines are the same line, and where the profile rule
(`dive_recordings.same_dive_by_profile`) lays one over the other, the difference between where the
line puts a computer's start and where its clock does is how far that clock read ahead. This module
asks that rule of stored rows, in four places:

- `settle_clocks` works out every recording's `clock_ahead` on one dive, whenever its recordings
  change, and moves the dive's time onto the computer that knows its time zone;
- `nearest_by_profile` is the import's: the stored recording a recording nothing else placed is one
  dive with, within a day of its start;
- `placed_by_profile` is the merge list's: the dives one dive's recordings are one dive with,
  however far apart their clocks;
- `profile_offsets` is the merge's: how far apart the clocks of the dives one request names are.

**`clock_ahead` is derived and never typed.** No route takes it, and every path that changes a
dive's recordings settles it again, so it is a function of the recordings a dive holds and of the
account's order of dive computers as it stood when they last changed: reordering the computers
settles nothing.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.dive import Dive
from ..models.dive_profile import DiveProfile
from ..models.dive_recording import DiveRecording
from ..schemas.dive_profile import DEPTH_SCALE, MILLISECONDS_PER_SECOND
from .dive_computers import first_in_order
from .dive_profiles import ProfileSeries, derive_depth_outline
from .dive_recordings import (
    DeviceIdentity,
    ProfileCandidate,
    RecordingCandidate,
    RecordingFacts,
    clock_ahead_by_profile,
    corrected,
    delta_seconds,
    depth_tolerance_cm,
    devices_differ,
    devices_on_dives,
    load_depth_lines,
    load_profile_candidates,
    outlines_could_agree,
    same_device,
    same_dive_by_profile,
)

# Within this many seconds, a dive's own start is one of its recordings' own starts: the one it was
# taken from rather than one the diver typed.
_SAME_START = 1.0


@dataclass(frozen=True, slots=True)
class _Stored:
    """One of a dive's recordings as the clocks read it."""

    id: int
    dive_id: int
    serial: str | None
    facts: RecordingFacts
    sampled: bool


def _stored(row: object) -> _Stored:
    return _Stored(
        id=row.id,  # type: ignore[attr-defined]
        dive_id=row.dive_id,  # type: ignore[attr-defined]
        serial=row.device_serial,  # type: ignore[attr-defined]
        sampled=row.profile_id is not None,  # type: ignore[attr-defined]
        facts=RecordingFacts(
            device=DeviceIdentity(
                brand=row.device_brand,  # type: ignore[attr-defined]
                model=row.device_model,  # type: ignore[attr-defined]
                serial=row.device_serial,  # type: ignore[attr-defined]
                dive_number=row.device_dive_number,  # type: ignore[attr-defined]
            ),
            start_time=row.start_time,  # type: ignore[attr-defined]
            utc_offset_minutes=row.utc_offset_minutes,  # type: ignore[attr-defined]
            duration=row.duration,  # type: ignore[attr-defined]
            max_depth=row.max_depth,  # type: ignore[attr-defined]
            clock_ahead=row.clock_ahead,  # type: ignore[attr-defined]
        ),
    )


async def _recordings_of(db: AsyncSession, dive_ids: Iterable[int]) -> list[_Stored]:
    """These dives' recordings in ordinal order, with whether each has samples."""
    rows = await db.execute(
        select(
            DiveRecording.id,
            DiveRecording.dive_id,
            DiveRecording.device_brand,
            DiveRecording.device_model,
            DiveRecording.device_serial,
            DiveRecording.device_dive_number,
            DiveRecording.start_time,
            DiveRecording.utc_offset_minutes,
            DiveRecording.duration,
            DiveRecording.max_depth,
            DiveRecording.clock_ahead,
            DiveProfile.id.label("profile_id"),
        )
        .outerjoin(DiveProfile, DiveProfile.recording_id == DiveRecording.id)
        .where(DiveRecording.dive_id.in_(set(dive_ids)))
        .order_by(DiveRecording.dive_id, DiveRecording.ordinal)
    )
    return [_stored(row) for row in rows]


# ---------------------------------------------------------------- one dive's clocks


async def settle_clocks(db: AsyncSession, *, dive_id: int) -> None:
    """Work out every recording's `clock_ahead` on one dive, and the dive's time where a clock moved
    it. Does not commit; called by every path that changes a dive's recordings, once they are
    written.

    **The reference** is one of the recordings with samples and a start: of those carrying a UTC
    offset, the one whose computer stands first in the account's order (`first_in_order`); where
    none carries one, the first by ordinal - the one shown by default where it has samples. Its
    `clock_ahead` is 0, and so is that of every recording the profile rule does not lay over it or
    lays less than `CLOCK_CORRECTION_FLOOR` from where its clock puts it.

    **The dive's time follows the reference's clock** where the reference knows its time zone and
    the dive's start is the own start of a recording whose clock read ahead or behind: it becomes
    the moment that recording began by the reference's clock, in the reference's offset. A start
    the diver typed equals no recording's, and stays.
    """
    dive = (
        await db.execute(
            select(Dive.user_id, Dive.start_time, Dive.utc_offset_minutes, Dive.start_date_only).where(
                Dive.id == dive_id
            )
        )
    ).one_or_none()
    if dive is None:
        return
    recordings = await _recordings_of(db, [dive_id])
    ahead = {recording.id: 0 for recording in recordings}
    placed = [recording for recording in recordings if recording.sampled and recording.facts.start_time is not None]
    reference = None
    if len(placed) > 1:
        reference = await _reference(db, user_id=dive.user_id, placed=placed)
        others = [
            recording
            for recording in placed
            if recording is not reference and devices_differ(reference.facts.device, recording.facts.device)
        ]
        lines = await load_depth_lines(db, recording_ids=[reference.id, *(recording.id for recording in others)])
        for recording in others:
            shift = same_dive_by_profile(
                reference.facts, lines.get(reference.id), recording.facts, lines.get(recording.id)
            )
            if shift is not None:
                ahead[recording.id] = corrected(clock_ahead_by_profile(reference.facts, recording.facts, shift))

    for recording in recordings:
        if recording.facts.clock_ahead != ahead[recording.id]:
            await db.execute(
                update(DiveRecording).where(DiveRecording.id == recording.id).values(clock_ahead=ahead[recording.id])
            )

    if reference is None or reference.facts.utc_offset_minutes is None or dive.start_date_only:
        return
    moved = next(
        (
            recording
            for recording in recordings
            if ahead[recording.id] != 0
            and recording.facts.start_time is not None
            and delta_seconds(
                dive.start_time,
                dive.utc_offset_minutes,
                recording.facts.start_time,
                recording.facts.utc_offset_minutes,
            )
            < _SAME_START
        ),
        None,
    )
    if moved is None:
        return
    await db.execute(
        update(Dive)
        .where(Dive.id == dive_id)
        .values(
            start_time=_by_reference(moved.facts, ahead_seconds=ahead[moved.id], reference=reference),
            utc_offset_minutes=reference.facts.utc_offset_minutes,
        )
    )


def _by_reference(facts: RecordingFacts, *, ahead_seconds: int, reference: _Stored) -> datetime:
    """The instant a recording began by the reference's clock.

    Its `clock_ahead` was measured between instants where both carry an offset, and between wall
    clocks where it carries none - so a wall clock less it is the reference's wall clock, which the
    reference's offset makes an instant.
    """
    assert facts.start_time is not None and reference.facts.utc_offset_minutes is not None
    began = facts.start_time - timedelta(seconds=ahead_seconds)
    if facts.utc_offset_minutes is not None:
        return began
    return began - timedelta(minutes=reference.facts.utc_offset_minutes)


async def _reference(db: AsyncSession, *, user_id: int, placed: Sequence[_Stored]) -> _Stored:
    zoned = [recording for recording in placed if recording.facts.utc_offset_minutes is not None]
    if not zoned:
        return placed[0]
    if len(zoned) == 1:
        return zoned[0]
    return zoned[await first_in_order(db, user_id=user_id, serials=[recording.serial for recording in zoned])]


# ---------------------------------------------------------------- the profile rule over stored rows


@dataclass(frozen=True, slots=True)
class _Match:
    """A stored recording the profile rule lays a recording over, and how many seconds the stored
    one's clock read ahead of that recording's."""

    candidate: RecordingCandidate
    ahead: float


async def _matches(
    db: AsyncSession,
    *,
    user_id: int,
    facts: RecordingFacts,
    depth: ProfileSeries | None,
    around: datetime | None,
    exclude_dive_ids: Sequence[int] = (),
) -> list[_Match]:
    """Every stored recording one recording is one dive with by its depth line.

    The spans and deepest readings are compared in the database (`load_profile_candidates`), the
    outlines next, and the samples are read only for the recordings whose outline could be the
    same line.
    """
    if depth is None or len(depth.t) < 2 or facts.start_time is None:
        return []
    duration = facts.duration if facts.duration is not None else round(depth.t[-1] / MILLISECONDS_PER_SECOND)
    deepest = max(depth.v) / DEPTH_SCALE
    candidates: list[ProfileCandidate] = [
        candidate
        for candidate in await load_profile_candidates(
            db, user_id=user_id, duration=duration, max_depth=deepest, around=around, exclude_dive_ids=exclude_dive_ids
        )
        if devices_differ(facts.device, candidate.recording.facts.device)
    ]
    outline = derive_depth_outline(depth) if candidates else None
    if outline is None:
        return []
    candidates = [
        candidate
        for candidate in candidates
        if candidate.outline is not None
        and outlines_could_agree(
            outline,
            candidate.outline,
            tolerance=depth_tolerance_cm(deepest, candidate.recording.facts.max_depth or 0.0),
        )
    ]
    lines = await load_depth_lines(db, recording_ids=[candidate.recording.id for candidate in candidates])
    matches = []
    for candidate in candidates:
        stored = candidate.recording.facts
        shift = same_dive_by_profile(facts, depth, stored, lines.get(candidate.recording.id))
        if shift is None:
            continue
        ahead = clock_ahead_by_profile(facts, stored, shift)
        if ahead is not None:
            matches.append(_Match(candidate=candidate.recording, ahead=ahead))
    return matches


def _apart(left: RecordingFacts, right: RecordingFacts) -> float:
    """How far apart two recordings' starts are on one clock, for nearest-first."""
    assert left.start_time is not None and right.start_time is not None
    return delta_seconds(left.start_time, left.utc_offset_minutes, right.start_time, right.utc_offset_minutes)


@dataclass(frozen=True, slots=True)
class ProfilePlacement:
    """Where the profile rule placed an incoming recording: the stored recording it is one dive
    with, and how many seconds the incoming computer's clock read ahead of that dive's time."""

    candidate: RecordingCandidate
    clock_ahead: int


async def nearest_by_profile(
    db: AsyncSession, *, user_id: int, incoming: RecordingFacts, depth: ProfileSeries | None
) -> ProfilePlacement | None:
    """The stored dive an incoming recording is by its depth line, within the candidate window of
    its start, on a dive holding no recording of its device; of several, the one whose recording
    starts nearest on one clock."""
    if incoming.start_time is None:
        return None
    matches = await _matches(db, user_id=user_id, facts=incoming, depth=depth, around=incoming.start_time)
    devices = await devices_on_dives(db, dive_ids={match.candidate.dive_id for match in matches})
    usable = [
        match
        for match in matches
        if not any(same_device(incoming.device, device) for device in devices[match.candidate.dive_id])
    ]
    if not usable:
        return None
    nearest = min(usable, key=lambda match: (_apart(incoming, match.candidate.facts), match.candidate.id))
    # The stored recording's clock is `ahead` of the incoming one's, and its own `clock_ahead` ahead
    # of its dive's time.
    return ProfilePlacement(
        candidate=nearest.candidate, clock_ahead=corrected(nearest.candidate.facts.clock_ahead - nearest.ahead)
    )


async def placed_by_profile(db: AsyncSession, *, user_id: int, dive_id: int) -> dict[int, int]:
    """The stored dives one dive is by its recordings' depth lines, however far apart their clocks,
    each with how many seconds its time reads ahead of this dive's - 0 below
    `CLOCK_CORRECTION_FLOOR`.

    A dive qualifies where it holds a recording the profile rule lays over one of this dive's, and
    no recording of that one's device. Of several dives whose matching recordings are of one
    computer, only the one nearest on one clock.
    """
    asked = [recording for recording in await _recordings_of(db, [dive_id]) if recording.sampled]
    lines = await load_depth_lines(db, recording_ids=[recording.id for recording in asked])
    found: list[tuple[float, RecordingCandidate, float]] = []
    for recording in asked:
        matches = await _matches(
            db,
            user_id=user_id,
            facts=recording.facts,
            depth=lines.get(recording.id),
            around=None,
            exclude_dive_ids=[dive_id],
        )
        devices = await devices_on_dives(db, dive_ids={match.candidate.dive_id for match in matches})
        for match in matches:
            stored = match.candidate.facts
            if any(same_device(recording.facts.device, device) for device in devices[match.candidate.dive_id]):
                continue
            # Each recording's clock less its own `clock_ahead` is its dive's time.
            dive_ahead = match.ahead - stored.clock_ahead + recording.facts.clock_ahead
            found.append((_apart(recording.facts, stored), match.candidate, dive_ahead))

    placed: dict[int, int] = {}
    computers: list[DeviceIdentity] = []
    for _, candidate, dive_ahead in sorted(found, key=lambda one: (one[0], one[1].dive_id)):
        if candidate.dive_id in placed or any(same_device(candidate.facts.device, one) for one in computers):
            continue
        placed[candidate.dive_id] = corrected(dive_ahead)
        computers.append(candidate.facts.device)
    return placed


class _Dated(Protocol):
    @property
    def id(self) -> int: ...

    @property
    def start_time(self) -> datetime: ...

    @property
    def utc_offset_minutes(self) -> int | None: ...


async def profile_offsets(db: AsyncSession, dives: Sequence[_Dated]) -> dict[int, int]:
    """How many seconds each of these dives' time reads ahead of the time the others are placed
    on, where the profile rule joins them with clocks `CLOCK_CORRECTION_FLOOR` or more apart; a
    dive it joins to none, or nearer, is absent.

    Dives the rule joins form a group, measured against one of them: the one whose own start lies
    nearest a dive outside the group, which is the clock the merge list placed the group on; or,
    where every dive is in the group, the first given.
    """
    recordings = [
        recording
        for recording in await _recordings_of(db, [dive.id for dive in dives])
        if recording.sampled and recording.facts.start_time is not None
    ]
    pairs = [
        (left, right)
        for index, left in enumerate(recordings)
        for right in recordings[index + 1 :]
        if left.dive_id != right.dive_id and devices_differ(left.facts.device, right.facts.device)
    ]
    lines = await load_depth_lines(db, recording_ids={one.id for pair in pairs for one in pair})
    edges: dict[int, dict[int, int]] = {}
    for left, right in pairs:
        shift = same_dive_by_profile(left.facts, lines.get(left.id), right.facts, lines.get(right.id))
        figure = None if shift is None else clock_ahead_by_profile(left.facts, right.facts, shift)
        if figure is None:
            continue
        dive_ahead = corrected(figure - right.facts.clock_ahead + left.facts.clock_ahead)
        if dive_ahead != 0:
            edges.setdefault(left.dive_id, {}).setdefault(right.dive_id, dive_ahead)
            edges.setdefault(right.dive_id, {}).setdefault(left.dive_id, -dive_ahead)

    by_id = {dive.id: dive for dive in dives}
    offsets: dict[int, int] = {}
    seen: set[int] = set()
    for dive in dives:
        if dive.id in seen or dive.id not in edges:
            continue
        group = _group(dive.id, edges)
        seen |= group.keys()
        outside = [one for one in dives if one.id not in group]
        root = (
            min(group, key=lambda member: min(_dive_apart(by_id[member], one) for one in outside))
            if outside
            else dive.id
        )
        offsets.update((member, ahead - group[root]) for member, ahead in group.items() if ahead - group[root] != 0)
    return offsets


def _group(start: int, edges: Mapping[int, Mapping[int, int]]) -> dict[int, int]:
    """Every dive the edges reach from `start`, with how far its time reads ahead of `start`'s."""
    group = {start: 0}
    waiting = [start]
    while waiting:
        current = waiting.pop()
        for other, ahead in edges.get(current, {}).items():
            if other not in group:
                group[other] = group[current] + ahead
                waiting.append(other)
    return group


def _dive_apart(left: _Dated, right: _Dated) -> float:
    return delta_seconds(left.start_time, left.utc_offset_minutes, right.start_time, right.utc_offset_minutes)
