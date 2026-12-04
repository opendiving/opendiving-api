import hashlib
import uuid as uuid_pkg
from datetime import date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from fastcrud import PaginatedListResponse, compute_offset, paginated_response
from sqlalchemy import ColumnElement, delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ...api.dependencies import fetch_owned_or_raise, get_current_user, get_downloading_user, hold_or_raise
from ...api.integrity import write_or_422
from ...core.db.database import async_get_db, release_read_transaction
from ...core.exceptions.http_exceptions import (
    BadRequestException,
    NotFoundException,
    UnprocessableEntityException,
)
from ...core.security import create_dive_file_token
from ...core.utils.binary_responses import not_modified, stored_bytes_response
from ...core.utils.cache import cache
from ...core.utils.datetime_offset import (
    combine_start_time,
    split_local_start_time,
    split_start_time,
    split_updated_start_time,
)
from ...core.utils.pagination import ItemsPerPageQuery, PageQuery, clamp_pagination
from ...core.utils.rate_limit import enforce_rate_limit
from ...core.utils.uploads import content_disposition_attachment, read_upload_within_limit
from ...crud.crud_courses import resolve_course_id_for_user
from ...crud.crud_dive_dive_sites import (
    get_dive_sites_for_dive,
    replace_dive_sites_for_dive,
)
from ...crud.crud_dive_drafts import crud_dive_drafts
from ...crud.crud_dive_gear_items import (
    get_gear_items_for_dive,
    replace_gear_items_for_dive,
)
from ...crud.crud_dive_mixtures import (
    get_linked_gear_item_ids,
    get_mixtures_for_dive,
    get_recent_volumes,
    replace_mixtures_for_dive,
)
from ...crud.crud_dive_sites import resolve_dive_site_ids_for_user, save_named_commons_sites
from ...crud.crud_dive_species import (
    StoredSighting,
    get_species_for_dive,
    replace_species_for_dive,
)
from ...crud.crud_dives import (
    at_dive_site,
    crud_dives,
    get_dives_page,
    showing_species,
    with_gear_item,
    with_person,
    with_tag,
)
from ...crud.crud_gear_items import get_gear_item_types_for_user, resolve_gear_item_ids_for_user
from ...crud.crud_people import get_people_for_dives, replace_people_for_dive, resolve_person_ids_for_user
from ...crud.crud_species import resolve_species_ids
from ...crud.crud_tags import get_tags_for_dives, replace_tags_for_dive, resolve_tag_id_for_user, resolve_tag_ids
from ...crud.crud_trips import resolve_trip_id_for_user
from ...models.dive import Dive
from ...models.dive_draft import DiveDraft
from ...schemas.dive import (
    DiveCreateInternal,
    DiveCreateRequest,
    DiveListItem,
    DiveListSort,
    DiveMergeCandidates,
    DiveMergeRequest,
    DiveMergeResult,
    DiveNeighbors,
    DiveNumberingSummary,
    DiveNumberSuggestion,
    DiveReadInternal,
    DiveReadWithMixtures,
    DiveRenumberRequest,
    DiveRenumberResult,
    DiveStartTime,
    DiveType,
    DiveUpdateRequest,
    RecordingRead,
    RecordingUpdateRequest,
    SightingWrite,
    validate_depth_pair,
)
from ...schemas.dive_draft import DIVE_DRAFT_NOT_FOUND, DiveDraftReadInternal
from ...schemas.dive_mixture import DiveMixtureCreate, RecentVolumes
from ...schemas.dive_profile import RecordingProfileRead
from ...schemas.gear_item import GearType
from ...schemas.lookup import LookupUntil, lookup_bound
from ...schemas.parsed_dive import ParsedDevice, ParsedDiveMatch, ParsedDiveResponse, ParsedDiveSchema
from ...schemas.person import PERSON_NOT_FOUND
from ...schemas.tag import TAG_NOT_FOUND
from ...services import dive_merge
from ...services.cache_invalidation import (
    invalidate_contact_caches,
    invalidate_course_caches,
    invalidate_dive_caches,
    invalidate_dive_site_caches,
    invalidate_gear_caches,
    invalidate_trip_caches,
)
from ...services.contact_links import CONTACT_NOT_FOUND, resolve_contact_reference
from ...services.dive_conditions import apply_diver_edits
from ...services.dive_detail import load_dive_detail, to_public_dive_with_mixtures
from ...services.dive_files import (
    MAX_DIVE_FILE_SIZE,
    DiveFileAlreadyLinkedError,
    DiveFileConflictError,
    DiveFileNotFoundError,
    DiveGoneError,
    InvalidDiveFileTokenError,
    delete_dive,
    delete_dive_file,
    derive_dive_fixes,
    ensure_room_to_attach,
    get_dive_file_sha256,
    is_same_stored_recording,
    load_dive_file,
    recording_holds_files,
    resolve_dive_file,
    store_recording_file,
)
from ...services.dive_list_items import to_dive_list_items
from ...services.dive_merge import DiveNotMergeableError
from ...services.dive_merge_candidates import find_merge_candidates, keep_separate
from ...services.dive_neighbors import find_dive_neighbors
from ...services.dive_numbering import renumber_dives, suggest_dive_number, summarize_numbering
from ...services.dive_profiles import (
    NormalizedProfile,
    get_profile_version,
    load_profile,
    to_recording_read_schema,
)
from ...services.dive_reader import (
    DiveFileReadError,
    UnsupportedDiveFileError,
    read_prefill,
    run_in_conversion_thread,
)
from ...services.dive_recordings import (
    DeviceIdentity,
    RecordingFacts,
    RecordingNotFoundError,
    delete_recording,
    device_of,
    get_recordings_for_dives,
    is_same_dive_loose,
    load_candidates,
    make_primary,
    resolve_recording,
    start_delta,
)
from ...services.dive_stats import recalculate_dive_stats
from ...services.gear_stats import recalculate_gear_dive_counts
from ...services.person_connections import resolve_people_references
from ...services.recording_clocks import settle_clocks
from ...services.recording_shape import gate_figures
from ..idempotency import IdempotentCreate

router = APIRouter(tags=["dives"])


_DIVE_CONSTRAINT_MESSAGES = {
    "ck_dive_submerged_time_positive": "Dive time must be positive.",
    "ck_dive_visibility_non_negative": "Visibility must be zero or positive.",
    "ck_dive_max_depth_positive": "Max depth must be positive.",
    "ck_dive_avg_depth_positive": "Average depth must be positive.",
    "ck_dive_weight_non_negative": "Weight must be zero or positive.",
    "ck_dive_altitude_range": "Altitude must be between -450 and 6500 meters.",
    "ck_dive_rating_range": "Rating must be between 1 and 5.",
    # Unreachable through the form - these columns are written only by the import path
    # (see DECISIONS.md) - but a constraint with no message here is worse than a raw 500:
    # both write paths already wrap `IntegrityError`, so an unmapped constraint falls
    # through to the generic "Invalid reference" below and 422s with a sentence about
    # something else entirely. A violation would mean a reader unit bug, so the messages
    # say so.
    "ck_dive_entry_latitude_range": "Imported latitudes must be between -90 and 90.",
    "ck_dive_exit_latitude_range": "Imported latitudes must be between -90 and 90.",
    "ck_dive_entry_longitude_range": "Imported longitudes must be between -180 and 180.",
    "ck_dive_exit_longitude_range": "Imported longitudes must be between -180 and 180.",
    "ck_dive_entry_position_pair": "An imported position needs both a latitude and a longitude.",
    "ck_dive_exit_position_pair": "An imported position needs both a latitude and a longitude.",
    # Reachable through the form, unlike the block above: a diver can type an average
    # deeper than their maximum. `validate_depth_pair` catches every route into it that
    # can see both numbers, so this is the backstop for the one that cannot - a PATCH
    # carrying one depth against a stored other half is checked before the write, and a
    # concurrent edit between that check and the UPDATE lands here.
    "ck_dive_avg_depth_within_max": "Average depth cannot be greater than max depth.",
    # Backstops: `SightingWrite` bounds the count and refuses the pair before anything is written.
    "ck_dive_species_count_positive": "A sighting's count must be at least 1.",
    "ck_dive_species_count_or_abundance": "A sighting carries a count or an abundance band, not both.",
}


def _validate_merged_depth_pair(avg_depth: float | None, max_depth: float | None) -> None:
    """Enforce `avg_depth <= max_depth` on a PATCH's merged result.

    The same shape `patch_course` uses for its date range, and for the same reason:
    `DiveUpdate` cannot see a pair whose other half is already stored, and
    `ck_dive_avg_depth_within_max` would refuse the write with an `IntegrityError` rather
    than a sentence naming the fields.
    """
    try:
        validate_depth_pair(avg_depth, max_depth)
    except ValueError as e:
        raise UnprocessableEntityException(str(e)) from e


async def _resolve_sightings(db: AsyncSession, sightings: list[SightingWrite]) -> list[StoredSighting]:
    """A write's sightings as the join table stores them, or the 422 an unknown species gets.

    No user filter, unlike every other reference a dive write resolves: the species catalog
    is global, so there is no owner to check against. See `resolve_species_ids`.
    """
    species_id_by_uuid = await resolve_species_ids(db=db, species_uuids=[s.species_uuid for s in sightings])
    if species_id_by_uuid is None:
        raise UnprocessableEntityException("Species not found.")
    return [
        StoredSighting(
            species_id=species_id_by_uuid[s.species_uuid], count=s.count, abundance=s.abundance, notes=s.notes
        )
        for s in sightings
    ]


def _fk_error_detail(exc: IntegrityError) -> str:
    """Translate a dive `IntegrityError` into a message worth showing a diver.

    Covers both foreign keys (a trip/course/site/gear item/species/person/tag that vanished
    between validation and insert) and the domain `CheckConstraint`s. Constraint violations surface from the DB
    layer, not Pydantic, so without this the caller would get a raw 500 instead of a
    sentence naming the field.
    """
    msg = str(exc.orig)
    if "dive_trip_id_fkey" in msg:
        return "Trip not found."
    if "dive_course_id_fkey" in msg:
        return "Course not found."
    if "dive_contact_id_fkey" in msg:
        return CONTACT_NOT_FOUND
    if "dive_site_id_fkey" in msg:
        return "Dive site not found."
    if "gear_item_id_fkey" in msg:
        return "Gear item not found."
    if "species_id_fkey" in msg:
        return "Species not found."
    if "person_id_fkey" in msg:
        return PERSON_NOT_FOUND
    if "tag_id_fkey" in msg:
        return TAG_NOT_FOUND
    for constraint, detail in _DIVE_CONSTRAINT_MESSAGES.items():
        if constraint in msg:
            return detail
    return "Invalid reference: a related record does not exist."


_MIXTURE_CONSTRAINT_MESSAGES = {
    "ck_dive_mixture_volume_positive": "Volume must be positive.",
    "ck_dive_mixture_oxygen_range": "Oxygen percentage must be between 0 and 100.",
    "ck_dive_mixture_helium_range": "Helium percentage must be between 0 and 100.",
    "ck_dive_mixture_oxygen_helium_sum": "Oxygen and helium percentages cannot sum to more than 100.",
    "ck_dive_mixture_pressure_order": "End pressure cannot be greater than start pressure.",
    # "above 0", not "between 0 and 350": a diver told the value must be between 0 and 350
    # has been told the 0 they just typed is legal.
    "ck_dive_mixture_start_pressure_range": "Start pressure must be above 0 and at most 350 bar.",
    "ck_dive_mixture_end_pressure_range": "End pressure must be between 0 and 350 bar.",
    "ck_dive_mixture_po2_limit_range": "Gas ppO2 limit must be between 0.4 and 2.0 bar.",
    "ck_dive_mixture_gas_number_non_negative": "Gas number cannot be negative.",
    # Behind `DiveCreateRequest`'s own refusal of a repeated vessel, and the item's delete.
    "ux_dive_mixture_dive_id_gear_item_id": "A gear item can be linked from one cylinder per dive.",
    "dive_mixture_gear_item_id_fkey": "Gear item not found.",
}


_RECORDING_CONSTRAINT_MESSAGES = {
    # Unreachable through any path that exists today, and here for the reason the imported
    # block in `_DIVE_CONSTRAINT_MESSAGES` is: both writers drop an inverted gradient-factor
    # pair before it can reach the column - `recording_shape.shape_deco_model`, which the
    # attach path and the importer both shape a recording with - so a violation would mean
    # it stopped working. Without a message the attach route would answer a 500 to a diver
    # whose file is perfectly importable apart from two numbers, and a reader bug would be
    # invisible in the response.
    "ck_dive_recording_deco_gf_low_within_high": (
        "This file's decompression settings are inconsistent: its low gradient factor is above its high one."
    ),
    # The readouts, on the same terms: `recording_shape.READOUT_BOUNDS` drops every value
    # these would refuse, so a violation is a reader unit bug.
    "ck_dive_recording_cns_start_non_negative": "Imported CNS values must be zero or positive.",
    "ck_dive_recording_cns_end_non_negative": "Imported CNS values must be zero or positive.",
    "ck_dive_recording_otu_start_non_negative": "Imported OTU values must be zero or positive.",
    "ck_dive_recording_otu_end_non_negative": "Imported OTU values must be zero or positive.",
    "ck_dive_recording_surface_pressure_range": "Imported surface pressure must be between 0.4 and 1.2 bar.",
}


def _recording_error_detail(exc: IntegrityError) -> str:
    """As `_fk_error_detail`, for the constraints on a recording's own columns.

    Its own table rather than an entry in the dive one, because the two are reached from
    different routes: a recording's columns are written by the attach path and by logbook
    import, never by a dive body, so a message about them would never be looked up there.
    """
    msg = str(exc.orig)
    for constraint, detail in _RECORDING_CONSTRAINT_MESSAGES.items():
        if constraint in msg:
            return detail
    return "This dive-computer file could not be stored: one of its values is not one this app can hold."


def _mixture_error_detail(exc: IntegrityError) -> str:
    """As `_fk_error_detail`, but for the gas-mixture constraints (oxygen/helium ranges,
    their sum, volume, pressure ordering). Separate because a mixture failure has to name
    the mixture rather than the dive.
    """
    msg = str(exc.orig)
    for constraint, detail in _MIXTURE_CONSTRAINT_MESSAGES.items():
        if constraint in msg:
            return detail
    return "Invalid gas mixture."


async def _after_dive_write(db: AsyncSession, user_id: int) -> None:
    """Bring everything derived from a diver's dives up to date after a committed dive write.

    Gear reads carry each item's `dive_count`; a trip's read counts its dives and the sites
    and species on them, and a site's summarises the dives naming it; a contact's and a
    course's lookup rank by the dives naming them. A write that moves a dive between two of
    any of these names only one in its request, so each family goes whole.
    """
    await recalculate_dive_stats(db=db, user_id=user_id)
    await recalculate_gear_dive_counts(db=db, user_id=user_id)
    await invalidate_dive_caches(user_id)
    await invalidate_gear_caches(user_id)
    await invalidate_trip_caches(user_id)
    await invalidate_dive_site_caches(user_id)
    await invalidate_contact_caches(user_id)
    await invalidate_course_caches(user_id)


async def _after_recordings_write(db: AsyncSession, user_id: int, dive: DiveReadInternal) -> None:
    """Bring what embeds a dive up to date after a committed change to its recordings.

    Its reads embed every recording, so they go. Where the change moved the dive's time - a
    computer that knows its time zone now gives it (`settle_clocks`) - everything a diver's own
    change of the time brings follows too.
    """
    now = (await db.execute(select(Dive.start_time, Dive.utc_offset_minutes).where(Dive.id == dive.id))).one_or_none()
    if now is not None and (now.start_time, now.utc_offset_minutes) != (dive.start_time, dive.utc_offset_minutes):
        await _after_dive_write(db, user_id)
    else:
        await invalidate_dive_caches(user_id)


async def _resolve_vessels(
    db: AsyncSession, mixtures: list[DiveMixtureCreate], *, owner_id: int, dive_id: int | None
) -> dict[uuid_pkg.UUID, int]:
    """The ids of the vessels a request's cylinders link, refusing one that is not the
    caller's and one the request newly links that is typed as something other than a
    cylinder.

    A link is "already carried" when the dive's stored cylinders link the item before this
    write, on any tank (none for a create): rows keep no identity across the replace, so it
    is judged by item, never by position. A carried link passes whatever the item's type is now, so retyping a
    vessel never blocks a save of the dives that link it; an untyped item passes, since the
    format cannot require the type.
    """
    uuids = {mixture.gear_item_uuid for mixture in mixtures if mixture.gear_item_uuid is not None}
    if not uuids:
        return {}
    kinds = await get_gear_item_types_for_user(db, uuids, user_id=owner_id)
    if kinds.keys() != uuids:
        raise UnprocessableEntityException("Gear item not found.")
    carried = set() if dive_id is None else await get_linked_gear_item_ids(db, dive_id)
    for item_uuid, (item_id, item_type) in kinds.items():
        if item_id not in carried and item_type is not None and item_type != GearType.CYLINDER:
            raise UnprocessableEntityException(
                f"Gear item {item_uuid} is not a cylinder; a tank links a gear item of type cylinder."
            )
    return {item_uuid: item_id for item_uuid, (item_id, _) in kinds.items()}


async def _link_updates(db: AsyncSession, values: DiveUpdateRequest, owner_id: int) -> dict[str, int | None]:
    """The `trip_id`/`course_id`/`contact_id` half of a PATCH's update data.

    Both are optional references the caller names by public uuid, and both have to tell an
    explicit `null` (detach) from an omitted key (leave alone) - which is what
    `model_fields_set` answers and the value alone cannot. A uuid that is not the caller's
    own resolves to `None` and is refused, so someone else's stays unprobeable.

    Lifted out of `patch_dive` rather than written inline twice: the second copy is what
    pushed that handler past the complexity ceiling, and two near-identical branches in a
    handler that long is exactly where the next reference would be added to only one of
    them.
    """
    updates: dict[str, int | None] = {}

    if "trip_uuid" in values.model_fields_set:
        if values.trip_uuid is None:
            updates["trip_id"] = None
        else:
            trip_id = await resolve_trip_id_for_user(db=db, trip_uuid=values.trip_uuid, user_id=owner_id)
            if trip_id is None:
                raise UnprocessableEntityException("Trip not found.")
            updates["trip_id"] = trip_id

    if "course_uuid" in values.model_fields_set:
        if values.course_uuid is None:
            updates["course_id"] = None
        else:
            course_id = await resolve_course_id_for_user(db=db, course_uuid=values.course_uuid, user_id=owner_id)
            if course_id is None:
                raise UnprocessableEntityException("Course not found.")
            updates["course_id"] = course_id

    if "contact_uuid" in values.model_fields_set:
        updates["contact_id"] = (
            None
            if values.contact_uuid is None
            else await resolve_contact_reference(db, contact_uuid=values.contact_uuid, user_id=owner_id)
        )

    return updates


async def _get_owned_dive(db: AsyncSession, uuid: uuid_pkg.UUID, current_user: dict) -> DiveReadInternal:
    """Fetch a dive by public uuid and assert the caller owns it.

    Thin wrapper over `fetch_owned_or_raise` - see there for why someone else's row reads
    as a 404 and, in particular, why this must run before any `@cache`-wrapped read
    helper.
    """
    return await fetch_owned_or_raise(
        db=db,
        crud=crud_dives,
        uuid=uuid,
        current_user=current_user,
        schema=DiveReadInternal,
        not_found_message="Dive not found",
    )


async def _hold_dive(db: AsyncSession, dive_id: int, *, for_delete: bool = False) -> None:
    """Hold a dive the route resolved before it writes to it or beneath it - see `hold_or_raise`."""
    await hold_or_raise(db, Dive, dive_id, not_found_message="Dive not found", for_delete=for_delete)


# What one account may have the dive-file reader convert in an hour, across `POST /dive/parse` and
# `POST /dive/{uuid}/recordings`: a diver logging a trip attaches a few dozen files, and each
# conversion holds many times its input in memory. Constants rather than settings, since a setting
# is a row in the self-hosting docs.
DIVE_FILE_READS_PER_USER = 60
DIVE_FILE_READS_WINDOW_SECONDS = 3600


async def _enforce_dive_file_read_limit(user_id: int) -> None:
    await enforce_rate_limit(f"dive-file-read:user:{user_id}", DIVE_FILE_READS_PER_USER, DIVE_FILE_READS_WINDOW_SECONDS)


@router.post("/dive/parse", response_model=ParsedDiveResponse)
async def parse_dive(
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
    file: Annotated[
        UploadFile,
        File(description="One dive-computer file, in any format logbook import reads, recording one dive"),
    ],
) -> ParsedDiveResponse:
    """Upload a dive-computer file and receive the dive it records, as the dive form's values.

    Any format logbook import reads is read here: a file recording one dive by one computer
    prefills the form. Its head decides the format and its name decides nothing. A file of
    several dives, or of one dive recorded by two computers, is a 422 pointing at logbook
    import; a file recording no dive is a 422; a zip is a 415 saying the form takes one file;
    bytes nothing reads are a 415 naming the formats this instance reads.

    Nothing is stored here - the bytes are read and dropped. What comes back alongside the
    dive is a `file_token` attesting that this read happened, naming the format it was read
    as: hand it to `POST /dive/{uuid}/recordings` with the same file, once the dive it
    pre-filled exists, and the export is kept against that dive. So a file the account has
    no room to keep is a 413 here, before it is read, naming the storage used and the limit;
    the dive can still be logged without it.

    `matches` is the second thing that comes back: dives of the caller's whose recordings
    started near this file's, so a form can offer *attach there* instead of logging a
    second dive for a computer the diver was already wearing. It is the **loose** test -
    the start window alone, nearest first - since a form is asking a question, not making a
    decision; the ones flagged `same_recording` passed the much narrower test that says
    this file is a second export of a record that dive already has.

    Rate limited per account, on an hourly budget shared with `POST /dive/{uuid}/recordings`;
    a request over it is a 429.
    """
    await _enforce_dive_file_read_limit(current_user["id"])
    if not file.filename:
        raise BadRequestException("Missing filename")

    content = await read_upload_within_limit(file, MAX_DIVE_FILE_SIZE)
    digest = hashlib.sha256(content).hexdigest()
    await ensure_room_to_attach(db, user_id=current_user["id"], data=content, digest=digest)
    # The thread frees the event loop, not the connection: the account and quota lookups
    # opened a transaction, and nothing they returned is a live ORM object.
    await release_read_transaction(db)
    try:
        # Off the event loop: reading is pure CPU with nothing awaited inside it, and the
        # FIT decoder is pure Python, roughly two orders of magnitude more CPU per byte than
        # the C-accelerated `json`/`expat` the text formats ride on. What bounds the worst
        # case is the reader's own cap on the messages one FIT may hold, which a file under
        # the upload cap can reach and no single dive does.
        format_id, parsed, profile = await run_in_conversion_thread(read_prefill, content)
    except UnsupportedDiveFileError as exc:
        # 415 and 409 stay raw `HTTPException`s - unlike 400/403/404/422, `http_exceptions`
        # has no class for either code.
        raise HTTPException(status_code=415, detail=str(exc)) from exc
    except DiveFileReadError as exc:
        raise UnprocessableEntityException(str(exc)) from exc

    return ParsedDiveResponse(
        **parsed.model_dump(),
        file_token=create_dive_file_token(
            user_uuid=current_user["uuid"],
            sha256=digest,
            parser_key=format_id,
        ),
        matches=await _parse_matches(db, user_id=current_user["id"], parsed=parsed, profile=profile),
    )


def _is_a_day(started_at: str) -> bool:
    try:
        date.fromisoformat(started_at)
    except ValueError:
        return False
    return True


async def _parse_matches(
    db: AsyncSession, *, user_id: int, parsed: ParsedDiveSchema, profile: NormalizedProfile | None
) -> list[ParsedDiveMatch]:
    """The caller's dives this parsed file might belong to, nearest start first.

    Scoped to the caller's own recordings by the query itself - `load_candidates` filters on
    `user_id` - so there is no ownership decision here to get wrong, and no way for the
    window to reach another diver's log.

    A file with no start time matches nothing and the list is empty: every gate is anchored
    on the clock, and a header-only export with no timestamp gives them nothing to compare.
    **Nor does a start that is a day** - a logbook file may state only the date - which
    `fromisoformat` would read as midnight and offer every dive recorded around it; the
    attach path takes a day as no recording's start (`dive_reader.start_of`), and so does
    this.
    """
    if parsed.start_time is None or _is_a_day(parsed.start_time):
        return []
    try:
        start_time, offset_minutes = split_local_start_time(datetime.fromisoformat(parsed.start_time))
    except ValueError:
        # A start `fromisoformat` cannot read. Not a reason to fail the parse - the form
        # still gets its values - just one with no clock to match on.
        return []

    # The recording's own figures, as `RecordingFacts` requires and the attach path passes
    # them - never the dive's, which a reader may have derived over a narrower window.
    duration, max_depth = gate_figures(profile)
    incoming = RecordingFacts(
        device=device_of(parsed.device),
        start_time=start_time,
        utc_offset_minutes=offset_minutes,
        duration=duration,
        max_depth=max_depth,
        sampled_span=None if profile is None else profile.duration,
    )
    # Nearest start first, so a form's default offer is the closest candidate rather than the
    # oldest. Sorted through `start_delta` rather than by a plain subtraction, because that
    # is the one function that knows whether a given pair is comparable as instants or only
    # as wall clocks - and a sort that got it wrong would put an eleven-hour "difference"
    # first for exactly the pair the *Clocks* rule exists for.
    nearest = sorted(
        (
            (delta, candidate)
            for candidate in await load_candidates(db, user_id=user_id, around=start_time)
            if is_same_dive_loose(incoming, candidate.facts)
            and (delta := start_delta(incoming, candidate.facts)) is not None
        ),
        key=lambda pair: pair[0],
    )
    return [
        ParsedDiveMatch(
            dive_uuid=candidate.dive_uuid,
            dive_number=candidate.dive_number,
            started_at=(
                None
                if candidate.facts.start_time is None
                else combine_start_time(candidate.facts.start_time, candidate.facts.utc_offset_minutes)
            ),
            recording_uuid=candidate.uuid,
            device=_match_device(candidate.facts.device),
            same_recording=await is_same_stored_recording(db, incoming, candidate),
        )
        for _, candidate in nearest
    ]


def _match_device(identity: DeviceIdentity) -> ParsedDevice | None:
    """A candidate's device as the response's shape, or `None` when it named nothing.

    Only the members the gates compare survive `DeviceIdentity`, which is deliberate: a form
    naming the match says *which computer*, and firmware is not that.
    """
    if identity.is_empty and identity.dive_number is None:
        return None
    return ParsedDevice(
        brand=identity.brand, model=identity.model, serial=identity.serial, dive_number=identity.dive_number
    )


@router.post(
    "/dive",
    response_model=DiveReadWithMixtures,
    status_code=201,
    dependencies=[Depends(IdempotentCreate(Dive, read="/dive/{uuid}"))],
)
async def write_dive(
    request: Request,
    dive: DiveCreateRequest,
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> DiveReadWithMixtures:
    """Log a dive, together with its gas mixtures, dive sites, gear, sightings, people and tags
    in one request.

    Every referenced trip, training course, contact, dive site, gear item and person must
    belong to the caller: one that doesn't - or doesn't exist - is a 422 naming which. A
    species uuid needs only to exist, the catalog being shared by every account. Dive sites
    keep the order given; index 0 is the primary site, and sightings keep the order they were
    spotted in, each with an optional count or abundance band and a note - a species named
    twice is a 422 naming it, and so is a sighting carrying both a count and a band. `people`
    keeps the diver's order, each with the role the person had; one named twice keeps the
    first. `tags` are names in the diver's order: each is trimmed and is the diver's tag it
    matches once both are case-folded, or a new one, and two that fold to one keep the first
    spelling. A value outside a dive's bounds (a non-positive submerged time, a mixture over
    100%) is also a 422 with the offending field named, and stores nothing: the dive and
    everything on it are saved together or not at all.
    """
    # A reference the caller does not own is a 422 and not a 403: from the caller's side a
    # foreign row and a missing one are the same thing, and a 403 would tell them apart.
    created_dive = await _stage_dive(db, dive, current_user)
    await db.commit()
    return await _read_logged_dive(db, created_dive, dive, current_user)


async def _stage_dive(db: AsyncSession, dive: DiveCreateRequest, current_user: dict) -> DiveReadInternal:
    """Everything `POST /dive` writes, flushed and uncommitted, so a caller can commit
    something else with it."""
    trip_id: int | None = None
    if dive.trip_uuid is not None:
        trip_id = await resolve_trip_id_for_user(db=db, trip_uuid=dive.trip_uuid, user_id=current_user["id"])
        if trip_id is None:
            raise UnprocessableEntityException("Trip not found.")

    course_id: int | None = None
    if dive.course_uuid is not None:
        course_id = await resolve_course_id_for_user(db=db, course_uuid=dive.course_uuid, user_id=current_user["id"])
        if course_id is None:
            raise UnprocessableEntityException("Course not found.")

    contact_id: int | None = None
    if dive.contact_uuid is not None:
        contact_id = await resolve_contact_reference(db, contact_uuid=dive.contact_uuid, user_id=current_user["id"])

    site_id_by_uuid = await resolve_dive_site_ids_for_user(
        db=db, dive_site_uuids=dive.dive_site_uuids, user_id=current_user["id"]
    )
    if site_id_by_uuid is None:
        raise UnprocessableEntityException("Dive site not found.")
    dive_site_ids = [site_id_by_uuid[u] for u in dive.dive_site_uuids]
    await save_named_commons_sites(db, user_id=current_user["id"], dive_site_ids=dive_site_ids)

    gear_id_by_uuid = await resolve_gear_item_ids_for_user(
        db=db, gear_item_uuids=dive.gear_item_uuids, user_id=current_user["id"]
    )
    if gear_id_by_uuid is None:
        raise UnprocessableEntityException("Gear item not found.")
    gear_item_ids = [gear_id_by_uuid[u] for u in dive.gear_item_uuids]

    vessel_ids = await _resolve_vessels(db, dive.mixtures, owner_id=current_user["id"], dive_id=None)

    sightings = await _resolve_sightings(db, dive.sightings)
    people = await resolve_people_references(db, dive.people, user_id=current_user["id"])
    # Created in this transaction, so a dive that fails to write leaves no new tag behind.
    tag_ids = await resolve_tag_ids(db, user_id=current_user["id"], names=dive.tags)

    dive_internal_dict = dive.model_dump(
        exclude={
            "mixtures",
            "dive_site_uuids",
            "gear_item_uuids",
            "sightings",
            "people",
            "tags",
            "trip_uuid",
            "course_uuid",
            "contact_uuid",
        }
    )
    utc_start_time, utc_offset_minutes = split_start_time(dive.start_time)
    dive_internal_dict["start_time"] = utc_start_time
    dive_internal = DiveCreateInternal(
        **dive_internal_dict,
        user_id=current_user["id"],
        trip_id=trip_id,
        course_id=course_id,
        contact_id=contact_id,
        utc_offset_minutes=utc_offset_minutes,
    )
    created_dive = await write_or_422(
        db,
        crud_dives.create(
            db=db, object=dive_internal, commit=False, schema_to_select=DiveReadInternal, return_as_model=True
        ),
        _fk_error_detail,
    )

    dive_id = created_dive.id
    await write_or_422(
        db,
        replace_mixtures_for_dive(
            db=db, dive_id=dive_id, mixtures=dive.mixtures, commit=False, gear_item_ids=vessel_ids
        ),
        _mixture_error_detail,
    )
    await write_or_422(
        db,
        replace_dive_sites_for_dive(db=db, dive_id=dive_id, dive_site_ids=dive_site_ids, commit=False),
        _fk_error_detail,
    )
    await write_or_422(
        db,
        replace_gear_items_for_dive(db=db, dive_id=dive_id, gear_item_ids=gear_item_ids, commit=False),
        _fk_error_detail,
    )
    await write_or_422(
        db, replace_species_for_dive(db=db, dive_id=dive_id, sightings=sightings, commit=False), _fk_error_detail
    )
    if people:
        await write_or_422(
            db, replace_people_for_dive(db=db, dive_id=dive_id, references=people, commit=False), _fk_error_detail
        )
    if tag_ids:
        await write_or_422(
            db, replace_tags_for_dive(db=db, dive_id=dive_id, tag_ids=tag_ids, commit=False), _fk_error_detail
        )
    return created_dive


async def _read_logged_dive(
    db: AsyncSession, created_dive: DiveReadInternal, dive: DiveCreateRequest, current_user: dict
) -> DiveReadWithMixtures:
    """After `_stage_dive`'s commit: what the dive's derivations owe, and the dive as created."""
    await _after_dive_write(db, current_user["id"])

    mixtures = await get_mixtures_for_dive(db=db, dive_id=created_dive.id)
    dive_sites = await get_dive_sites_for_dive(db=db, dive_id=created_dive.id)
    gear_items = await get_gear_items_for_dive(db=db, dive_id=created_dive.id)
    stored_sightings = await get_species_for_dive(db=db, dive_id=created_dive.id)
    stored_people = (await get_people_for_dives(db, [created_dive.id]))[created_dive.id] if dive.people else []
    stored_tags = (await get_tags_for_dives(db, [created_dive.id]))[created_dive.id] if dive.tags else []
    return to_public_dive_with_mixtures(
        created_dive,
        user_uuid=current_user["uuid"],
        trip_uuid=dive.trip_uuid,
        course_uuid=dive.course_uuid,
        contact_uuid=dive.contact_uuid,
        dive_sites=dive_sites,
        gear_items=gear_items,
        mixtures=mixtures,
        sightings=stored_sightings,
        people=stored_people,
        tags=stored_tags,
    )


@router.post(
    "/dive-draft/{uuid}/dive",
    response_model=DiveReadWithMixtures,
    status_code=201,
    dependencies=[Depends(IdempotentCreate(Dive, read="/dive/{uuid}"))],
)
async def log_dive_draft(
    request: Request,
    uuid: uuid_pkg.UUID,
    dive: DiveCreateRequest,
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> DiveReadWithMixtures:
    """Log a dive draft: create the dive exactly as `POST /dive` does, from the full body the
    form now holds, and delete the draft in the same transaction.

    One request, so no client can log the dive and leave its draft behind, or the reverse: a
    dive this refuses - every 422 `POST /dive` gives - leaves the draft as it was. 404 when the
    draft is not the caller's, or has already been logged or discarded. Under an
    `Idempotency-Key`, a repeat answers the dive the first one created, before the draft it
    deleted is looked for.
    """
    draft = await fetch_owned_or_raise(
        db=db,
        crud=crud_dive_drafts,
        uuid=uuid,
        current_user=current_user,
        schema=DiveDraftReadInternal,
        not_found_message=DIVE_DRAFT_NOT_FOUND,
    )
    # First, so a second log of the same draft waits on this row's lock and then finds it gone.
    if (await db.execute(delete(DiveDraft).where(DiveDraft.id == draft.id).returning(DiveDraft.id))).first() is None:
        raise NotFoundException(DIVE_DRAFT_NOT_FOUND)
    created_dive = await _stage_dive(db, dive, current_user)
    await db.commit()
    return await _read_logged_dive(db, created_dive, dive, current_user)


# Every filter has to appear in this key, and every placeholder in it is looked up as a
# **keyword** argument - so a new filter passed positionally raises at key construction rather
# than quietly collapsing two different result sets onto one entry.
@cache(
    key_prefix=(
        "user_{user_id}_dives:page_{page}:items_per_page:{items_per_page}"
        ":trip_{trip_id}:course_{course_id}:site_{dive_site_id}:gear_{gear_item_id}:species_{species_id}"
        ":person_{person_id}:tag_{tag_id}:type_{dive_type}:sort_{sort}"
    ),
    resource_id_name="user_id",
    expiration=60,
)
async def _cached_read_dives(
    request: Request,
    user_id: int,
    user_uuid: uuid_pkg.UUID,
    db: AsyncSession,
    page: int,
    items_per_page: int,
    trip_id: int | None,
    course_id: int | None,
    dive_site_id: int | None,
    gear_item_id: int | None,
    species_id: int | None,
    person_id: int | None,
    tag_id: int | None,
    dive_type: DiveType | None,
    sort: DiveListSort,
) -> dict:
    """Fetches (and caches) a user's paginated dive list.

    This is only ever called after the caller's authorization has already been checked by
    `read_dives` below - it must not be called directly from a route, since the `@cache`
    decorator serves cached responses without re-running any authorization logic.

    Keyed and filtered by internal integer ids (rather than the caller-supplied uuids)
    since those are already known/resolved by the time this is called.
    """
    conditions: list[ColumnElement[bool]] = []
    if trip_id is not None:
        conditions.append(Dive.trip_id == trip_id)
    if course_id is not None:
        conditions.append(Dive.course_id == course_id)
    if dive_site_id is not None:
        # A dive that includes this site among its (possibly several) dive sites.
        conditions.append(at_dive_site(dive_site_id))
    if gear_item_id is not None:
        conditions.append(with_gear_item(gear_item_id))
    if species_id is not None:
        conditions.append(showing_species(species_id))
    if person_id is not None:
        # The dives whose `people` name this person - the rows its `dive_count` counts.
        conditions.append(with_person(person_id))
    if tag_id is not None:
        # And the tag's, likewise.
        conditions.append(with_tag(tag_id))
    if dive_type is not None:
        conditions.append(Dive.type == dive_type.value)

    dives_data = await get_dives_page(
        db,
        user_id=user_id,
        offset=compute_offset(page, items_per_page),
        limit=items_per_page,
        conditions=conditions,
        sort=sort,
    )

    dives_data["data"] = await to_dive_list_items(db, dives_data["data"], user_id=user_id, user_uuid=user_uuid)

    response: dict[str, Any] = paginated_response(crud_data=dives_data, page=page, items_per_page=items_per_page)
    return response


@router.get("/dives", response_model=PaginatedListResponse[DiveListItem])
async def read_dives(
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
    page: PageQuery = 1,
    items_per_page: ItemsPerPageQuery = 10,
    trip_uuid: Annotated[uuid_pkg.UUID | None, Query(description="Only the dives on this trip")] = None,
    course_uuid: Annotated[uuid_pkg.UUID | None, Query(description="Only the dives of this course")] = None,
    dive_site_uuid: Annotated[uuid_pkg.UUID | None, Query(description="Only the dives that include this site")] = None,
    gear_item_uuid: Annotated[
        uuid_pkg.UUID | None, Query(description="Only the dives that used this gear item")
    ] = None,
    species_uuid: Annotated[
        uuid_pkg.UUID | None, Query(description="Only the dives that recorded this species")
    ] = None,
    person_uuid: Annotated[uuid_pkg.UUID | None, Query(description="Only the dives that name this person")] = None,
    tag_uuid: Annotated[uuid_pkg.UUID | None, Query(description="Only the dives carrying this tag")] = None,
    dive_type: Annotated[DiveType | None, Query(alias="type", description="Only dives of this kind")] = None,
    sort: Annotated[
        DiveListSort,
        Query(
            description="`date`, newest first; or `rating`, highest first, every unrated dive after every rated "
            "one and ties newest first"
        ),
    ] = DiveListSort.DATE,
) -> dict:
    """List the caller's dives, each with its trip, course, sites, gear and depth outline -
    newest first, or by rating.

    The `trip_uuid`, `course_uuid`, `dive_site_uuid`, `gear_item_uuid`, `species_uuid`,
    `person_uuid`, `tag_uuid` and `type` filters are combinable, and a uuid naming something
    that doesn't exist or isn't the caller's returns an empty page rather than an error - it
    reveals nothing about whether that resource exists. `dive_site_uuid` matches any dive that
    *includes* the site, since a dive can span several, and `species_uuid` any dive that
    recorded that species, `person_uuid` any dive whose `people` name that person and
    `tag_uuid` any dive carrying that tag. `type` is an exact match on the stored value, and
    one outside the vocabulary is a 422. Out-of-range pagination is clamped, not rejected.
    """
    # A bad `type` is a 422 where a bad uuid is an empty page: a uuid names a resource whose
    # existence must stay unprobeable, while `type` names a member of a closed set the client
    # already has.
    page, items_per_page = clamp_pagination(page, items_per_page)

    trip_id: int | None = None
    if trip_uuid is not None:
        # -1 is a sentinel that can never match a real trip, so filtering safely
        # yields an empty result set for a nonexistent/foreign trip uuid.
        trip_id = await resolve_trip_id_for_user(db=db, trip_uuid=trip_uuid, user_id=current_user["id"]) or -1

    course_id: int | None = None
    if course_uuid is not None:
        # Same -1 sentinel as the trip filter above, for the same reason.
        course_id = await resolve_course_id_for_user(db=db, course_uuid=course_uuid, user_id=current_user["id"]) or -1

    dive_site_id: int | None = None
    if dive_site_uuid is not None:
        site_map = await resolve_dive_site_ids_for_user(
            db=db, dive_site_uuids=[dive_site_uuid], user_id=current_user["id"]
        )
        dive_site_id = (site_map or {}).get(dive_site_uuid, -1)

    gear_item_id: int | None = None
    if gear_item_uuid is not None:
        gear_map = await resolve_gear_item_ids_for_user(
            db=db, gear_item_uuids=[gear_item_uuid], user_id=current_user["id"]
        )
        gear_item_id = (gear_map or {}).get(gear_item_uuid, -1)

    species_id: int | None = None
    if species_uuid is not None:
        # Unlike its two neighbours this resolver takes no `user_id` - the species catalog is
        # global, so there is no owner to compare against (see `resolve_species_ids`). The -1
        # sentinel still applies, and it has to arrive through `(map or {})`: that function
        # returns **`None`, not an empty map**, when any uuid is unknown, so a bare `.get`
        # would raise `AttributeError` and answer 500 on exactly the unknown-uuid case this
        # filter has to answer with an empty page.
        species_map = await resolve_species_ids(db=db, species_uuids=[species_uuid])
        species_id = (species_map or {}).get(species_uuid, -1)

    person_id: int | None = None
    if person_uuid is not None:
        person_map = await resolve_person_ids_for_user(db, [person_uuid], current_user["id"])
        person_id = (person_map or {}).get(person_uuid, -1)

    tag_id: int | None = None
    if tag_uuid is not None:
        tag_id = await resolve_tag_id_for_user(db, tag_uuid=tag_uuid, user_id=current_user["id"]) or -1

    return await _cached_read_dives(
        request,
        user_id=current_user["id"],
        user_uuid=current_user["uuid"],
        db=db,
        page=page,
        items_per_page=items_per_page,
        trip_id=trip_id,
        course_id=course_id,
        dive_site_id=dive_site_id,
        gear_item_id=gear_item_id,
        species_id=species_id,
        person_id=person_id,
        tag_id=tag_id,
        dive_type=dive_type,
        sort=sort,
    )


# -------------- numbering --------------
# All three of these are about the caller's own log as a whole rather than a page of it,
# which is why they sit beside `/user/dive-stats` and `/user/gas-use-history` in shape.
# `services/dive_numbering.py` carries the reasoning for what they do and, more to the
# point, for what they deliberately don't.


@router.get("/dives/next-number", response_model=DiveNumberSuggestion)
async def read_next_dive_number(
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
    start_time: Annotated[
        DiveStartTime,
        Query(description="The start time of the dive being logged, with its UTC offset"),
    ],
) -> DiveNumberSuggestion:
    """The dive number to prefill for a dive starting at `start_time`.

    A suggestion, not a reservation - nothing is held, and the client is free to ignore
    it.
    """
    # Not `@cache`d: it varies by `start_time`, so the keys would fan out per form keystroke
    # to save two narrow indexed queries.
    return await suggest_dive_number(db=db, user_id=current_user["id"], start_time=start_time)


# Keyed under the `user_{id}_dives:` prefix for the same reason as
# `_cached_gas_use_history` in `users.py`: `invalidate_dive_caches()` already sweeps
# `user_{id}_dives:*` after every dive create, update and delete, so this summary drops
# with them rather than being a third pattern to remember there. The renumber endpoint
# below calls that same helper, which is what keeps this from surviving its own fix.
@cache(key_prefix="user_{user_id}_dives:numbering", resource_id_name="user_id", expiration=60)
async def _cached_numbering_summary(request: Request, user_id: int, db: AsyncSession) -> DiveNumberingSummary:
    """Fetches (and caches) a user's dive-numbering summary. Authorization happens in the
    route before this is reached - `@cache` serves a hit without re-checking it.
    """
    return await summarize_numbering(db=db, user_id=user_id)


@router.get("/dives/numbering", response_model=DiveNumberingSummary)
async def read_dive_numbering(
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> DiveNumberingSummary:
    """The state of the caller's dive numbering: its range, its gaps, its duplicates, and
    whether it runs in date order.

    Purely descriptive. Gaps in particular are as often deliberate (a log that continues
    a paper logbook) as accidental, so this reports and the diver decides.
    """
    return await _cached_numbering_summary(request, user_id=current_user["id"], db=db)


@router.post("/dives/renumber", response_model=DiveRenumberResult)
async def renumber_user_dives(
    request: Request,
    values: DiveRenumberRequest,
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> DiveRenumberResult:
    """Renumber the caller's dives consecutively, in chronological order.

    The one place in the app that rewrites numbers a diver entered, and it only ever runs
    when asked. Send `dry_run: true` first for the exact change list without writing.
    """
    result = await renumber_dives(
        db=db,
        user_id=current_user["id"],
        start_at=values.start_at,
        from_start_time=values.from_start_time,
        dry_run=values.dry_run,
    )

    if not result.dry_run and result.changes:
        # Only the dive caches. Unlike every other dive write, this one can't have moved
        # `recalculate_dive_stats`'s figures (count, max depth, total time) or any gear
        # item's `dive_count` - it changed a label on dives that already existed.
        await invalidate_dive_caches(current_user["id"])

    return result


# -------------- recent volumes --------------

_RECENT_VOLUMES_LIMIT = 10

# Under `user_{id}_dives:` like the numbering summary, so the sweep every mixture write
# already runs drops it; `until` is one UTC instant, as the lookups key theirs.
_RECENT_VOLUMES_CACHE_KEY_PREFIX = "user_{user_id}_dives:recent_volumes:until_{until}"


@cache(key_prefix=_RECENT_VOLUMES_CACHE_KEY_PREFIX, resource_id_name="user_id", expiration=60)
async def _cached_recent_volumes(
    request: Request, user_id: int, db: AsyncSession, until: datetime | None
) -> RecentVolumes:
    """Fetches (and caches) a user's recent cylinder volumes. Authorization happens in the
    route before this is reached - `@cache` serves a hit without re-checking it.
    """
    return RecentVolumes(
        volumes=await get_recent_volumes(db, user_id=user_id, bound=until, limit=_RECENT_VOLUMES_LIMIT)
    )


@router.get("/dives/recent-volumes", response_model=RecentVolumes)
async def read_recent_volumes(
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
    until: LookupUntil = None,
) -> RecentVolumes:
    """The distinct cylinder volumes the caller's dives at or before `until` used, the most
    recently used first, at most ten.

    `until` is the edited dive's start, so a back-filled dive is offered the cylinders of its
    own time rather than today's.
    """
    return await _cached_recent_volumes(request, user_id=current_user["id"], db=db, until=lookup_bound(until))


# Keyed `user_{user_id}_dive:{uuid}` rather than the flat `dive_cache:{uuid}` it used to
# be. A dive read embeds its dive sites' and gear items' names, so renaming either has to
# drop the cached dives that reference it - and the renaming endpoint knows only the
# owner's id, not which of their dives are affected. Scoping the key by user is what makes
# `invalidate_dive_caches()` able to express that as a pattern at all.
#
# **This carried a `:v2` shape suffix for a day**, added when the decompression members
# landed and removed once the response cache became namespaced per build
# (`core/utils/cache.py`), which is the same property for every cached response and without
# anyone having to decide to have it. The reasoning is worth keeping even though the suffix
# is gone, because it is what the namespace has to be good enough to replace: every member
# that change added is defaulted - `RecordingRead.mode` and `.deco_model` are
# `Field(default=None)`, and `DiveProfileInfo.channels` was already a plain `list[str]`, so a
# short one still validates. An entry from the previous build therefore replays *cleanly* and
# tells a diver their dive has no mode, no model and four curves, for the whole of the hour
# this key lives. **A wrong answer, not the 500** that a required field with no default
# produces (`day` on `DiveActivityPoint`) - which is the failure a shape check on read would
# catch and this one would not, and why the namespace does not reason about shape at all.
#
# **If a suffix is ever wanted here again, it goes after the colon**, not after an
# underscore. `invalidate_dive_caches` sweeps `user_{id}_dives:*` and `user_{id}_dive:*` -
# two literal patterns rather than one `user_{id}_dive*`, deliberately, so the shorter one
# does not also eat the dive *site* list. A `user_{id}_dive_v2` falls outside both, and
# invalidation would silently stop working on this read.
@cache(key_prefix="user_{user_id}_dive", resource_id_name="uuid", resource_id_type=uuid_pkg.UUID)
async def _cached_read_dive(
    request: Request, user_id: int, uuid: uuid_pkg.UUID, owner_uuid: uuid_pkg.UUID, db: AsyncSession
) -> DiveReadWithMixtures:
    """Fetches (and caches) a single dive by uuid.

    Like `_cached_read_dives`, this must only be called after authorization has already
    been checked, since `@cache` can serve a cached response without re-checking it.
    `user_id` is always the dive's owner (the route rejects anyone else), so it both
    scopes the cache key and can't be used to read another user's dive.
    """
    return await load_dive_detail(db, user_id=user_id, owner_uuid=owner_uuid, uuid=uuid)


@router.get("/dive/{uuid}", response_model=DiveReadWithMixtures)
async def read_dive(
    request: Request,
    uuid: uuid_pkg.UUID,
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> DiveReadWithMixtures:
    """Return a single dive with its mixtures, sites, gear, sightings, people, tags and recordings.

    404 when no such dive exists - and the same 404 when it belongs to another user, so
    someone else's uuid stays unprobeable.

    `recordings` is what recorded the dive, in order, the first primary. Each carries its
    device, its own start, the files it was read from and a summary of its samples - the
    samples themselves are not included, `GET /dive/{uuid}/recording/{rid}/profile` serving
    those separately since they are far larger than the rest of the dive put together.
    """
    await _get_owned_dive(db, uuid, current_user)

    return await _cached_read_dive(
        request, user_id=current_user["id"], uuid=uuid, owner_uuid=current_user["uuid"], db=db
    )


# Keyed `user_{id}_dives:neighbors:{uuid}` - under the *list* prefix rather than the
# `user_{id}_dive:` one a per-dive read would suggest, and for the reason `_cached_dive_activity`
# gives: this answer is about a dive's place among the others, so it goes stale when any
# of the owner's dives moves, not when this one changes. `invalidate_dive_caches()`
# already sweeps `user_{id}_dives:*` on every dive create, update and delete, which is
# exactly that set of events, so this needed no invalidation change of its own.
#
# The default hour rather than the 60s its siblings under this prefix use, and for the
# reason `_cached_read_dive` takes the default too: those are series a dashboard polls,
# where a short TTL is a cheap second line behind the invalidation, while this is a
# per-dive answer that only a dive write can change - and every one of those sweeps the
# prefix.
#
# Same authorization caveat as every `@cache`d helper here: a hit skips the body, so this
# must only ever be called after the route below has established the caller owns the dive.
@cache(key_prefix="user_{user_id}_dives:neighbors", resource_id_name="uuid", resource_id_type=uuid_pkg.UUID)
async def _cached_read_dive_neighbors(
    request: Request, user_id: int, uuid: uuid_pkg.UUID, start_time: datetime, dive_id: int, db: AsyncSession
) -> DiveNeighbors:
    """Fetches (and caches) one dive's chronological neighbours. `uuid` is here to key the
    cache - the query itself runs off the `(start_time, dive_id)` position the route
    already resolved.
    """
    return await find_dive_neighbors(db=db, user_id=user_id, start_time=start_time, dive_id=dive_id)


@router.get("/dive/{uuid}/neighbors", response_model=DiveNeighbors)
async def read_dive_neighbors(
    request: Request,
    uuid: uuid_pkg.UUID,
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> DiveNeighbors:
    """Return the dives immediately before and after this one in the caller's own log.

    Enough of each to link to it and tell the two apart - uuid, number, start time, max depth
    and submerged time - so a dive page can offer prev/next, or a choice between the two,
    without fetching either dive. `max_depth` is null where the dive has none recorded.
    `previous` is the one logged earlier and `next` the one logged later, which is the
    reverse of `GET /dives`, where the list runs newest first. Either is null at the ends
    of the log.

    Always the whole log: the `trip_uuid`/`course_uuid`/`dive_site_uuid`/`gear_item_uuid` filters on
    `GET /dives` have no counterpart here, so walking prev/next from a dive opened out of a
    filtered list leaves that filter behind at the first step.

    Chronology is `start_time`, never `dive_number`, and only the caller's own dives are ever
    neighbours. A dive that does not exist and one that belongs to another account are the
    same 404, exactly as `GET /dive/{uuid}`.
    """
    # Chronology by `start_time` and not `dive_number`: `services/dive_numbering.py` has why.
    dive = await _get_owned_dive(db, uuid, current_user)

    return await _cached_read_dive_neighbors(
        request, user_id=current_user["id"], uuid=uuid, start_time=dive.start_time, dive_id=dive.id, db=db
    )


@router.patch("/dive/{uuid}")
async def patch_dive(
    request: Request,
    uuid: uuid_pkg.UUID,
    values: DiveUpdateRequest,
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> dict[str, str]:
    """Partially update a dive; omitted fields are left untouched.

    404 unless the caller owns it, exactly as for a dive that doesn't exist. The
    list-valued fields - `mixtures`, `dive_site_uuids`, `gear_item_uuids`, `sightings`,
    `people`, `tags` - are replaced wholesale when present, not merged, so sending a shorter
    list removes the difference and omitting the key entirely leaves it alone. Passing `null`
    for `trip_uuid` detaches the dive from its trip, which is distinct from omitting the key.
    Passing `null` for `course_uuid` detaches it from its training course the same way, and
    `null` for `contact_uuid` from its contact. Referencing anything the caller doesn't own
    is a 422, as is a value outside a dive's bounds, and either leaves the stored dive
    exactly as it was.

    `start_time` normally has to carry a UTC offset. The exception is a dive whose offset
    is already unknown - an imported dive whose source recorded none - where an offsetless
    value like `2026-04-17T11:49:23` is accepted and leaves the offset unknown, so the wall
    clock stays editable without inventing one. Sending an offsetless value for a dive that
    *has* an offset is a 422: an update may preserve that state but never create it.

    A bare date like `2026-04-17` follows the same rule one level down: accepted only for a
    dive whose time of day is already unknown, keeping it so, and a 422 for any other. Any
    date-time ends that state.
    """
    db_dive = await _get_owned_dive(db, uuid, current_user)
    await _hold_dive(db, db_dive.id)
    owner_id = db_dive.user_id

    update_data = values.model_dump(
        exclude={
            "mixtures",
            "dive_site_uuids",
            "gear_item_uuids",
            "sightings",
            "people",
            "tags",
            "trip_uuid",
            "course_uuid",
            "contact_uuid",
        },
        exclude_unset=True,
    )

    # Keyed off `model_fields_set`, matching the reference branches in `_link_updates`,
    # so every optional-field branch on this path reads the same way. `DiveUpdate` rejects an
    # explicit null for `start_time` (the column is `NOT NULL`), so a field that is set
    # is always a real datetime here - which is what stops a null slipping past this
    # branch into the update and leaving `utc_offset_minutes` describing the *old* time.
    #
    # The offset and time-of-day rules are the stored dive's to answer, which is why they
    # are here and not on `DiveUpdate`: an offsetless value or a bare date preserves a state
    # the dive is already in and is refused on one that is not. See
    # `core/utils/datetime_offset.py`.
    if "start_time" in values.model_fields_set and values.start_time is not None:
        try:
            utc_start_time, utc_offset_minutes, date_only = split_updated_start_time(
                values.start_time, db_dive.utc_offset_minutes, db_dive.start_date_only
            )
        except ValueError as e:
            raise UnprocessableEntityException(str(e)) from e
        update_data["start_time"] = utc_start_time
        update_data["utc_offset_minutes"] = utc_offset_minutes
        update_data["start_date_only"] = date_only

    # Against the *merged* pair, since a PATCH may carry either depth alone - the case
    # neither `DiveUpdate`'s validator nor `DiveCreate`'s can see.
    _validate_merged_depth_pair(
        values.avg_depth if "avg_depth" in values.model_fields_set else db_dive.avg_depth,
        values.max_depth if "max_depth" in values.model_fields_set else db_dive.max_depth,
    )

    update_data.update(await _link_updates(db, values, owner_id))

    # A different value for a field the fetch filled is the diver's and clears its mark; an
    # empty one, from a form loaded before the fill arrived, leaves the fill standing.
    await apply_diver_edits(db, db_dive.id, db_dive.model_dump(), update_data)

    dive_site_ids: list[int] | None = None
    if values.dive_site_uuids is not None:
        site_id_by_uuid = await resolve_dive_site_ids_for_user(
            db=db, dive_site_uuids=values.dive_site_uuids, user_id=owner_id
        )
        if site_id_by_uuid is None:
            raise UnprocessableEntityException("Dive site not found.")
        dive_site_ids = [site_id_by_uuid[u] for u in values.dive_site_uuids]
        await save_named_commons_sites(db, user_id=owner_id, dive_site_ids=dive_site_ids)

    gear_item_ids: list[int] | None = None
    if values.gear_item_uuids is not None:
        gear_id_by_uuid = await resolve_gear_item_ids_for_user(
            db=db, gear_item_uuids=values.gear_item_uuids, user_id=owner_id
        )
        if gear_id_by_uuid is None:
            raise UnprocessableEntityException("Gear item not found.")
        gear_item_ids = [gear_id_by_uuid[u] for u in values.gear_item_uuids]

    vessel_ids = (
        {}
        if values.mixtures is None
        else await _resolve_vessels(db, values.mixtures, owner_id=owner_id, dive_id=db_dive.id)
    )

    sightings = None if values.sightings is None else await _resolve_sightings(db, values.sightings)

    people = None if values.people is None else await resolve_people_references(db, values.people, user_id=owner_id)

    tag_ids = None if values.tags is None else await resolve_tag_ids(db, user_id=owner_id, names=values.tags)

    dive_id = db_dive.id

    if update_data:
        await write_or_422(db, crud_dives.update(db=db, object=update_data, uuid=uuid, commit=False), _fk_error_detail)
    if values.mixtures is not None:
        await write_or_422(
            db,
            replace_mixtures_for_dive(
                db=db, dive_id=dive_id, mixtures=values.mixtures, commit=False, gear_item_ids=vessel_ids
            ),
            _mixture_error_detail,
        )
    if dive_site_ids is not None:
        await write_or_422(
            db,
            replace_dive_sites_for_dive(db=db, dive_id=dive_id, dive_site_ids=dive_site_ids, commit=False),
            _fk_error_detail,
        )
    if gear_item_ids is not None:
        await write_or_422(
            db,
            replace_gear_items_for_dive(db=db, dive_id=dive_id, gear_item_ids=gear_item_ids, commit=False),
            _fk_error_detail,
        )
    if sightings is not None:
        await write_or_422(
            db, replace_species_for_dive(db=db, dive_id=dive_id, sightings=sightings, commit=False), _fk_error_detail
        )
    if people is not None:
        await write_or_422(
            db, replace_people_for_dive(db=db, dive_id=dive_id, references=people, commit=False), _fk_error_detail
        )
    if tag_ids is not None:
        await write_or_422(
            db, replace_tags_for_dive(db=db, dive_id=dive_id, tag_ids=tag_ids, commit=False), _fk_error_detail
        )

    if (
        update_data
        or values.mixtures is not None
        or dive_site_ids is not None
        or gear_item_ids is not None
        or sightings is not None
        or people is not None
        or tag_ids is not None
    ):
        await db.commit()
        await _after_dive_write(db, owner_id)

    return {"message": "Dive updated"}


@router.delete("/dive/{uuid}")
async def erase_dive(
    request: Request,
    uuid: uuid_pkg.UUID,
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> dict[str, str]:
    """Delete a dive, and every recording and export stored against it.

    404 unless the caller owns it, exactly as for a dive that doesn't exist. The exports go
    for good, so the same file can be imported again into a fresh dive.
    """
    db_dive = await _get_owned_dive(db, uuid, current_user)
    await _hold_dive(db, db_dive.id, for_delete=True)
    owner_id = db_dive.user_id

    await delete_dive(db, dive_id=db_dive.id)
    await db.commit()
    await _after_dive_write(db, owner_id)

    return {"message": "Dive deleted"}


# Keyed `user_{id}_dives:merge_candidates:{uuid}`, under the list prefix for the neighbours'
# reason: the answer is about a dive's place among the others, so any write to any of the
# owner's dives can move it, and `invalidate_dive_caches()` sweeps exactly that prefix on every
# one. Same authorization caveat as every `@cache`d helper here.
@cache(key_prefix="user_{user_id}_dives:merge_candidates", resource_id_name="uuid", resource_id_type=uuid_pkg.UUID)
async def _cached_read_dive_merge_candidates(
    request: Request, user_id: int, uuid: uuid_pkg.UUID, dive_id: int, db: AsyncSession
) -> DiveMergeCandidates:
    """Fetches (and caches) the dives a merge of one dive is offered over. `uuid` keys the
    cache; the query runs off the id the route already resolved."""
    return await find_merge_candidates(db, user_id=user_id, dive_id=dive_id)


@router.get("/dive/{uuid}/merge-candidates", response_model=DiveMergeCandidates)
async def read_dive_merge_candidates(
    request: Request,
    uuid: uuid_pkg.UUID,
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> DiveMergeCandidates:
    """Return the dives a merge of this dive is offered over, and which are likely one dive.

    A dive computer ends a dive once its diver has been at the surface for a while, so a dive
    with time at the surface reaches the log as several. `dives` is the run of the caller's dives
    holding this one, earliest first, this dive's own row among them: every dive with less than
    an hour at the surface between it and the dives before it. Only dives with a dive-computer
    recording are listed or end a run; a dive entered by hand has an empty list. A run longer
    than 100 dives is cut to the 100 nearest this one.

    Each row carries what `GET /dive/{uuid}/neighbors` gives a neighbour, the surface time before
    it, its place on one time axis the rows share, and the device and depth outline a
    `GET /dives` row draws. Times are measured between the dives' recordings, on the instants
    they record where every recording records a UTC offset and on their wall clocks where any
    does not.

    `likely_same_dive` marks the dives likely the same dive as this one: no more than 20 minutes
    at the surface between each and the one before, with a freedive never one of several.
    `merge_suggested` is true where at least two rows are, until `POST /dive/{uuid}/keep-separate`
    is called on this dive.

    A dive another computer recorded of this one is listed and marked likely the same dive
    however far apart the two clocks are: one holding a recording whose depth line is the same
    line as one of this dive's recordings, and no recording of that recording's computer. Of
    several such dives of one computer, only the one nearest in time is. Where its clock reads
    7.5 minutes or more from this dive's, it is placed on this dive's clock, over this dive, and
    its row's `clock_ahead` says how far its clock reads ahead; every other row's is 0. Rows
    stand in the order of their places.

    The answer is cached, and any write to any of the caller's dives drops it. A dive that does
    not exist and one that belongs to another account are the same 404, exactly as
    `GET /dive/{uuid}`.
    """
    dive = await _get_owned_dive(db, uuid, current_user)

    return await _cached_read_dive_merge_candidates(
        request, user_id=current_user["id"], uuid=uuid, dive_id=dive.id, db=db
    )


@router.post("/dive/{uuid}/keep-separate", response_model=DiveMergeCandidates)
async def keep_dives_separate(
    request: Request,
    uuid: uuid_pkg.UUID,
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> DiveMergeCandidates:
    """Stop suggesting that this dive and the dives likely the same dive be merged.

    Records the time on this dive and on every dive `GET /dive/{uuid}/merge-candidates` marks
    `likely_same_dive`, and answers that read as it now stands, its `merge_suggested` false.
    Nothing clears it: a dive that arrives later beside them is not kept separate, so its own
    read suggests the merge again. The rows listed and `likely_same_dive` do not change, and the
    dives can still be merged. Calling it again succeeds and changes no answer.

    404 when the dive does not exist or belongs to another account, exactly as `GET /dive/{uuid}`.
    """
    dive = await _get_owned_dive(db, uuid, current_user)
    await _hold_dive(db, dive.id)
    owner_id = dive.user_id

    await keep_separate(db, user_id=owner_id, dive_id=dive.id)
    await db.commit()
    await invalidate_dive_caches(owner_id)

    return await _cached_read_dive_merge_candidates(request, user_id=owner_id, uuid=uuid, dive_id=dive.id, db=db)


@router.post("/dives/merge", response_model=DiveMergeResult)
async def merge_dives(
    request: Request,
    values: DiveMergeRequest,
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> DiveMergeResult:
    """Fold several of your dives into one. **Not reversible.**

    For a dive a dive computer logged in pieces: it ends a dive once its diver has been at the
    surface for a while, or when it shuts down, and import never folds one computer's records of
    one dive. Merging them is the diver's call. From 2 to 100 dives, in any order.

    **The earliest dive survives**, by the clock rule import matching uses: by instant where every
    dive records a UTC offset, by wall clock where any does not. Dives two computers recorded of
    one dive, whose depth lines agree while their clocks are 7.5 minutes or more apart, are placed
    where their lines agree, as the merge list places them, so the dive that list shows first
    survives. The others are absorbed in that order.
    Each one's recordings, files, sites, gear, species, people, tags and notes move onto the
    surviving dive, its notes under a heading naming its number, and its cylinders fill the
    blanks of the ones the dives share and join the list where the surviving dive lacks them;
    the dive itself is deleted, no read finds it again and nothing here can be undone. Its uuid
    is the surviving dive's to an import and to `POST /dive-computers/known-dives`: a file or a
    document of a merged-away dive adds no dive.

    **Each recording that arrives folds into the surviving dive's recording of the same
    computer, or is appended.** One computer's records fold into a single recording: each
    record's samples are offset by the delta between its own start and the earliest record's -
    the *recordings'* starts, never the dives' - and every stretch where the computer was off
    stays an empty stretch, with no surface samples invented to bridge it. Whatever files the
    records kept stay downloadable on the one recording, and the folded samples are marked as a
    merge: nothing on this server can produce them again from those files. A recording of a
    computer the surviving dive holds no recording of, or one with no start to place it by, is
    appended after the others, so a dive worn on two computers ends with a recording for each.
    The surviving dive's primary recording stays first. A fold's records run one after the
    other, so it starts on the earliest record's CNS, OTU and tank pressures and ends on the
    latest's; where two computers' folds give one tank its pressures, the primary recording's
    stand.

    Where its primary recording took part in a fold, the surviving dive takes the time in the
    water and the average depth those folded samples hold, a stretch the computer was off
    counting only when it went off in the water; otherwise both stand as the surviving dive had
    them. Either way its maximum depth is the deepest any of its recordings reached, and another
    computer's cylinder numbering is mapped onto this dive's own list. Each recording's
    `clock_ahead` is worked out again, and where the surviving dive's time was a computer's
    whose clock read ahead or behind, it moves onto the clock of the one that knows its time zone.

    404 when any uuid is not a live dive of yours, exactly as for a dive that does not exist. 422
    when fewer than 2 or more than 100 uuids are given or one is given twice, when any dive was
    entered by hand and has no recording to fold, or when the surviving dive's average depth is
    deeper than anything the merged recordings actually reached. A refused request changes
    nothing.
    """
    dives = [await _get_owned_dive(db, uuid, current_user) for uuid in values.dive_uuids]
    # In one order whichever order the request named them in, so two merges sharing a dive
    # cannot each hold one the other waits on.
    for dive_id in sorted(dive.id for dive in dives):
        await _hold_dive(db, dive_id, for_delete=True)

    try:
        merged = await dive_merge.merge_dives(db, dives)
    except DiveNotMergeableError as exc:
        await db.rollback()
        raise UnprocessableEntityException(str(exc)) from exc
    except IntegrityError as exc:
        await db.rollback()
        raise UnprocessableEntityException(_fk_error_detail(exc)) from exc

    await db.commit()

    owner_id = dives[0].user_id
    await _after_dive_write(db, owner_id)

    return DiveMergeResult(
        dive=await _cached_read_dive(
            request, user_id=owner_id, uuid=merged.survivor_uuid, owner_uuid=current_user["uuid"], db=db
        ),
        removed_dive_uuids=list(merged.removed_uuids),
    )


# -------------- recordings, and the files behind them --------------
# A dive's files are attached in a second request rather than riding along with
# `POST /dive`: that endpoint takes a JSON `DiveCreateRequest` (which is `extra="forbid"`),
# and turning the one resource-creating route in the app into a multipart one to carry an
# optional attachment is a poor trade.
#
# **`PUT /dive/{uuid}/file` is gone, and so are the three routes beside it.** They were
# whole-slot replace over a slot that no longer exists: a dive holds an ordered list of
# recordings and each holds a list of files, so there is nothing left for a `PUT` to
# replace. What they became:
#
#   PUT    /dive/{uuid}/file            ->  POST   /dive/{uuid}/recordings
#   GET    /dive/{uuid}/file            ->  GET    /dive/{uuid}/file/{fid}
#   DELETE /dive/{uuid}/file            ->  DELETE /dive/{uuid}/file/{fid}
#   GET    /dive/{uuid}/profile         ->  GET    /dive/{uuid}/recording/{rid}/profile
#
# `POST` rather than `PUT` on the first, deliberately: attaching is no longer idempotent in
# the HTTP sense - the same bytes twice are still a no-op, but two *different* files are two
# additions rather than a replacement - and a `PUT` that appended would be a lie about the
# method. Nothing was deployed anywhere when this was written and the web client moved in the
# same change, so nothing is aliased.


@router.post("/dive/{uuid}/recordings", response_model=RecordingRead, status_code=201)
async def write_dive_recording(
    request: Request,
    uuid: uuid_pkg.UUID,
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
    file: Annotated[UploadFile, File(description="A dive-computer export of this dive")],
    file_token: Annotated[str, Form(description="The `file_token` returned by `POST /dive/parse` for this file")],
) -> RecordingRead:
    """Attach a dive-computer export to this dive, in the recording it belongs to.

    `file_token` is what admits the file: the one `POST /dive/parse` returned to this
    account for these exact bytes, else a 422. 404 unless the caller owns the dive, exactly
    as for a dive that doesn't exist.

    Returns the **recording** the file landed in, not just the file, since which of them it
    landed in is the server's decision. A file whose device
    and start match one of this dive's existing recordings is a second export of that same
    record (the same computer's JSON and FIT, say) and fills its blanks without overwriting
    anything; anything else is a second computer and gets a recording of its own, appended
    after the last - or, where both computers name a serial and the new one comes before the
    primary recording's in `GET /dive-computers`, made the primary, as
    `PATCH /dive/{uuid}/recording/{rid}` with `{"primary": true}` makes it. Either way the
    recording's cylinders may fill blank members of the dive's cylinders they pair with, and
    never overwrite one. The file that creates the dive's first
    recording fills none: the form has already saved its cylinders. The dive's entry and exit
    fixes are derived again from all its files, each the first of them that has one.

    The same bytes twice is a no-op returning the recording they are already in. Bytes
    already stored against *another* dive of this account are a 409 naming it: the realistic
    cause is logging one export as two dives. A 409 that asks for a retry means another
    upload to this dive changed its recordings while this one was in flight. A value in the
    file this instance cannot store is a 422 naming the field.

    Rate limited per account, on an hourly budget shared with `POST /dive/parse`; a request
    over it is a 429.
    """
    await _enforce_dive_file_read_limit(current_user["id"])
    # The token proves this server parsed these exact bytes for this account, so the route
    # neither re-parses nor has to trust that an arbitrary upload is a dive log at all.
    db_dive = await _get_owned_dive(db, uuid, current_user)

    try:
        stored = await store_recording_file(
            db=db,
            user_id=current_user["id"],
            user_uuid=current_user["uuid"],
            dive_id=db_dive.id,
            upload=file,
            file_token=file_token,
        )
    except InvalidDiveFileTokenError as exc:
        raise UnprocessableEntityException(str(exc)) from exc
    except DiveFileAlreadyLinkedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except DiveFileConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except DiveGoneError as exc:
        raise NotFoundException("Dive not found") from exc
    except IntegrityError as exc:
        # A value the shaping let through and the database will not take. Every writable
        # column here is filled from a file rather than from a body, so this is a reader bug
        # rather than a diver's mistake - but a 500 would say nothing at all, and the message
        # names the field so the file can be reported.
        raise UnprocessableEntityException(_recording_error_detail(exc)) from exc

    # The re-derivation rewrites the dive's cylinders, which name the vessels a gear item's
    # figures count.
    await recalculate_gear_dive_counts(db=db, user_id=current_user["id"])
    # Dive reads embed every recording, its files' metadata *and* the summary of the profile
    # extracted from them, so they're now stale.
    await _after_recordings_write(db, current_user["id"], db_dive)
    await invalidate_gear_caches(current_user["id"])

    # Read back after the write rather than returned from it: the response is the *recording*
    # - its device, its files, its profile summary - and assembling that is this layer's job
    # rather than the storage service's. A caller that got only the file back would have to
    # issue this very query itself to render anything.
    recordings = (await get_recordings_for_dives(db=db, dive_ids=[db_dive.id])).get(db_dive.id, [])
    return next(recording for recording in recordings if any(file.uuid == stored.file_uuid for file in recording.files))


@router.get("/dive/{uuid}/file/{fid}")
async def read_dive_file(
    request: Request,
    uuid: uuid_pkg.UUID,
    fid: uuid_pkg.UUID,
    current_user: Annotated[dict, Depends(get_downloading_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
    v: Annotated[
        str | None,
        Query(description="Opaque cache-busting version token; ignored by the server"),
    ] = None,
) -> Response:
    """Serve one of a dive's stored exports back to its owner, as an attachment.

    `fid` is the file's own uuid, from the dive's `recordings[].files[]`. 404 unless the
    caller owns the dive, and 404 again for a uuid that is not one of *this* dive's files,
    whether it exists elsewhere or not.

    The response carries an `ETag`, and a request whose `If-None-Match` names it is a 304.
    It is cacheable by the caller alone for five minutes; `v` is ignored by the server, so
    a client varies it to give each version its own cache entry.
    """
    # Not `@cache`d, for the same reason as the certification card download: Redis here holds
    # serialized API responses, and parking multi-megabyte binaries in it would evict
    # everything else the cache exists for. The `ETag`/`If-None-Match` pair does the
    # equivalent job in the browser.
    db_dive = await _get_owned_dive(db, uuid, current_user)

    try:
        file_id, _ = await resolve_dive_file(db=db, dive_id=db_dive.id, uuid=fid)
    except DiveFileNotFoundError as exc:
        raise NotFoundException(str(exc)) from exc

    # Check the hash before loading the bytes, so a conditional request costs one narrow
    # query rather than a full read that gets thrown away.
    sha256 = await get_dive_file_sha256(db=db, file_id=file_id)
    if sha256 is None:
        raise NotFoundException("This dive has no such file")

    etag = f'"{sha256}"'
    if request.headers.get("if-none-match") == etag:
        return not_modified(etag, cache_control="private, max-age=300")

    file = await load_dive_file(db=db, file_id=file_id)
    if file is None:
        raise NotFoundException("This dive has no such file")

    # `attachment`, not `inline`: a browser navigating here with a download ticket must save
    # the file under its name, and XML opened in a tab at the app's own origin is exactly
    # what we don't want. `private` because this is one diver's
    # file and no shared cache should keep a copy; the `ETag` makes re-validation after 5
    # minutes cheap.
    return stored_bytes_response(
        file.data,
        media_type=file.content_type,
        etag=etag,
        cache_control="private, max-age=300",
        disposition=content_disposition_attachment(file.original_filename, default="dive-file"),
    )


@router.get("/dive/{uuid}/recording/{rid}/profile", response_model=RecordingProfileRead)
async def read_dive_profile(
    request: Request,
    uuid: uuid_pkg.UUID,
    rid: uuid_pkg.UUID,
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
    v: Annotated[
        str | None,
        Query(description="Opaque cache-busting version token; ignored by the server"),
    ] = None,
) -> Response | RecordingProfileRead:
    """Serve one recording's per-sample curves and the events alongside them.

    404 unless the caller owns the dive, and 404 again when the dive has no such recording
    or the recording has no profile.

    Its channels: what its sensors read - depth, deco ceiling, temperature, per-cylinder tank
    pressure and the diver's heart rate - and what its computer worked out from them - the
    no-decompression clock, the time to surface, the computed ppO2, the CNS clock and the two
    gradient factors. A recording carries whichever of them its files recorded, and `channels`
    on the dive read says which without fetching the samples.

    Per **recording**, not per dive: a diver on two computers has two profiles of one dive
    and neither is a version of the other. `rid` is the recording's uuid, from the dive's
    `recordings[]`; the first of those is the primary one, which is what a client showing a
    single chart should draw. The `times` are elapsed milliseconds from that recording's own
    `started_at`, which is why a recording carries a start of its own.

    `provenance` says where the samples came from - read off this recording's files,
    supplied by an imported document, or folded from a computer's records by a merge. The same
    value rides `recordings[].profile` on `GET /dive/{uuid}`, so a client that has the dive
    read already need not fetch the samples to ask.

    `dive_end_time` says where the dive ends on the axis, short of `duration` by the minutes
    a computer goes on recording at the surface. The samples run to `duration` all the same.

    The response carries an `ETag` that changes whenever the samples do, and a request whose
    `If-None-Match` names it is a 304. It is cacheable by the caller alone for five minutes;
    `v` is ignored by the server, so a client varies it with the profile's `uuid` and
    `updated_at` to give a re-extraction or a relabel its own cache entry.
    """
    # Not `@cache`d, and for a sharper reason than the file route above. A profile's samples
    # change only when its row is rewritten, and its `ETag` carries the row's own identity,
    # which every rewrite renews - the ideal `ETag` case and the worst Redis case: every dive
    # cache key lives under `user_{id}_dive*` and `invalidate_dive_caches` sweeps the lot on
    # every dive edit and every dive-site or gear rename - none of which can change a profile.
    # Caching it would mean evicting and refetching tens of KB per dive for nothing.
    db_dive = await _get_owned_dive(db, uuid, current_user)

    try:
        recording_id = await resolve_recording(db=db, dive_id=db_dive.id, uuid=rid)
    except RecordingNotFoundError as exc:
        raise NotFoundException(str(exc)) from exc

    # The version before the payload, so a conditional request costs one two-column query
    # rather than decoding tens of KB of JSONB only to throw it away.
    version = await get_profile_version(db=db, recording_id=recording_id)
    if version is None:
        raise NotFoundException("This recording has no profile")

    etag = f'"{version}"'
    if request.headers.get("if-none-match") == etag:
        return not_modified(etag, cache_control="private, max-age=300")

    profile = await load_profile(db=db, recording_id=recording_id)
    if profile is None:
        raise NotFoundException("This recording has no profile")

    # Set here rather than left to `ClientCacheMiddleware`, which never overrides a
    # `Cache-Control` an endpoint set for itself.
    response = JSONResponse(content=jsonable_encoder(to_recording_read_schema(profile)))
    response.headers["Cache-Control"] = "private, max-age=300"
    response.headers["ETag"] = etag
    return response


@router.delete("/dive/{uuid}/file/{fid}")
async def erase_dive_file(
    request: Request,
    uuid: uuid_pkg.UUID,
    fid: uuid_pkg.UUID,
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> dict[str, str]:
    """Delete one stored export, leaving the dive itself.

    404 unless the caller owns the dive, exactly as for a dive that doesn't exist, and 404
    again when the dive has no such file - so this is not idempotent: a repeat delete reports
    the absence rather than succeeding quietly.

    **What goes with the file is what was only ever read off it**, and how much that is depends on
    what is left. The recording's profile and readouts are re-derived from its remaining files, and
    the dive's entry and exit fixes from the files the dive still holds, each the first of them that
    has one, else none. A recording whose last file goes normally goes with it. The exception is a
    recording whose profile no file could re-yield - one a merge produced, or one a document
    supplied - which survives its last file's deletion along with its samples.

    The dive keeps everything that went through the form, its cylinders included.
    """
    db_dive = await _get_owned_dive(db, uuid, current_user)
    await _hold_dive(db, db_dive.id)

    try:
        file_id, _ = await resolve_dive_file(db=db, dive_id=db_dive.id, uuid=fid)
        await delete_dive_file(db=db, file_id=file_id)
    except DiveFileNotFoundError as exc:
        raise NotFoundException(str(exc)) from exc

    await _after_recordings_write(db, current_user["id"], db_dive)
    return {"message": "Dive file deleted"}


@router.delete("/dive/{uuid}/recording/{rid}")
async def erase_dive_recording(
    request: Request,
    uuid: uuid_pkg.UUID,
    rid: uuid_pkg.UUID,
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> dict[str, str]:
    """Delete a whole recording - its files, its samples and what was derived from them.

    The only way to remove a recording that holds no files, which is what logbook import
    creates from a document or from a file it does not keep, and what a merge can leave
    behind: there is no file whose deletion would take it.

    Removing the primary recording promotes the next one. The dive's entry and exit fixes are
    derived again from the files it still holds, cleared where none has one if this recording
    held files, and kept if it held none - removing no file, the deletion has no position to
    take away. The remaining recordings' `clock_ahead` is worked out again. 404 unless the
    caller owns the dive, and 404 again when it has no such recording.
    """
    db_dive = await _get_owned_dive(db, uuid, current_user)
    await _hold_dive(db, db_dive.id)

    try:
        recording_id = await resolve_recording(db=db, dive_id=db_dive.id, uuid=rid)
    except RecordingNotFoundError as exc:
        raise NotFoundException(str(exc)) from exc

    # Asked before the delete, which takes the files with it.
    held_files = await recording_holds_files(db=db, recording_id=recording_id)

    await delete_recording(db=db, recording_id=recording_id, dive_id=db_dive.id, commit=False)
    await settle_clocks(db, dive_id=db_dive.id)
    await derive_dive_fixes(db=db, dive_id=db_dive.id, clear=held_files)
    await db.commit()

    await _after_recordings_write(db, current_user["id"], db_dive)
    return {"message": "Dive recording deleted"}


@router.patch("/dive/{uuid}/recording/{rid}", response_model=RecordingRead)
async def patch_dive_recording(
    request: Request,
    uuid: uuid_pkg.UUID,
    rid: uuid_pkg.UUID,
    values: RecordingUpdateRequest,
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> RecordingRead:
    """Make one of a dive's recordings the primary one.

    `{"primary": true}` moves it to ordinal 0 and shifts the rest down, keeping their order.
    That decides two things at once: which profile and readouts a single-chart client shows,
    and which one a one-profile-per-dive export writes. Not the dive's entry and exit fixes,
    which follow the files' attach order whatever recording holds them. Where none of the dive's
    recordings records a UTC offset, the primary is also the one whose clock the others'
    `clock_ahead` is measured against, so each is worked out again.

    `{"primary": false}` is a 422: some recording has to be primary, so there is no "make
    this one *not* primary" operation, and the diver means to promote a different one. 404
    unless the caller owns the dive, and 404 again when it has no such recording.
    """
    db_dive = await _get_owned_dive(db, uuid, current_user)
    await _hold_dive(db, db_dive.id)

    try:
        recording_id = await resolve_recording(db=db, dive_id=db_dive.id, uuid=rid)
        await make_primary(db=db, recording_id=recording_id, dive_id=db_dive.id)
    except RecordingNotFoundError as exc:
        raise NotFoundException(str(exc)) from exc
    await settle_clocks(db, dive_id=db_dive.id)

    await db.commit()
    await _after_recordings_write(db, current_user["id"], db_dive)

    recordings = (await get_recordings_for_dives(db=db, dive_ids=[db_dive.id])).get(db_dive.id, [])
    return next(recording for recording in recordings if recording.uuid == rid)
