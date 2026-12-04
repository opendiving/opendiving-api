from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Float, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, declared_attr, mapped_column

from ..core.db.database import Base
from ..core.db.models import PublicUUIDMixin, TimestampMixin


class DiveRecording(Base, PublicUUIDMixin, TimestampMixin):
    """One device's record of one dive.

    One stored export and one profile per dive, keyed on `dive_id`, would leave three
    things inexpressible, and each of them is an ordinary thing a diver does: wearing two
    computers, exporting the same computer twice in two formats, and having a dive cut in
    half by a computer that shut down mid-water. A recording is the row that makes all three representable - the
    plural unit between the dive and the files, matching DiveJSON's own §6.4a.

    **A recording need not have a file.** Logbook import stores no bytes for a bare document
    (see *"A bare document creates no file rows"* in `DECISIONS.md`), nor for a converted file
    it does not keep - a logbook of several dives, a file past the size cap - so a recording
    it creates from one carries a device, a start and a profile and nothing else. That is
    first-class rather than degenerate: it is how a logbook's dives arrive, and both backfills
    are written to leave it alone. Nor need it have a device or
    samples: a recording of readouts alone - a dive-level `cns_end` a logbook carried, with
    no computer named - is one (spec §3 rule 4).

    **Ordinal 0 is primary**, which is order rather than a flag - the same choice the
    format makes, and for the format's reason: a flag every writer has to set is a value
    every reader has to default. The primary recording is the one a single-profile
    consumer takes (the app's own UDDF export does exactly this).

    **`user_id` is denormalized off `dive` and the match query is why.** Every gate in
    `services/dive_recordings.py` runs per account over `(user_id, start_time)`, comparing
    an incoming recording against candidates from the whole logbook rather than from one
    dive - so the index it needs cannot be reached through a join without dragging `dive`
    into a query that wants nothing else from it. `dive_file` denormalizes the same column
    for the same shape of reason.

    Deletion is `services/dive_recordings.py`'s, or the cascade's when the dive goes; either
    way the stored files' keys are read first, since no cascade unlinks a stored object.

    **One row deletion is deliberately elsewhere**, and it is the exception that says what
    `delete_recording` is for: `services/dive_merge.py` folds a computer's records of one dive
    into one recording and deletes each absorbed row directly, having first moved its files
    onto the survivor. `delete_recording` would read those files' storage keys and unlink the
    blobs after the commit, which is exactly wrong for bytes that just moved.
    """

    __tablename__ = "dive_recording"

    id: Mapped[int] = mapped_column("id", autoincrement=True, nullable=False, primary_key=True, init=False)
    dive_id: Mapped[int] = mapped_column(ForeignKey("dive.id", ondelete="CASCADE"), index=True)
    # Denormalized off `dive` - see the class docstring. Not a redundant copy that could
    # drift: the two writes that create one both take the owner from the dive they resolved,
    # and the one write that moves a recording between dives (`services/dive_merge.py`) is
    # within one account by construction, both dives having been resolved through
    # `fetch_owned_or_raise` against the same caller. That is the invariant, and it is
    # narrower than the one stated here until the merge landed: "nothing moves a recording
    # between dives" was true then and is not now.
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"))
    # Position among this dive's recordings; 0 is primary. Unique with `dive_id`, so two
    # recordings can never claim the same slot even momentarily - which is what makes the
    # promotion on deletion (and the `PATCH .../recording/{rid}` swap) a sequence of
    # statements rather than a lock.
    ordinal: Mapped[int] = mapped_column(Integer)

    # What recorded it, as the file named it - the six members of `ParsedDevice`, stored as
    # read and compared case-folded (see `services/dive_recordings.py::same_device`). All
    # nullable, because no format carries all six and because a recording that logbook
    # import created before this table existed has none of them.
    #
    # `brand`, not `manufacturer`: the published format uses that word for a maker on a
    # device and on a gear item alike, and `gear_item.brand` beside it already did.
    device_brand: Mapped[str | None] = mapped_column(String(64), default=None)
    device_model: Mapped[str | None] = mapped_column(String(64), default=None)
    # Opaque and never parsed. The one member that settles the identity question outright:
    # two files carrying equal serials are one computer, two carrying different ones are
    # two, and nothing else in a dive-computer export is that decisive.
    device_serial: Mapped[str | None] = mapped_column(String(64), default=None)
    device_firmware: Mapped[str | None] = mapped_column(String(32), default=None)
    # What the computer calls itself, as its owner set it - `Porvoo` on the Ocean in the
    # corpus. Deliberately not `device_model`: the same machine's FIT export names the
    # model `Suunto Ocean`, and folding the two would either lose the model or claim the
    # diver named their computer after it.
    device_name: Mapped[str | None] = mapped_column(String(64), default=None)
    # The *computer's* own counter, not the diver's numbering - `dive.dive_number` is that.
    # `0` is a real count (a computer that has recorded no dive yet writes it), which is why
    # this is nullable rather than defaulting to zero.
    device_dive_number: Mapped[int | None] = mapped_column(Integer, default=None)

    # **How this computer was configured for this dive**, which is the recording's and not
    # the dive's: a backup run in gauge mode beside a primary on open circuit is ordinary
    # practice, and the dive was not a gauge dive. Two computers give two answers to every
    # column below, and this row is what can hold both.
    #
    # A closed vocabulary with **no DB `CHECK`**, the pattern `water_type` and
    # `GearItem.type` follow: the Pydantic enum on the write shapes is the boundary, and the
    # read shapes widen to `StoredVocabulary` so one unrecognized row cannot fail a whole
    # dive read. NULL means the file recorded no mode - never "open circuit".
    mode: Mapped[str | None] = mapped_column(String(32), default=None)

    # The decompression model this device ran, as five prefixed columns rather than a JSONB
    # object: they are five scalars a `psql` session and a `WHERE` clause both want, and the
    # prefix is what keeps them legible beside the device block above. `DECO_MODEL_COLUMNS`
    # in `services/dive_recordings.py` is the one place the member-to-column mapping lives.
    #
    # **Not a channel.** The readouts a model produces - the no-deco clock, the time to
    # surface, the gradient factors - are samples and live on `dive_profile`; the model is
    # one setting for the whole dive and lives here. A setting stored per sample would be the
    # same five values repeated several thousand times.
    deco_algorithm: Mapped[str | None] = mapped_column(String(32), default=None)
    # The device's own name for its model, as the source spelled it - `Suunto Fused RGBM 2`,
    # `ZHL-16C`. Free text on purpose and deliberately not folded into `deco_algorithm`:
    # vendors name and version their models as they please, and a family is a claim about
    # the mathematics that a product string does not make.
    deco_name: Mapped[str | None] = mapped_column(String(64), default=None)
    # Whole percent, written both or neither - one alone names no setting. The `CHECK` below
    # is the backstop; every write path drops both halves before it can fire.
    deco_gf_low: Mapped[int | None] = mapped_column(Integer, default=None)
    deco_gf_high: Mapped[int | None] = mapped_column(Integer, default=None)
    # The device's own conservatism setting, on the device's own scale - Suunto's P-2 to P2.
    # **Unfloored, unlike every other reading in this app**: a negative here is P-1 rather
    # than an absent-marker, and `0` is the P0 setting rather than nothing. The number means
    # nothing without `deco_name` and the device columns above, which is why it is stored
    # beside them rather than normalized into something comparable across vendors.
    deco_conservatism: Mapped[int | None] = mapped_column(Integer, default=None)
    # The water density this device divided pressure by - a `Salinity` value, on `mode`'s
    # terms: a setting of the computer, not a kind of water (that is `dive.water_type`).
    salinity: Mapped[str | None] = mapped_column(String(32), default=None)

    # What this device reported about the dive as a whole, off its own arithmetic and its own
    # barometer - the recording's rather than the dive's, because two computers give two
    # answers (spec §6.4a). Written only by the import paths, never by a form: CNS and OTU
    # depend on the algorithm the device ran and the exposure it carried over, so a typed
    # value would be a guess wearing a reading's clothes. See DECISIONS.md.
    #
    # `Float` for CNS: the Suunto DM5 XML export rounds it to whole percent where the JSON
    # export of the same dive records 0.069 (a 0-1 fraction, 6.9 %).
    cns_start: Mapped[float | None] = mapped_column(Float, default=None)
    cns_end: Mapped[float | None] = mapped_column(Float, default=None)
    otu_start: Mapped[float | None] = mapped_column(Float, default=None)
    otu_end: Mapped[float | None] = mapped_column(Float, default=None)
    # In bar, display-only: `services/dive_gas.py` deliberately assumes 1 bar at the surface.
    surface_pressure_bar: Mapped[float | None] = mapped_column(Float, default=None)

    # The device's own start, split exactly as the dive's is: the instant in `start_time`
    # and the offset it was expressed in beside it, with NULL meaning "the source recorded a
    # wall clock and no offset" (DiveJSON §5.2). A second computer starts when its diver's
    # wrist goes under, not when the first one's did, so this is the recording's own and not
    # a copy of the dive's. See `core/utils/datetime_offset.py`, and the *Clocks* rule in
    # `services/dive_recordings.py` for why the gates compare wall clocks whenever either
    # side's offset is unknown.
    start_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    utc_offset_minutes: Mapped[int | None] = mapped_column(Integer, default=None)

    # **For the match gates, and never shown as the dive's.** The recording's samples' span in
    # whole seconds and their deepest reading, on every path - a DiveJSON Recording carries no
    # scalars of its own to read them from, and an attached file is read as one - and
    # rewritten from the samples whenever a re-derivation stores them (`store_gate_figures`).
    # NULL where the recording has no profile.
    duration: Mapped[int | None] = mapped_column(Integer, default=None)
    max_depth: Mapped[float | None] = mapped_column(Float, default=None)

    # How many seconds this computer's clock read ahead of its dive's time, negative where it read
    # behind: worked out from the depth lines whenever the dive's recordings change, and never
    # typed (`services/recording_clocks.py`). 0 on the recording the dive's time is taken from,
    # and wherever the profiles put the clocks less than seven and a half minutes apart. Left to
    # the server's default on an insert, as every writer leaves it.
    clock_ahead: Mapped[int] = mapped_column(Integer, server_default="0", init=False)

    @declared_attr.directive
    @classmethod
    def __table_args__(cls) -> tuple:
        return (
            # A gradient factor pair runs low-to-high, which no schema can express and every
            # write path already enforces: `recording_shape.shape_deco_model`, which the attach
            # path and the import both shape a recording with, drops both halves, precisely so
            # this never fires. It is
            # here because the rule is about the row rather than about any one path into it,
            # and because a value that reached the column inverted would be a setting nobody
            # could have dialled in. NULL on either side passes - the pair is both-or-neither
            # and that is the writers' rule, not a constraint's.
            CheckConstraint(
                "deco_gf_low IS NULL OR deco_gf_high IS NULL OR deco_gf_low <= deco_gf_high",
                name="ck_dive_recording_deco_gf_low_within_high",
            ),
            # `>= 0` rather than `> 0`: a dive begun with no oxygen loading records a real 0.
            # No upper bound - CNS above 100 % is exactly the reading a diver most needs.
            CheckConstraint("cns_start IS NULL OR cns_start >= 0", name="ck_dive_recording_cns_start_non_negative"),
            CheckConstraint("cns_end IS NULL OR cns_end >= 0", name="ck_dive_recording_cns_end_non_negative"),
            CheckConstraint("otu_start IS NULL OR otu_start >= 0", name="ck_dive_recording_otu_start_non_negative"),
            CheckConstraint("otu_end IS NULL OR otu_end >= 0", name="ck_dive_recording_otu_end_non_negative"),
            # Both sides: anything outside is a unit error (both Suunto exports write Pascal),
            # and the floor is 0.4 because `ck_dive_altitude_range`'s 6500 m ceiling is about
            # 0.44 bar - the DiveJSON floor too. Mirrored by `_drop_implausible_surface_pressure`
            # in `schemas/parsed_dive.py`.
            CheckConstraint(
                "surface_pressure_bar IS NULL OR (surface_pressure_bar >= 0.4 AND surface_pressure_bar <= 1.2)",
                name="ck_dive_recording_surface_pressure_range",
            ),
            # One recording per slot per dive: a dive does not accumulate records nobody
            # asked for, and the ones it has are in a defined order.
            Index("ux_dive_recording_dive_id_ordinal", "dive_id", "ordinal", unique=True),
            # The match query's index, and the reason `user_id` is on this table at all.
            # Candidates are the account's recordings whose stored `start_time` lies within
            # twenty-six hours of an incoming one's - twelve hours of fuzz, wider than any
            # gate can reach, plus the fourteen an offset can move a wall clock from its
            # instant - and the gates then compute the right delta per pair in Python.
            Index("ix_dive_recording_user_id_start_time", "user_id", "start_time"),
        )
