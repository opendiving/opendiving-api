"""Recordings: what one device recorded of one dive, and how two of them are matched.

The **only** module that decides whether two records are the same recording, the same
dive, or neither. Two halves, on the `dive_files.py` idiom: the top one is pure and DB-free
(`same_device`, `devices_differ`, `delta_seconds`, the three gates, the profile rule,
`holds_listed_start`), so the decisions worth testing are testable without a database; the bottom
one persists.

**The profile rule sets the clocks aside** (`same_dive_by_profile`): two computers' depth lines of
one dive are one line wherever their clocks put them, which is what joins a computer switched to
winter time and one that was not. `recording_clocks.py` asks it of stored rows.

**Why any of this exists.** At most one export and one profile per dive would not survive
three ordinary things a diver does: wearing two computers, exporting one computer
twice (the same Suunto Ocean writes a JSON and a FIT of one dive, and neither carries what
the other does), and surfacing mid-dive so a computer logs two records. A recording is the
row between the dive and its files that makes all three representable.

**Every match is within one account.** Candidates come from `dive_recording` by
`(user_id, start_time)` and nothing here ever looks at another diver's rows.
"""

import logging
import uuid as uuid_pkg
from bisect import bisect_right
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from divejson import IN_WATER_DEPTH
from pydantic import ValidationError
from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Subquery
from uuid6 import uuid7

from ..core.utils.datetime_offset import combine_start_time
from ..models.dive import Dive
from ..models.dive_file import DiveFile
from ..models.dive_profile import DiveProfile
from ..models.dive_recording import DiveRecording
from ..schemas.dive import (
    DiveFileInfo,
    DiveMode,
    RecordingDecoModel,
    RecordingDevice,
    RecordingRead,
    RecordingReadouts,
    Salinity,
)
from ..schemas.dive_profile import DEPTH_SCALE, MILLISECONDS_PER_SECOND, DepthOutline
from ..schemas.parsed_dive import ParsedDecoModel, ParsedDevice
from . import blob_store
from .dive_profiles import MERGE_PARSER_KEY, ProfileSeries, dive_end_time, get_profile_infos_for_recordings

logger = logging.getLogger(__name__)

# The six device columns, in one place: the read schema, the fill rule and the row writes
# all walk this rather than repeating the list, so a seventh member added to `ParsedDevice`
# is added here and nowhere else. Keyed member name -> column name, because the two differ
# by a prefix and the prefix is what keeps `dive_recording` readable in `psql`.
DEVICE_COLUMNS: dict[str, str] = {
    "brand": "device_brand",
    "model": "device_model",
    "serial": "device_serial",
    "firmware": "device_firmware",
    "name": "device_name",
    "dive_number": "device_dive_number",
}

# The deco model's five members, the same way: keyed member name -> column name. Its own
# table rather than an extension of `DEVICE_COLUMNS`, because a device and a model are two
# objects on the wire and two objects on the way in - the read schema builds one of each,
# `same_device` compares only the first, and folding them would make a gradient factor read
# as evidence of which computer this was.
#
# The read shape, the fill rule and the row writes all walk this, so a sixth member of the
# model is added here and nowhere else.
DECO_MODEL_COLUMNS: dict[str, str] = {
    "algorithm": "deco_algorithm",
    "name": "deco_name",
    "gf_low": "deco_gf_low",
    "gf_high": "deco_gf_high",
    "conservatism": "deco_conservatism",
}

# The recording's readout columns, which are `RecordingReadouts`' members by name - read off
# the schema so the read shape and every write of these columns name the same set.
READOUT_COLUMNS: tuple[str, ...] = tuple(RecordingReadouts.model_fields)

# |Δ start| admitting a second *file of the same recording*, in seconds. Two, because the
# same computer's two exports of one dive disagree by rounding and nothing else: the corpus's
# Ocean writes `15:17:38.67` in its JSON and `15:17:38` in its FIT.
SAME_RECORDING_START_TOLERANCE = 2.0
# And the same tolerance on the sampled span, for the same reason - two readings of one
# sample stream, not two dives. In the profile axis's milliseconds, which the span is.
SAME_RECORDING_SPAN_TOLERANCE = 2000

# The strict gate's numbers are Subsurface's `likely_same` (`core/dive.cpp`), adopted as
# they are rather than re-derived: a floor of a minute on the start delta, widening to half
# the longer dive so that two computers whose clocks drifted across a long dive still pair;
# depths within a tenth or a metre; durations within five minutes.
STRICT_START_FLOOR = 60.0
STRICT_DEPTH_FRACTION = 0.1
STRICT_DEPTH_ABSOLUTE = 1.0
STRICT_DURATION_TOLERANCE = 300.0

# How far either side of an incoming start the candidate query reaches: twelve hours of
# fuzz, wider than any gate above can admit, plus the fourteen an offset can move a wall
# clock from its instant. Wide on purpose - the query is an index scan on
# `(user_id, start_time)` and the gates do the real work in Python, so the cost of being
# generous here is a few rows and the cost of being tight is a match that silently never
# fires for a diver whose computer is set to the wrong side of the date line.
CANDIDATE_WINDOW = timedelta(hours=26)


class RecordingNotFoundError(Exception):
    """No recording of this dive under that uuid."""


@dataclass(frozen=True, slots=True)
class DeviceIdentity:
    """A device as some file named it, for comparison only.

    Built from a `ParsedDevice` (the attach path), from a `dive_recording` row (the stored
    side) or from an imported document's device. `firmware` and `name` are deliberately
    absent: neither distinguishes two computers - firmware changes on one machine and a
    name is whatever its owner typed - so carrying them here would invite a comparison that
    reads as evidence and is not.
    """

    brand: str | None = None
    model: str | None = None
    serial: str | None = None
    dive_number: int | None = None

    @property
    def is_empty(self) -> bool:
        """Whether this describes nothing - which is what an older document's recording has.

        Not the same as "no serial": a device carrying only a brand is a real, weak claim
        and the gates treat it as one. This is the case where the *file* said nothing at
        all, and the same-recording gate falls back to start and span for it.
        """
        return self.brand is None and self.model is None and self.serial is None


def _folded(value: str | None) -> str | None:
    """Trimmed and case-folded, or `None`.

    Every device string is compared this way and stored as read. A FIT's
    `file_id.manufacturer` decodes to the profile's lowercase `suunto` while the same
    computer's app JSON writes the literal `Suunto`, so a case-sensitive comparison would
    read one machine's two exports as two machines - which is the exact defect a recording
    exists to prevent.
    """
    if value is None:
        return None
    return value.strip().casefold() or None


def folded_serial(serial: str | None) -> str | None:
    """A serial as the gates compare it, and so the one computer it names."""
    return _folded(serial)


def device_of(source: ParsedDevice | None) -> DeviceIdentity:
    """A parse's device as an identity. An absent device is an empty identity, not `None`,
    so every caller compares the same shape."""
    if source is None:
        return DeviceIdentity()
    return DeviceIdentity(brand=source.brand, model=source.model, serial=source.serial, dive_number=source.dive_number)


def same_device(left: DeviceIdentity, right: DeviceIdentity) -> bool:
    """Whether these two files describe the same computer.

    **One rule underlies this and `devices_differ` below: a member absent on either side
    never makes two devices differ.** Only a member *both* sides carry, whose values
    disagree, does. That is not leniency - it is what the formats force. The `.ssrf` reader
    reports no brand at all and UDDF's `<manufacturer>` is optional, so without it an
    `.ssrf` `{model: "Suunto Ocean"}` and that same computer's FIT
    `{brand: "suunto", model: "Suunto Ocean"}` would be neither the same nor different, and
    "a different device" is the strict gate's entry condition - so the gate would either
    never fire or mint a second recording for one computer.

    Two devices are the same when both carry a serial and the serials are equal, or when at
    most one carries a serial and the models are equal or either is unknown. The brands
    must not disagree in either branch, which an absent brand never does.

    So the corpus's Suunto JSON (serial `253810000400`, brand `Suunto`, no model) and its
    FIT (no serial, brand `suunto`, model `Suunto Ocean`) are the same device: one serial in
    play, brands equal folded, one model unknown.
    """
    if _disagree(left.brand, right.brand):
        return False

    left_serial, right_serial = _folded(left.serial), _folded(right.serial)
    if left_serial is not None and right_serial is not None:
        return left_serial == right_serial
    return not _disagree(left.model, right.model)


def devices_differ(left: DeviceIdentity, right: DeviceIdentity) -> bool:
    """Whether these two files describe *different* computers - the strict gate's entry.

    Not `not same_device(...)`. The two are deliberately not complements: a pair may be
    neither, which is what two devices with nothing comparable between them are, and
    reading "not the same" as "different" would let the strict gate fire on a pair it knows
    nothing about.

    Different means both carry serials that differ, both carry brands that differ, or -
    **with at most one serial in play** - both carry models that differ. That last
    qualifier is load-bearing rather than defensive: without it, equal serials with
    differing model strings would satisfy *same* and *different* at once, and a real pair
    produces exactly that (a Shearwater UDDF's `<model>Perdix 3</model>` beside the same
    computer's `.ssrf` `@model='Shearwater Perdix 3'`, both serial `D9772626`). A serial
    both sides carry settles the question either way.
    """
    if _disagree(left.brand, right.brand):
        return True

    left_serial, right_serial = _folded(left.serial), _folded(right.serial)
    if left_serial is not None and right_serial is not None:
        return left_serial != right_serial
    return _disagree(left.model, right.model)


def _disagree(left: str | None, right: str | None) -> bool:
    """Whether both sides carry this member and the two values are not equal."""
    folded_left, folded_right = _folded(left), _folded(right)
    return folded_left is not None and folded_right is not None and folded_left != folded_right


def wall_clock(start_time: datetime, utc_offset_minutes: int | None) -> datetime:
    """The clock face the diver would have read, from the stored column pair.

    An offset-less recording already holds its wall clock in `start_time`, labelled UTC
    because a `timestamptz` has nowhere else to put it (see `core/utils/datetime_offset.py`),
    so that column *is* the answer. One that carries an offset holds a real instant, and the
    wall clock is that instant shifted by it.
    """
    if utc_offset_minutes is None:
        return start_time
    return start_time + timedelta(minutes=utc_offset_minutes)


def delta_seconds(
    left_start: datetime,
    left_offset: int | None,
    right_start: datetime,
    right_offset: int | None,
) -> float:
    """|Δ| between two recordings' starts - `signed_delta_seconds`, unsigned."""
    return abs(signed_delta_seconds(left_start, left_offset, right_start, right_offset))


def signed_delta_seconds(
    left_start: datetime,
    left_offset: int | None,
    right_start: datetime,
    right_offset: int | None,
) -> float:
    """The left start minus the right, measured on whichever clock both can speak.

    **Between instants when both sides carry an offset, and between wall clocks when either
    does not.** This is the single most consequential line in the module and it is not a
    fallback: Shearwater Cloud Desktop writes a local wall clock with a `Z` suffix, so a
    Perdix recording converted from its UDDF carries no offset at all and its `start_time`
    holds `15:18:10` labelled UTC - while the Suunto that was on the same diver's other
    wrist stamps `15:17:38+03:00`, an instant of `12:17:38Z`. Comparing the two columns
    naively gives 11 055 seconds and no gate ever fires. The one thing a device without an
    offset and a device with one share is the clock face their divers set, so that is what
    is compared whenever an offset is missing.

    The rejected alternative is converting a wall clock to an instant using the account's or
    the dive's offset. That fabricates the offset DiveJSON §5.2 forbids inventing, and
    writes it into a comparison where it would be invisible.
    """
    if left_offset is not None and right_offset is not None:
        return (left_start - right_start).total_seconds()
    return (wall_clock(left_start, left_offset) - wall_clock(right_start, right_offset)).total_seconds()


def seconds_on_one_clock(starts: Sequence[tuple[datetime, int | None]]) -> list[float]:
    """Each start's place on one clock shared by all of them, in seconds from the earliest.

    `signed_delta_seconds`' rule taken over every start at once rather than over a pair:
    instants where every start records an offset, wall clocks where any does not. Pairwise,
    three starts of which one has no offset could be ordered three ways round, an instant
    difference between two of them disagreeing with the wall-clock difference each has with
    the third; on one clock every start has one place.
    """
    if not starts:
        return []
    instants = all(offset is not None for _, offset in starts)
    clock = [start if instants else wall_clock(start, offset) for start, offset in starts]
    origin = min(clock)
    return [(moment - origin).total_seconds() for moment in clock]


@dataclass(frozen=True, slots=True)
class RecordingFacts:
    """One side of a match: what it was recorded by, when, and the two figures the strict
    gate compares.

    `duration` and `max_depth` are **the recording's own**, never the dive's: its samples'
    span and deepest reading, on every path (`recording_shape.gate_figures`). `duration` is
    whole seconds. `sampled_span` is the same span in the axis's milliseconds, which the
    same-recording gate compares at a two-second tolerance the strict gate has no use for.

    `start_time` is `None` only on a stored side: a recording whose source stated no start,
    which on a date-only dive is every recording that did not state its own.

    `merged` is a stored side's too: its profile is the merge action's (`MERGE_PARSER_KEY`),
    which `is_same_recording` holds to its span clause.

    `clock_ahead` is a stored side's as well: how far its computer's clock read ahead of its dive's
    time (`recording_clocks.settle_clocks`), which only placing it in time reads. Every gate
    compares the start the computer wrote.
    """

    device: DeviceIdentity
    start_time: datetime | None
    utc_offset_minutes: int | None = None
    duration: int | None = None
    max_depth: float | None = None
    sampled_span: int | None = None
    merged: bool = False
    clock_ahead: int = 0


@dataclass(frozen=True, slots=True)
class RecordingCandidate:
    """A stored recording the gates may match against, plus what a form needs to name it."""

    id: int
    uuid: uuid_pkg.UUID
    dive_id: int
    dive_uuid: uuid_pkg.UUID
    dive_number: int
    ordinal: int
    facts: RecordingFacts


def is_same_recording(incoming: RecordingFacts, stored: RecordingFacts) -> bool:
    """Whether these are two files of one record - the second-file case.

    The same device, starts within two seconds, device counters equal where both carry one,
    and sampled spans within two seconds where both have samples - **unless both carry one
    serial**, which with the starts within two seconds settles the pair whatever the spans.
    The corpus's JSON and FIT of one Ocean dive pass on every clause (0.67 s apart, 3 473 s
    each, one serial between them); the two halves of the interrupted Perdix dive fail on the
    start (223 s) before the span is reached, neither carrying a counter - Shearwater Cloud
    writes the diver's `<divenumber>`, not the computer's `<internaldivenumber>`.

    **A shared serial yields to the span on a recording the merge action produced**
    (`stored.merged`). It spans every piece of a dive under the first piece's start, so a file
    of the first piece alone shares its serial and start and would fill it from part of a
    dive. Only the profile's parser key marks one here; a merged recording whose
    key a re-derivation replaced is recognised by its files' starts, which the database
    cannot answer and `dive_files.is_same_stored_recording` reads (`holds_another_start`).

    **A stored recording that names no device at all is matched on start and span alone.**
    That is not a weakening: it is the row a logbook import created before this table
    existed, or from a document whose source recorded nothing about the computer, and
    refusing to fill it would leave a diver unable to attach the very file that would say
    what recorded it. The residual risk is two computers of unknown model started within two
    seconds *and* recording spans within two seconds of each other, which the second clause
    makes remote and which the attach form's own choice makes harmless.

    **A stored recording with no start is matched on device and span alone**, the start clause
    skipped rather than failed. That is the recording a date-only dive's import leaves when
    its document states no start for it, and refusing it would turn that dive and the file
    that later records it into two recordings of one computer; `fill_start` then gives it the
    file's start.
    """
    if not stored.device.is_empty and not same_device(incoming.device, stored.device):
        return False
    if (
        incoming.device.dive_number is not None
        and stored.device.dive_number is not None
        and incoming.device.dive_number != stored.device.dive_number
    ):
        return False
    if stored.start_time is not None:
        delta = start_delta(incoming, stored)
        if delta is None or delta > SAME_RECORDING_START_TOLERANCE:
            return False
    if spans_apart(incoming, stored):
        return stored.start_time is not None and not stored.merged and shares_serial(incoming, stored)
    return True


def spans_apart(incoming: RecordingFacts, stored: RecordingFacts) -> bool:
    """Whether both sides have samples and their sampled spans differ by more than two seconds."""
    return (
        incoming.sampled_span is not None
        and stored.sampled_span is not None
        and abs(incoming.sampled_span - stored.sampled_span) > SAME_RECORDING_SPAN_TOLERANCE
    )


def shares_serial(incoming: RecordingFacts, stored: RecordingFacts) -> bool:
    """Whether both sides carry a serial and the two are one, folded as every device string is.

    What lets two exports of one dive that trimmed it differently be one recording: the
    Perdix goes on logging at the surface, and its log runs to 4 010 s where Shearwater
    Cloud's UDDF of the same dive stops at 3 730 s.
    """
    serial = _folded(incoming.device.serial)
    return serial is not None and serial == _folded(stored.device.serial)


def holds_another_start(stored: RecordingFacts, file_starts: Sequence[tuple[datetime, int | None]]) -> bool:
    """Whether a recording's kept files state a start beyond the gate's tolerance of its own.

    No recording this gate built can: it admits a file only within that tolerance of the
    stored start. A merge's can, holding every piece's files under the first piece's start -
    which is how one is recognised once a re-derivation has replaced its `merge` profile.
    """
    if stored.start_time is None:
        return False
    return any(
        delta_seconds(start, offset, stored.start_time, stored.utc_offset_minutes) > SAME_RECORDING_START_TOLERANCE
        for start, offset in file_starts
    )


def holds_listed_start(stored: RecordingFacts, start: datetime, offset: int | None) -> bool:
    """Whether a stored recording of a computer holds a start that computer lists for a dive.

    Within the same-recording tolerance of the recording's own start, on the gates' clock;
    or, on a merge's recording, anywhere from its start through the end of its samples, which
    is where each later record it absorbed began. The device is the caller's to have compared.

    Asked by the dive-computer list and by logbook import alike (`dive_files.merge_holding`),
    so a record the list holds is one an import adds no dive for. No gate asks the span clause:
    a file of a merged span's later piece would fill the merge from part of a dive, and a record
    the merge holds belongs to it instead.
    """
    if stored.start_time is None:
        return False
    delta = signed_delta_seconds(start, offset, stored.start_time, stored.utc_offset_minutes)
    if abs(delta) <= SAME_RECORDING_START_TOLERANCE:
        return True
    return (
        stored.merged
        and stored.sampled_span is not None
        and 0 <= delta <= stored.sampled_span / MILLISECONDS_PER_SECOND
    )


def is_same_dive_strict(incoming: RecordingFacts, stored: RecordingFacts) -> bool:
    """Whether these are two devices' records of one dive - the gate import attaches on.

    Subsurface's `likely_same`, with its own numbers: a different device (or the same one
    reporting a different counter, which is one computer's two dives), starts within
    `max(60 s, half the longer duration)`, maximum depths within 10 % or 1 m, and durations
    within five minutes.

    **The absent rule here is Subsurface's, not this module's, and it differs from
    `same_device`'s.** A figure *neither* side carries does not stop a match; a figure one
    side carries alone does - because a recording claiming 45 m against one claiming nothing
    is not evidence of agreement. `likely_same` additionally refuses a pair when either
    duration is zero, which is kept: a zero-length record is a device that logged nothing,
    and nothing is not a match.
    """
    if not devices_differ(incoming.device, stored.device):
        same_counter = incoming.device.dive_number == stored.device.dive_number
        both_counted = incoming.device.dive_number is not None and stored.device.dive_number is not None
        if not (both_counted and not same_counter):
            # The same device with the same counter (or with none) is one computer's record
            # of one dive. Two of those are the *merge* action's case - a dive interrupted
            # mid-water - and never a second recording of one dive.
            return False

    if not _within(incoming.duration, stored.duration, STRICT_DURATION_TOLERANCE):
        return False
    if incoming.duration == 0 or stored.duration == 0:
        return False
    if not _within_depth(incoming.max_depth, stored.max_depth):
        return False

    delta = start_delta(incoming, stored)
    return delta is not None and delta <= same_dive_window(incoming.duration, stored.duration)


def is_same_dive_loose(incoming: RecordingFacts, stored: RecordingFacts) -> bool:
    """The start window alone - the candidates a form offers, where the diver decides.

    Deliberately the strict gate's *start* clause with nothing else attached. A form is
    asking "did you mean one of these?", and a depth or duration clause there would silently
    withhold the dive a diver is looking straight at because their second computer surfaced
    early.
    """
    delta = start_delta(incoming, stored)
    return delta is not None and delta <= same_dive_window(incoming.duration, stored.duration)


def same_dive_window(left_duration: int | None, right_duration: int | None) -> float:
    """How far apart, in seconds, two recordings' starts may lie and still be one dive's.

    A minute, widening to half the longer recording; an unknown duration counts as none.
    """
    return max(STRICT_START_FLOOR, max(left_duration or 0, right_duration or 0) / 2)


# ---------------------------------------------------------------- one dive by its profile

# What either of two computers' records of one dive may hold that the other does not, in seconds:
# one that woke late or logged on at the surface. The two spans differ by no more, either.
PROFILE_MARGIN = 600
# The share of the time either computer is in the water over which the two depth lines must agree
# within the strict gate's depth tolerance. Short of all of it, so a sensor's spike or a sample
# interval laid over a fast descent does not part one dive in two.
PROFILE_AGREEMENT = 0.95
# Seconds between the points two lines are compared at, while the shift that lays one over the
# other is sought; that shift is then refined to the second.
PROFILE_STEP = 10
# A line whose middle half in the water stays within this, in centimetres, has nothing in it to
# match: two pool sessions are the same flat line whatever their dates.
FEATURELESS_RANGE_CM = 100
# Half the smallest step a time zone or summer time moves a clock by, in seconds: a clock the
# profiles put less than this from another is drawn as it reads, and one further is corrected.
CLOCK_CORRECTION_FLOOR = 450
# The outline's resolution is coarser than the samples', so the outline is asked loosely and
# only to save reading samples: a deepest reading per slice sits deeper than the line through it.
_OUTLINE_TOLERANCE_FACTOR = 2
_OUTLINE_AGREEMENT = 0.8
_IN_WATER_CM = float(IN_WATER_DEPTH) * DEPTH_SCALE
# The largest `dive_recording.clock_ahead` holds.
_CLOCK_AHEAD_LIMIT = 2**31 - 1


def depth_tolerance_cm(left_max: float, right_max: float) -> float:
    """The strict gate's depth tolerance for two recordings' deepest readings, in centimetres."""
    return max(STRICT_DEPTH_ABSOLUTE, max(left_max, right_max) * STRICT_DEPTH_FRACTION) * DEPTH_SCALE


def is_featureless(depth: ProfileSeries) -> bool:
    """Whether a depth line stays within a metre over the middle half of its time in the water.

    The time in the water runs from the first reading deeper than `IN_WATER_DEPTH` to where the
    dive ends (`dive_end_time`). A line never in the water is featureless too.
    """
    entered = next((at for at, value in zip(depth.t, depth.v, strict=True) if value > _IN_WATER_CM), None)
    if entered is None:
        return True
    left = dive_end_time(depth) or depth.t[-1]
    if left <= entered:
        return True
    quarter = (left - entered) / 4
    low, high = entered + quarter, left - quarter
    middle: list[float] = [value for at, value in zip(depth.t, depth.v, strict=True) if low <= at <= high]
    middle.extend(value for at in (low, high) if (value := _depth_at(depth, at)) is not None)
    return max(middle) - min(middle) <= FEATURELESS_RANGE_CM


def _depth_at(depth: ProfileSeries, at: float) -> float | None:
    """The line's depth at `at` milliseconds, straight between the readings either side; `None`
    outside its readings."""
    if not depth.t or at < depth.t[0] or at > depth.t[-1]:
        return None
    index = bisect_right(depth.t, at)
    if index >= len(depth.t):
        return depth.v[-1]
    before, after = depth.t[index - 1], depth.t[index]
    return depth.v[index - 1] + (depth.v[index] - depth.v[index - 1]) * (at - before) / (after - before)


@dataclass(frozen=True, slots=True)
class _Grid:
    """A depth line read every `PROFILE_STEP`: `values[i]` is its depth at `(first + i)` steps."""

    first: int
    values: list[float]


def _grid(depth: ProfileSeries) -> _Grid:
    step = PROFILE_STEP * MILLISECONDS_PER_SECOND
    first = -(-depth.t[0] // step)
    last = depth.t[-1] // step
    return _Grid(first=first, values=[_depth_at(depth, index * step) or 0.0 for index in range(first, last + 1)])


def _within_margin(left: ProfileSeries, right: ProfileSeries, shift: float, margin: float) -> bool:
    """Whether, with `right`'s own 0 laid at `shift` milliseconds on `left`'s axis, neither line
    records more than `margin` milliseconds outside the other."""
    overlap = min(left.t[-1], right.t[-1] + shift) - max(left.t[0], right.t[0] + shift)
    return overlap > 0 and max(left.t[-1] - left.t[0], right.t[-1] - right.t[0]) - overlap <= margin


def _score(
    pairs: Iterable[tuple[float, float]], tolerance: float, scales: tuple[float, float]
) -> tuple[float, float] | None:
    """The share of the points where either line is in the water at which the two agree within
    `tolerance`, and how closely they agree there; `None` where neither is ever in the water.

    How closely is the mean difference of the two lines each over its own deepest reading
    (`scales`), so a computer that reads a few percent deeper, set for other water, does not pull
    the shift towards where its deeper line happens to sit nearer the other.
    """
    counted = agreeing = 0
    total = 0.0
    left_scale, right_scale = scales
    for left, right in pairs:
        if max(left, right) <= _IN_WATER_CM:
            continue
        counted += 1
        total += abs(left / left_scale - right / right_scale)
        agreeing += abs(left - right) <= tolerance
    return None if counted == 0 else (agreeing / counted, -total / counted)


def lay_over(
    left: ProfileSeries,
    right: ProfileSeries,
    *,
    tolerance: float,
    agreement: float = PROFILE_AGREEMENT,
    margin: float = PROFILE_MARGIN * MILLISECONDS_PER_SECOND,
) -> float | None:
    """Where `right`'s own 0 lies on `left`'s axis, in seconds, at the shift that lays the two
    depth lines over each other best; `None` where at no shift are they the same line.

    The same line: neither records more than `margin` outside the other, and at no less than
    `agreement` of the points where either is in the water their depths are within `tolerance`
    centimetres. Of the shifts that qualify the one agreeing at the most points wins, then the one
    whose mean difference is least. Sought every `PROFILE_STEP` over each line read at that step,
    then to the second around the best, at the step's points.
    """
    step = PROFILE_STEP * MILLISECONDS_PER_SECOND
    left_grid, right_grid = _grid(left), _grid(right)
    scales = (float(max(max(left.v), 1)), float(max(max(right.v), 1)))
    best: tuple[tuple[float, float], int] | None = None
    lowest = (left.t[0] - right.t[-1]) // step
    for offset in range(lowest, left.t[-1] // step - right.t[0] // step + 2):
        if not _within_margin(left, right, offset * step, margin):
            continue
        start = max(left_grid.first, right_grid.first + offset)
        end = min(left_grid.first + len(left_grid.values), right_grid.first + offset + len(right_grid.values))
        score = _score(
            (
                (left_grid.values[index - left_grid.first], right_grid.values[index - offset - right_grid.first])
                for index in range(start, end)
            ),
            tolerance,
            scales,
        )
        if score is not None and (best is None or score > best[0]):
            best = (score, offset * step)
    if best is None:
        return None

    coarse = best[1]
    for shift in range(coarse - step + MILLISECONDS_PER_SECOND, coarse + step, MILLISECONDS_PER_SECOND):
        if shift == coarse or not _within_margin(left, right, shift, margin):
            continue
        points = range(max(left.t[0], right.t[0] + shift), min(left.t[-1], right.t[-1] + shift) + 1, step)
        score = _score(
            (
                (depth_left, depth_right)
                for at in points
                if (depth_left := _depth_at(left, at)) is not None
                and (depth_right := _depth_at(right, at - shift)) is not None
            ),
            tolerance,
            scales,
        )
        if score is not None and score > best[0]:
            best = (score, shift)
    (share, _), shift = best
    return shift / MILLISECONDS_PER_SECOND if share >= agreement else None


def same_dive_by_profile(
    left: RecordingFacts, left_depth: ProfileSeries | None, right: RecordingFacts, right_depth: ProfileSeries | None
) -> float | None:
    """Whether two computers' recordings are one dive by their depth lines, whatever their clocks
    say - and if so where `right`'s own 0 lies on `left`'s axis, in seconds.

    Two devices that differ (`devices_differ`), each with depth readings, whose spans differ by
    `PROFILE_MARGIN` or less and whose deepest readings are within the strict gate's tolerance,
    neither line featureless (`is_featureless`), and one laid over the other agreeing
    (`lay_over`). The starts play no part: what decides how far a pass looks is its own rule.
    """
    if not devices_differ(left.device, right.device):
        return None
    if left_depth is None or right_depth is None or len(left_depth.t) < 2 or len(right_depth.t) < 2:
        return None
    if abs(_span(left, left_depth) - _span(right, right_depth)) > PROFILE_MARGIN:
        return None
    left_max, right_max = max(left_depth.v) / DEPTH_SCALE, max(right_depth.v) / DEPTH_SCALE
    if not _within_depth(left_max, right_max):
        return None
    if is_featureless(left_depth) or is_featureless(right_depth):
        return None
    return lay_over(left_depth, right_depth, tolerance=depth_tolerance_cm(left_max, right_max))


def _span(facts: RecordingFacts, depth: ProfileSeries) -> float:
    """A recording's span in seconds: its gate figure, or its depth line's where it has none."""
    return facts.duration if facts.duration is not None else depth.t[-1] / MILLISECONDS_PER_SECOND


def outlines_could_agree(left: DepthOutline, right: DepthOutline, *, tolerance: float) -> bool:
    """Whether two stored outlines could be one depth line, asked before either's samples are read.

    `lay_over` over the outlines as lines of their slices, with twice the tolerance, a lower
    agreement and a slice's width more of margin on either side, so a pair `same_dive_by_profile`
    would take is never refused here.
    """
    left_line, right_line = _outline_line(left), _outline_line(right)
    slack = max(left.span / len(left.values), right.span / len(right.values))
    return (
        lay_over(
            left_line,
            right_line,
            tolerance=tolerance * _OUTLINE_TOLERANCE_FACTOR,
            agreement=_OUTLINE_AGREEMENT,
            margin=PROFILE_MARGIN * MILLISECONDS_PER_SECOND + 2 * slack,
        )
        is not None
    )


def _outline_line(outline: DepthOutline) -> ProfileSeries:
    """An outline as a line through the middle of each of its slices."""
    width = outline.span / len(outline.values)
    return ProfileSeries(t=[round(width * (index + 0.5)) for index in range(len(outline.values))], v=outline.values)


def clock_ahead_by_profile(left: RecordingFacts, right: RecordingFacts, shift: float) -> float | None:
    """How many seconds `right`'s clock read ahead of `left`'s, given where the profiles lay
    `right`'s own 0 on `left`'s axis; `None` where either states no start. On one clock
    (`signed_delta_seconds`)."""
    if left.start_time is None or right.start_time is None:
        return None
    return (
        signed_delta_seconds(right.start_time, right.utc_offset_minutes, left.start_time, left.utc_offset_minutes)
        - shift
    )


def corrected(seconds: float | None) -> int:
    """A clock difference as `clock_ahead` stores it: whole seconds from `CLOCK_CORRECTION_FLOOR`
    either way, and 0 below it, where there is none, or past what the column holds - a clock
    sixty-eight years off is no clock, and a document's starts can say anything."""
    if seconds is None or not CLOCK_CORRECTION_FLOOR <= abs(seconds) <= _CLOCK_AHEAD_LIMIT:
        return 0
    return round(seconds)


def starts_on_dive_axis(recordings: Sequence[RecordingFacts]) -> list[int | None]:
    """Where each of one dive's recordings, in ordinal order, starts on the axis they share.

    In milliseconds from the start of whichever placed recording started first, so the
    earliest reads 0 and none reads below it; `None` for a recording that cannot be placed.
    Only a recording with samples (`sampled_span`) and a start can be. The first such by
    ordinal is the anchor, and every other is placed by its delta to the anchor alone,
    provided that delta is inside the same-dive window. Each start is taken less its
    `clock_ahead`, so a computer whose clock the profiles corrected lies where its line agrees
    with the others'.

    Against one anchor rather than pairwise: two non-anchor recordings whose offsets differ
    can disagree between their instant and wall-clock deltas, and three compared pairwise can
    fail to order at all. Measured from the anchor, every placed recording has exactly one
    position.
    """
    timed = [
        (index, recording.start_time - timedelta(seconds=recording.clock_ahead), recording)
        for index, recording in enumerate(recordings)
        if recording.sampled_span is not None and recording.start_time is not None
    ]
    if not timed:
        return [None] * len(recordings)

    _, anchor_start, anchor = timed[0]
    deltas: dict[int, float] = {}
    for index, start, recording in timed:
        delta = signed_delta_seconds(start, recording.utc_offset_minutes, anchor_start, anchor.utc_offset_minutes)
        if abs(delta) <= same_dive_window(recording.duration, anchor.duration):
            deltas[index] = delta

    origin = min(deltas.values())
    return [
        None if index not in deltas else round((deltas[index] - origin) * MILLISECONDS_PER_SECOND)
        for index in range(len(recordings))
    ]


def start_delta(incoming: RecordingFacts, stored: RecordingFacts) -> float | None:
    """|Δ| between two sides' starts, or `None` when either states none - a window cannot hold it."""
    if incoming.start_time is None or stored.start_time is None:
        return None
    return delta_seconds(incoming.start_time, incoming.utc_offset_minutes, stored.start_time, stored.utc_offset_minutes)


def _within(left: int | None, right: int | None, tolerance: float) -> bool:
    """Subsurface's absent rule: neither side carrying it is fine, one side alone is not."""
    if left is None and right is None:
        return True
    if left is None or right is None:
        return False
    return abs(left - right) <= tolerance


def _within_depth(left: float | None, right: float | None) -> bool:
    """Depths agree within a tenth or a metre - whichever is the more generous.

    The absolute metre is what makes the fraction usable in shallow water: 10 % of a 4 m
    training dive is 40 cm, which two computers on one wrist routinely disagree by.
    """
    if left is None and right is None:
        return True
    if left is None or right is None:
        return False
    return abs(left - right) <= max(STRICT_DEPTH_ABSOLUTE, max(left, right) * STRICT_DEPTH_FRACTION)


# ---------------------------------------------------------------- persistence


def _facts(row: object) -> RecordingFacts:
    """A selected `dive_recording` row as the gates' input.

    Takes any row exposing the columns rather than a model instance, because every query
    here selects explicit columns - the same discipline `_find_by_digest` follows in
    `dive_files.py`, and for the same reason: what a decision reads should be visible in
    the statement that reads it.
    """
    return RecordingFacts(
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
        sampled_span=row.sampled_span,  # type: ignore[attr-defined]
        merged=row.parser_key == MERGE_PARSER_KEY,  # type: ignore[attr-defined]
        clock_ahead=getattr(row, "clock_ahead", 0),
    )


async def load_candidates(
    db: AsyncSession, *, user_id: int, around: datetime, exclude_dive_id: int | None = None
) -> list[RecordingCandidate]:
    """This account's recordings whose stored start is within the candidate window.

    One indexed query on `(user_id, start_time)`, joined to `dive` for the two things a
    form needs to name a match and to `dive_profile` for the sampled span the
    same-recording gate compares and the provenance that marks a merge's. Deleted dives are
    excluded: a match that attached a file to a dive its owner cannot open would be
    indistinguishable from the file vanishing.

    **The window is compared against the stored column, not against a wall clock.** It has
    to be, because it is an index scan and the wall clock is not a column - which is
    precisely why the window is fourteen hours wider than any gate can reach. The gates
    then compute the right delta per pair.
    """
    stmt = (
        select(
            DiveRecording.id,
            DiveRecording.uuid,
            DiveRecording.dive_id,
            DiveRecording.ordinal,
            DiveRecording.device_brand,
            DiveRecording.device_model,
            DiveRecording.device_serial,
            DiveRecording.device_dive_number,
            DiveRecording.start_time,
            DiveRecording.utc_offset_minutes,
            DiveRecording.duration,
            DiveRecording.max_depth,
            DiveProfile.duration.label("sampled_span"),
            DiveProfile.parser_key,
            Dive.uuid.label("dive_uuid"),
            Dive.dive_number,
        )
        .join(Dive, Dive.id == DiveRecording.dive_id)
        .outerjoin(DiveProfile, DiveProfile.recording_id == DiveRecording.id)
        .where(
            DiveRecording.user_id == user_id,
            DiveRecording.start_time.is_not(None),
            DiveRecording.start_time >= around - CANDIDATE_WINDOW,
            DiveRecording.start_time <= around + CANDIDATE_WINDOW,
        )
        .order_by(DiveRecording.start_time, DiveRecording.id)
    )
    if exclude_dive_id is not None:
        stmt = stmt.where(DiveRecording.dive_id != exclude_dive_id)

    return [
        RecordingCandidate(
            id=row.id,
            uuid=row.uuid,
            dive_id=row.dive_id,
            dive_uuid=row.dive_uuid,
            dive_number=row.dive_number,
            ordinal=row.ordinal,
            facts=_facts(row),
        )
        for row in await db.execute(stmt)
    ]


@dataclass(frozen=True, slots=True)
class ProfileCandidate:
    """A stored recording the profile rule may match against, with its stored outline."""

    recording: RecordingCandidate
    outline: DepthOutline | None


async def load_profile_candidates(
    db: AsyncSession,
    *,
    user_id: int,
    duration: int,
    max_depth: float,
    around: datetime | None = None,
    exclude_dive_ids: Sequence[int] = (),
) -> list[ProfileCandidate]:
    """This account's recordings with samples whose span and deepest reading the profile rule
    admits beside these, with a start - within the candidate window of `around` where one is
    given - on a dive not excluded.

    **The two figures are compared here, in the database**, so a pass that sets the clock aside
    reads only the recordings that could be the same dive, and of those only the outline; the
    samples are read later, for the few whose outline could be the same line.
    """
    tolerance = func.greatest(
        STRICT_DEPTH_ABSOLUTE, func.greatest(DiveRecording.max_depth, max_depth) * STRICT_DEPTH_FRACTION
    )
    stmt = (
        select(
            DiveRecording.id,
            DiveRecording.uuid,
            DiveRecording.dive_id,
            DiveRecording.ordinal,
            DiveRecording.device_brand,
            DiveRecording.device_model,
            DiveRecording.device_serial,
            DiveRecording.device_dive_number,
            DiveRecording.start_time,
            DiveRecording.utc_offset_minutes,
            DiveRecording.duration,
            DiveRecording.max_depth,
            DiveRecording.clock_ahead,
            DiveProfile.duration.label("sampled_span"),
            DiveProfile.parser_key,
            DiveProfile.depth_outline,
            Dive.uuid.label("dive_uuid"),
            Dive.dive_number,
        )
        .join(Dive, Dive.id == DiveRecording.dive_id)
        .join(DiveProfile, DiveProfile.recording_id == DiveRecording.id)
        .where(
            DiveRecording.user_id == user_id,
            DiveRecording.start_time.is_not(None),
            DiveRecording.duration.between(duration - PROFILE_MARGIN, duration + PROFILE_MARGIN),
            func.abs(DiveRecording.max_depth - max_depth) <= tolerance,
        )
        .order_by(DiveRecording.start_time, DiveRecording.id)
    )
    if around is not None:
        stmt = stmt.where(
            DiveRecording.start_time >= around - CANDIDATE_WINDOW, DiveRecording.start_time <= around + CANDIDATE_WINDOW
        )
    if exclude_dive_ids:
        stmt = stmt.where(DiveRecording.dive_id.not_in(set(exclude_dive_ids)))
    return [
        ProfileCandidate(
            recording=RecordingCandidate(
                id=row.id,
                uuid=row.uuid,
                dive_id=row.dive_id,
                dive_uuid=row.dive_uuid,
                dive_number=row.dive_number,
                ordinal=row.ordinal,
                facts=_facts(row),
            ),
            outline=stored_outline(row.depth_outline),
        )
        for row in await db.execute(stmt)
    ]


def stored_outline(value: object) -> DepthOutline | None:
    """A stored `depth_outline`, or `None` where there is none or it no longer validates."""
    if value is None:
        return None
    try:
        return DepthOutline.model_validate(value)
    except ValidationError:
        return None


async def load_depth_lines(db: AsyncSession, *, recording_ids: Iterable[int]) -> dict[int, ProfileSeries]:
    """The stored depth channel of each of these recordings that has one, and nothing else of
    its samples."""
    wanted = set(recording_ids)
    if not wanted:
        return {}
    rows = await db.execute(
        select(DiveProfile.recording_id, DiveProfile.data["depth"].label("depth")).where(
            DiveProfile.recording_id.in_(wanted)
        )
    )
    return {
        row.recording_id: ProfileSeries(t=list(row.depth["t"]), v=list(row.depth["v"]))
        for row in rows
        if row.depth and len(row.depth.get("t") or ()) >= 2
    }


async def devices_on_dives(db: AsyncSession, *, dive_ids: Iterable[int]) -> dict[int, list[DeviceIdentity]]:
    """The device of every recording each of these dives holds."""
    wanted = set(dive_ids)
    if not wanted:
        return {}
    rows = await db.execute(
        select(
            DiveRecording.dive_id,
            DiveRecording.device_brand,
            DiveRecording.device_model,
            DiveRecording.device_serial,
            DiveRecording.device_dive_number,
        ).where(DiveRecording.dive_id.in_(wanted))
    )
    devices: dict[int, list[DeviceIdentity]] = {dive_id: [] for dive_id in wanted}
    for row in rows:
        devices[row.dive_id].append(
            DeviceIdentity(
                brand=row.device_brand,
                model=row.device_model,
                serial=row.device_serial,
                dive_number=row.device_dive_number,
            )
        )
    return devices


async def load_recordings_for_dive(db: AsyncSession, *, dive_id: int) -> list[RecordingCandidate]:
    """One dive's recordings in ordinal order, as the gates' shape.

    The attach route's own candidate set: the same-recording test is applied within the
    target dive only, because the route was told which dive the file belongs to.
    """
    stmt = (
        select(
            DiveRecording.id,
            DiveRecording.uuid,
            DiveRecording.dive_id,
            DiveRecording.ordinal,
            DiveRecording.device_brand,
            DiveRecording.device_model,
            DiveRecording.device_serial,
            DiveRecording.device_dive_number,
            DiveRecording.start_time,
            DiveRecording.utc_offset_minutes,
            DiveRecording.duration,
            DiveRecording.max_depth,
            DiveProfile.duration.label("sampled_span"),
            DiveProfile.parser_key,
            Dive.uuid.label("dive_uuid"),
            Dive.dive_number,
        )
        .join(Dive, Dive.id == DiveRecording.dive_id)
        .outerjoin(DiveProfile, DiveProfile.recording_id == DiveRecording.id)
        .where(DiveRecording.dive_id == dive_id)
        .order_by(DiveRecording.ordinal)
    )
    return [
        RecordingCandidate(
            id=row.id,
            uuid=row.uuid,
            dive_id=row.dive_id,
            dive_uuid=row.dive_uuid,
            dive_number=row.dive_number,
            ordinal=row.ordinal,
            facts=_facts(row),
        )
        for row in await db.execute(stmt)
    ]


async def next_ordinal(db: AsyncSession, *, dive_id: int) -> int:
    """The slot a new recording of this dive takes - one past the last, or 0.

    Read rather than counted, because a deletion that did not renumber would make a count
    collide. `delete_recording` does renumber, so the two agree; reading the maximum is what
    keeps that an invariant rather than a dependency.
    """
    highest = (
        await db.execute(select(func.max(DiveRecording.ordinal)).where(DiveRecording.dive_id == dive_id))
    ).scalar_one_or_none()
    return 0 if highest is None else int(highest) + 1


async def create_recording(
    db: AsyncSession,
    *,
    dive_id: int,
    user_id: int,
    ordinal: int,
    device: ParsedDevice | None = None,
    mode: DiveMode | None = None,
    deco_model: ParsedDecoModel | None = None,
    salinity: Salinity | None = None,
    readouts: Mapping[str, float | None] | None = None,
    start_time: datetime | None = None,
    utc_offset_minutes: int | None = None,
    duration: int | None = None,
    max_depth: float | None = None,
) -> int:
    """Insert one recording and return its row id. Does not commit.

    The device's six members, the model's five and the readouts are spread from their column
    tables rather than named, so a member added to any of them is stored without this
    function being edited.
    """
    values: dict[str, object] = {
        "dive_id": dive_id,
        "user_id": user_id,
        "ordinal": ordinal,
        "mode": None if mode is None else mode.value,
        "salinity": None if salinity is None else salinity.value,
        **{name: (readouts or {}).get(name) for name in READOUT_COLUMNS},
        "start_time": start_time,
        "utc_offset_minutes": utc_offset_minutes,
        "duration": duration,
        "max_depth": max_depth,
        # Spelled out rather than left to `PublicUUIDMixin`'s `default_factory`: that is a
        # dataclass-level default applied when the ORM constructs an instance, and this
        # Core-level INSERT never constructs one.
        "uuid": uuid7(),
        "created_at": datetime.now(UTC),
    }
    for member, column in DEVICE_COLUMNS.items():
        values[column] = None if device is None else getattr(device, member)
    for member, column in DECO_MODEL_COLUMNS.items():
        value = None if deco_model is None else getattr(deco_model, member)
        # `.value`, because `algorithm` is the one member of the five that is an enum on the
        # parsed shape and a plain string in the column - the closed-vocabulary pattern
        # `mode` above follows.
        values[column] = value.value if isinstance(value, StrEnum) else value

    result = await db.execute(insert(DiveRecording).values(**values).returning(DiveRecording.id))
    return int(result.scalar_one())


async def fill_device_fields(db: AsyncSession, *, recording_id: int, device: ParsedDevice | None) -> None:
    """Fill this recording's blank device columns from a later file. **Never overwrites.**

    A second file of one recording contributes what the first did not carry - the JSON's
    serial beside the FIT's model - and takes nothing from it. The rejected alternative is
    "the later file wins", which loses a value a diver corrected between two uploads and is
    the same objection this repository already records against profile-derived pressures.

    Written as a `COALESCE` per column rather than read-then-write: it is one statement, it
    cannot race a concurrent fill into overwriting anything, and it is the rule stated
    exactly once in SQL instead of once in SQL and once in Python.
    """
    if device is None:
        return
    values = {
        column: func.coalesce(getattr(DiveRecording, column), getattr(device, member))
        for member, column in DEVICE_COLUMNS.items()
        if getattr(device, member) is not None
    }
    if not values:
        return
    await db.execute(update(DiveRecording).where(DiveRecording.id == recording_id).values(**values))


async def fill_recording_settings(
    db: AsyncSession,
    *,
    recording_id: int,
    mode: DiveMode | None,
    deco_model: ParsedDecoModel | None,
    salinity: Salinity | None = None,
) -> None:
    """Fill this recording's blank mode, salinity and deco-model columns from a later file.
    **Never overwrites**, exactly as `fill_device_fields` does not.

    The same rule and the same reason: a second file of one recording contributes what the
    first did not carry - a Suunto's JSON names the model its FIT has no room for - and takes
    nothing from it. Separate from `fill_device_fields` because the two shapes come off
    different objects and a caller holding only one of them should not have to pass the other
    as `None`; identical in mechanism, down to the `COALESCE`.

    **The `gf_low`/`gf_high` pair is not filled half at a time.** Each column coalesces
    independently, which is right for five unrelated settings and would be wrong for these
    two: a file carrying only `gf_high` reaches here with both already dropped
    (`ParsedDecoModel._pair_the_gradient_factors`), so there is never half a pair to fill
    with - and a stored pair is whole for the same reason, so a `COALESCE` on one of them can
    only ever fill both or neither.
    """
    values: dict[str, object] = {}
    if mode is not None:
        values["mode"] = func.coalesce(DiveRecording.mode, mode.value)
    if salinity is not None:
        values["salinity"] = func.coalesce(DiveRecording.salinity, salinity.value)
    for member, column in DECO_MODEL_COLUMNS.items():
        value = None if deco_model is None else getattr(deco_model, member)
        if value is not None:
            values[column] = func.coalesce(
                getattr(DiveRecording, column), value.value if isinstance(value, StrEnum) else value
            )
    if not values:
        return
    await db.execute(update(DiveRecording).where(DiveRecording.id == recording_id).values(**values))


async def store_readouts(db: AsyncSession, *, recording_id: int, readouts: Mapping[str, float | None]) -> None:
    """Write a recording's readouts **outright**, `None` included, in the caller's transaction.

    The re-derivation's write, for a recording whose whole set of files has just been read:
    a reading the files no longer yield is cleared rather than left claiming evidence the
    recording does not hold.
    """
    await db.execute(
        update(DiveRecording)
        .where(DiveRecording.id == recording_id)
        .values(**{name: readouts.get(name) for name in READOUT_COLUMNS})
    )


async def fill_readouts(db: AsyncSession, *, recording_id: int, readouts: Mapping[str, float | None]) -> None:
    """Write only the readouts this recording does not already have. **Never overwrites.**

    The readout half of *a second file of one recording fills and never overwrites*: a FIT
    arriving beside a JSON of one dive contributes the `cns_end` the JSON had none of.
    """
    values = {
        name: func.coalesce(getattr(DiveRecording, name), value)
        for name, value in readouts.items()
        if name in READOUT_COLUMNS and value is not None
    }
    if values:
        await db.execute(update(DiveRecording).where(DiveRecording.id == recording_id).values(**values))


async def store_gate_figures(
    db: AsyncSession, *, recording_id: int, duration: int | None, max_depth: float | None
) -> None:
    """Write the two match figures **outright**, from the samples a re-derivation just stored.

    Outright rather than filled because nobody edits them and they have one rule: the
    samples' span and deepest reading (`recording_shape.gate_figures`). A recording stored
    with a device's logged figures would otherwise keep them beside a sampled span the strict
    gate cannot bridge - 3 051 s logged against 3 473 s sampled on the corpus Ocean file,
    past `STRICT_DURATION_TOLERANCE`.
    """
    await db.execute(
        update(DiveRecording).where(DiveRecording.id == recording_id).values(duration=duration, max_depth=max_depth)
    )


async def fill_gate_figures(
    db: AsyncSession, *, recording_id: int, duration: int | None, max_depth: float | None
) -> None:
    """Fill the two match figures where the recording has none. Same fill-only rule.

    The import's, for a document's recording matching one this account holds and bringing no
    file: it stores no samples over the ones that recording has, so it has no samples of its
    own to rewrite the figures from. One that brings a file re-derives them from its files.
    """
    values: dict[str, object] = {}
    if duration is not None:
        values["duration"] = func.coalesce(DiveRecording.duration, duration)
    if max_depth is not None:
        values["max_depth"] = func.coalesce(DiveRecording.max_depth, max_depth)
    if values:
        await db.execute(update(DiveRecording).where(DiveRecording.id == recording_id).values(**values))


async def fill_start(
    db: AsyncSession, *, recording_id: int, start_time: datetime | None, utc_offset_minutes: int | None
) -> None:
    """Fill a NULL start, and a NULL offset from a file that recorded one.

    **The offset fill is a same-recording privilege and no other match's.** A second file of
    the same recording is the same device saying the same thing twice, so an offset one of
    them wrote is a fact about this record rather than an invention. A second *device*'s
    offset is its own clock's and says nothing about this one, which is why the same-dive
    gates never reach this.

    **The two columns are filled together or not at all, and this is the one fill in the
    module that cannot be a pair of `COALESCE`s.** They are not two independent values: a NULL
    offset means `start_time` holds a *wall clock labelled UTC* rather than an instant
    (`core/utils/datetime_offset.py`), so writing an offset onto a row that already has a
    start silently reinterprets a column nobody rewrote - and `combine_start_time` then reads
    the recording back three hours late for exactly the Shearwater pair the *Clocks* rule
    exists for. Filling the offset therefore converts the wall clock to the instant it names,
    which preserves the clock face the diver read and is the only reading under which both
    columns stay true.

    Read-then-write rather than one statement, deliberately: expressing that as SQL means a
    `CASE` over both columns, and the rule is hard enough to state once. Every caller is
    inside a transaction on a dive only its owner can reach, so there is no race for the read
    to lose.
    """
    if start_time is None:
        return

    stored = (
        await db.execute(
            select(DiveRecording.start_time, DiveRecording.utc_offset_minutes).where(DiveRecording.id == recording_id)
        )
    ).one_or_none()
    if stored is None:  # pragma: no cover - the caller matched against this row
        return

    if stored.start_time is None:
        values: dict[str, object] = {"start_time": start_time, "utc_offset_minutes": utc_offset_minutes}
    elif stored.utc_offset_minutes is None and utc_offset_minutes is not None:
        # The stored column is the wall clock; the incoming offset is what makes it an
        # instant. Subtracting rather than trusting the incoming `start_time` keeps the
        # stored recording's own clock reading, which may differ from this file's by the two
        # seconds the same-recording gate admits.
        values = {
            "start_time": stored.start_time - timedelta(minutes=utc_offset_minutes),
            "utc_offset_minutes": utc_offset_minutes,
        }
    else:
        # A start already known on the terms it was written under. Nothing to fill, and
        # nothing here may overwrite.
        return

    await db.execute(update(DiveRecording).where(DiveRecording.id == recording_id).values(**values))


async def recording_start(db: AsyncSession, *, recording_id: int) -> tuple[datetime | None, int | None]:
    """A recording's stored start as its column pair - the origin its profile's axis counts from."""
    row = (
        await db.execute(
            select(DiveRecording.start_time, DiveRecording.utc_offset_minutes).where(DiveRecording.id == recording_id)
        )
    ).one_or_none()
    return (None, None) if row is None else (row.start_time, row.utc_offset_minutes)


async def storage_keys_for_recordings(db: AsyncSession, *, recording_ids: Sequence[int]) -> list[str]:
    """Every stored file key these recordings hold.

    Collected *before* the delete, because the row cascade takes the `dive_file` rows with
    it and `blob_store.delete_after_commit` needs the keys after that has happened. The
    ordering rule is the module-wide one: delete the row, then unlink after the commit.
    """
    if not recording_ids:
        return []
    rows = await db.execute(select(DiveFile.storage_key).where(DiveFile.recording_id.in_(set(recording_ids))))
    return list(rows.scalars())


async def delete_recording(db: AsyncSession, *, recording_id: int, dive_id: int, commit: bool = False) -> None:
    """Remove one recording, its files and its profile, then close the ordinal gap.

    The files and the profile go by the FK cascade rather than by hand - unlike the dive
    cascade, this one really fires, because recordings are hard-deleted. The blobs still
    need unlinking after the commit, which is why the keys are read first.
    """
    keys = await storage_keys_for_recordings(db, recording_ids=[recording_id])
    await db.execute(delete(DiveRecording).where(DiveRecording.id == recording_id))
    blob_store.delete_after_commit(db, keys)
    await renumber_ordinals(db, dive_id=dive_id)
    if commit:
        await db.commit()


async def renumber_ordinals(db: AsyncSession, *, dive_id: int) -> None:
    """Close any gap in a dive's ordinals, keeping the order. 0 is primary afterwards.

    **Every row moves through a temporary negative slot first.** `ux_dive_recording_dive_id_
    ordinal` is checked per statement, so shifting 1 -> 0 while 0 still exists is a
    violation even when the row at 0 is about to move too; negating first frees the whole
    range and cannot itself collide, since no stored ordinal is ever negative.
    """
    rows = (
        (
            await db.execute(
                select(DiveRecording.id).where(DiveRecording.dive_id == dive_id).order_by(DiveRecording.ordinal)
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return

    await db.execute(
        update(DiveRecording).where(DiveRecording.dive_id == dive_id).values(ordinal=-DiveRecording.ordinal - 1)
    )
    for position, row_id in enumerate(rows):
        await db.execute(update(DiveRecording).where(DiveRecording.id == row_id).values(ordinal=position))


async def make_primary(db: AsyncSession, *, recording_id: int, dive_id: int) -> None:
    """Move one recording to ordinal 0, keeping the rest in their existing order.

    Through the same negative-slot pass as `renumber_ordinals`, and for the same reason.
    """
    rows = (
        (
            await db.execute(
                select(DiveRecording.id).where(DiveRecording.dive_id == dive_id).order_by(DiveRecording.ordinal)
            )
        )
        .scalars()
        .all()
    )
    if recording_id not in rows:
        raise RecordingNotFoundError("That recording does not belong to this dive.")

    ordered = [recording_id, *(row_id for row_id in rows if row_id != recording_id)]
    await db.execute(
        update(DiveRecording).where(DiveRecording.dive_id == dive_id).values(ordinal=-DiveRecording.ordinal - 1)
    )
    for position, row_id in enumerate(ordered):
        await db.execute(update(DiveRecording).where(DiveRecording.id == row_id).values(ordinal=position))


async def recording_counts_for_dives(db: AsyncSession, *, dive_ids: Sequence[int]) -> dict[int, int]:
    """How many recordings each dive holds, for the dive list; a dive with none is absent."""
    if not dive_ids:
        return {}
    rows = await db.execute(
        select(DiveRecording.dive_id, func.count().label("recordings"))
        .where(DiveRecording.dive_id.in_(set(dive_ids)))
        .group_by(DiveRecording.dive_id)
    )
    return {row.dive_id: row.recordings for row in rows}


async def resolve_recording(db: AsyncSession, *, dive_id: int, uuid: uuid_pkg.UUID) -> int:
    """One of this dive's recordings by public uuid, or `RecordingNotFoundError`.

    Scoped to the dive rather than looked up globally, so a uuid belonging to another dive -
    the caller's own or anybody's - is indistinguishable from one that does not exist. The
    same reasoning as `fetch_owned_or_raise`'s 404-not-403.
    """
    row_id = (
        await db.execute(select(DiveRecording.id).where(DiveRecording.dive_id == dive_id, DiveRecording.uuid == uuid))
    ).scalar_one_or_none()
    if row_id is None:
        raise RecordingNotFoundError("This dive has no such recording.")
    return int(row_id)


async def get_recordings_for_dives(db: AsyncSession, *, dive_ids: Sequence[int]) -> dict[int, list[RecordingRead]]:
    """Every dive's recordings, with their files and profile summaries, in three queries.

    Batched though only the detail endpoint asks for it, and only ever for one dive: it is
    what a recordings marker in the dive list would need without a rewrite. The two child
    reads select explicit columns, so neither stored payload is ever loaded.
    """
    if not dive_ids:
        return {}

    rows = (
        (
            await db.execute(
                select(DiveRecording)
                .where(DiveRecording.dive_id.in_(set(dive_ids)))
                .order_by(DiveRecording.dive_id, DiveRecording.ordinal)
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return {dive_id: [] for dive_id in dive_ids}

    recording_ids = [row.id for row in rows]
    profiles = await get_profile_infos_for_recordings(db, recording_ids=recording_ids)
    files = await get_file_infos_for_recordings(db, recording_ids=recording_ids)

    rows_by_dive: dict[int, list[DiveRecording]] = {}
    for row in rows:
        rows_by_dive.setdefault(row.dive_id, []).append(row)
    axis_starts: dict[int, int | None] = {}
    for dive_rows in rows_by_dive.values():
        starts = starts_on_dive_axis(
            [
                RecordingFacts(
                    device=DeviceIdentity(),
                    start_time=row.start_time,
                    utc_offset_minutes=row.utc_offset_minutes,
                    duration=row.duration,
                    sampled_span=profiles[row.id].duration if row.id in profiles else None,
                    clock_ahead=row.clock_ahead,
                )
                for row in dive_rows
            ]
        )
        axis_starts.update(zip((row.id for row in dive_rows), starts, strict=True))

    by_dive: dict[int, list[RecordingRead]] = {dive_id: [] for dive_id in dive_ids}
    for row in rows:
        by_dive.setdefault(row.dive_id, []).append(
            RecordingRead(
                uuid=row.uuid,
                ordinal=row.ordinal,
                device=_read_device(row),
                mode=row.mode,
                deco_model=_read_deco_model(row),
                salinity=row.salinity,
                **{name: getattr(row, name) for name in READOUT_COLUMNS},
                started_at=(
                    None if row.start_time is None else combine_start_time(row.start_time, row.utc_offset_minutes)
                ),
                start_on_dive_axis=axis_starts[row.id],
                clock_ahead=row.clock_ahead,
                files=files.get(row.id, []),
                profile=profiles.get(row.id),
                created_at=row.created_at,
                updated_at=row.updated_at,
            )
        )
    return by_dive


def _read_device(row: DiveRecording) -> RecordingDevice | None:
    """The six columns as the response's device, or `None` when the file named nothing.

    `None` rather than an object of six nulls, on `ParsedDiveSchema._drop_empty_device`'s
    terms: a recording whose source said nothing about the computer must not come back
    claiming it named one.
    """
    members = {member: getattr(row, column) for member, column in DEVICE_COLUMNS.items()}
    if all(value is None for value in members.values()):
        return None
    return RecordingDevice(**members)


def _read_deco_model(row: DiveRecording) -> RecordingDecoModel | None:
    """The five columns as the response's deco model, or `None` where nothing recorded one.

    `_read_device`'s rule, one object across: a recording whose files said nothing about the
    model must not come back claiming an empty one, and §6.4c says a model with no members is
    not written either. So the same all-null test rather than a flag.
    """
    members = {member: getattr(row, column) for member, column in DECO_MODEL_COLUMNS.items()}
    if all(value is None for value in members.values()):
        return None
    return RecordingDecoModel(**members)


async def get_file_infos_for_recordings(
    db: AsyncSession, *, recording_ids: Sequence[int]
) -> dict[int, list[DiveFileInfo]]:
    """Each recording's stored files, in attach order, each with its rank across the whole dive.

    `id` orders them, which is attach order by construction - a later upload gets a higher
    sequence value - and it is what the fill rule means by "the first file that recorded
    it", a FIT file's profile channels apart. `attach_order` is the same order taken across
    every recording of the dive, which is the order `derive_dive_fixes` takes the dive's fixes
    in: a client applies that rule to these ranks, so the two have to agree.
    """
    if not recording_ids:
        return {}
    ranks = attach_orders(recording_ids)
    stmt = (
        select(
            ranks.c.attach_order,
            DiveFile.recording_id,
            DiveFile.uuid,
            DiveFile.content_type,
            DiveFile.byte_size,
            DiveFile.original_filename,
            DiveFile.parser_key,
            DiveFile.created_at,
            DiveFile.updated_at,
            DiveFile.entry_latitude,
            DiveFile.entry_longitude,
        )
        .join(ranks, ranks.c.id == DiveFile.id)
        .where(DiveFile.recording_id.in_(set(recording_ids)))
        .order_by(DiveFile.recording_id, DiveFile.id)
    )
    infos: dict[int, list[DiveFileInfo]] = {}
    for row in await db.execute(stmt):
        infos.setdefault(row.recording_id, []).append(
            DiveFileInfo(
                uuid=row.uuid,
                content_type=row.content_type,
                byte_size=row.byte_size,
                original_filename=row.original_filename,
                parser_key=row.parser_key,
                created_at=row.created_at,
                updated_at=row.updated_at,
                entry_latitude=row.entry_latitude,
                entry_longitude=row.entry_longitude,
                attach_order=row.attach_order,
            )
        )
    return infos


def attach_orders(recording_ids: Sequence[int]) -> Subquery:
    """Each file's 0-based rank by `dive_file.id` among *all* its dive's files - of every
    recording of every dive these recordings belong to, so a caller naming only some of a
    dive's recordings still gets the dive-wide rank. Joined on `id`."""
    dive_ids = select(DiveRecording.dive_id).where(DiveRecording.id.in_(set(recording_ids)))
    return (
        select(
            DiveFile.id,
            (func.row_number().over(partition_by=DiveFile.dive_id, order_by=DiveFile.id) - 1).label("attach_order"),
        )
        .where(DiveFile.dive_id.in_(dive_ids))
        .subquery()
    )
