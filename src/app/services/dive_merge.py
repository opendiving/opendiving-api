"""Folding any number of dives into one: which survives, what moves, and how one computer's records
land on one axis.

**Why this exists at all.** A dive computer ends a dive once its diver has been at the surface
longer than a delay - ten seconds to ten minutes, by model and setting - and a computer that shuts
down mid-water ends one too. A training dive with skills at the surface, or a diver who surfaced to
reposition the boat, therefore reaches the logbook as a run of dives, and on two computers as two
runs cut at different places. Logbook import refuses to fold them by design (one device's records
of one dive is the case the strict gate deliberately never admits). Merging is the diver saying
*these are one*, which is the one thing no gate can decide from the data.

**The earliest dive survives and every other is deleted**, after everything on it moves. Nothing
here is undone: an absorbed dive is gone, and a diver who merges the wrong ones has to rebuild them
by hand. That is the same bargain `DELETE /dive/{uuid}` already offers, and the route says so. Each
absorbed dive's uuid, and every uuid merged into it before, is written to `dive_merged_uuid` against
the surviving dive, so to an import and to the dive-computer list that uuid is the merged dive.

**Each recording that arrives folds or is appended, and the device test picks.** A computer's
records fold into the surviving dive's recording of that computer - each record's samples offset
onto the earliest record's clock, every gap where the computer was off left as a gap - and the
dive's time in the water is read off its primary recording's folded samples. A recording of a
computer the surviving dive holds no recording of is appended, which is Subsurface's *join* rather
than its merge, so a session worn on two computers, each of which cut it up differently, ends as
one dive with a recording for each.

**One request is one merge, never a chain of pairs.** Each computer's samples are joined on one
axis and capped once, every absorbed dive's notes join under a heading of their own, and a request
the merge refuses writes nothing. Folding pair by pair would cap the joined samples again at every
step and leave half a session merged where a later step refused.
"""

import uuid as uuid_pkg
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Protocol

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ..core.schemas import NOTES_MAX_LENGTH
from ..crud.crud_dive_mixtures import get_mixtures_for_dive, replace_mixtures_for_dive, vessel_ids_for_dive
from ..models.dive import Dive
from ..models.dive_dive_site import DiveDiveSite
from ..models.dive_file import DiveFile
from ..models.dive_gear_item import DiveGearItem
from ..models.dive_merged_uuid import DiveMergedUuid
from ..models.dive_person import DivePerson
from ..models.dive_profile import DiveProfile
from ..models.dive_recording import DiveRecording
from ..models.dive_species import DiveSpecies
from ..models.dive_tag import DiveTag
from ..schemas.custom_property import merge_custom_properties
from ..schemas.dive import DiveReadInternal
from ..schemas.dive_mixture import as_create
from ..schemas.dive_profile import DEPTH_SCALE, MILLISECONDS_PER_SECOND
from .dive_files import (
    apply_gas_mapping,
    derive_dive_fixes,
    fill_is_storable,
    pair_cylinders,
    pair_may_fill,
    relabel_gas_numbers,
)
from .dive_profiles import (
    MERGE_PARSER_KEY,
    NormalizedProfile,
    attribute_and_cap,
    delete_profile_for_recording,
    join_profiles,
    load_stored_profile,
    profile_payload_digest,
    replace_profile_samples,
    shift_profile,
    store_profile,
)
from .dive_recordings import (
    DECO_MODEL_COLUMNS,
    DEVICE_COLUMNS,
    READOUT_COLUMNS,
    DeviceIdentity,
    next_ordinal,
    same_device,
    seconds_on_one_clock,
)
from .recording_clocks import profile_offsets, settle_clocks
from .recording_shape import in_water_of


class DiveNotMergeableError(Exception):
    """These dives cannot be folded into one, and the message says which and why."""


@dataclass(frozen=True, slots=True)
class MergedDives:
    """What the merge did, for the route to answer with."""

    survivor_id: int
    survivor_uuid: uuid_pkg.UUID
    # The absorbed dives, in the order they were absorbed.
    removed_uuids: tuple[uuid_pkg.UUID, ...]


@dataclass(frozen=True, slots=True)
class MergeRecording:
    """One recording as the merge reasons about it: where it sits and what recorded it."""

    id: int
    ordinal: int
    start_time: datetime | None
    utc_offset_minutes: int | None
    device: DeviceIdentity


@dataclass(slots=True)
class MergeTarget:
    """One recording the surviving dive holds once the merge is done, and the records that fold
    into it."""

    recording: MergeRecording
    # The dive it came from: the surviving dive's own, or an absorbed one's where it is appended.
    dive_id: int
    # Its device as the records folding into it fill it, which is what the next record arriving
    # is compared against: a record naming a serial makes the recording that computer's.
    device: DeviceIdentity
    # Each record folding into it with the dive it came from, in the order they arrived.
    records: list[tuple[int, MergeRecording]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class DiveFigures:
    """What a merge writes over the surviving dive's figures, `None` meaning leave it alone."""

    submerged_time: int | None
    avg_depth: float | None
    max_depth: float | None


class _Placed(Protocol):
    """What the merge's order reads off a dive."""

    @property
    def id(self) -> int: ...

    @property
    def start_time(self) -> datetime: ...

    @property
    def utc_offset_minutes(self) -> int | None: ...


# ---------------------------------------------------------------- pure, DB-free


def merge_order[T: _Placed](dives: Sequence[T], *, ahead: Mapping[int, int] | None = None) -> list[T]:
    """The dives earliest first, the order the earliest survives by and the others are absorbed in.

    On one clock for all of them (`seconds_on_one_clock`): by instant where every dive records a
    UTC offset, by wall clock where any does not. The row id breaks a tie, so dives whose starts
    are equal on that clock resolve to the same survivor whichever order a request named them in.
    A dive `ahead` names is placed by its start less those seconds: one whose clock the depth lines
    put that far from the others' (`recording_clocks.profile_offsets`), which the merge list places
    so too.
    """
    shifted = ahead or {}
    positions = seconds_on_one_clock(
        [(dive.start_time - timedelta(seconds=shifted.get(dive.id, 0)), dive.utc_offset_minutes) for dive in dives]
    )
    return [dive for _, _, dive in sorted(zip(positions, (dive.id for dive in dives), dives, strict=True))]


def plan_recordings(
    survivor_id: int,
    survivor_recordings: Sequence[MergeRecording],
    absorbed: Sequence[tuple[int, Sequence[MergeRecording]]],
) -> list[MergeTarget]:
    """The surviving dive's recordings once every absorbed dive's have arrived, in ordinal order.

    Each recording that arrives, in the order of its dive and then of its ordinal, **folds into the
    first recording of the same device that records a start, where it records one itself**, and is
    otherwise appended after the last. A recording appended here is one a later arrival can fold
    into, so a second computer's pieces end as one recording of that computer. The surviving dive's
    own recordings keep their order, so its primary stays primary.

    The device half of the test is decision-grade on its own; the starts are what makes a fold
    expressible at all, since a record's samples are placed by its start and there is nothing to
    place without one. A record that cannot be placed sits beside the others instead: nothing is
    lost, it keeps its own samples, and the diver can delete whichever they do not want - where
    refusing would block a merge whose sites, gear, species, people and notes are perfectly
    mergeable over a clock reading nobody can supply.
    """
    targets = [
        MergeTarget(recording=recording, dive_id=survivor_id, device=recording.device)
        for recording in survivor_recordings
    ]
    for dive_id, recordings in absorbed:
        for recording in recordings:
            target = None
            if recording.start_time is not None:
                target = next(
                    (
                        candidate
                        for candidate in targets
                        if candidate.recording.start_time is not None
                        and same_device(candidate.device, recording.device)
                    ),
                    None,
                )
            if target is None:
                targets.append(MergeTarget(recording=recording, dive_id=dive_id, device=recording.device))
            else:
                target.records.append((dive_id, recording))
                target.device = _filled(target.device, recording.device)
    return targets


def _filled(device: DeviceIdentity, other: DeviceIdentity) -> DeviceIdentity:
    """`device` with its blanks filled from `other`, as the fold fills the recording's columns."""
    return DeviceIdentity(
        brand=device.brand if device.brand is not None else other.brand,
        model=device.model if device.model is not None else other.model,
        serial=device.serial if device.serial is not None else other.serial,
        dive_number=device.dive_number if device.dive_number is not None else other.dive_number,
    )


def dive_figures(depths_cm: Sequence[int | None], *, folded: NormalizedProfile | None) -> DiveFigures:
    """The surviving dive's figures, by whether its primary recording took part in a fold.

    **A fold's `submerged_time` and `avg_depth` are the time in the water over the folded samples**
    (`in_water_of`), so a stretch between two records counts when the record before it ends deeper
    than the threshold - a computer that died at depth - and not when the diver had surfaced.
    Neither the sampled span, which counts that surface stretch, nor the dives' submerged times
    summed, which drop the in-water one.

    **Where the primary took part in no fold - `folded` is `None` - both stand.** Any other
    computer recorded the same time in the water, and the surviving dive's figures are its primary
    computer's. So do a fold's when its samples hold no interval in the water.

    `max_depth` is the deepest reading across every recording the dive then holds: a depth is a
    reading rather than an instant, and needs no axis.
    """
    in_water = in_water_of(folded)
    depths = [depth for depth in depths_cm if depth is not None]
    return DiveFigures(
        # The table's `submerged_time > 0`: a stretch in the water shorter than half a second rounds
        # to nothing, and the diver's figure stands rather than a zero the row would refuse.
        submerged_time=in_water.submerged_time if in_water is not None and in_water.submerged_time > 0 else None,
        avg_depth=None if in_water is None else float(in_water.avg_depth),
        max_depth=max(depths) / DEPTH_SCALE if depths else None,
    )


def merged_notes(survivor: str, absorbed: str, *, dive_number: int) -> str:
    """The surviving dive's notes with an absorbed dive's appended under a line naming it.

    No read finds the absorbed dive again, so its notes have nowhere else to go, and a diver who
    wrote "lost the group at the wreck" on one piece wrote it about this dive. The heading is what
    keeps them apart afterwards - appending them bare would read as one continuous entry that the
    diver never wrote. Each absorbed dive's notes are appended to the result of the last, so every
    heading sits at the top level, in the order the dives were absorbed.

    **Nothing is written when the absorbed dive had no notes.** A heading over an empty section is
    noise in a field the diver owns, and the merge is recorded on the dive's recordings rather than
    in its prose.

    Truncated to the same `NOTES_MAX_LENGTH` every notes field carries, because dives each within
    the limit are not together: without this the merged dive would be unreadable through its own
    read schema, which validates the length.
    """
    if not absorbed.strip():
        return survivor
    heading = f"Notes from dive {dive_number}, merged into this one:"
    joined = f"{survivor.rstrip()}\n\n{heading}\n{absorbed}" if survivor.strip() else f"{heading}\n{absorbed}"
    return joined[:NOTES_MAX_LENGTH]


def by_side_pressures(
    contributions: Sequence[Mapping[int, tuple[float | None, float | None]]],
) -> dict[int, tuple[float, float | None]]:
    """A folded tank's start pressure from the earliest record and its end from the latest, by the
    surviving cylinder's index.

    `contributions` is each record's dive's `(start, end)` for the surviving dive's cylinders it
    pairs with, in the records' start order. The records run one after the other, so an earlier
    one's end is the tank at a restart, not at the surface. Only a record with a start pressure
    takes part, the pressures going as a pair, and a tank fewer than two records give one is left
    as the fill leaves it; the latest end falls back to an earlier one's where it has none.
    """
    pressures: dict[int, tuple[float, float | None]] = {}
    for index in sorted({index for contribution in contributions for index in contribution}):
        readings = [
            reading
            for contribution in contributions
            if (reading := contribution.get(index)) is not None and reading[0] is not None
        ]
        if len(readings) < 2:
            continue
        start = readings[0][0]
        assert start is not None
        ends = [end for _, end in readings if end is not None]
        pressures[index] = (start, ends[-1] if ends else None)
    return pressures


# ---------------------------------------------------------------- persistence


async def merge_dives(db: AsyncSession, dives: Sequence[DiveReadInternal]) -> MergedDives:
    """Fold several of one diver's dives into one. Does **not** commit - the caller owns that, and
    rolls back on a refusal, since the cylinders are rewritten before the last check runs.

    Every dive must already have been resolved as the caller's own and held for its delete
    (`hold_row`); nothing here re-checks either, on `store_recording_file`'s terms.

    Raises `DiveNotMergeableError` when any dive was entered by hand - a dive with no recording has
    nothing this could fold, and Subsurface refuses the same pair in `likely_same` - or when the
    surviving dive's own average depth would end up deeper than the maximum the merged recordings
    actually reached.
    """
    ordered = merge_order(dives, ahead=await profile_offsets(db, dives))
    survivor, absorbed = ordered[0], ordered[1:]

    recordings = {dive.id: await _recordings(db, dive_id=dive.id) for dive in ordered}
    for dive in ordered:
        if not recordings[dive.id]:
            raise DiveNotMergeableError(
                f"Dive {dive.dive_number} was entered by hand and has no dive-computer recording, so there is "
                "nothing to merge. Merging folds a dive computer's records of one dive together."
            )

    # **Before anything else is written**, because the labels an absorbed dive's pressure channels
    # are stored under have to be rewritten as those channels move - and in a fold they are
    # rewritten *into* a surviving recording's own samples, where there would be no telling them
    # apart afterwards. A merge is an arrival: the absorbed dive goes, so a cylinder it pairs fills
    # the survivor's blanks rather than taking the values only it recorded with it.
    mappings, contributions = await _relabel_cylinders(db, survivor_id=survivor.id, absorbed=absorbed)

    targets = plan_recordings(
        survivor.id, recordings[survivor.id], [(dive.id, recordings[dive.id]) for dive in absorbed]
    )
    clock = _one_clock(ordered, recordings)
    folds = [await _plan_fold(db, target, clock=clock, mappings=mappings) for target in targets if target.records]
    primary_fold = next((fold for fold in folds if fold.recording_id == targets[0].recording.id), None)

    figures = dive_figures(
        await _deepest(db, recordings=[target.recording for target in targets], folds=folds),
        folded=None if primary_fold is None else primary_fold.profile,
    )
    _refuse_a_depth_the_dive_contradicts(survivor, figures)

    await _write_fold_pressures(
        db, survivor_id=survivor.id, folds=folds, primary=primary_fold, contributions=contributions
    )

    appended = [target for target in targets if target.dive_id != survivor.id]
    await _move_recordings(
        db, [(target.recording, mappings[target.dive_id]) for target in appended], dive_id=survivor.id
    )
    for fold in folds:
        await _write_fold(db, fold, dive_id=survivor.id)

    notes = survivor.notes
    properties = [prop.model_dump() for prop in survivor.custom_properties]
    for dive in absorbed:
        await _move_links(db, from_dive_id=dive.id, to_dive_id=survivor.id, dive_number=dive.dive_number)
        notes = merged_notes(notes, dive.notes, dive_number=dive.dive_number)
        # Joined as saved sites' are, so properties on any absorbed dive survive in dive order.
        properties = merge_custom_properties(properties, [prop.model_dump() for prop in dive.custom_properties])

    values: dict[str, object] = {"notes": notes, "custom_properties": properties}
    for column in ("submerged_time", "avg_depth", "max_depth"):
        if (value := getattr(figures, column)) is not None:
            values[column] = value
    await db.execute(update(Dive).where(Dive.id == survivor.id).values(**values))
    # From every file the dive now holds, in its order, as any other change to its files - and
    # without clearing, since no file came or went: a fix only a document gave the surviving
    # dive stays where the files give none.
    await derive_dive_fixes(db, dive_id=survivor.id, clear=False)

    # Each absorbed dive's uuid, and every uuid merged into it before, now names the surviving
    # dive, written in the transaction that deletes the absorbed row so no uuid is ever both a
    # dive's and a merged one. Its collided link rows, cylinders and conditions row go with it.
    absorbed_ids = [dive.id for dive in absorbed]
    await db.execute(update(DiveMergedUuid).where(DiveMergedUuid.dive_id.in_(absorbed_ids)).values(dive_id=survivor.id))
    await db.execute(insert(DiveMergedUuid).values([{"uuid": dive.uuid, "dive_id": survivor.id} for dive in absorbed]))
    await db.execute(delete(Dive).where(Dive.id.in_(absorbed_ids)))
    await settle_clocks(db, dive_id=survivor.id)

    return MergedDives(
        survivor_id=survivor.id, survivor_uuid=survivor.uuid, removed_uuids=tuple(dive.uuid for dive in absorbed)
    )


def _one_clock(
    ordered: Sequence[DiveReadInternal], recordings: Mapping[int, Sequence[MergeRecording]]
) -> dict[int, float]:
    """Every recording's start on one clock for the dives in hand, by recording id.

    A recording with no start stands at its dive's, so it still decides whether the clock is one
    of instants; it is never placed in a fold, which takes only records with a start.
    """
    placed = [
        (recording.id, recording.start_time, recording.utc_offset_minutes)
        if recording.start_time is not None
        else (recording.id, dive.start_time, dive.utc_offset_minutes)
        for dive in ordered
        for recording in recordings[dive.id]
    ]
    seconds = seconds_on_one_clock([(start, offset) for _, start, offset in placed])
    return {recording_id: position for (recording_id, _, _), position in zip(placed, seconds, strict=True)}


# A fold's readouts that belong to one end of the dive: the earliest record has its start, the
# latest its end.
START_READOUTS = ("cns_start", "otu_start")
END_READOUTS = ("cns_end", "otu_end")
# What an absorbed record's row only fills on the surviving one: everything else a second file
# of one recording fills through `fill_device_fields`, `fill_recording_settings` and
# `fill_readouts`.
_FILLED_COLUMNS = (
    *DEVICE_COLUMNS.values(),
    "mode",
    "salinity",
    *DECO_MODEL_COLUMNS.values(),
    *(column for column in READOUT_COLUMNS if column not in (*START_READOUTS, *END_READOUTS)),
)

# One cylinder's `(start_pressure, end_pressure)` as a dive recorded it, by the index of the
# surviving dive's cylinder it pairs with.
type _Contribution = dict[int, tuple[float | None, float | None]]


async def _relabel_cylinders(
    db: AsyncSession, *, survivor_id: int, absorbed: Sequence[DiveReadInternal]
) -> tuple[dict[int, dict[int, int]], dict[int, _Contribution]]:
    """Carry each absorbed dive's cylinders onto the surviving dive's list, in the order the dives
    are absorbed, and return each dive's label map and what it recorded of each cylinder.

    Each dive meets the list as the dives before it left it, so a deco bottle the second dive
    brought is the one the third dive's pairs with. The surviving dive's rows are only ever
    appended to, and `get_mixtures_for_dive` reads them in saved order, so a cylinder's index in
    the list names one tank from the first dive to the last - which is what the fold's by-side
    pressures are keyed on.
    """
    stored = await get_mixtures_for_dive(db=db, dive_id=survivor_id)
    contributions: dict[int, _Contribution] = {
        survivor_id: {index: (row.start_pressure, row.end_pressure) for index, row in enumerate(stored)}
    }
    mappings: dict[int, dict[int, int]] = {survivor_id: {}}
    for dive in absorbed:
        incoming = await get_mixtures_for_dive(db=db, dive_id=dive.id)
        mapping, cylinders = relabel_gas_numbers(incoming, stored, fill=True)
        pairs, _ = pair_cylinders(incoming, stored)
        contribution: _Contribution = {
            stored.index(pair.row): (pair.incoming.start_pressure, pair.incoming.end_pressure)
            for pair in pairs
            if pair_may_fill(pair, trust_position=False)
        }
        if cylinders is not None:
            await replace_mixtures_for_dive(
                db=db,
                dive_id=survivor_id,
                mixtures=cylinders,
                commit=False,
                gear_item_ids=await vessel_ids_for_dive(db, cylinders, dive_id=survivor_id),
            )
            # A cylinder appended for this dive carries the values this dive recorded of it.
            contribution |= {
                index: (cylinders[index].start_pressure, cylinders[index].end_pressure)
                for index in range(len(stored), len(cylinders))
            }
            stored = await get_mixtures_for_dive(db=db, dive_id=survivor_id)
        mappings[dive.id] = mapping
        contributions[dive.id] = contribution
    return mappings, contributions


@dataclass(frozen=True, slots=True)
class _Fold:
    """One computer's records, resolved onto one axis and ready to write."""

    # The recording that survives: the surviving dive's own, or one appended from an absorbed dive.
    recording_id: int
    # The records whose files move onto it and whose rows then go, in the order they arrived.
    absorbed_recording_ids: tuple[int, ...]
    # Every record's recording id, the surviving one's included, in arrival order and in start
    # order; and each record's dive, in start order.
    arrival_order: tuple[int, ...]
    start_order: tuple[int, ...]
    dives_in_start_order: tuple[int, ...]
    # The start the folded samples are elapsed from: the earliest record's, which is not always
    # the surviving recording's own.
    start_time: datetime
    utc_offset_minutes: int | None
    profile: NormalizedProfile | None


async def _plan_fold(
    db: AsyncSession, target: MergeTarget, *, clock: Mapping[int, float], mappings: Mapping[int, Mapping[int, int]]
) -> _Fold:
    """Put every record's samples on one axis, with each gap between them left as a gap.

    **Each record is offset by its own start less the earliest record's start, on one clock**, never
    by the dives' starts: a dive's `start_time` is the diver's logbook entry and a recording's is the
    device's own stamp, and using the former would slide a piece of the profile by whatever the
    diver typed. The records join in start order, so a diver who logged the pieces in any order
    still gets samples that run forwards, and the surviving recording's own start moves back where
    its record is not the earliest.

    Each record's cylinder labels are rewritten through its dive's map **before** the join,
    because afterwards its pressure channels are indistinguishable from the others'. The joined
    samples are capped once, here, rather than once per record joined.
    """
    records = [(target.dive_id, target.recording), *target.records]
    # Stable, so two records starting together keep the order they arrived in.
    in_start_order = sorted(records, key=lambda record: clock[record[1].id])
    origin = in_start_order[0][1]

    joined: NormalizedProfile | None = None
    for dive_id, recording in in_start_order:
        stored = await load_stored_profile(db, recording_id=recording.id)
        profile = None if stored is None else apply_gas_mapping(stored.profile, dict(mappings[dive_id]))
        if profile is not None:
            offset = round((clock[recording.id] - clock[origin.id]) * MILLISECONDS_PER_SECOND)
            profile = shift_profile(profile, offset)
        joined = join_profiles(joined, profile)

    assert origin.start_time is not None  # `plan_recordings` folds only records with a start
    return _Fold(
        recording_id=target.recording.id,
        absorbed_recording_ids=tuple(recording.id for _, recording in target.records),
        arrival_order=tuple(recording.id for _, recording in records),
        start_order=tuple(recording.id for _, recording in in_start_order),
        dives_in_start_order=tuple(dive_id for dive_id, _ in in_start_order),
        start_time=origin.start_time,
        utc_offset_minutes=origin.utc_offset_minutes,
        profile=attribute_and_cap(joined),
    )


async def _write_fold_pressures(
    db: AsyncSession,
    *,
    survivor_id: int,
    folds: Sequence[_Fold],
    primary: _Fold | None,
    contributions: Mapping[int, _Contribution],
) -> None:
    """Give each folded tank its start pressure from the earliest record and its end from the
    latest (`by_side_pressures`), over what the cylinders' fill left.

    Where the folds of two computers both give one cylinder its pressures, the primary recording's
    fold's stand, as the dive's figures follow it: it is applied last.
    """
    stored = await get_mixtures_for_dive(db=db, dive_id=survivor_id)
    pressures: dict[int, tuple[float, float | None]] = {}
    for fold in sorted(folds, key=lambda fold: fold is primary):
        dives = list(dict.fromkeys(fold.dives_in_start_order))
        pressures |= by_side_pressures([contributions[dive_id] for dive_id in dives])

    changes = {
        index: {"start_pressure": start, "end_pressure": end}
        for index, (start, end) in pressures.items()
        if index < len(stored)
        and (stored[index].start_pressure, stored[index].end_pressure) != (start, end)
        and fill_is_storable(stored[index], {"start_pressure": start, "end_pressure": end})
    }
    if not changes:
        return
    cylinders = [as_create(row).model_copy(update=changes.get(index, {})) for index, row in enumerate(stored)]
    await replace_mixtures_for_dive(
        db=db,
        dive_id=survivor_id,
        mixtures=cylinders,
        commit=False,
        gear_item_ids=await vessel_ids_for_dive(db, cylinders, dive_id=survivor_id),
    )


async def _write_fold(db: AsyncSession, fold: _Fold, *, dive_id: int) -> None:
    """Land a folded recording: its files, its samples, its start and its gate figures.

    **The absorbed records' files move rather than going with their rows**, which is the point of
    keeping them: nothing on this instance can re-derive folded samples, so the files each record
    held are the only evidence left of what the computer wrote, and they stay downloadable. The
    rows themselves are then deleted directly rather than through `delete_recording` - that one
    reads the storage keys first and unlinks the blobs after the commit, which is exactly the wrong
    thing for bytes that just moved. Their profiles go with them, by the foreign key's cascade.

    **The surviving recording's own `duration` and `max_depth` are recomputed from the folded
    profile.** They are the columns the match gates compare, and after a fold the recording
    describes every record; leaving them at one record's figures would have every later gate
    comparing an incoming file against part of a dive. The column is seconds, so the span is
    divided into it.

    **The absorbed records' device, settings and surface pressure fill the surviving one's
    blanks**, in the order they arrived, on the rule every second record of one recording follows:
    fill, never overwrite. The gradient factors fill per column and still land whole, since each
    row stores the pair whole or not at all. **The CNS and OTU readouts are taken by side
    instead**: the records run one after the other, so the dive starts on the earliest record's
    and ends on the latest's that has one.
    """
    columns = (*_FILLED_COLUMNS, *START_READOUTS, *END_READOUTS)
    rows = {
        row.id: row
        for row in await db.execute(
            select(DiveRecording.id, *(getattr(DiveRecording, column) for column in columns)).where(
                DiveRecording.id.in_(fold.arrival_order)
            )
        )
    }
    values: dict[str, object] = {}
    for column in _FILLED_COLUMNS:
        values[column] = _first(getattr(rows[recording_id], column) for recording_id in fold.arrival_order)
    for column in START_READOUTS:
        values[column] = _first(getattr(rows[recording_id], column) for recording_id in fold.start_order)
    for column in END_READOUTS:
        values[column] = _first(getattr(rows[recording_id], column) for recording_id in reversed(fold.start_order))

    await db.execute(
        update(DiveFile)
        .where(DiveFile.recording_id.in_(fold.absorbed_recording_ids))
        .values(recording_id=fold.recording_id, dive_id=dive_id)
    )
    await db.execute(delete(DiveRecording).where(DiveRecording.id.in_(fold.absorbed_recording_ids)))

    if fold.profile is None:
        # No record held a sample, so there is nothing folded to protect and the recording's
        # profile is once again whatever its files yield - which is what the backfill will work
        # out. Any stored row goes, rather than being left describing one of the records.
        await delete_profile_for_recording(db, recording_id=fold.recording_id, commit=False)
    else:
        await store_profile(
            db,
            recording_id=fold.recording_id,
            dive_id=dive_id,
            profile=fold.profile,
            source_sha256=profile_payload_digest(fold.profile),
            parser_key=MERGE_PARSER_KEY,
            reader_version=None,
            commit=False,
        )

    depths = fold.profile.depth.v if fold.profile is not None and fold.profile.depth else []
    await db.execute(
        update(DiveRecording)
        .where(DiveRecording.id == fold.recording_id)
        .values(
            **values,
            start_time=fold.start_time,
            utc_offset_minutes=fold.utc_offset_minutes,
            duration=None if fold.profile is None else round(fold.profile.duration / MILLISECONDS_PER_SECOND),
            max_depth=max(depths) / DEPTH_SCALE if depths else None,
        )
    )


def _first(values: Iterable[object]) -> object:
    """The first of `values` that is not `None`."""
    return next((value for value in values if value is not None), None)


async def _move_recordings(
    db: AsyncSession, recordings: Sequence[tuple[MergeRecording, Mapping[int, int]]], *, dive_id: int
) -> None:
    """Re-point whole recordings at the surviving dive, appended after its last.

    Their samples are untouched and unshifted: a recording's `times` are elapsed from its own
    start, which moves with it, so the only thing that changes is which dive the row belongs
    to. What *does* change is the labelling - another computer numbers its tanks its own way,
    and those numbers now have to mean the surviving dive's cylinders, through the map of the
    dive each recording came from.

    `dive_id` is denormalized onto `dive_file` and `dive_profile` as a read key, so both
    follow. Nothing here touches `user_id`: a merge is within one account by construction.
    """
    ordinal = await next_ordinal(db, dive_id=dive_id)
    for position, (recording, mapping) in enumerate(recordings):
        await db.execute(
            update(DiveRecording)
            .where(DiveRecording.id == recording.id)
            .values(dive_id=dive_id, ordinal=ordinal + position)
        )
        await db.execute(update(DiveFile).where(DiveFile.recording_id == recording.id).values(dive_id=dive_id))
        await db.execute(update(DiveProfile).where(DiveProfile.recording_id == recording.id).values(dive_id=dive_id))
        if mapping:
            stored = await load_stored_profile(db, recording_id=recording.id)
            if stored is not None:
                remapped = apply_gas_mapping(stored.profile, dict(mapping))
                if remapped is not None:
                    await replace_profile_samples(db, recording_id=recording.id, profile=remapped)


async def _move_links(db: AsyncSession, *, from_dive_id: int, to_dive_id: int, dive_number: int) -> None:
    """Carry an absorbed dive's sites, gear, sightings, people and tags across, skipping what is
    already there - a person on both dives keeps the surviving dive's role, and a species on
    both keeps the surviving dive's sighting, which `_fold_sightings` completes first.

    One statement per table, because each carries a `(dive_id, x_id)` uniqueness constraint
    and both dives may name the same site or the same wing: the rows that would collide are
    left where they are and go down with the dive, and the rest are re-pointed and appended
    after the surviving dive's own. Deleting the collisions instead would buy nothing - the
    dive they belong to is about to be deleted.

    `position` is rewritten rather than kept, so the surviving dive's own list stays first and
    the incoming one follows in its own order.
    """
    await _fold_sightings(db, from_dive_id=from_dive_id, to_dive_id=to_dive_id, dive_number=dive_number)
    for model, reference in _LINKED_COLLECTIONS:
        highest = (
            await db.execute(select(func.max(model.position)).where(model.dive_id == to_dive_id))
        ).scalar_one_or_none()
        next_position = 0 if highest is None else int(highest) + 1
        moving = (
            (
                await db.execute(
                    select(model.id)
                    .where(
                        model.dive_id == from_dive_id,
                        reference.not_in(select(reference).where(model.dive_id == to_dive_id)),
                    )
                    .order_by(model.position, model.id)
                )
            )
            .scalars()
            .all()
        )
        for offset, row_id in enumerate(moving):
            await db.execute(
                update(model).where(model.id == row_id).values(dive_id=to_dive_id, position=next_position + offset)
            )


async def _fold_sightings(db: AsyncSession, *, from_dive_id: int, to_dive_id: int, dive_number: int) -> None:
    """Complete each sighting the surviving dive and an absorbed one both record from the
    absorbed dive's, before it is left behind.

    Records of one dive counted the same animals, so the surviving dive's quantity stands
    rather than the counts being summed - its count or its band, whichever it carries - and only a
    sighting carrying neither takes the absorbed one's, as an absorbed record's readouts fill the
    surviving one's blanks. The absorbed one's note joins under its dive's number, as the dives' own
    notes do (`merged_notes`).
    """
    absorbed = aliased(DiveSpecies)
    rows = await db.execute(
        select(
            DiveSpecies.id,
            DiveSpecies.count,
            DiveSpecies.abundance,
            DiveSpecies.notes,
            absorbed.count,
            absorbed.abundance,
            absorbed.notes,
        )
        .join(absorbed, (absorbed.species_id == DiveSpecies.species_id) & (absorbed.dive_id == from_dive_id))
        .where(DiveSpecies.dive_id == to_dive_id)
    )
    for row_id, count, abundance, notes, absorbed_count, absorbed_abundance, absorbed_notes in rows.all():
        # A row carries at most one of the two (`ck_dive_species_count_or_abundance`), so the
        # pair is taken whole from whichever dive answers.
        if count is None and abundance is None:
            folded_count, folded_abundance = absorbed_count, absorbed_abundance
        else:
            folded_count, folded_abundance = count, abundance
        folded_notes = merged_notes(notes, absorbed_notes, dive_number=dive_number)
        if (folded_count, folded_abundance, folded_notes) != (count, abundance, notes):
            await db.execute(
                update(DiveSpecies)
                .where(DiveSpecies.id == row_id)
                .values(count=folded_count, abundance=folded_abundance, notes=folded_notes)
            )


# The collections a dive links rather than owns, each with the column that says which
# row it points at - the half of its `(dive_id, x_id)` uniqueness constraint that decides
# whether the surviving dive already has this one.
_LINKED_COLLECTIONS = (
    (DiveDiveSite, DiveDiveSite.dive_site_id),
    (DiveGearItem, DiveGearItem.gear_item_id),
    (DiveSpecies, DiveSpecies.species_id),
    (DivePerson, DivePerson.person_id),
    (DiveTag, DiveTag.tag_id),
)


def _refuse_a_depth_the_dive_contradicts(dive: DiveReadInternal, figures: DiveFigures) -> None:
    """Stop before writing a maximum shallower than the average depth the dive keeps.

    `ck_dive_avg_depth_within_max` would otherwise refuse the write from inside the
    transaction, and an `IntegrityError` there is a 500 rather than anything a diver can act
    on. An average the merge derives is a mean of the very samples the maximum is read from,
    so only one the dive keeps can disagree - one typed deeper than any recording ever
    went - and the number to change is that one, which is the diver's, on a form they can
    reach, and not this route's to silently drop.
    """
    if figures.max_depth is None or figures.avg_depth is not None:
        return
    if dive.avg_depth is None or dive.avg_depth <= figures.max_depth:
        return
    raise DiveNotMergeableError(
        f"Dive {dive.dive_number} records an average depth of {dive.avg_depth} m, which is deeper than the "
        f"{figures.max_depth} m the merged recordings reached. Correct the average depth first, then merge."
    )


async def _recordings(db: AsyncSession, *, dive_id: int) -> list[MergeRecording]:
    """One dive's recordings in ordinal order, with what the gates compare devices on.

    Explicit columns rather than entities, on this layer's standing discipline: what a
    decision reads should be visible in the statement that reads it.
    """
    stmt = (
        select(
            DiveRecording.id,
            DiveRecording.ordinal,
            DiveRecording.start_time,
            DiveRecording.utc_offset_minutes,
            DiveRecording.device_brand,
            DiveRecording.device_model,
            DiveRecording.device_serial,
            DiveRecording.device_dive_number,
        )
        .where(DiveRecording.dive_id == dive_id)
        .order_by(DiveRecording.ordinal)
    )
    return [
        MergeRecording(
            id=row.id,
            ordinal=row.ordinal,
            start_time=row.start_time,
            utc_offset_minutes=row.utc_offset_minutes,
            device=DeviceIdentity(
                brand=row.device_brand,
                model=row.device_model,
                serial=row.device_serial,
                dive_number=row.device_dive_number,
            ),
        )
        for row in await db.execute(stmt)
    ]


async def _deepest(
    db: AsyncSession, *, recordings: Sequence[MergeRecording], folds: Sequence[_Fold]
) -> list[int | None]:
    """Each of these recordings' deepest sample in centimetres, for `dive_figures`.

    A folded recording is about to stop describing what it describes now: its depth is taken
    from the folded profile in hand rather than from the row, because the row has not been
    written yet and the figures are checked before anything is.
    """
    stmt = select(DiveProfile.recording_id, DiveProfile.max_depth_cm).where(
        DiveProfile.recording_id.in_({recording.id for recording in recordings})
    )
    stored = {row.recording_id: row.max_depth_cm for row in await db.execute(stmt)}
    folded = {fold.recording_id: fold.profile for fold in folds}

    deepest: list[int | None] = []
    for recording in recordings:
        if recording.id in folded:
            profile = folded[recording.id]
            depths = profile.depth.v if profile is not None and profile.depth else []
            deepest.append(max(depths) if depths else None)
        else:
            deepest.append(stored.get(recording.id))
    return deepest
