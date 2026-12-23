"""Streams `logbook.divejson` - a complete DiveJSON 1.0 copy of a diver's logbook.

The shape, and why the app's own JSON format became the published one, is documented on
`schemas/export.py`. This module is only concerned with producing it without ever holding
it whole.

**Why it is streamed rather than serialized from `ExportEnvelope`.** Every dive embeds
its full profile, and a profile is a few thousand samples across its channels. A
model instance for a thousand-dive log, plus the encoded JSON of the same, is hundreds of
megabytes resident - for a file the caller is going to write straight to a socket or a
temp file. So the envelope's scalars are emitted once, and each dive is loaded, encoded
and dropped one at a time. Streaming is also what puts `format` and `version` first, which
the format asks of a writer (spec §4) and which nothing about a dict would guarantee.

That trade has a cost: the declared shape (`ExportEnvelope`) is not on the write path and
could drift from what is actually written. `tests/test_export_json.py` closes it by
validating this generator's output against that model, against the `divejson` package's JSON
Schema and against the spec's beyond-schema rules - which is why the model is worth declaring at
all.
"""

import json
import uuid as uuid_pkg
from collections.abc import AsyncIterator
from datetime import datetime
from enum import StrEnum
from typing import Any

from fastapi.encoders import jsonable_encoder
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.config import settings
from ...core.utils.datetime_offset import combine_dive_start_time, combine_start_time
from ...models.certification import Certification
from ...models.contact import Contact
from ...models.course import Course
from ...models.dive import Dive
from ...models.dive_site import DiveSite
from ...models.person import Person
from ...models.species import Species
from ...models.trip import Trip
from ...schemas.certification import CertificationAgency, CertificationSide
from ...schemas.contact import ContactRole, address_from_row
from ...schemas.course import CourseStatus
from ...schemas.dive import (
    Abundance,
    Current,
    DecoAlgorithm,
    DiveMode,
    DiveType,
    EntryType,
    Salinity,
    WaterType,
    Waves,
    Weather,
)
from ...schemas.dive_mixture import DiveMixtureRead, GasRole, TankUsage
from ...schemas.dive_site import WIKIDATA, WORMS, identifier_problem
from ...schemas.export import (
    CUSTOM_PROPERTIES_EXTENSION,
    DIVEJSON_FORMAT,
    DIVEJSON_PRODUCER_KEY,
    DIVEJSON_VERSION,
    EXPORT_EXTENSIONS,
    ExportAddress,
    ExportBoundingBox,
    ExportCertification,
    ExportContact,
    ExportCourse,
    ExportCylinder,
    ExportDecoModel,
    ExportDevice,
    ExportDive,
    ExportDiver,
    ExportDiveSite,
    ExportEmergencyContact,
    ExportExternalId,
    ExportGearItem,
    ExportGearServiceRecord,
    ExportGearServiceSchedule,
    ExportGearSet,
    ExportGenerator,
    ExportInsurance,
    ExportLink,
    ExportLocation,
    ExportPerson,
    ExportPersonReference,
    ExportPosition,
    ExportRecording,
    ExportSighting,
    ExportSpecies,
    ExportStoredFile,
    ExportTrip,
    ExportTripPart,
)
from ...schemas.gear_item import CylinderMaterial, GearType
from ...schemas.gear_service import ServiceKind
from ...schemas.location import DIVE_SITE_LOCATION_PREFIX, LocationRead, location_from_row
from ...schemas.person import PersonRole
from ...schemas.trip import TripPartRead
from ...schemas.user import UnitPreferences
from ...schemas.user_picture import PictureKind
from ..dive_profiles import LoadedProfile, load_profile, to_read_schema
from ..libdivecomputer import spell_instant
from .loader import ExportBundle, ExportFileRow, ExportRecordingRow, ExportReference
from .paths import ArchivePaths


def _encode(value: Any) -> bytes:
    """One JSON value, compact, as UTF-8, and with absent members left out.

    `exclude_none=True` is the format's "nothing invented" rule at the serializer (spec
    §5.4): there is exactly one spelling of "not recorded" and it is absence, so a `None`
    anywhere in these models means the member is simply not written. The format's schema
    rejects an explicit null, so this is enforced rather than stylistic.

    `ensure_ascii=False` because the file is declared UTF-8 and a diver's notes read
    better as themselves than as `\\u00e4`-escapes; compact because the payload is
    dominated by profile arrays, where indentation would multiply the size of the thing
    for no reader's benefit.
    """
    return json.dumps(jsonable_encoder(value, exclude_none=True), ensure_ascii=False).encode("utf-8")


def _encode_collection(records: list[Any]) -> bytes:
    """A top-level collection, one record per line.

    The layout `dives` gets from being streamed a dive at a time, given to the collections
    that are small enough to encode in one go - so every top-level array reads the same way
    in a diff or a pager, rather than `dives` alone being legible and every other collection
    arriving as one unbounded line. The whitespace is between values only, where JSON gives
    it no meaning, so nothing about the document changes for a reader that parses it.
    """
    if not records:
        return b"[]"
    return b"[\n" + b",\n".join(_encode(record) for record in records) + b"\n]"


def _speakable(value: str | None, vocabulary: type[StrEnum]) -> bool:
    """Whether a stored value can be written into a DiveJSON document at all.

    Unlike the read schemas, the export shapes in `schemas/export.py` cannot widen: their
    enums are the format's own, on objects the schema closes
    (`additionalProperties: false`), so a value outside one would make the document
    invalid - which is the one thing a writer must not produce. But raising is not the
    alternative: these columns carry no DB `CHECK` on purpose and revision `f9d04a823776`
    deliberately leaves one unrepaired value behind, so a stored value outside a vocabulary
    is data the writer has to have an answer for. See *"A stored vocabulary is read back as
    a string"* in DECISIONS.md.

    The answer is the format's own, split by whether the member is REQUIRED - which is a
    question for the schema, not for intuition. A course's `agency` and `status` both read
    like REQUIRED members and neither is (`$defs/course` requires only uuid/name; spec
    §6.17 marks both O).

    - REQUIRED (`gear_service_schedule.type`, `gear_service_record.type`,
      `certification.agency`) - the record is uninterpretable and is omitted, which is the
      writer's side of the rule the reader already follows (spec §5.6, and
      `logbook_import/planner.py::_agency`, which skips for that reason).
    - OPTIONAL (`gear_item.type`, `dive.water_type` and the dive's other vocabularies, a
      site's `water_type` and `entry_types`, `dive_recording.mode`/`salinity`,
      `dive_mixture.role`/`usage`, `course.agency`/`status`)
      - `_sayable` below drops the *field* and keeps the record.
      A diver's cylinder must not vanish from their export over how its category is spelt,
      and neither must their course.

    **An omitted record is a record nothing may reference.** DiveJSON checks referential
    closure, so dropping a schedule without also clearing what points at it produces a
    document the validator rejects - which is worse than the 500, because it fails at the
    far end, on someone else's importer. `gear_service_schedule` is the one omittable
    collection anything references, and `gear_service_record.gear_service_schedule_uuid` is
    OPTIONAL, so it resolves through `_schedule_uuid` and becomes absent - a state it
    already has a meaning for.

    Nothing is lost from an archive either way: the CSVs carry every row with its stored
    value, having no vocabulary to keep.
    """
    return value in set(vocabulary)


def _sayable[T: StrEnum](value: str | None, vocabulary: type[T]) -> T | None:
    """An OPTIONAL member's value, or `None` when the format has no word for it - see
    `_speakable` for why that is a different answer from skipping the record."""
    return vocabulary(value) if value is not None and _speakable(value, vocabulary) else None


def _extensions(custom_properties: list[dict[str, str]], **entries: Any) -> dict[str, Any] | None:
    """This producer's entry on one record - its custom properties and whatever else the format
    has no member for - or none where the record holds nothing to put in it."""
    payload = {name: value for name, value in entries.items() if value is not None}
    if custom_properties:
        payload[CUSTOM_PROPERTIES_EXTENSION] = custom_properties
    return {DIVEJSON_PRODUCER_KEY: payload} if payload else None


def _export_course(bundle: ExportBundle, course: Course) -> ExportCourse:
    """One course, as the document spells it. Never omitted: nothing a course stores is a
    REQUIRED member the format could find unreadable."""
    agency, agency_other = _course_agency(course)
    contact = bundle.contact_for(course)
    return ExportCourse(
        uuid=course.uuid,
        name=course.name,
        agency=agency,
        agency_other=agency_other,
        status=_sayable(course.status, CourseStatus),
        starts_on=course.start_date,
        ends_on=course.end_date,
        instructor_number=course.instructor_number,
        contact_uuid=None if contact is None else contact.uuid,
        people=_people(bundle.people_for(course)),
        links=_links(course.links),
        notes=_text(course.notes),
        created_at=course.created_at,
        extensions=_extensions(course.custom_properties),
    )


def _people(references: list[ExportReference]) -> list[ExportPersonReference]:
    """A host's people as references. A stored role the format has no word for is written
    as absence and the reference kept - `role` is OPTIONAL, so §5.6's reading of it."""
    return [
        ExportPersonReference(person_uuid=reference.person.uuid, role=_sayable(reference.role, PersonRole))
        for reference in references
    ]


def _export_person(bundle: ExportBundle, person: Person) -> ExportPerson:
    """One person, as §6.20 spells it. A connected one carries its account's public id under
    this producer's key - the value that account's own export writes as its diver's `uuid`;
    one not connected carries no entry at all."""
    connected = bundle.connected_uuid_by_person.get(person.id)
    return ExportPerson(
        uuid=person.uuid,
        name=person.name,
        email=_filled(person.email),
        phone=_filled(person.phone),
        links=_links(person.links),
        notes=_text(person.notes),
        created_at=person.created_at,
        extensions=_extensions(person.custom_properties, user_uuid=connected),
    )


def _export_contact(contact: Contact) -> ExportContact:
    """One contact, as §6.18 spells it.

    `roles` goes through `_sayable` item by item - an OPTIONAL member's values the format
    has no word for are dropped and the rest kept, the list rule §5.6 states - and an empty
    set is written as absence, as are no registry entries. The address is written only with
    its country, which the column constraint guarantees whenever any of it is stored.
    """
    roles = [role for value in contact.roles if (role := _sayable(value, ContactRole)) is not None]
    address = address_from_row(contact)
    return ExportContact(
        uuid=contact.uuid,
        name=contact.name,
        roles=roles or None,
        phone=_filled(contact.phone),
        email=_filled(contact.email),
        links=_links(contact.links),
        address=None if address is None else ExportAddress(**address.model_dump()),
        position=_position(contact.latitude, contact.longitude),
        external_ids=[ExportExternalId(**entry) for entry in contact.external_ids] or None,
        notes=_text(contact.notes),
        created_at=contact.created_at,
        extensions=_extensions(contact.custom_properties),
    )


def _export_dive_site(bundle: ExportBundle, site: DiveSite) -> ExportDiveSite:
    """One dive site, as §6.10 spells it.

    The vocabularies go through `_sayable` - `entry_types` item by item, as a contact's roles
    do - and each list the site holds nothing in is written as absence. A Commons record reads
    as the diver's own record: its facts, with their notes, their tags and the date they saved it.
    """
    entry_types = [entry for value in site.entry_types if (entry := _sayable(value, EntryType)) is not None]
    saved = bundle.saved_by_site[site.id]
    return ExportDiveSite(
        uuid=site.uuid,
        name=site.name,
        other_names=site.other_names or None,
        # The locality's own centre and box, never the site's pin - which goes in `position`
        # below and is a different fact (spec §6.10).
        location=_location(location_from_row(site, DIVE_SITE_LOCATION_PREFIX)),
        position=_position(site.latitude, site.longitude),
        external_ids=[ExportExternalId(**entry) for entry in bundle.external_ids_for(site)] or None,
        depth_from=site.depth_from,
        depth_to=site.depth_to,
        water_type=_sayable(site.water_type, WaterType),
        altitude=site.altitude,
        entry_types=entry_types or None,
        tags=[tag.name for tag in bundle.tags_for(site)] or None,
        notes=_text(saved.notes),
        created_at=saved.created_at,
        extensions=_extensions(saved.custom_properties),
    )


def _course_agency(course: Course) -> tuple[CertificationAgency | None, str | None]:
    """A course's `agency`/`agency_other` pair as `$defs/course` admits it.

    That object pairs the two: `agency_other` is REQUIRED beside `other` and forbidden
    beside anything else, an absent `agency` included. So the pair is written together or
    not at all, and `agency` being OPTIONAL (spec §6.17) means "not at all" costs the two
    fields rather than the diver's course.

    Three stored pairs reach "not at all": no agency, which is the state the column now
    has; a value the vocabulary has no word for, which §5.6 already reads as absent; and an
    `other` with nothing to name it, which claims an agency without producing one. The
    reader takes the same three the same way (`logbook_import/planner.py::_agency` and
    `_course_agency`), and a stray `agency_other` beside a named agency is dropped there
    too.
    """
    return _agency_pair(course.agency, course.agency_other) or (None, None)


def _certification_agency(certification: Certification) -> tuple[CertificationAgency, str | None] | None:
    """A certification's pair as `$defs/certification` admits it, or `None` when it names no
    agency - which omits the record, `agency` being REQUIRED there (spec §6.16).

    A value the vocabulary has no word for and an `other` naming nobody reach `None`, as on a
    course, and a stray `agency_other` beside a named agency is dropped the same way. A stored
    pair can break the rule because the admin panel writes through `CertificationUpdate`,
    which cannot check one.
    """
    return _agency_pair(certification.agency, certification.agency_other)


def _agency_pair(agency: str | None, agency_other: str | None) -> tuple[CertificationAgency, str | None] | None:
    """The pairing rule both records share: `agency_other` beside `other` and nowhere else."""
    sayable = _sayable(agency, CertificationAgency)
    if sayable is None:
        return None
    if sayable is not CertificationAgency.OTHER:
        return sayable, None
    return (sayable, agency_other) if (agency_other or "").strip() else None


def _text(value: str | None) -> str | None:
    """A free-text column as the format spells it: an empty one is *absent*.

    These columns are `NOT NULL` with `""` meaning "the diver wrote nothing", so this app
    cannot tell a blank note from no note. DiveJSON can (spec §5.4 makes an empty string a
    recorded empty value), and writing `""` would claim the stronger of the two readings
    about data that never carried the distinction.
    """
    return value or None


def _position(latitude: float | None, longitude: float | None) -> ExportPosition | None:
    """Both halves or nothing - half a coordinate is unrepresentable (spec §6).

    A dive's `ck_dive_*_position_pair` constraints and a site's or a contact's write schemas
    already refuse a half pair, so this is the same rule stated where the document is built
    rather than a second guess at it.
    """
    if latitude is None or longitude is None:
        return None
    return ExportPosition(latitude=latitude, longitude=longitude)


def _mixture(mixture: DiveMixtureRead) -> ExportCylinder:
    """A read cylinder as the format's shape, `po2_limit` spelled `ppo2_limit`.

    `role`/`usage` go through `_sayable` because the format's shape types them as enums, so
    a value the read shape carried through has to be dropped here rather than handed over,
    or this rebuild raises mid-stream on exactly the row the read schemas were widened for.
    """
    return ExportCylinder(
        volume=mixture.volume,
        start_pressure=mixture.start_pressure,
        end_pressure=mixture.end_pressure,
        oxygen=mixture.oxygen,
        helium=mixture.helium,
        ppo2_limit=mixture.po2_limit,
        gas_number=mixture.gas_number,
        role=_sayable(mixture.role, GasRole),
        usage=_sayable(mixture.usage, TankUsage),
        gear_uuid=None if mixture.gear_item is None else mixture.gear_item.uuid,
    )


def _links(stored: list[dict[str, Any]]) -> list[ExportLink] | None:
    """A record's links as stored, or absence for none, without the write's check: what it
    would refuse is only a contact's first link filled from a stored website holding
    whitespace or a control character, and that address is the diver's to keep."""
    return [ExportLink(url=entry["url"], label=entry.get("label")) for entry in stored] or None


def _filled(value: str | None) -> str | None:
    """A person's or contact's text column as the format spells it: blank is absent, never an
    empty member."""
    return value if value and value.strip() else None


def _portrait_file(bundle: ExportBundle, paths: ArchivePaths | None) -> ExportStoredFile | None:
    """The portrait's original as a Stored File, with the crop this app frames it with.

    The original rather than the rendition: the format carries the picture whole and leaves
    the framing to each reader (spec §6.1), and the rendition's bytes are this app's, with no
    filename the diver gave them. The crop is this app's framing, so it rides this producer's
    key, where an import into this app reads it back.
    """
    picture = bundle.pictures.get(PictureKind.PORTRAIT)
    if (
        picture is None
        or picture.original_sha256 is None
        or picture.original_content_type is None
        or picture.original_byte_size is None
        or picture.original_filename is None
    ):
        return None
    member = None if paths is None else paths.pictures.get(PictureKind.PORTRAIT)
    crop = {"x": picture.crop_x, "y": picture.crop_y, "width": picture.crop_width, "height": picture.crop_height}
    return ExportStoredFile(
        uuid=picture.uuid,
        original_filename=picture.original_filename,
        content_type=picture.original_content_type,
        byte_size=picture.original_byte_size,
        sha256=picture.original_sha256,
        archive_path=None if member is None else member.name,
        extensions={DIVEJSON_PRODUCER_KEY: {"crop": crop}},
    )


def _diver(bundle: ExportBundle, paths: ArchivePaths | None) -> ExportDiver:
    user = bundle.user
    details = bundle.checkin_details
    return ExportDiver(
        uuid=user.uuid,
        name=user.name,
        # The check-in email, the address the diver gives out. `user.email` is the sign-in
        # address, which no export carries.
        email=details.email,
        phone=details.phone,
        born_on=details.date_of_birth,
        emergency_contacts=[ExportEmergencyContact(**contact.model_dump()) for contact in details.emergency_contacts]
        or None,
        insurances=[ExportInsurance(**policy.model_dump()) for policy in details.insurance_policies] or None,
        portrait_file=_portrait_file(bundle, paths),
        created_at=user.created_at,
        # The account-level preferences. They are here because `/export/archive` says
        # nothing in the account is reachable only through the app - and under this
        # producer's key because they are application settings rather than logbook data,
        # which the format gives no core member (spec §6.1). `unit_preferences` in particular is
        # the diver's own setting travelling with a document whose measurements deliberately do
        # not bend to it (see `schemas/export.py`).
        #
        # The presets are `{name, hidden_fields}` and nothing else: `uuid`, `user_uuid` and
        # `created_at` identify a row in *this* instance, and a document that is going to be
        # read somewhere else has no use for them. Ordered the way `GET /dive-form-presets`
        # orders them, which is what makes the golden-file test meaningful. The picked preset
        # travels by name for the same reason; the name is unique within the account.
        extensions={
            DIVEJSON_PRODUCER_KEY: {
                "unit_preferences": UnitPreferences.model_validate(user.unit_preferences).model_dump(),
                "gear_service_emails": user.gear_service_emails,
                "renewal_reminder_emails": user.renewal_reminder_emails,
                "year_in_review_emails": user.year_in_review_emails,
                "dive_form_hidden_fields": list(user.dive_form_hidden_fields),
                "dive_form_preset_name": next(
                    (preset.name for preset in bundle.dive_form_presets if preset.uuid == user.dive_form_preset_uuid),
                    None,
                ),
                "dive_form_presets": [
                    {"name": preset.name, "hidden_fields": list(preset.hidden_fields)}
                    for preset in bundle.dive_form_presets
                ],
                # The diver's order of their dive computers, by serial: what they placed, and not
                # the computers placed after them, which an importing account's own recordings say.
                "dive_computer_order": list(user.dive_computer_order),
                # Every tag by name, so one on no live dive is in the document too - it is in
                # the account, and the Tags card lists it.
                "tags": [tag.name for tag in bundle.tags],
            }
        },
    )


def _location(location: LocationRead | None) -> ExportLocation | None:
    """One place, for either host - a trip part's or a dive site's locality.

    Shared because §6.9 defines the object once: a second copy for the site half is how the
    two would come to spell the same place differently.
    """
    if location is None:
        return None
    position = _position(location.latitude, location.longitude)
    corners = (location.bbox_south, location.bbox_north, location.bbox_west, location.bbox_east)
    # A box needs its point: the spec makes `bbox` depend on `position`, because a rectangle
    # with no centre is a frame around nothing a reader can place.
    bbox = None
    if position is not None and all(corner is not None for corner in corners):
        south, north, west, east = corners
        bbox = ExportBoundingBox(south=south, north=north, west=west, east=east)  # type: ignore[arg-type]
    return ExportLocation(name=location.name, position=position, bbox=bbox)


def _trip_part(part: TripPartRead) -> ExportTripPart:
    return ExportTripPart(
        starts_on=part.start_date,
        ends_on=part.end_date,
        location=_location(part.location),
        accommodation_uuid=part.accommodation_uuid,
    )


def _trip(bundle: ExportBundle, trip: Trip, parts: list[TripPartRead]) -> ExportTrip:
    """A trip as `$defs/trip` describes it: a name and a sequence of parts.

    Every stored part is written, in the diver's own order, including one carrying neither
    a date nor a place - §6.9a makes the empty object conforming, and dropping it would
    lose a stretch the diver added and a position the rest are numbered by. Nothing here
    derives a span: the trip member that held one is gone from the format, and a reader
    that wants a range takes the earliest start and the latest end across these.
    """
    return ExportTrip(
        uuid=trip.uuid,
        name=trip.name,
        parts=[_trip_part(part) for part in parts],
        people=_people(bundle.people_for(trip)),
        links=_links(trip.links),
        notes=_text(trip.notes),
        created_at=trip.created_at,
        extensions=_extensions(trip.custom_properties),
    )


def _stored_file(bundle: ExportBundle, file: ExportFileRow, paths: ArchivePaths | None) -> ExportStoredFile | None:
    """One stored export as the format's Stored File, or `None` if its digest has gone.

    The metadata and the digest are two statements of the same read transaction, so a file
    deleted between them leaves one with a row and the other without a key. Narrow, but
    `archive._write_blobs` already handles the same race for the bytes, and a download that
    500s because a file vanished mid-export is the wrong answer to it.
    """
    digest = bundle.dive_file_sha256.get(file.id)
    if digest is None:
        return None
    return ExportStoredFile(
        uuid=file.info.uuid,
        original_filename=file.info.original_filename,
        content_type=file.info.content_type,
        byte_size=file.info.byte_size,
        sha256=digest,
        archive_path=None if paths is None else paths.dive_files.get(file.id),
        # Which of this app's readers understood the file, and for a dive-computer original
        # the tag that reader needs. Reader registries are application-specific, so the format
        # has no core member for one (spec §6.7) and it rides this producer's key - where the
        # archive-restore path reads it back, in the shape the iOS app first wrote the tag.
        extensions={DIVEJSON_PRODUCER_KEY: _stored_file_entry(file)},
    )


def _stored_file_entry(file: ExportFileRow) -> dict[str, Any]:
    entry: dict[str, Any] = {"parser_key": file.info.parser_key}
    if file.descriptor is not None:
        entry["descriptor"] = {
            "vendor": file.descriptor.vendor,
            "product": file.descriptor.product,
            "model": file.descriptor.model,
        }
    if file.fallback_start is not None:
        entry["fallback_start"] = spell_instant(file.fallback_start)
    return entry


def _recording(
    bundle: ExportBundle,
    dive: Dive,
    row: ExportRecordingRow,
    *,
    profile: LoadedProfile | None,
    paths: ArchivePaths | None,
) -> ExportRecording | None:
    """One recording, or `None` when nothing about it survived to be written.

    §3's rule 4 - a recording carries at least one of its device, its profile, its files and
    a readout - is satisfied here rather than asserted: a row with none of them left after the
    digest race above describes nothing, and a document is better without it than with an
    empty object a reader has to skip.

    **`started_at` is written only when it differs from the dive's**, §6.4a's absent-means-
    the-dive's rule. Compared on the stored column pair rather than on the combined string,
    because two recordings of one dive may legitimately carry different offsets and a
    string comparison would call `12:17:38Z` and `15:17:38+03:00` different starts. On a
    date-only dive every stated start is written, since the dive's is a day and its stored
    midnight is no start a recording could share.
    """
    files = [stored for file in row.files if (stored := _stored_file(bundle, file, paths)) is not None]
    device = ExportDevice(**row.device) if row.device else None
    # **§3's rule 4 counts the readouts and not the settings**, which the spec states
    # outright: a mode or a salinity with no device, no samples, no file and no readout
    # behind it is a setting nothing recorded a dive with, so a row carrying only those is
    # still dropped. A readout alone is a record - a computer's own arithmetic.
    if device is None and profile is None and not files and not row.readouts:
        return None

    # Through `_sayable`, the same as `water_type` and a mixture's `role`: the column has no
    # `CHECK`, so it really can hold a value the format has no word for, and an OPTIONAL
    # member's answer to that is to drop the *field* and keep the record. Dropping the
    # recording instead would lose a diver's profile over how a mode is spelt.
    deco_model = (
        ExportDecoModel(
            **{member: value for member, value in row.deco_model.items() if member != "algorithm"},
            algorithm=_sayable(row.deco_model.get("algorithm"), DecoAlgorithm),
        )
        if row.deco_model
        else None
    )

    started_at = None
    if row.start_time is not None and (
        dive.start_date_only or row.start_time != dive.start_time or row.utc_offset_minutes != dive.utc_offset_minutes
    ):
        started_at = combine_start_time(row.start_time, row.utc_offset_minutes)
    return ExportRecording(
        device=device,
        mode=_sayable(row.mode, DiveMode),
        deco_model=deco_model,
        salinity=_sayable(row.salinity, Salinity),
        started_at=started_at,
        surface_pressure=row.readouts.get("surface_pressure_bar"),
        cns_start=row.readouts.get("cns_start"),
        cns_end=row.readouts.get("cns_end"),
        otu_start=row.readouts.get("otu_start"),
        otu_end=row.readouts.get("otu_end"),
        source_files=files,
        profile=None if profile is None else to_read_schema(profile),
    )


def _dive(
    bundle: ExportBundle,
    dive: Dive,
    *,
    profiles: dict[int, LoadedProfile | None],
    paths: ArchivePaths | None,
) -> ExportDive:
    recordings = [
        written
        for row in bundle.recordings_by_dive.get(dive.id, [])
        if (written := _recording(bundle, dive, row, profile=profiles.get(row.id), paths=paths)) is not None
    ]

    trip = bundle.trip_for(dive)
    course = bundle.course_for(dive)
    contact = bundle.contact_for(dive)
    return ExportDive(
        uuid=dive.uuid,
        number=dive.dive_number,
        # The API's one rule for this column everywhere: one combined offset-aware
        # string, never the stored UTC instant next to a separate offset - or the bare date
        # where only the day was recorded. That is also the format's rule (spec §5.2), which
        # is where it came from.
        started_at=combine_dive_start_time(dive.start_time, dive.utc_offset_minutes, dive.start_date_only),
        submerged_time=dive.submerged_time,
        notes=_text(dive.notes),
        max_depth=dive.max_depth,
        avg_depth=dive.avg_depth,
        bottom_temperature=dive.bottom_temperature,
        visibility=dive.visibility,
        weight=dive.weight,
        water_type=_sayable(dive.water_type, WaterType),
        altitude=dive.altitude,
        type=_sayable(dive.type, DiveType),
        rating=dive.rating,
        tags=[tag.name for tag in bundle.tags_for(dive)],
        air_temperature=dive.air_temperature,
        current=_sayable(dive.current, Current),
        waves=_sayable(dive.waves, Waves),
        weather=_sayable(dive.weather, Weather),
        entry_type=_sayable(dive.entry_type, EntryType),
        boat_name=dive.boat_name,
        entry_position=_position(dive.entry_latitude, dive.entry_longitude),
        exit_position=_position(dive.exit_latitude, dive.exit_longitude),
        trip_uuid=None if trip is None else trip.uuid,
        course_uuid=None if course is None else course.uuid,
        contact_uuid=None if contact is None else contact.uuid,
        site_uuids=[site.uuid for site in bundle.sites_for(dive)],
        gear_uuids=[item.uuid for item in bundle.gear_for(dive)],
        sightings=[
            ExportSighting(
                species_uuid=species.uuid,
                count=sighting.count,
                abundance=_sayable(sighting.abundance, Abundance),
                notes=_text(sighting.notes),
            )
            for species, sighting in bundle.sightings_for(dive)
        ],
        people=_people(bundle.people_for(dive)),
        cylinders=[_mixture(mixture) for mixture in bundle.mixtures_by_dive[dive.id]],
        recordings=recordings,
        created_at=dive.created_at,
        extensions=_extensions(
            dive.custom_properties,
            conditions=None
            if (conditions := bundle.conditions_by_dive.get(dive.id)) is None
            else conditions.model_dump(mode="json"),
        ),
    )


def _certifications(bundle: ExportBundle, paths: ArchivePaths | None) -> list[ExportCertification]:
    exported = []
    for certification in bundle.certifications:
        # Keyed by side rather than collected into a list: a card has one front and one
        # back, and the format says so with two members precisely so a document cannot
        # claim two fronts (spec §6.16).
        by_side: dict[str, ExportStoredFile] = {
            info.side.value: ExportStoredFile(
                uuid=info.uuid,
                original_filename=info.original_filename,
                content_type=info.content_type,
                byte_size=info.byte_size,
                sha256=digest,
                archive_path=(
                    None if paths is None else paths.certification_files.get((certification.id, info.side.value))
                ),
            )
            for info in bundle.cert_files_by_cert.get(certification.id, [])
            # Same race as a dive's export - see `_dive`.
            if (digest := bundle.cert_file_sha256.get((certification.id, info.side.value))) is not None
        }
        # REQUIRED, and the certification carries nothing that survives without it.
        agency = _certification_agency(certification)
        if agency is None:
            continue
        course = bundle.course_for(certification)
        contact = bundle.contact_for(certification)
        instructor = bundle.instructor_for(certification)
        exported.append(
            ExportCertification(
                uuid=certification.uuid,
                agency=agency[0],
                agency_other=agency[1],
                name=certification.name,
                number=certification.certification_number,
                certified_on=certification.certified_on,
                expires_on=certification.expires_on,
                instructor_uuid=None if instructor is None else instructor.uuid,
                instructor_number=certification.instructor_number,
                contact_uuid=None if contact is None else contact.uuid,
                course_uuid=None if course is None else course.uuid,
                notes=_text(certification.notes),
                front_file=by_side.get(CertificationSide.FRONT.value),
                back_file=by_side.get(CertificationSide.BACK.value),
                created_at=certification.created_at,
                extensions=_extensions(certification.custom_properties),
            )
        )
    return exported


def _species_external_ids(species: Species) -> list[ExportExternalId]:
    """The catalog row's registry columns as the format's list, the WoRMS entry first.

    The item id is left out where it is not of Wikidata's form: the register only ever
    writes one that is, but CRUDAdmin's species view takes it typed by hand, and one bad
    value there must not make the whole export non-conforming.
    """
    entries = [ExportExternalId(registry=WORMS, identifier=str(species.aphia_id))]
    qid = species.wikidata_qid
    if qid is not None and identifier_problem(WIKIDATA, qid) is None:
        entries.append(ExportExternalId(registry=WIKIDATA, identifier=qid))
    return entries


def _collections(bundle: ExportBundle, paths: ArchivePaths | None) -> list[tuple[str, list[Any]]]:
    """Everything after `dives`, in the order `ExportEnvelope` declares it.

    All of it is small enough to encode in one go - the biggest is a few hundred gear
    items - so only `dives` is loaded and encoded a record at a time. They are still
    *written* a record to a line, by `_encode_collection`, which is a layout question
    rather than a memory one.
    """
    return [
        (
            "trips",
            [_trip(bundle, trip, bundle.parts_by_trip[trip.id]) for trip in bundle.trips],
        ),
        (
            "courses",
            # Every course the diver has, with no filter: `agency` and `status` are both
            # OPTIONAL (spec §6.17), so neither can cost the record - see `_speakable`.
            [_export_course(bundle, course) for course in bundle.courses],
        ),
        ("sites", [_export_dive_site(bundle, site) for site in bundle.dive_sites]),
        (
            "species",
            [
                ExportSpecies(
                    uuid=species.uuid,
                    external_ids=_species_external_ids(species),
                    scientific_name=species.scientific_name,
                    common_name=species.common_name,
                    rank=species.rank,
                    created_at=species.created_at,
                )
                for species in bundle.species
            ],
        ),
        (
            "gear",
            [
                ExportGearItem(
                    uuid=item.uuid,
                    name=item.name,
                    brand=item.brand,
                    type=_sayable(item.type, GearType),
                    links=_links(item.links),
                    notes=_text(item.notes),
                    rented=item.rented,
                    archived=item.is_archived,
                    archived_at=item.archived_at,
                    volume=item.volume,
                    working_pressure=item.working_pressure,
                    material=_sayable(item.material, CylinderMaterial),
                    dive_count=item.dive_count,
                    dive_time=item.dive_time,
                    created_at=item.created_at,
                    extensions=_extensions(item.custom_properties),
                )
                for item in bundle.gear_items
            ],
        ),
        (
            "gear_sets",
            [
                ExportGearSet(
                    uuid=gear_set.uuid,
                    name=gear_set.name,
                    weight=gear_set.weight,
                    gear_uuids=[
                        item.uuid
                        for item_id in bundle.item_ids_by_set[gear_set.id]
                        if (item := bundle.gear_item_by_id.get(item_id))
                    ],
                    created_at=gear_set.created_at,
                    extensions=_extensions(gear_set.custom_properties),
                )
                for gear_set in bundle.gear_sets
            ],
        ),
        (
            "gear_service_schedules",
            [
                ExportGearServiceSchedule(
                    uuid=schedule.uuid,
                    gear_uuid=item.uuid,
                    type=schedule.kind,
                    label=schedule.label,
                    starts_on=schedule.starts_on,
                    interval_months=schedule.interval_months,
                    interval_dives=schedule.interval_dives,
                    interval_hours=schedule.interval_hours,
                    dive_count_at_start=schedule.dive_count_at_start,
                    dive_time_at_start=schedule.dive_time_at_start,
                    active=schedule.is_active,
                    last_service_on=schedule.last_service_on,
                    next_due_on=schedule.next_due_on,
                    next_due_at_dive_count=schedule.next_due_at_dive_count,
                    next_due_at_dive_time=schedule.next_due_at_dive_time,
                    created_at=schedule.created_at,
                )
                for schedule in bundle.schedules
                # `.get()`-and-skip rather than indexing, for the reason spelled out on
                # `ExportBundle.gear_for`: a miss here can only be hand-edited data, and a
                # 500 on the export is the worst answer to a row nobody can see.
                if (item := bundle.gear_item_by_id.get(schedule.gear_item_id))
                and _speakable(schedule.kind, ServiceKind)
            ],
        ),
        (
            "gear_service_records",
            [
                ExportGearServiceRecord(
                    uuid=record.uuid,
                    gear_uuid=item.uuid,
                    gear_service_schedule_uuid=(
                        None
                        if record.gear_service_schedule_id is None
                        else _schedule_uuid(bundle, record.gear_service_schedule_id)
                    ),
                    type=record.kind,
                    serviced_on=record.serviced_on,
                    dive_count_at_service=record.dive_count_at_service,
                    dive_time_at_service=record.dive_time_at_service,
                    label=record.label,
                    performed_by=record.performed_by,
                    contact_uuid=None if (contact := bundle.contact_for(record)) is None else contact.uuid,
                    notes=_text(record.notes),
                    created_at=record.created_at,
                )
                for record in bundle.service_records
                if (item := bundle.gear_item_by_id.get(record.gear_item_id)) and _speakable(record.kind, ServiceKind)
            ],
        ),
        ("certifications", _certifications(bundle, paths)),
        ("contacts", [_export_contact(contact) for contact in bundle.contacts]),
        ("people", [_export_person(bundle, person) for person in bundle.people]),
    ]


def _schedule_uuid(bundle: ExportBundle, schedule_id: int) -> uuid_pkg.UUID | None:
    """A record's schedule, or `None` when the rule it was logged against is gone.

    History outlives the rule by design (see `models/gear_service_record.py`), and the FK
    is `ON DELETE SET NULL` for exactly that: deleting a schedule nulls
    `gear_service_record.gear_service_schedule_id` at the source, so the id never reaches
    this function and the null comes from the caller rather than from here. The member is
    then simply absent, which is what the format says about a record whose rule was
    deleted (spec §6.15).

    The `.get()` is still what stands between a stale id and a `KeyError` - it is reachable
    only through hand-edited data now, and skipping is the right answer there for the reason
    `ExportBundle.gear_for` gives.

    A schedule *omitted* for an unspeakable `kind` answers `None` here too, and for the
    same reason the deleted one does: it is not in the document, so nothing in the document
    may point at it (see `_speakable`).
    """
    schedule = bundle.schedule_by_id.get(schedule_id)
    if schedule is None or not _speakable(schedule.kind, ServiceKind):
        return None
    return schedule.uuid


async def write_divejson(
    db: AsyncSession,
    bundle: ExportBundle,
    *,
    exported_at: datetime,
    paths: ArchivePaths | None = None,
) -> AsyncIterator[bytes]:
    """Stream the whole logbook as a DiveJSON document.

    One writer, two surfaces: `GET /export/divejson` serves these bytes directly and the
    archive stores them as its `logbook.divejson` member, the way `GET /export/uddf` and
    `dives.uddf` already work.

    `paths` is the archive's member layout, which fills in each stored file's
    `archive_path`, the portrait's included. `None` leaves those *absent*; only `archive.py`
    passes a layout today, and without one there is no zip for a path to point into.
    """
    yield b'{"format": ' + _encode(DIVEJSON_FORMAT) + b",\n"
    yield b'"version": ' + _encode(DIVEJSON_VERSION) + b",\n"
    yield b'"exported_at": ' + _encode(exported_at) + b",\n"
    yield b'"generator": ' + _encode(ExportGenerator(name=settings.APP_NAME, version=settings.APP_VERSION)) + b",\n"
    yield b'"diver": ' + _encode(_diver(bundle, paths)) + b",\n"

    yield b'"dives": ['
    for index, dive in enumerate(bundle.dives):
        # One dive's profiles at a time, which is what keeps peak memory to a dive rather
        # than a logbook, over however many recordings the dive has.
        profiles = {
            row.id: await load_profile(db, recording_id=row.id) if row.has_profile else None
            for row in bundle.recordings_by_dive.get(dive.id, [])
        }
        separator = b",\n" if index else b"\n"
        yield separator + _encode(_dive(bundle, dive, profiles=profiles, paths=paths))
    yield b"\n],\n" if bundle.dives else b"],\n"

    for key, records in _collections(bundle, paths):
        yield _encode(key) + b": " + _encode_collection(records) + b",\n"
    # Last, where the format's own member order puts it: the markers `read_as_written` keys on.
    yield b'"extensions": ' + _encode(EXPORT_EXTENSIONS) + b"\n}\n"
