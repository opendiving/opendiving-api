"""The shape of `logbook.divejson` - a complete, structured copy of a diver's logbook.

This is a **DiveJSON 1.0 document**. DiveJSON is the open dive-log interchange format
this project maintains (<https://divejson.org>, repository of record
<https://github.com/divejson/divejson>), and its specification - not this module - is the
normative statement of the shape. What lives here is the writer's half of the
reference implementation: every member below is defined in `spec/divejson.md` §§4-6, and
the JSON Schema the `divejson` package publishes plus the beyond-schema rules in that
spec's §3 are what `tests/test_export_json.py` holds this to, through
`divejson.validate_document` - the reference validator itself, not a copy of it kept in
this repository.

It replaced the app's own `opendiving-export` format rather than sitting beside it: two
JSON shapes for one logbook is two things to keep in step forever, and the public one
would not have been the one the app itself used. So this file is both "the export" and
"the format", and the questions its old `EXPORT_VERSION` comment left open - when the
free-change window closes, what a version bump means - are answered by the specification's
§7 instead.

Where it differs from the API's own read shapes, and why:

- **No nulls, anywhere.** Absence is the only spelling of "not recorded" (spec §5.4), so
  the writer serializes with `exclude_none=True` and the schema rejects an explicit null.
  An empty `notes` is written as *absent* for the same reason: the column is `NOT NULL`
  with `""` standing for "the diver wrote nothing", so this app cannot tell a blank note
  from no note, and emitting `""` would claim the stronger of the two.
- **Nothing is re-scaled or re-unitised.** Depths meters, pressures bar, temperatures
  Celsius, a dive's submerged time seconds and the profile axis milliseconds - which is the
  format's own canonical system (spec §5.1), so the app's wire values travel unchanged. The
  embedded profile keeps the integer scales `GET /dive/{uuid}/recording/{rid}/profile` uses,
  which the spec fixes too. The diver's `unit_preferences` are account data, say which
  system they read each family in, and change none of it (DECISIONS.md, *"Measurements are
  metric in the database and on the wire; `unit_preferences` is who's looking"*).
- **Records reference each other by public `uuid`**, never by internal integer id - an
  implementation detail of this database that would be actively misleading in a file
  meant to outlive it. Spec §5.3 makes that the format's rule and adds referential
  closure: every uuid a record names is defined in the same document.
- **Whatever the format has no core member for rides `extensions.opendiving`** (spec
  §5.5): the diver's account preferences, which parser read a stored dive-computer file,
  the crop this app frames the portrait with, the account a person is connected to, a record's
  custom properties (`CUSTOM_PROPERTIES_EXTENSION`), and at
  the document's root the markers of the profile's axis unit and temperature scale
  (`EXPORT_EXTENSIONS`). A writer may not invent core
  members, so this is the sanctioned slot.

The one derived value in here is `archive_path`, which is a fact about the zip rather than
about the logbook.
"""

import uuid as uuid_pkg
from datetime import date, datetime
from typing import Annotated, Any

from pydantic import BaseModel, Field

from ..core.schemas import PublicUUIDSchema
from .certification import CertificationAgency
from .contact import ContactRole
from .course import CourseStatus
from .dive import (
    Abundance,
    Current,
    DecoAlgorithm,
    DiveLocalStartTime,
    DiveMode,
    DiveType,
    EntryType,
    Salinity,
    WaterType,
    Waves,
    Weather,
)
from .dive_mixture import GasRole, TankUsage
from .dive_profile import TEMPERATURE_SCALE, DiveProfileRead
from .gear_item import CylinderMaterial, GearType
from .gear_service import ServiceKind
from .person import PersonRole

# The format marker and the version the writer declares, both spec-defined literals, and
# written as the document's first two members so a reader can dispatch before parsing
# further (spec §4, a SHOULD). `version` is `"major.minor"` as a *string*: minor versions
# are additive, which the old bare integer could not signal without either lying or
# breaking every reader.
DIVEJSON_FORMAT = "divejson"
DIVEJSON_VERSION = "1.0"

# Spec §8. The `.divejson` extension is what `export_filename` is asked for, and the media
# type is what `GET /export/divejson` serves; IANA vendor-tree registration follows the
# specification's own 1.0 freeze rather than preceding it.
DIVEJSON_MEDIA_TYPE = "application/vnd.dive+json"
DIVEJSON_EXTENSION = "divejson"

# This producer's key inside every `extensions` object (spec §5.5). Stable by contract -
# a reader that learned to understand our entries keeps understanding them.
DIVEJSON_PRODUCER_KEY = "opendiving"

# Where a record's custom properties ride: `extensions.opendiving.custom_properties`, the
# `{"key", "value"}` list as the API carries it, written only where the record holds one.
CUSTOM_PROPERTIES_EXTENSION = "custom_properties"

# The document root's `extensions`: which unit this writer's profile axis is in, and which
# scale its temperature readings are. Every export before the axis moved to milliseconds wrote
# seconds under the same member names and no axis marker, and every one before temperatures
# moved to hundredths wrote tenths with no scale marker, so this app's importer reads a document
# of its own by the markers it carries - `services/logbook_import/reader.py`, `read_as_written`.
# The scale marker is the stored scale itself, which is what the export writes.
PROFILE_AXIS_MARKER = "profile_axis"
PROFILE_AXIS_MILLISECONDS = "milliseconds"
PROFILE_TEMPERATURE_SCALE_MARKER = "profile_temperature_scale"
EXPORT_EXTENSIONS: dict[str, Any] = {
    DIVEJSON_PRODUCER_KEY: {
        PROFILE_AXIS_MARKER: PROFILE_AXIS_MILLISECONDS,
        PROFILE_TEMPERATURE_SCALE_MARKER: TEMPERATURE_SCALE,
    }
}

# Every `extensions` member: producer key to that producer's payload. Typed loosely on
# purpose - the spec allows any JSON value under a key, and a reader must not fail on
# content it does not recognize.
# The `= None` default is written at each use site rather than folded in here, because
# Pydantic's mypy plugin does not read a default out of `Annotated[T, Field(default=...)]`
# and would report every construction that omits it as a missing argument.
ExportExtensions = Annotated[
    dict[str, Any] | None,
    Field(description="Producer-keyed extension data (DiveJSON spec §5.5)"),
]


class ExportGenerator(BaseModel):
    """What wrote the document. A reader that hits something odd wants to know which
    version produced it - the same reason UDDF has `<generator>`."""

    name: str
    version: str | None = None


class ExportPosition(BaseModel):
    """A WGS 84 point, both halves required.

    An object rather than a `latitude`/`longitude` pair of members, because half a
    coordinate is unrepresentable: the grouping is "nothing invented" enforced by shape
    rather than by rule (spec §6).
    """

    latitude: float
    longitude: float


class ExportBoundingBox(BaseModel):
    """The rectangle a geocoder returned for a named place, so a reader can frame a map
    around the whole area without re-geocoding. `west` may exceed `east`, which means the
    box crosses the antimeridian."""

    south: float
    north: float
    west: float
    east: float


class ExportEmergencyContact(BaseModel):
    """Who to call (spec §6.1). `name` is REQUIRED: a stored contact without one is not
    written at all, since the format has no contact nobody is named in."""

    name: str
    phone: str | None = None
    relationship: str | None = None


class ExportInsurance(BaseModel):
    """A dive insurance policy (spec §6.1). `provider` is REQUIRED, for the reason
    `ExportEmergencyContact.name` is: a policy number with no insurer is not written."""

    provider: str
    number: str | None = None
    expires_on: date | None = None


class ExportStoredFile(PublicUUIDSchema):
    """A binary the source logbook stores: a dive-computer export, one side of a c-card, or
    the diver's portrait.

    `sha256` is the stored digest of the bytes, not one computed at export time, so
    checking an extracted file against it verifies the whole round trip - database column
    to zip member - rather than just that the zip is internally consistent.

    `archive_path` is **absent** outside an archive: there is no container for the path to
    point into, and the format has one spelling of "not applicable" (spec §6.7). Which
    parser read a dive-computer file rides `extensions.opendiving.parser_key` - parser
    registries are application-specific and have no core member - and the portrait's crop
    rides `extensions.opendiving.crop`, in the upright original's pixels.

    A dive-computer file hangs off a **recording** rather than off the dive, and a recording
    may carry several: the same computer exported twice in two formats is one record in two
    spellings. Each carries its own `uuid`, which §3's uuid-uniqueness rule is checked
    against; an import mints a fresh one rather than keeping it.
    """

    original_filename: str
    content_type: str
    byte_size: int
    sha256: str
    archive_path: str | None = None
    extensions: ExportExtensions = None


class ExportDiver(PublicUUIDSchema):
    """Whose logbook this is.

    The check-in details a dive shop's desk asks for are core members (spec §6.1): the email
    the diver gives out, the date of birth, the phone, and the emergency contacts and the
    insurance policies in the diver's order. Each is absent where the diver filled nothing
    in. `email` is the check-in email and never the sign-in address, which no export carries.

    `portrait_file` is the check-in portrait's original, whole: the format leaves the framing
    to each reader, so this app's crop rides the file's own `extensions.opendiving` and an
    import into this app keeps it. The avatar has no member.

    `unit_preferences`, the email opt-outs (`gear_service_emails`, `renewal_reminder_emails`,
    `year_in_review_emails`), the dive form's hidden fields and presets, and the order of the
    diver's dive computers are application preferences rather than logbook data, so the format
    gives them no core member and they travel under this producer's key (spec §6.1). They are
    here at all because `/export/archive` promises nothing in the account is reachable only
    through the app - which is the whole reason the presets ride along too, UI configuration or
    not.
    The diver's `tags` ride there for the same promise: a tag on no live dive is on no
    dive's `tags`, and still in the account.
    """

    name: str
    email: str | None = None
    phone: str | None = None
    born_on: date | None = None
    emergency_contacts: list[ExportEmergencyContact] | None = None
    insurances: list[ExportInsurance] | None = None
    portrait_file: ExportStoredFile | None = None
    created_at: datetime
    extensions: ExportExtensions = None


class ExportDevice(BaseModel):
    """What recorded one recording, as its own export named it (spec §6.4b).

    Every member OPTIONAL and every string non-empty: a member the source never wrote is
    absent, never `""` and never `null`. An object with no member at all is not written -
    `envelope._recording` drops it rather than emitting `{}`, which the schema would accept
    and which would claim the file named a computer it did not.

    `brand` is the maker, and it is the same word §6.12 uses for a gear item's - one word for
    one concept across the format.
    """

    brand: str | None = None
    model: str | None = None
    serial: Annotated[str | None, Field(default=None, description="Opaque, as the source wrote it; never parsed")]
    firmware: str | None = None
    name: Annotated[str | None, Field(default=None, description="What the device calls itself, as its owner set it")]
    dive_number: Annotated[
        int | None,
        Field(
            default=None,
            ge=0,
            description="The device's own counter - not the diver's numbering, which is §6.2's `number`",
        ),
    ]


class ExportDecoModel(BaseModel):
    """The decompression model one device ran on one dive (spec §6.4c).

    Every member OPTIONAL, and an object with no member at all is not written -
    `envelope._recording` drops it rather than emitting `{}`, on `ExportDevice`'s terms and
    for §6.4c's own reason: an empty model says nothing a missing `deco_model` does not.

    `algorithm` is the **family** and `name` is the product, and neither is derived from the
    other: one source names `<buehlmann>` as an element and never spells a product, another
    writes `Suunto Fused RGBM 2` as a string and never names a family.

    `gf_low` and `gf_high` are written both or neither, and `gf_low <= gf_high` is a §3 rule
    the schema cannot express. Both hold here by construction rather than by assertion -
    `recording_shape.shape_deco_model`, which the attach path and the importer both shape a
    recording with, drops both halves before a row can carry a half or an inverted pair, and
    `ck_dive_recording_deco_gf_low_within_high` is the backstop under it.
    """

    algorithm: Annotated[DecoAlgorithm | None, Field(default=None, description="The model's family, not the product")]
    name: Annotated[
        str | None, Field(default=None, description="The device's own name for its model, as the source spelled it")
    ]
    gf_low: Annotated[int | None, Field(default=None, ge=0, le=100, description="Whole percent")]
    gf_high: Annotated[int | None, Field(default=None, ge=0, le=100, description="Whole percent")]
    conservatism: Annotated[
        int | None,
        Field(
            default=None,
            description="The device's own conservatism setting, on the device's own scale. Unfloored: a negative is "
            "Suunto's P-1 rather than an absent-marker.",
        ),
    ]


class ExportCylinder(BaseModel):
    """One cylinder as the format spells it (spec §6.3).

    The app's own `DiveMixtureBase` member for member, but for `ppo2_limit`, which the
    column, the REST field and the CSV keep as `po2_limit`: the format renamed it to match
    `ppo2`, and a spelling is not worth a data repair on every stored row or preset.
    """

    volume: float | None = None
    start_pressure: float | None = None
    end_pressure: float | None = None
    oxygen: float | None = None
    helium: float | None = None
    ppo2_limit: float | None = None
    gas_number: int | None = None
    role: GasRole | None = None
    usage: TankUsage | None = None
    gear_uuid: uuid_pkg.UUID | None = None


class ExportRecording(BaseModel):
    """One device's record of one dive (spec §6.4a).

    **In order, and the first is primary** - the one a reader shows by default and the one a
    single-profile consumer takes. Order rather than a flag, matching the format: a flag
    every writer has to set is a value every reader has to default.

    `started_at` is written **only when it differs from the dive's**, because §6.4a says an
    absent one means the dive's. A second computer that entered the water later has its own;
    the ordinary single-computer dive does not, and writing a copy of the dive's start on
    every recording would be noise a reader has to compare rather than read.

    A recording carries at least one of `device`, `profile`, `source_files` and a readout -
    §3's beyond-schema rule 4 - which this writer satisfies by construction: it only emits a
    recording for a row that has one. **`mode`, `deco_model` and `salinity` are not on that
    list**, and the format says so in as many words: a setting with no device, no samples, no
    file and no readout behind it is a setting nothing recorded a dive with, so a row
    carrying only those is still dropped. A readout alone is a record - a computer's own
    arithmetic nothing else can produce.
    """

    device: ExportDevice | None = None
    # **The device's, not the dive's.** A backup computer run in gauge mode beside a primary
    # on open circuit is ordinary practice and the dive was not a gauge dive; two computers
    # running different gradient factors give the diver two ceilings, which is exactly why
    # divers wear two. The diver's own statement about the kind of dive it was is the dive's
    # `type`, and neither is ever derived from the other.
    mode: DiveMode | None = None
    deco_model: ExportDecoModel | None = None
    salinity: Salinity | None = None
    started_at: Annotated[
        datetime | None,
        Field(
            default=None,
            description="This device's own start, when it differs from the dive's. Absent means the dive's (§6.4a).",
        ),
    ]
    surface_pressure: Annotated[float | None, Field(default=None, description="Ambient surface pressure, in bar")]
    cns_start: float | None = None
    cns_end: float | None = None
    otu_start: float | None = None
    otu_end: float | None = None
    source_files: Annotated[list[ExportStoredFile], Field(default_factory=list, description="In attach order")]
    profile: DiveProfileRead | None = None


class ExportSighting(BaseModel):
    """One species seen on one dive (spec §6.3a). An absent `count` is seen, not counted, unless
    `abundance` gives the band, and an empty note is written as absence, as on every record."""

    species_uuid: uuid_pkg.UUID
    count: int | None = None
    abundance: Abundance | None = None
    notes: str | None = None


class ExportDive(PublicUUIDSchema):
    """One dive, with everything that hangs off it embedded rather than referenced.

    `site_uuids` is in visit order - index 0 is the primary site - which is the ordering
    UDDF cannot express and the reason this list exists at all. `gear_uuids` and
    `sightings` are the diver's own order in the same way.

    **`source_file` and `profile` are not members of a dive**, and that is the format's
    change rather than this app's preference: both moved onto `recordings[]` with nothing
    left behind, because a dive can be recorded by more than one computer and a copy on the
    dive would be one more invariant for a writer to break. A reader wanting "the" profile
    takes `recordings[0].profile`.

    A recording's `profile` is the full per-sample payload in the same integer scales the
    API serves, so the document alone can redraw every curve without re-parsing the files.
    It is `DiveProfileRead`, the base of what `GET /dive/{uuid}/recording/{rid}/profile`
    returns: one profile vocabulary on both surfaces, rather than a second set of models
    that could drift. That route serves `RecordingProfileRead`, which adds `provenance` and
    `dive_end_time`, which the format has no core member for and which therefore cannot ride
    the document's `profile` object - the schema closes it.
    """

    number: int
    # Offset-aware wherever the source recorded an offset, offset-less where it did not -
    # spec §5.2's local date-time - and a bare date where it recorded no time of day, each
    # written verbatim from the stored columns rather than fabricating a zone or a clock.
    # `exported_at` on the envelope is the one member that must always carry one, and it is
    # generated rather than recorded.
    started_at: DiveLocalStartTime
    submerged_time: Annotated[int, Field(description="Time in the water in seconds, as logged")]
    notes: str | None = None
    max_depth: float | None = None
    avg_depth: Annotated[
        float | None, Field(default=None, description="Never greater than `max_depth` - a checked rule, spec §6.2")
    ]
    bottom_temperature: Annotated[float | None, Field(default=None, description="In degrees Celsius")]
    visibility: Annotated[int | None, Field(default=None, description="Underwater visibility in meters")]
    weight: Annotated[float | None, Field(default=None, description="Total ballast carried, in kilograms")]
    # Water type is in this document and in `dives.csv`, and in neither UDDF: 3.2.2 has no
    # *per-dive* salinity or density slot at all - the `density` elements it does have are
    # site-level (`sitedata`) and deco-planner input (`baseCalculationType`), neither of
    # which is a fact about one dive. Altitude does have one, and UDDF gets it. See
    # DECISIONS.md.
    water_type: WaterType | None = None
    altitude: Annotated[
        int | None, Field(default=None, description="Elevation of the water surface, in meters above sea level")
    ]
    type: DiveType | None = None
    rating: Annotated[int | None, Field(default=None, description="The diver's own, 1 to 5")]
    tags: Annotated[
        list[str], Field(default_factory=list, description="In the diver's order, no two alike once case-folded")
    ]
    air_temperature: Annotated[float | None, Field(default=None, description="In degrees Celsius")]
    current: Current | None = None
    waves: Waves | None = None
    weather: Weather | None = None
    entry_type: EntryType | None = None
    boat_name: str | None = None
    # UDDF 3.2.2 has nowhere to put a per-dive position - its only `<geography>` hangs off
    # a `<site>`, and neither `informationbeforedive` nor `waypoint` has a coordinate
    # element - so this document and `dives.csv` are the only two exports that carry them.
    # See DECISIONS.md.
    entry_position: ExportPosition | None = None
    exit_position: ExportPosition | None = None
    trip_uuid: uuid_pkg.UUID | None = None
    course_uuid: uuid_pkg.UUID | None = None
    contact_uuid: uuid_pkg.UUID | None = None
    site_uuids: Annotated[list[uuid_pkg.UUID], Field(default_factory=list, description="In visit order")]
    gear_uuids: Annotated[list[uuid_pkg.UUID], Field(default_factory=list, description="In the diver's own order")]
    sightings: Annotated[list[ExportSighting], Field(default_factory=list, description="In the diver's own order")]
    people: ExportPeople
    # Not the API's `DiveMixtureRead`, which carries the internal row `id`: nothing here
    # references a cylinder, so that id would be the one integer key in the document.
    cylinders: Annotated[list[ExportCylinder], Field(default_factory=list)]
    recordings: Annotated[
        list[ExportRecording],
        Field(default_factory=list, description="What recorded this dive, in order; the first is primary"),
    ]
    created_at: datetime
    # `{"opendiving": {"conditions": ...}}` for a dive a weather provider answered for: the
    # record `GET /dive/{uuid}` returns, so this app's own import can tell a value the diver
    # recorded from one a service supplied. The dive's `air_temperature`, `weather` and `waves`
    # above are the dive's whichever it was - every other reader ignores this entry.
    extensions: ExportExtensions = None


class ExportLocation(BaseModel):
    """A named place (spec §6.9) - where a part of a trip went, or the locality a dive site
    is in. One object on both hosts, as the format defines it once.

    A value object with no `uuid`, because it has none to export: neither host's place is
    addressed by anything in this document or in the database. The bounding box travels
    with the point because it is what the geocoder said the place *covers*, and a reader
    redrawing the map wants the region rather than a pin in the middle of a country.

    `name` is the place as a person writes it, and a place's only name: the geocoder names a
    place through its region, so a second, fuller form would say nothing a reader uses.
    """

    name: str
    position: ExportPosition | None = None
    bbox: ExportBoundingBox | None = None


class ExportTripPart(BaseModel):
    """One stretch of a trip: an optional date range, an optional place and an optional
    accommodation (spec §6.9a).

    Every member is optional and an empty object conforms - a part the diver added and
    filled in nothing of is a stretch the source recorded nothing about, which the format
    spells as absence rather than as an invented date. `accommodation_uuid` resolves in
    `contacts`, the one reference in the document an embedded object carries.
    """

    starts_on: date | None = None
    ends_on: date | None = None
    location: ExportLocation | None = None
    accommodation_uuid: uuid_pkg.UUID | None = None


class ExportPersonReference(BaseModel):
    """One person on one dive, trip or course, with the role they had (spec §6.20). A stored
    role the format has no word for is written as absence, and the reference kept."""

    person_uuid: uuid_pkg.UUID
    role: PersonRole | None = None


ExportPeople = Annotated[list[ExportPersonReference], Field(default_factory=list, description="In the diver's order")]


class ExportLink(BaseModel):
    """One of a record's links (spec §6.18): the address, and the label where it has one."""

    url: str
    label: str | None = None


# Written only where a record has some: an empty list says nothing a missing member does not.
ExportLinks = Annotated[list[ExportLink] | None, Field(default=None, description="In the diver's order")]


class ExportTrip(PublicUUIDSchema):
    """A trip as a sequence of parts, with no dates of its own (spec §6.8).

    Its span is the earliest `starts_on` among its parts and the latest `ends_on`, so
    writing it here as well would put two statements of one fact in the same record. A
    trip whose parts carry no dates has no span, and says so by carrying none.
    """

    name: str
    parts: Annotated[
        list[ExportTripPart],
        Field(default_factory=list, description="The stretches of this trip, in the order the diver arranged them"),
    ]
    # Who came on the trip, which no walk of its dives derives.
    people: ExportPeople
    links: ExportLinks
    notes: str | None = None
    created_at: datetime
    extensions: ExportExtensions = None


class ExportCourse(PublicUUIDSchema):
    """One training course, with no reference of its own.

    The link is on the *children*: an `ExportDive` and an `ExportCertification` each carry
    a `course_uuid`, so a reader rebuilds the grouping by walking those rather than by
    reading a list here. Same direction as `ExportTrip`, and for the same reason - the
    course is the thing that keeps existing when a dive is deleted.
    """

    name: str
    # OPTIONAL in the format, like `status` below (`$defs/course` requires only
    # uuid/name), because a course taught by a private instructor ran under no agency.
    # Absent also carries a stored value outside the vocabulary, and `agency_other`
    # travels with it - see `_course_agency` in `services/export/envelope.py`, which is
    # the only thing allowed to produce this pair.
    agency: CertificationAgency | None = None
    agency_other: str | None = None
    # Spec §6.17 says absent means not recorded, and readers must not assume `completed`.
    # Null is also where a stored status outside the vocabulary lands - see `_speakable`
    # in `services/export/envelope.py`.
    status: CourseStatus | None = None
    starts_on: date | None = None
    ends_on: date | None = None
    instructor_number: str | None = None
    contact_uuid: uuid_pkg.UUID | None = None
    # Its instructors among them, by role.
    people: ExportPeople
    links: ExportLinks
    notes: str | None = None
    created_at: datetime
    extensions: ExportExtensions = None


class ExportExternalId(BaseModel):
    """A record's entry in a registry outside the logbook - a site's, a species' or a
    contact's (spec §6.10a)."""

    registry: str
    identifier: str


class ExportDiveSite(PublicUUIDSchema):
    """One dive site (spec §6.10), its members in the section's order.

    **Two positions, and they are different facts.** `position` is the site - the pin a
    diver dropped, the entry point, the wreck. `location.position` is the centre of the
    locality it sits in and `location.bbox` that locality's extent, which is an area rather
    than a point. Neither is ever filled from the other, here or anywhere upstream of here.

    `water_type`, `altitude` and `entry_types` are the place's, and a dive's are the day's:
    neither is written from the other. A list the site holds nothing in is written as
    absence, as a contact's empty `roles` is.
    """

    name: str
    other_names: list[str] | None = None
    location: ExportLocation | None = None
    position: ExportPosition | None = None
    external_ids: list[ExportExternalId] | None = None
    depth_from: float | None = None
    depth_to: float | None = None
    water_type: WaterType | None = None
    altitude: int | None = None
    entry_types: list[EntryType] | None = None
    tags: list[str] | None = None
    notes: str | None = None
    created_at: datetime
    extensions: ExportExtensions = None


class ExportSpecies(PublicUUIDSchema):
    """One species from the catalog, as far as this diver's dives reference it.

    The odd one out in this document: every other collection here is the diver's own rows,
    while the species catalog belongs to nobody (see `models/species.py`). What is
    exported is the slice the logbook points at, which is what makes the document
    self-contained - a reader resolving a sighting's `species_uuid` finds every one of them
    defined here.

    `external_ids` is the member that matters outside this database, and the format says
    so: the uuids are this instance's, while the `worms` entry - the World Register of
    Marine Species' AphiaID - is what a reader matches its own catalog on (spec §6.11). The
    `wikidata` entry links onward for anything that would rather start from Wikidata. The
    record is a snapshot for human readers, never a source a reader creates catalog rows
    from.
    """

    external_ids: list[ExportExternalId]
    scientific_name: str
    common_name: str | None = None
    rank: str
    created_at: datetime


class ExportGearItem(PublicUUIDSchema):
    name: str
    brand: str | None = None
    type: GearType | None = None
    links: ExportLinks
    notes: str | None = None
    rented: bool
    archived: bool
    archived_at: datetime | None = None
    volume: float | None = None
    working_pressure: float | None = None
    material: CylinderMaterial | None = None
    dive_count: int
    dive_time: int
    created_at: datetime
    extensions: ExportExtensions = None


class ExportGearSet(PublicUUIDSchema):
    name: str
    weight: float | None = None
    gear_uuids: Annotated[list[uuid_pkg.UUID], Field(default_factory=list, description="In the set's own order")]
    created_at: datetime
    extensions: ExportExtensions = None


class ExportGearServiceSchedule(PublicUUIDSchema):
    gear_uuid: uuid_pkg.UUID
    type: ServiceKind
    label: str | None = None
    starts_on: date
    interval_months: int | None = None
    interval_dives: int | None = None
    interval_hours: int | None = None
    dive_count_at_start: int
    dive_time_at_start: int
    active: bool
    last_service_on: date | None = None
    next_due_on: date | None = None
    next_due_at_dive_count: int | None = None
    next_due_at_dive_time: int | None = None
    created_at: datetime


class ExportGearServiceRecord(PublicUUIDSchema):
    gear_uuid: uuid_pkg.UUID
    gear_service_schedule_uuid: uuid_pkg.UUID | None = None
    type: ServiceKind
    serviced_on: date
    dive_count_at_service: int
    dive_time_at_service: int
    label: str | None = None
    performed_by: str | None = None
    contact_uuid: uuid_pkg.UUID | None = None
    notes: str | None = None
    created_at: datetime


class ExportCertification(PublicUUIDSchema):
    """One c-card.

    The two scans are `front_file`/`back_file` rather than a list with a side
    discriminator, because a card has one front and one back and a list could claim two
    fronts (spec §6.16).
    """

    agency: CertificationAgency
    agency_other: str | None = None
    name: str
    number: str | None = None
    certified_on: date | None = None
    expires_on: date | None = None
    instructor_uuid: uuid_pkg.UUID | None = None
    instructor_number: str | None = None
    contact_uuid: uuid_pkg.UUID | None = None
    course_uuid: uuid_pkg.UUID | None = None
    notes: str | None = None
    front_file: ExportStoredFile | None = None
    back_file: ExportStoredFile | None = None
    created_at: datetime
    extensions: ExportExtensions = None


class ExportAddress(BaseModel):
    """A contact's postal address (spec §6.19), anchored on `country` as UDDF's is."""

    street: str | None = None
    city: str | None = None
    postcode: str | None = None
    region: str | None = None
    country: str


class ExportContact(PublicUUIDSchema):
    """A party the diver dealt with - a dive center, a school, a shop, a place they stayed
    (spec §6.18). The dives, courses, certifications, service records and trip parts that
    name one carry its uuid; nothing here points back.

    `roles` and `external_ids` are written even when empty only as absence: an empty list
    says nothing a missing member does not.
    """

    name: str
    roles: list[ContactRole] | None = None
    phone: str | None = None
    email: str | None = None
    links: ExportLinks
    address: ExportAddress | None = None
    position: ExportPosition | None = None
    external_ids: list[ExportExternalId] | None = None
    notes: str | None = None
    created_at: datetime
    extensions: ExportExtensions = None


class ExportPerson(PublicUUIDSchema):
    """An individual the diver was with (spec §6.20). The dives, trips and courses that list
    one, and the certifications it signed, carry its uuid; nothing here points back.

    A person connected to an account on this instance carries that account's public id under
    this producer's key, as `user_uuid` - the value that account's own export writes as its
    diver's `uuid`. The format carries no identity for a person, so the tie rides here
    (spec §5.5), where an import into this app reads it back.
    """

    name: str
    email: str | None = None
    phone: str | None = None
    links: ExportLinks
    notes: str | None = None
    created_at: datetime
    extensions: ExportExtensions = None


class ExportEnvelope(BaseModel):
    """The whole document, in the member order spec §4 recommends.

    **Never used to serialize.** `services/export/envelope.py` streams the file a record
    at a time so a thousand-dive log with its profiles never sits in memory whole, which
    means this model would drift out of step with the real output if nothing checked it.
    `tests/test_export_json.py` closes that gap by validating the streamed bytes against
    this model *and* against the `divejson` package's JSON Schema and the spec's
    beyond-schema rules - so it is the app's statement of the format, kept honest by a test
    rather than by being on the write path.
    """

    format: str = DIVEJSON_FORMAT
    version: str = DIVEJSON_VERSION
    exported_at: datetime
    generator: ExportGenerator
    diver: ExportDiver
    dives: Annotated[list[ExportDive], Field(default_factory=list)]
    trips: Annotated[list[ExportTrip], Field(default_factory=list)]
    courses: Annotated[list[ExportCourse], Field(default_factory=list)]
    sites: Annotated[list[ExportDiveSite], Field(default_factory=list)]
    species: Annotated[list[ExportSpecies], Field(default_factory=list)]
    gear: Annotated[list[ExportGearItem], Field(default_factory=list)]
    gear_sets: Annotated[list[ExportGearSet], Field(default_factory=list)]
    gear_service_schedules: Annotated[list[ExportGearServiceSchedule], Field(default_factory=list)]
    gear_service_records: Annotated[list[ExportGearServiceRecord], Field(default_factory=list)]
    certifications: Annotated[list[ExportCertification], Field(default_factory=list)]
    contacts: Annotated[list[ExportContact], Field(default_factory=list)]
    people: Annotated[list[ExportPerson], Field(default_factory=list)]
    extensions: ExportExtensions = None
