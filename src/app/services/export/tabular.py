"""The CSV half of the export - the files that open in a spreadsheet.

Named `tabular` rather than `csv` so it cannot shadow the stdlib module it is built on.

`dives.csv` is the one a diver actually wants: one row per dive, flattened, with the
related records folded into readable cells (sites `;`-joined in visit order, cylinders as
`EAN32 12L 200->80bar`) rather than spread across a normalized set of tables nobody opens
in Excel. The archive ships the normalized files alongside it - `mixtures.csv` and the
rest - so the joins are still there for anyone who wants them.

Three things this is careful about:

- **Quoting.** Notes hold commas, quotes and newlines, and every one of those is a way to
  produce a file that opens wrong. `csv.writer` handles all of it; nothing here builds a
  row by joining strings.
- **The byte-order mark.** Every file here is written UTF-8 **with** a BOM, because the
  likely consumer is Excel, which reads a BOM-less UTF-8 CSV as the local ANSI codepage
  and turns every accented site name into mojibake. Python's `csv`, pandas and every other
  programmatic reader either strip it (`encoding="utf-8-sig"`) or tolerate it in the first
  header cell. It used to be on `dives.csv` alone, on the theory that the normalized files
  are read by scripts rather than spreadsheets - but `dive-sites.csv`, `trips.csv` and
  `certifications.csv` carry exactly the same free text, and a diver double-clicking one
  out of the archive hits precisely the failure the BOM exists to prevent. A mangled site
  name is a worse outcome than a `utf-8-sig` a script author has to pass.
- **`\\r\\n`.** RFC 4180's line ending, and what `csv.writer` emits by default. Left
  alone rather than normalized to `\\n`, since the spreadsheet is the audience.

Numbers are written exactly as stored - meters, bar, degrees Celsius, seconds - with no
rounding beyond what the derived SAC/RMV figures already carry.

**Formula injection is knowingly not neutralized**, and that is a decision rather than an
oversight. A cell beginning `=`, `+`, `-` or `@` is evaluated by Excel and LibreOffice, and
notes, site names and filenames all reach cells verbatim. Every value here is the caller's
own data handed back to the caller, so there is no cross-account vector; the only scenario
left is a diver deliberately typing a formula into their own logbook and sharing the file.
Against that, the usual mitigation - prefixing such cells with an apostrophe - would mangle
a great many real rows, because dive notes beginning with a dash are ordinary
("- 20 min at 30 m"). Corrupting the common case to guard the contrived one is the wrong
trade. Revisit if the export ever carries data a *second* party supplied.
"""

import csv
import io
from collections.abc import Iterable, Iterator
from datetime import datetime
from typing import Any

from ...core.utils.datetime_offset import combine_dive_start_time
from ...core.utils.trip_span import trip_span
from ...models.dive import Dive
from ...schemas.certification import CertificationAgency
from ...schemas.dive_mixture import DiveMixtureRead
from ..dive_gas import resolve_gas_use
from .loader import ExportBundle, ExportReference
from .naming import gas_name, trip_place_names

# Excel's cue that the file is UTF-8. See the module docstring.
BOM = "\ufeff"

DIVES_HEADER = (
    "dive_number",
    "date",
    "time",
    "utc_offset",
    "submerged_time_seconds",
    "type",
    "rating",
    # By name, `;`-joined in the diver's order; `tags.csv` has the uuids.
    "tags",
    "max_depth_m",
    "avg_depth_m",
    "bottom_temperature_c",
    "visibility_m",
    "weight_kg",
    "water_type",
    "altitude_m",
    "air_temperature_c",
    "current",
    "waves",
    "weather",
    "entry_type",
    "boat_name",
    "trip",
    # The course a training dive was logged on, as its *name* - the same shape as `trip`
    # beside it. `courses.csv` carries the uuid that actually joins the two files.
    "course",
    # The contact that ran the dive, by name on the same terms; `contacts.csv` has the uuid.
    "contact",
    # Who the diver was with, by name and role - `people.csv` has the uuids.
    "people",
    "dive_sites",
    "species",
    "cylinders",
    "gas_used_l",
    "rmv_l_per_min",
    "sac_bar_per_min",
    # The primary recording's readouts - the ones the dive page shows.
    "cns_end",
    "otu_end",
    "surface_pressure_bar",
    # Empty where the dive computer recorded no fix, rather than `0` - which a reader
    # would take for Null Island, the trap `dive-sites.csv` avoids the same way.
    "entry_latitude",
    "entry_longitude",
    "exit_latitude",
    "exit_longitude",
    # Plural, and every file of every recording: a dive is recorded by as many computers as
    # the diver wore and each of them may have been exported more than once. Joined with
    # `; `, in recording then attach order, so the column reads as one cell in a spreadsheet
    # and its order matches the document's `recordings[]`.
    "source_files",
    "notes",
    "dive_uuid",
)


def _people_cell(references: list[ExportReference]) -> str | None:
    """A host's people as one cell: names in the diver's order, each with its role in
    brackets where it has one, joined with the `;` these files mean *list* by."""
    cell = "; ".join(
        reference.person.name if reference.role is None else f"{reference.person.name} ({reference.role})"
        for reference in references
    )
    return cell or None


def _links_cell(links: list[dict[str, Any]]) -> str | None:
    """A record's links as one cell: addresses in the diver's order, each with its label in
    brackets where it has one, joined as `_people_cell` joins names."""
    cell = "; ".join(link["url"] if not link.get("label") else f"{link['url']} ({link['label']})" for link in links)
    return cell or None


def _agency_cell(agency: str | None, agency_other: str | None) -> str | None:
    """The agency the diver named: `agency_other` stands in for `other` and for nothing else.

    `agency_other` is the whole point of `other`, so that cell shows what the diver typed
    rather than the enum's escape hatch. Beside any other agency it is a stray value the
    admin panel can store and the write schemas refuse, and showing it would name the wrong
    agency for the record.
    """
    if agency == CertificationAgency.OTHER and (agency_other or "").strip():
        return agency_other
    return agency


def _rows_to_csv(header: tuple[str, ...], rows: Iterable[tuple[Any, ...]]) -> Iterator[str]:
    """Serialize a header and rows with `csv.writer`, one chunk per row.

    The buffer is truncated after every row so this stays O(1) in memory over a log of
    any size - the whole reason the callers below are generators rather than list
    builders.
    """
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    yield BOM
    for row in (header, *rows):
        writer.writerow(row)
        yield buffer.getvalue()
        buffer.seek(0)
        buffer.truncate(0)


def _cylinder_summary(mixture: DiveMixtureRead) -> str:
    """One cylinder as a diver would read it out: `EAN32 12L 200->80bar`.

    Every part after the gas is dropped when it wasn't recorded, so a hand-entered
    cylinder with no pressures reads `Air 12L` rather than `Air 12L None->Nonebar`. The
    size is now one of those parts rather than always present: a mix-only cylinder reads
    `EAN32 200->80bar`, and `gas_name` carries the mirror case where the mix is what is
    missing. A cylinder that recorded neither is still a row here, because the pressures
    or the role it *did* record are what the diver is reading the column for.
    """
    parts = [gas_name(mixture.oxygen, mixture.helium)]
    if mixture.volume is not None:
        parts.append(f"{mixture.volume:g}L")
    if mixture.start_pressure is not None and mixture.end_pressure is not None:
        parts.append(f"{mixture.start_pressure:g}->{mixture.end_pressure:g}bar")
    elif mixture.start_pressure is not None:
        parts.append(f"{mixture.start_pressure:g}bar")
    if mixture.role is not None:
        parts.append(f"({mixture.role})")
    if mixture.usage is not None:
        parts.append(f"({mixture.usage})")
    return " ".join(parts)


def _utc_offset(minutes: int | None) -> str:
    """`+02:00` - the same spelling the combined `start_time` carries, in its own column
    so a spreadsheet can sort on local time without parsing an offset out of a string.

    Empty for a dive whose source recorded no offset: the two columns beside it are still
    the wall clock the diver logged, and any string here would be a claim about the instant
    that nothing in the row supports.
    """
    if minutes is None:
        return ""
    sign = "-" if minutes < 0 else "+"
    hours, remainder = divmod(abs(minutes), 60)
    return f"{sign}{hours:02d}:{remainder:02d}"


def _dive_row(bundle: ExportBundle, dive: Dive) -> tuple[Any, ...]:
    local = combine_dive_start_time(dive.start_time, dive.utc_offset_minutes, dive.start_date_only)
    # The time column is empty where no time of day was recorded, as the offset beside it is
    # where no offset was. `datetime` is a `date`, so the narrower test is the one that tells.
    day, clock = (local.date(), local.strftime("%H:%M:%S")) if isinstance(local, datetime) else (local, "")
    mixtures = bundle.mixtures_by_dive[dive.id]
    gas_use = resolve_gas_use(
        submerged_time=dive.submerged_time,
        avg_depth=dive.avg_depth,
        mixtures=mixtures,
        attribution=bundle.attribution_by_dive.get(dive.id),
    )
    trip = bundle.trip_for(dive)
    course = bundle.course_for(dive)
    contact = bundle.contact_for(dive)
    recordings = bundle.recordings_by_dive.get(dive.id, [])
    source_files = "; ".join(file.info.original_filename for recording in recordings for file in recording.files)
    readouts = recordings[0].readouts if recordings else {}
    return (
        dive.dive_number,
        day.isoformat(),
        clock,
        _utc_offset(dive.utc_offset_minutes),
        dive.submerged_time,
        dive.type,
        dive.rating,
        "; ".join(tag.name for tag in bundle.tags_for(dive)),
        dive.max_depth,
        dive.avg_depth,
        dive.bottom_temperature,
        dive.visibility,
        dive.weight,
        dive.water_type,
        dive.altitude,
        dive.air_temperature,
        dive.current,
        dive.waves,
        dive.weather,
        dive.entry_type,
        dive.boat_name,
        None if trip is None else trip.name,
        None if course is None else course.name,
        None if contact is None else contact.name,
        _people_cell(bundle.people_for(dive)),
        "; ".join(site.name for site in bundle.sites_for(dive)),
        # Scientific names, not the common ones a diver reads on the dive page: they are
        # unambiguous, every row has one (a common name is often null), and a spreadsheet
        # cell is where you want the string that can be looked up rather than the friendly
        # one. `species.csv` carries both.
        "; ".join(species.scientific_name for species in bundle.species_for(dive)),
        "; ".join(_cylinder_summary(mixture) for mixture in mixtures),
        None if gas_use is None else gas_use.gas_used,
        None if gas_use is None else gas_use.rmv,
        None if gas_use is None else gas_use.sac_bar_per_min,
        readouts.get("cns_end"),
        readouts.get("otu_end"),
        readouts.get("surface_pressure_bar"),
        dive.entry_latitude,
        dive.entry_longitude,
        dive.exit_latitude,
        dive.exit_longitude,
        source_files or None,
        dive.notes,
        str(dive.uuid),
    )


def write_dives_csv(bundle: ExportBundle) -> Iterator[str]:
    """The flat, human view: one row per dive, oldest first."""
    return _rows_to_csv(DIVES_HEADER, (_dive_row(bundle, dive) for dive in bundle.dives))


MIXTURES_HEADER = (
    "dive_number",
    "dive_uuid",
    "gas",
    "oxygen_percent",
    "helium_percent",
    "volume_l",
    "start_pressure_bar",
    "end_pressure_bar",
    "po2_limit_bar",
    "gas_number",
    "role",
    "usage",
    # The vessel this cylinder is, by name and by the uuid that joins `gear-items.csv`.
    "gear_item",
    "gear_item_uuid",
)


def write_mixtures_csv(bundle: ExportBundle) -> Iterator[str]:
    """One row per cylinder - the normalized view `dives.csv` summarizes into a cell."""

    def rows() -> Iterator[tuple[Any, ...]]:
        for dive in bundle.dives:
            for mixture in bundle.mixtures_by_dive[dive.id]:
                yield (
                    dive.dive_number,
                    str(dive.uuid),
                    gas_name(mixture.oxygen, mixture.helium),
                    mixture.oxygen,
                    mixture.helium,
                    mixture.volume,
                    mixture.start_pressure,
                    mixture.end_pressure,
                    mixture.po2_limit,
                    mixture.gas_number,
                    mixture.role,
                    mixture.usage,
                    None if mixture.gear_item is None else mixture.gear_item.name,
                    None if mixture.gear_item is None else str(mixture.gear_item.uuid),
                )

    return _rows_to_csv(MIXTURES_HEADER, rows())


TRIPS_HEADER = (
    "name",
    "location",
    "accommodations",
    "people",
    "start_date",
    "end_date",
    "dives",
    "links",
    "notes",
    "trip_uuid",
)


def write_trips_csv(bundle: ExportBundle) -> Iterator[str]:
    counts: dict[int, int] = {}
    for dive in bundle.dives:
        if dive.trip_id is not None:
            counts[dive.trip_id] = counts.get(dive.trip_id, 0) + 1

    def rows() -> Iterator[tuple[Any, ...]]:
        for trip in bundle.trips:
            parts = bundle.parts_by_trip[trip.id]
            # The header is unchanged, so the span the two date cells held is derived from
            # the parts. Both can now be absent - a trip whose parts carry no dates has no
            # span - where `start_date` was previously a `NOT NULL` column and needed no
            # branch.
            start_date, end_date = trip_span(parts)
            yield (
                trip.name,
                # One cell where the trip has a list of places, joined with the `;` this
                # file means *list* by. A spreadsheet column is not a place to put a nested
                # shape, and `logbook.divejson` is where the structured places are.
                trip_place_names(parts),
                # Where the diver stayed, part by part, joined the same way; a part with no
                # accommodation adds nothing.
                "; ".join(
                    contact.name
                    for part in parts
                    if part.accommodation_uuid is not None
                    and (contact := bundle.contact_by_uuid.get(part.accommodation_uuid)) is not None
                ),
                _people_cell(bundle.people_for(trip)),
                None if start_date is None else start_date.isoformat(),
                None if end_date is None else end_date.isoformat(),
                counts.get(trip.id, 0),
                _links_cell(trip.links),
                trip.notes,
                str(trip.uuid),
            )

    return _rows_to_csv(TRIPS_HEADER, rows())


COURSES_HEADER = (
    "name",
    "agency",
    "status",
    "start_date",
    "end_date",
    # The first instructor among the course's people, by name, beside the number.
    "instructor_name",
    "instructor_number",
    # Who ran it, by name: a CSV carries names, as `course` does in `dives.csv`.
    "contact",
    "people",
    "dives",
    "certifications",
    "links",
    "notes",
    "course_uuid",
)


def write_courses_csv(bundle: ExportBundle) -> Iterator[str]:
    """One row per training course, with how many dives were logged on it and how many
    cards it issued - the two things a course is *for*, which a reader would otherwise have
    to derive by joining `dives.csv` and `certifications.csv` back on the uuid."""
    dive_counts: dict[int, int] = {}
    for dive in bundle.dives:
        if dive.course_id is not None:
            dive_counts[dive.course_id] = dive_counts.get(dive.course_id, 0) + 1

    certification_counts: dict[int, int] = {}
    for certification in bundle.certifications:
        if certification.course_id is not None:
            certification_counts[certification.course_id] = certification_counts.get(certification.course_id, 0) + 1

    def rows() -> Iterator[tuple[Any, ...]]:
        for course in bundle.courses:
            yield (
                course.name,
                # A course that ran under no agency yields `None` and so an empty cell,
                # which is how every other unrecorded value in these files reads; the
                # certification column never can, its column being `NOT NULL`.
                _agency_cell(course.agency, course.agency_other),
                course.status,
                None if course.start_date is None else course.start_date.isoformat(),
                None if course.end_date is None else course.end_date.isoformat(),
                None if (instructor := bundle.instructor_for(course)) is None else instructor.name,
                course.instructor_number,
                None if (contact := bundle.contact_for(course)) is None else contact.name,
                _people_cell(bundle.people_for(course)),
                dive_counts.get(course.id, 0),
                certification_counts.get(course.id, 0),
                _links_cell(course.links),
                course.notes,
                str(course.uuid),
            )

    return _rows_to_csv(COURSES_HEADER, rows())


DIVE_SITES_HEADER = (
    "name",
    "other_names",
    "location",
    "latitude",
    "longitude",
    "external_ids",
    "depth_from",
    "depth_to",
    "water_type",
    "altitude",
    "entry_types",
    "tags",
    "dives",
    "notes",
    "dive_site_uuid",
)


def write_dive_sites_csv(bundle: ExportBundle) -> Iterator[str]:
    """One row per site, each list joined with the `;` these files mean *list* by. A
    registry entry is `registry:identifier`, which splits at its first colon: a registry
    is named as a producer key is, and that has none."""
    counts: dict[int, int] = {}
    for site_ids in bundle.site_ids_by_dive.values():
        for site_id in site_ids:
            counts[site_id] = counts.get(site_id, 0) + 1

    def rows() -> Iterator[tuple[Any, ...]]:
        for site in bundle.dive_sites:
            yield (
                site.name,
                "; ".join(site.other_names),
                site.location_name,
                site.latitude,
                site.longitude,
                "; ".join(f"{entry['registry']}:{entry['identifier']}" for entry in bundle.external_ids_for(site)),
                site.depth_from,
                site.depth_to,
                site.water_type,
                site.altitude,
                # The stored strings, as `contacts.csv` writes a role: a CSV has no vocabulary
                # to keep.
                "; ".join(site.entry_types),
                "; ".join(tag.name for tag in bundle.tags_for(site)),
                counts.get(site.id, 0),
                bundle.saved_by_site[site.id].notes,
                str(site.uuid),
            )

    return _rows_to_csv(DIVE_SITES_HEADER, rows())


SPECIES_HEADER = ("scientific_name", "common_name", "rank", "aphia_id", "dives", "species_uuid")


def write_species_csv(bundle: ExportBundle) -> Iterator[str]:
    """One row per species the diver's dives reference, with how many of them saw it.

    `dives` counts dives, the same distinction `species_seen` makes: a species logged on ten
    dives is one row reading `10`, whatever each sighting counted. A column summing those
    counts would count one turtle met on two dives as two, so how many were seen stays with
    its dive, in the DiveJSON document beside this file.
    """
    counts: dict[int, int] = {}
    for sightings in bundle.sightings_by_dive.values():
        # De-duplicated per dive, though the unique constraint on `dive_species` already
        # guarantees it - the count means "dives", so a shape change that ever allowed the
        # same species twice on one dive must not silently turn this into a sightings count.
        for species_id in {sighting.species_id for sighting in sightings}:
            counts[species_id] = counts.get(species_id, 0) + 1

    def rows() -> Iterator[tuple[Any, ...]]:
        for species in bundle.species:
            yield (
                species.scientific_name,
                species.common_name,
                species.rank,
                species.aphia_id,
                counts.get(species.id, 0),
                str(species.uuid),
            )

    return _rows_to_csv(SPECIES_HEADER, rows())


GEAR_ITEMS_HEADER = (
    "name",
    "brand",
    "type",
    "volume_l",
    "working_pressure_bar",
    "material",
    "rented",
    "archived",
    "dive_count",
    "dive_time_seconds",
    "sets",
    "links",
    "notes",
    "gear_item_uuid",
)


def write_gear_items_csv(bundle: ExportBundle) -> Iterator[str]:
    """One row per item, with the sets it belongs to folded in - the gear-set membership
    has no file of its own, since a set is a shortcut for filling in a form rather than
    a record of anything that happened."""
    sets_by_item: dict[int, list[str]] = {}
    for gear_set in bundle.gear_sets:
        for item_id in bundle.item_ids_by_set[gear_set.id]:
            sets_by_item.setdefault(item_id, []).append(gear_set.name)

    def rows() -> Iterator[tuple[Any, ...]]:
        for item in bundle.gear_items:
            yield (
                item.name,
                item.brand,
                item.type,
                item.volume,
                item.working_pressure,
                item.material,
                item.rented,
                item.is_archived,
                item.dive_count,
                item.dive_time,
                "; ".join(sets_by_item.get(item.id, [])),
                _links_cell(item.links),
                item.notes,
                str(item.uuid),
            )

    return _rows_to_csv(GEAR_ITEMS_HEADER, rows())


GEAR_SERVICE_HEADER = (
    "gear_item",
    "gear_item_uuid",
    "row_type",
    "kind",
    "label",
    "serviced_on",
    "performed_by",
    # The shop that did the work, by name, beside the person in `performed_by`.
    "contact",
    "interval_months",
    "interval_dives",
    "interval_hours",
    "last_service_on",
    "next_due_on",
    "next_due_at_dive_count",
    "next_due_at_dive_time_seconds",
    "active",
    "notes",
    "row_uuid",
)


def write_gear_service_csv(bundle: ExportBundle) -> Iterator[str]:
    """Schedules and records in one file, told apart by `row_type`.

    Two files would be more normalized and less useful: what a diver checks is "when is
    this regulator next due, and when was it last done", and that is one item's rows read
    together. The columns each kind doesn't use are left empty.
    """

    def item_columns(gear_item_id: int) -> tuple[str, str]:
        """Name *and* uuid: a name is not unique across a diver's history, and the uuid is
        what actually joins this file to `gear-items.csv`."""
        item = bundle.gear_item_by_id.get(gear_item_id)
        return ("", "") if item is None else (item.name, str(item.uuid))

    def rows() -> Iterator[tuple[Any, ...]]:
        for schedule in bundle.schedules:
            yield (
                *item_columns(schedule.gear_item_id),
                "schedule",
                # The stored string, not `ServiceKind(...)`. A CSV column has no closed
                # vocabulary to keep - unlike the DiveJSON envelope, whose `type` is the
                # format's enum - so round-tripping through the enum only bought a
                # `ValueError` on a row outside it, which took the whole archive down. See
                # *"A stored vocabulary is read back as a string"* in DECISIONS.md.
                schedule.kind,
                schedule.label,
                None,
                None,
                None,
                schedule.interval_months,
                schedule.interval_dives,
                schedule.interval_hours,
                None if schedule.last_service_on is None else schedule.last_service_on.isoformat(),
                None if schedule.next_due_on is None else schedule.next_due_on.isoformat(),
                schedule.next_due_at_dive_count,
                schedule.next_due_at_dive_time,
                schedule.is_active,
                None,
                str(schedule.uuid),
            )
        for record in bundle.service_records:
            yield (
                *item_columns(record.gear_item_id),
                "record",
                record.kind,
                record.label,
                record.serviced_on.isoformat(),
                record.performed_by,
                None if (contact := bundle.contact_for(record)) is None else contact.name,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                record.notes,
                str(record.uuid),
            )

    return _rows_to_csv(GEAR_SERVICE_HEADER, rows())


CERTIFICATIONS_HEADER = (
    "agency",
    "name",
    "certification_number",
    "certified_on",
    "expires_on",
    # The person who signed the card, by name.
    "instructor_name",
    "instructor_number",
    "contact",
    # The course that issued this card, as its *name* - the same shape as `dives.csv`'s
    # `course` column, and new surface rather than a mirror of anything: a certification
    # has never carried a reference before.
    "course",
    "notes",
    "certification_uuid",
)


def write_certifications_csv(bundle: ExportBundle) -> Iterator[str]:
    def rows() -> Iterator[tuple[Any, ...]]:
        for certification in bundle.certifications:
            yield (
                _agency_cell(certification.agency, certification.agency_other),
                certification.name,
                certification.certification_number,
                None if certification.certified_on is None else certification.certified_on.isoformat(),
                None if certification.expires_on is None else certification.expires_on.isoformat(),
                None if (instructor := bundle.instructor_for(certification)) is None else instructor.name,
                certification.instructor_number,
                None if (contact := bundle.contact_for(certification)) is None else contact.name,
                None if (course := bundle.course_for(certification)) is None else course.name,
                certification.notes,
                str(certification.uuid),
            )

    return _rows_to_csv(CERTIFICATIONS_HEADER, rows())


CONTACTS_HEADER = (
    "name",
    "roles",
    "phone",
    "email",
    "links",
    "street",
    "city",
    "postcode",
    "region",
    "country",
    "latitude",
    "longitude",
    "external_ids",
    "notes",
    "contact_uuid",
)


def write_contacts_csv(bundle: ExportBundle) -> Iterator[str]:
    """One row per contact, roles joined with the `;` these files mean *list* by and the
    address spread across its own columns, so a spreadsheet can filter by country. A registry
    entry is `registry:identifier`, as `dive-sites.csv` writes one."""

    def rows() -> Iterator[tuple[Any, ...]]:
        for contact in bundle.contacts:
            yield (
                contact.name,
                # The stored strings, as `gear-service.csv` writes a kind: a CSV has no
                # vocabulary to keep.
                "; ".join(contact.roles),
                contact.phone,
                contact.email,
                _links_cell(contact.links),
                contact.address_street,
                contact.address_city,
                contact.address_postcode,
                contact.address_region,
                contact.address_country,
                contact.latitude,
                contact.longitude,
                "; ".join(f"{entry['registry']}:{entry['identifier']}" for entry in contact.external_ids),
                contact.notes,
                str(contact.uuid),
            )

    return _rows_to_csv(CONTACTS_HEADER, rows())


PEOPLE_HEADER = ("name", "email", "phone", "dives", "links", "notes", "person_uuid")


def write_people_csv(bundle: ExportBundle) -> Iterator[str]:
    """One row per person, with how many of the exported dives name them."""
    dive_counts: dict[int, int] = {}
    for dive in bundle.dives:
        for reference in bundle.people_for(dive):
            dive_counts[reference.person.id] = dive_counts.get(reference.person.id, 0) + 1

    def rows() -> Iterator[tuple[Any, ...]]:
        for person in bundle.people:
            yield (
                person.name,
                person.email,
                person.phone,
                dive_counts.get(person.id, 0),
                _links_cell(person.links),
                person.notes,
                str(person.uuid),
            )

    return _rows_to_csv(PEOPLE_HEADER, rows())


TAGS_HEADER = ("name", "dives", "sites", "tag_uuid")


def write_tags_csv(bundle: ExportBundle) -> Iterator[str]:
    """One row per tag, with how many of the exported dives and sites carry it - zero for a
    tag on none, which is in the account all the same."""
    dive_counts: dict[int, int] = {}
    for dive in bundle.dives:
        for tag in bundle.tags_for(dive):
            dive_counts[tag.id] = dive_counts.get(tag.id, 0) + 1
    site_counts: dict[int, int] = {}
    for site in bundle.dive_sites:
        for tag in bundle.tags_for(site):
            site_counts[tag.id] = site_counts.get(tag.id, 0) + 1

    return _rows_to_csv(
        TAGS_HEADER,
        ((tag.name, dive_counts.get(tag.id, 0), site_counts.get(tag.id, 0), str(tag.uuid)) for tag in bundle.tags),
    )


# The archive's `csv/` directory, in the order the files are added to it.
CSV_WRITERS = (
    ("dives.csv", write_dives_csv),
    ("mixtures.csv", write_mixtures_csv),
    ("trips.csv", write_trips_csv),
    ("courses.csv", write_courses_csv),
    ("dive-sites.csv", write_dive_sites_csv),
    ("species.csv", write_species_csv),
    ("gear-items.csv", write_gear_items_csv),
    ("gear-service.csv", write_gear_service_csv),
    ("certifications.csv", write_certifications_csv),
    ("contacts.csv", write_contacts_csv),
    ("people.csv", write_people_csv),
    ("tags.csv", write_tags_csv),
)
