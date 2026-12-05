"""Turning a plan into rows, in one transaction and with no judgement of its own.

Everything worth deciding was decided in `planner.py`; this module issues the statements.
That split is what makes the review honest - the report a diver approves is produced by
the same pass that decides what to write - and it is why the only notes added here are the
ones a plan genuinely cannot predict: a restored file whose bytes do not match their digest,
one whose bytes are not a format this app stores, and whether the portrait the diver took was
still theirs to replace when the write reached it.

**Atomicity is in rows, and the blobs sit deliberately outside it.** Nothing here commits;
the caller does, once, at the end - so a failed, refused or interrupted import writes no
rows at all, and a retry after a timeout can never half-duplicate a logbook. The files
volume is written *before* that commit, which is the ordering `store_recording_file` and
`store_certification_file` already use for the same reason: every database-visible state
names bytes that exist, and the only thing a failure can leave is an unreferenced file.
That is the recorded and accepted orphan case, reclaimed by `sweep_orphaned_files.py`; there
is no compensating unlink, which is the concurrent-write trap `DECISIONS.md` records as
having already gone wrong once. The objects are held back in a `StagedFiles` until the
whole import has fitted the account (`staging.py`); a caller that hands none gets them
written at the end of this file's rows.

**A file that is one recording's is stored as the dive form stores it**: its row, then the
recording derived from all its files through `rederive_recording`, so the recording an
import creates or fills is the one the form would for the same files in the same order.

The write order is the planner's (`_Planner.plan`), so every reference resolves to a
row that already exists.
"""

import hashlib
import logging
import uuid as uuid_pkg
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from typing import Any, cast

from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool
from uuid6 import uuid7

from ...crud.crud_checkin_details import write_checkin_details
from ...crud.crud_dive_dive_sites import replace_dive_sites_for_dive
from ...crud.crud_dive_gear_items import replace_gear_items_for_dive
from ...crud.crud_dive_mixtures import get_mixtures_for_dive, replace_mixtures_for_dive, vessel_ids_for_dive
from ...crud.crud_dive_sites import save_commons_site
from ...crud.crud_dive_species import replace_species_for_dive
from ...crud.crud_gear_set_items import replace_gear_items_for_set
from ...crud.crud_people import (
    StoredReference,
    replace_people_for_course,
    replace_people_for_dive,
    replace_people_for_trip,
)
from ...crud.crud_tags import replace_tags_for_dive, replace_tags_for_dive_site, tag_ids_by_name
from ...models.certification import Certification
from ...models.certification_file import CertificationFile
from ...models.contact import Contact
from ...models.course import Course
from ...models.dive import Dive
from ...models.dive_conditions import DiveConditions
from ...models.dive_dive_site import DiveDiveSite
from ...models.dive_file import DiveFile
from ...models.dive_gear_item import DiveGearItem
from ...models.dive_mixture import DiveMixture
from ...models.dive_person import DivePerson
from ...models.dive_recording import DiveRecording
from ...models.dive_site import DiveSite
from ...models.dive_species import DiveSpecies
from ...models.dive_tag import DiveTag
from ...models.gear_item import GearItem
from ...models.gear_service_record import GearServiceRecord
from ...models.gear_service_schedule import GearServiceSchedule
from ...models.gear_set import GearSet
from ...models.person import Person
from ...models.saved_site import SavedSite
from ...models.trip import Trip
from ...models.trip_part import TripPart
from ...schemas.certification import CertificationSide
from ...schemas.checkin_details import CheckinDetailsUpdate
from ...schemas.dive import DiveMode, Salinity
from ...schemas.dive_mixture import DiveMixtureCreate
from ...schemas.logbook_import import ImportNote, ImportNoteCode
from ...schemas.parsed_dive import DiveMixtureSchema, ParsedDecoModel, ParsedDevice
from ..certification_files import KEY_KIND as CERTIFICATION_KEY_KIND
from ..certification_files import (
    UnsupportedCardFileError,
    sniff_content_type,
    strip_card_image,
)
from ..dive_computers import show_first_by_default
from ..dive_conditions import FILLABLE as FILLABLE_CONDITIONS
from ..dive_conditions import restore_conditions
from ..dive_files import KEY_KIND as DIVE_FILE_KEY_KIND
from ..dive_files import (
    TECH_SCALAR_FIELDS,
    LinkedCylinder,
    RecordingChange,
    apply_gas_mapping,
    derive_dive_fixes,
    extract_recording,
    fill_dive_mixtures,
    fill_tech_scalars,
    load_recording_files,
    rederive_recording,
    relabel_gas_numbers,
    store_file_fixes,
)
from ..dive_profiles import (
    IMPORT_PARSER_KEY,
    get_existing_profile,
    profile_payload_digest,
    recording_source_digest,
    store_profile,
)
from ..dive_reader import run_in_conversion_thread
from ..dive_recordings import (
    DECO_MODEL_COLUMNS,
    DEVICE_COLUMNS,
    create_recording,
    fill_device_fields,
    fill_gate_figures,
    fill_readouts,
    fill_recording_settings,
    fill_start,
    next_ordinal,
    recording_start,
    store_gate_figures,
)
from ..dive_stats import recalculate_dive_stats
from ..gear_service import recalculate_service_schedule, reconstruct_dive_time_snapshots
from ..gear_stats import recalculate_gear_dive_counts
from ..recording_clocks import settle_clocks
from ..user_pictures import write_imported_portrait
from .planner import (
    Action,
    ImportPlan,
    PlannedDiveFill,
    PlannedFile,
    PlannedPersonReference,
    PlannedProfile,
    PlannedRecord,
    PlannedRecording,
    PlannedRecordingMatch,
)
from .reader import LoadedImport
from .staging import StagedFiles

logger = logging.getLogger(__name__)


class ImportDiveGoneError(Exception):
    """A dive the plan writes a recording beneath was deleted while the import was applied,
    which fails the apply whole."""


def _read_digested(loaded: LoadedImport, path: str) -> tuple[bytes, str] | None:
    """One file's bytes and their SHA-256, or `None` when they cannot be had - in a thread,
    since inflating a member and hashing it both take as long as the file is large."""
    data = loaded.read_member(path)
    return None if data is None else (data, hashlib.sha256(data).hexdigest())


@dataclass(frozen=True, slots=True)
class _StoredBlob:
    """A binary that is already on the volume, waiting for the row that names it."""

    storage_key: str
    digest: str
    byte_size: int
    # What the object occupies, which for a dive-computer file is its zstd frame.
    stored_byte_size: int
    content_type: str


@dataclass(frozen=True, slots=True)
class ShownByDefault:
    """An attach that moved its recording to the front of a dive: the dive, the ordinal the
    recording was written at, and the document dive it came from."""

    dive_id: int
    ordinal: int
    source_uuid: uuid_pkg.UUID


@dataclass(frozen=True, slots=True)
class WrittenImport:
    """What one file's write did that its plan could not say: the row each dive it created
    went into, by the document's uuid, and how many files each recording match
    stored and the ordinal its recording holds on its dive once the file is written - both
    aligned with `ImportPlan.recording_matches`, an attach's slot being assigned only as it is
    written - and the attaches whose recording became the one shown by default, in order."""

    dive_ids: dict[uuid_pkg.UUID, int]
    match_files: list[int]
    match_ordinals: list[int]
    shown_by_default: list[ShownByDefault]


class _Writer:
    def __init__(
        self, db: AsyncSession, *, user_id: int, loaded: LoadedImport, plan: ImportPlan, staged: StagedFiles
    ) -> None:
        self._db = db
        self._user_id = user_id
        self._loaded = loaded
        self._plan = plan
        self._staged = staged
        self._match_files: list[int] = []
        self.match_ordinals: list[int] = []
        self.shown_by_default: list[ShownByDefault] = []
        self._now = datetime.now(UTC)
        # Document uuid -> row id, per collection. Seeded with everything the plan already
        # resolved (a link names a row) and filled in as rows are created.
        self._ids: dict[tuple[str, uuid_pkg.UUID], int] = {
            (collection, record.source_uuid): record.row_id
            for collection, records in plan.records.items()
            for record in records.values()
            if record.row_id is not None
        }
        # Every schedule whose due dates this import invalidated - the ones it wrote, and
        # the ones it merely hung a new service record on. The second kind is what a
        # "recalculate what I created" reading misses; see `_recalculate`.
        self._schedule_ids: list[int] = []
        # Schedules and records whose document stated no dive-time snapshot.
        self._reconstruct_schedule_ids: list[int] = []
        self._reconstruct_record_ids: list[int] = []
        # Tag name -> row id, for every name the plan's dives and tag list carry.
        self._tag_ids: dict[str, int] = {}
        # Each (document dive, stored dive) whose cylinders a recording's own write already paired
        # with the dive's: an attach maps them onto the dive's labels, and a fill that brings its
        # file re-derives them. The dive fill leaves those cylinders to it.
        self._paired: set[tuple[uuid_pkg.UUID, int]] = set()

    # ------------------------------------------------------------------ helpers

    def _id(self, collection: str, source_uuid: uuid_pkg.UUID | None) -> int | None:
        return None if source_uuid is None else self._ids.get((collection, source_uuid))

    def dive_id(self, source_uuid: uuid_pkg.UUID) -> int:
        return self._ids[("dives", source_uuid)]

    @property
    def match_files(self) -> list[int]:
        return list(self._match_files)

    def _ids_for(self, collection: str, source_uuids: list[uuid_pkg.UUID]) -> list[int]:
        return [row_id for row_id in (self._id(collection, one) for one in source_uuids) if row_id is not None]

    def _vessel_ids(self, mixtures: list[DiveMixtureCreate]) -> dict[uuid_pkg.UUID, int]:
        """A planned dive's cylinder links, whose `gear_item_uuid` the planner resolved to the
        gear record's source uuid, mapped to the rows this import wrote or matched for them."""
        return {
            source: row_id
            for mixture in mixtures
            if (source := mixture.gear_item_uuid) is not None and (row_id := self._id("gear", source)) is not None
        }

    async def _write_row(self, collection: str, model: Any, record: PlannedRecord) -> int:
        """Insert a new row, recording the id its document uuid now names."""
        result = await self._db.execute(
            # `uuid` is spelled out rather than left to `PublicUUIDMixin`'s
            # `default_factory`: that is a dataclass-level default applied when the ORM
            # constructs an instance, and a Core-level INSERT never constructs one.
            insert(model).values(**record.values, uuid=record.uuid).returning(model.id)
        )
        row_id = int(result.scalar_one())
        self._ids[(collection, record.source_uuid)] = row_id
        return row_id

    def _note(
        self, code: ImportNoteCode, message: str, *, collection: str | None = None, uuid: uuid_pkg.UUID | None = None
    ) -> None:
        self._plan.notes.append(ImportNote(code=code, collection=collection, uuid=uuid, message=message))

    # ------------------------------------------------------------------ blobs

    async def _store_blob(
        self, planned: PlannedFile, *, kind: str, collection: str, record_uuid: uuid_pkg.UUID, sniff: bool
    ) -> _StoredBlob | None:
        """Verify one file the import stores and stage it for the volume.

        **The digest is checked against the one the plan names** - an archive's member
        against the document's own manifest entry, which is what makes a restored file
        verified end to end rather than merely present: the entry was written from the source
        instance's stored digest, so a match says the bytes survived the export, the zip and
        the transfer intact. An imported file is checked against the digest it was read
        under.

        `sniff` is for card images, whose content type is read off the leading bytes exactly
        as `store_certification_file` reads it - a document is no more trustworthy about a
        media type than an uploader is, and that value ends up in a response header. They are
        stripped of their metadata as an upload is, so an export made before uploads were
        stripped does not bring a card's location back; what is stored, and keyed, is the
        stripped image under its own digest.
        """
        read = await run_in_threadpool(_read_digested, self._loaded, planned.archive_path)
        if read is None:
            # Either the member vanished from the container's index or it would not inflate
            # - a password-protected archive, a CRC failure, a compression method this build
            # has no decoder for. `read_member` collapses them because the answer here is
            # the same for all of them, and it is not "abort a half-written import".
            self._file_skipped(collection, record_uuid, "its bytes could not be read out of the archive")
            return None
        data, digest = read
        if digest != planned.sha256:
            self._file_skipped(collection, record_uuid, "its bytes did not match the digest the document recorded")
            return None

        content_type = planned.content_type
        strip: Callable[[bytes], bytes] | None = None
        if sniff:
            try:
                content_type = sniff_content_type(data)
            except UnsupportedCardFileError:
                self._file_skipped(collection, record_uuid, "its bytes are not an image or a PDF")
                return None
            strip = partial(strip_card_image, content_type=content_type)
            try:
                data = await run_in_threadpool(strip, data)
            except UnsupportedCardFileError:
                self._file_skipped(collection, record_uuid, "its image is damaged")
                return None
            digest = hashlib.sha256(data).hexdigest()

        # Minted per write and never derived from the row, which is `blob_store.new_key`'s
        # whole rule: a retired key must never be mintable again, or a concurrent write's
        # post-commit unlink deletes the file another request has just put there. Re-read
        # when it is written rather than held, so an import's files are not all in memory at
        # once.
        key, stored_byte_size = self._staged.stage(
            kind=kind,
            sha256=digest,
            size=len(data),
            read=self._rereader(planned.archive_path, planned.sha256, strip=strip, digest=digest),
        )
        return _StoredBlob(
            storage_key=key,
            digest=digest,
            byte_size=len(data),
            stored_byte_size=stored_byte_size,
            content_type=content_type,
        )

    def _rereader(
        self, path: str, manifest: str, *, strip: Callable[[bytes], bytes] | None, digest: str
    ) -> Callable[[], bytes]:
        """How a staged file's bytes are read again when it is written: checked against the
        manifest's digest, stripped again where they were stripped, and checked against the
        digest they were staged under, since a key names its bytes' digest and a row claims
        the bytes exist."""

        def read() -> bytes:
            data = self._loaded.read_member(path)
            if data is not None and hashlib.sha256(data).hexdigest() == manifest:
                if strip is not None:
                    data = strip(data)
                if hashlib.sha256(data).hexdigest() == digest:
                    return data
            raise RuntimeError(f"A file staged for storage under {digest} could not be read back")

        return read

    def _file_skipped(self, collection: str, record_uuid: uuid_pkg.UUID, reason: str) -> None:
        """Correct the plan's file counts for the one thing planning cannot know.

        `member_size` told the plan the member was there and small enough; only reading it
        can say whether it is the file the document claims. So the count moves here rather
        than the review being vaguer about it.
        """
        self._plan.files_restored -= 1
        self._plan.files_skipped += 1
        self._note(
            ImportNoteCode.FILE_SKIPPED,
            f"A stored file was not restored because {reason}.",
            collection=collection,
            uuid=record_uuid,
        )

    # ------------------------------------------------------------------ collections

    async def write(self) -> None:
        await self._write_check_in()
        await self._write_portrait()
        await self._write_contacts()
        await self._write_people()
        await self._write_trips()
        await self._write_courses()
        # Before the sites, which name tags as the dives do.
        await self._write_tags()
        await self._write_sites()
        await self._write_gear()
        await self._write_gear_sets()
        await self._write_schedules()
        await self._write_service_records()
        await self._write_certifications()
        await self._write_dives()
        # After the dives, deliberately: no match names a dive of this file's own, and
        # writing them last keeps that true of the order as well as of the plan.
        await self._write_recording_matches()
        await self._write_dive_fills()
        await self._settle_clocks()
        await self._recalculate()

    async def _write_check_in(self) -> None:
        """Through the route's own write, so a policy saved unchanged keeps its reminder."""
        if self._plan.check_in_values:
            await write_checkin_details(
                self._db,
                user_id=self._user_id,
                values=CheckinDetailsUpdate.model_validate(self._plan.check_in_values),
                commit=False,
            )

    async def _write_portrait(self) -> None:
        portrait = self._plan.portrait
        if portrait is None or not portrait.take:
            return
        if await write_imported_portrait(
            self._db,
            user_id=self._user_id,
            picture=portrait.picture,
            filename=portrait.filename,
            held=portrait.held,
            put=self._staged.put,
        ):
            self._note(
                ImportNoteCode.CHECK_IN_DETAIL_WRITTEN, "The portrait chosen in the review was saved to this account."
            )
        else:
            self._note(
                ImportNoteCode.PORTRAIT_KEPT,
                "This account's portrait was kept: it changed while the archive's was being saved.",
            )

    async def _write_contacts(self) -> None:
        for record in self._plan.writable("contacts"):
            await self._write_row("contacts", Contact, record)

    async def _write_people(self) -> None:
        for record in self._plan.writable("people"):
            await self._write_row("people", Person, record)

    def _person_id(self, reference: PlannedPersonReference | None) -> int | None:
        if reference is None:
            return None
        return reference.row_id or self._id("people", reference.source_uuid)

    def _people(self, children: dict[str, Any]) -> list[StoredReference]:
        """A host's people as the join tables store them, the ones that resolved to no row
        left out."""
        return [
            (person_id, reference.role)
            for reference in children.get("people") or []
            if (person_id := self._person_id(reference)) is not None
        ]

    def _contact_id(self, record: PlannedRecord) -> int | None:
        """The contact a record names: a row the planner already matched by name, or one a
        reference resolves to."""
        return record.children.get("contact_id") or self._id("contacts", record.children.get("contact_uuid"))

    async def _write_trips(self) -> None:
        for record in self._plan.writable("trips"):
            trip_id = await self._write_row("trips", Trip, record)
            parts = record.children.get("parts") or []
            if parts:
                await self._db.execute(
                    insert(TripPart),
                    [
                        {
                            "trip_id": trip_id,
                            **{column: value for column, value in row.items() if column != "accommodation_uuid"},
                            "accommodation_contact_id": self._id("contacts", row.get("accommodation_uuid")),
                        }
                        for row in parts
                    ],
                )
            await replace_people_for_trip(self._db, trip_id, self._people(record.children), commit=False)

    async def _write_courses(self) -> None:
        for record in self._plan.writable("courses"):
            record.values["contact_id"] = self._contact_id(record)
            course_id = await self._write_row("courses", Course, record)
            await replace_people_for_course(self._db, course_id, self._people(record.children), commit=False)

    async def _write_sites(self) -> None:
        for record in self._plan.writable("sites"):
            site_id = await self._write_row("sites", DiveSite, record)
            await self._db.execute(
                insert(SavedSite).values(
                    user_id=record.values["user_id"],
                    dive_site_id=site_id,
                    notes=record.children["notes"],
                    created_at=record.values["created_at"],
                    custom_properties=record.children["custom_properties"],
                )
            )
            tag_ids = [self._tag_ids[name] for name in record.children.get("tags") or []]
            if tag_ids:
                await replace_tags_for_dive_site(self._db, site_id, tag_ids, user_id=self._user_id, commit=False)
        await self._save_commons_sites()

    async def _save_commons_sites(self) -> None:
        """The Commons records the document names and the caller has not saved: a saved row and
        their tags, with nothing written to the record."""
        for record in self._plan.commons_to_save():
            site_id = cast(int, record.row_id)
            saved = await save_commons_site(
                self._db,
                user_id=self._user_id,
                dive_site_id=site_id,
                notes=record.children["notes"],
                custom_properties=record.children["custom_properties"],
            )
            tag_ids = [self._tag_ids[name] for name in record.children.get("tags") or []]
            if saved and tag_ids:
                await replace_tags_for_dive_site(self._db, site_id, tag_ids, user_id=self._user_id, commit=False)

    async def _write_gear(self) -> None:
        for record in self._plan.writable("gear"):
            await self._write_row("gear", GearItem, record)

    async def _write_gear_sets(self) -> None:
        for record in self._plan.writable("gear_sets"):
            set_id = await self._write_row("gear_sets", GearSet, record)
            await replace_gear_items_for_set(
                db=self._db,
                gear_set_id=set_id,
                gear_item_ids=self._ids_for("gear", record.children.get("gear_uuids") or []),
                commit=False,
            )

    async def _write_schedules(self) -> None:
        for record in self._plan.writable("gear_service_schedules"):
            gear_item_id = self._id("gear", record.children.get("gear_uuid"))
            if gear_item_id is None:
                continue
            record.values["gear_item_id"] = gear_item_id
            schedule_id = await self._write_row("gear_service_schedules", GearServiceSchedule, record)
            if record.children.get("reconstruct_dive_time"):
                self._reconstruct_schedule_ids.append(schedule_id)
            self._stale_schedule(schedule_id)

    async def _write_service_records(self) -> None:
        for record in self._plan.writable("gear_service_records"):
            gear_item_id = self._id("gear", record.children.get("gear_uuid"))
            if gear_item_id is None:
                continue
            record.values["gear_item_id"] = gear_item_id
            schedule_id = self._id("gear_service_schedules", record.children.get("schedule_uuid"))
            record.values["gear_service_schedule_id"] = schedule_id
            record.values["contact_id"] = self._contact_id(record)
            record_id = await self._write_row("gear_service_records", GearServiceRecord, record)
            if record.children.get("reconstruct_dive_time"):
                self._reconstruct_record_ids.append(record_id)
            # **Whether or not this import wrote that schedule.** A record attached to a rule
            # the caller already had moves its due dates exactly as one attached to a rule
            # this import created does, and `api/v1/gear_service.py` recalculates on every
            # record create, update and delete for precisely that reason. Collecting only
            # the schedules this import wrote left a linked one carrying a stale
            # `last_service_on`, stale `next_due_*`, and stale notify state that would go on
            # suppressing the reminder for a threshold it had already crossed.
            self._stale_schedule(schedule_id)

    async def _write_certifications(self) -> None:
        for record in self._plan.writable("certifications"):
            record.values["course_id"] = self._id("courses", record.children.get("course_uuid"))
            record.values["contact_id"] = self._contact_id(record)
            record.values["instructor_id"] = self._person_id(record.children.get("instructor"))
            certification_id = await self._write_row("certifications", Certification, record)
            for side in (CertificationSide.FRONT, CertificationSide.BACK):
                planned = record.children.get(side.value)
                if planned is None:
                    continue
                stored = await self._store_blob(
                    planned,
                    kind=CERTIFICATION_KEY_KIND,
                    collection="certifications",
                    record_uuid=record.source_uuid,
                    sniff=True,
                )
                if stored is None:
                    continue
                await self._db.execute(
                    insert(CertificationFile).values(
                        certification_id=certification_id,
                        side=side.value,
                        content_type=stored.content_type,
                        byte_size=stored.byte_size,
                        original_filename=planned.original_filename,
                        sha256=stored.digest,
                        storage_key=stored.storage_key,
                        uuid=uuid7(),
                        created_at=self._now,
                    )
                )

    async def _write_tags(self) -> None:
        """Every tag the sites, the dives and the tag list name, the ones the caller has
        matched by the unique index's own fold and the rest created."""
        names = [*self._plan.tags]
        for children in (
            *(record.children for record in self._plan.writable("sites")),
            *(record.children for record in self._plan.commons_to_save()),
            *(record.children for record in self._plan.writable("dives")),
            *(fill.children for fill in self._plan.dive_fills),
        ):
            names.extend(children.get("tags") or [])
        self._tag_ids = await tag_ids_by_name(self._db, user_id=self._user_id, names=list(dict.fromkeys(names)))

    async def _write_dives(self) -> None:
        for record in self._plan.writable("dives"):
            record.values["trip_id"] = self._id("trips", record.children.get("trip_uuid"))
            record.values["course_id"] = self._id("courses", record.children.get("course_uuid"))
            record.values["contact_id"] = self._contact_id(record)
            dive_id = await self._write_row("dives", Dive, record)

            mixtures = [DiveMixtureCreate(**row) for row in record.children.get("mixtures") or []]
            await replace_mixtures_for_dive(
                db=self._db,
                dive_id=dive_id,
                mixtures=mixtures,
                commit=False,
                gear_item_ids=self._vessel_ids(mixtures),
            )
            await replace_dive_sites_for_dive(
                db=self._db,
                dive_id=dive_id,
                dive_site_ids=self._ids_for("sites", record.children.get("site_uuids") or []),
                commit=False,
            )
            await replace_gear_items_for_dive(
                db=self._db,
                dive_id=dive_id,
                gear_item_ids=self._ids_for("gear", record.children.get("gear_uuids") or []),
                commit=False,
            )
            await replace_species_for_dive(
                db=self._db, dive_id=dive_id, sightings=record.children.get("sightings") or [], commit=False
            )
            await replace_people_for_dive(self._db, dive_id, self._people(record.children), commit=False)
            await replace_tags_for_dive(
                self._db, dive_id, [self._tag_ids[name] for name in record.children.get("tags") or []], commit=False
            )
            for recording in record.children.get("recordings") or []:
                await self._write_recording(record, dive_id, recording)
            # After the sites, whose pin the record's position is checked against.
            if (conditions := record.children.get("conditions")) is not None:
                await restore_conditions(self._db, dive_id, conditions, record.values)

    async def _write_recording(
        self, record: PlannedRecord, dive_id: int, planned: PlannedRecording, *, ordinal: int | None = None
    ) -> int:
        """One recording, its files and its samples, which have to agree with each other.

        **A recording holding the imported file itself is the dive form's**: created from the
        document's reading of the file, then given the file and derived from it by
        `rederive_recording` - its profile keyed by the file's format, the digest of its files
        and the reader's version, its labels, gate figures and readouts rewritten - exactly
        as the form's attach leaves the recording it creates. `_keep` does that.

        Otherwise `dive_profile.source_sha256`'s documented job is to match what the profile
        was read out of - `should_extract` and the backfill's candidate query both select on
        the mismatch - so it splits by path. On the **archive** path it records the restored
        files' digest, which is truthful (the source instance extracted precisely this
        profile from precisely those bytes) and leaves files and profile in agreement. The
        profile is still the document's, which no reader of this instance produced, so its
        `reader_version` is NULL - and a restored file this build reads makes the recording a
        backfill candidate, re-read from its restored bytes on the next run. With **no file**
        there are no file rows - the recording cannot be a candidate - and the column records
        the imported payload's own digest, purely as provenance.

        That is not the invention rule being bent: §5.4 governs logbook data a writer emits,
        and these columns describe where *this instance's copy* came from, which really is
        the import.

        `parser_key` is `divejson_import` whenever this instance stored no bytes, and that is
        more than provenance: it is what tells both backfills these samples can never be
        re-derived here, so nothing later overwrites them with an extraction off files the
        recording does not have.
        """
        position = planned.ordinal if ordinal is None else ordinal
        recording_id = await create_recording(
            self._db,
            dive_id=dive_id,
            user_id=self._user_id,
            ordinal=position,
            mode=None if planned.mode is None else DiveMode(planned.mode),
            salinity=None if planned.salinity is None else Salinity(planned.salinity),
            readouts=planned.readouts,
            start_time=planned.start_time,
            utc_offset_minutes=planned.utc_offset_minutes,
            duration=planned.duration,
            max_depth=planned.max_depth,
        )
        # The device columns and the model's, both already keyed by column name and both
        # already bounded by the planner - one statement rather than two, since they land on
        # the same row and neither depends on the other. `mode` goes through
        # `create_recording` instead, being a plain column the insert already names.
        columns = {**planned.device, **planned.deco_model}
        if columns:
            await self._db.execute(update(DiveRecording).where(DiveRecording.id == recording_id).values(**columns))

        digests, parser_key = await self._write_recording_files(
            record.source_uuid, recording_id=recording_id, dive_id=dive_id, planned_files=planned.files
        )
        if planned.kept is not None and await self._keep(
            planned.kept,
            record_uuid=record.source_uuid,
            recording_id=recording_id,
            dive_id=dive_id,
            ordinal=position,
            origin=(planned.start_time, planned.utc_offset_minutes),
            change=RecordingChange.CREATED,
        ):
            return recording_id

        if planned.profile is None:
            return recording_id
        await store_profile(
            self._db,
            recording_id=recording_id,
            dive_id=dive_id,
            profile=planned.profile.profile,
            source_sha256=recording_source_digest(digests) if digests else _payload_digest(planned.profile),
            parser_key=(parser_key or IMPORT_PARSER_KEY) if digests else IMPORT_PARSER_KEY,
            reader_version=None,
            commit=False,
            duration=planned.profile.duration,
        )
        return recording_id

    async def _keep(
        self,
        planned: PlannedFile,
        *,
        record_uuid: uuid_pkg.UUID,
        recording_id: int,
        dive_id: int,
        ordinal: int,
        origin: tuple[datetime | None, int | None],
        change: RecordingChange,
    ) -> bool:
        """Store the imported file on a recording and derive the recording from its files, as
        `store_recording_file` does. Returns whether the file was stored.

        `origin` is the recording's stored start before the file arrived, which the form's
        attach places each file's samples against; `change` is `CREATED` for a recording the
        file creates and `JOINED` for one that already existed. The files a recording already
        holds are read in attach order - this import's own from the files it holds, the
        account's from the store - and none of this import's is converted twice.
        """
        if not await self._place_dive_file(
            planned, record_uuid=record_uuid, recording_id=recording_id, dive_id=dive_id
        ):
            return False
        kept = self._loaded.kept
        if kept is not None:
            self._staged.extractions[kept.sha256] = kept.extraction
        files = await load_recording_files(self._db, recording_id=recording_id, held=self._staged.held)
        extraction = await run_in_conversion_thread(
            extract_recording, files, self._staged.extractions, start_time=origin[0], utc_offset_minutes=origin[1]
        )
        await rederive_recording(
            self._db,
            recording_id=recording_id,
            dive_id=dive_id,
            ordinal=ordinal,
            change=change,
            files=files,
            extraction=extraction,
        )
        # A file added, so the dive's fixes are its files', as the form's attach leaves them.
        await store_file_fixes(self._db, recording_id=recording_id, fixes=extraction.fixes)
        await derive_dive_fixes(self._db, dive_id=dive_id, clear=True)
        return True

    async def _write_recording_files(
        self,
        source_uuid: uuid_pkg.UUID,
        *,
        recording_id: int,
        dive_id: int,
        planned_files: Sequence[PlannedFile],
    ) -> tuple[list[str], str | None]:
        """Store an archive's bytes against one recording. Returns their digests, in order.

        Shared by both write paths, and that is the point: a recording the import *creates*
        and one it *fills* are alike in this respect - each is a record whose files the
        archive is carrying, and the planner has already counted and claimed them either
        way. It lived inside `_write_recording` while only that path had files, and the fill
        path then silently dropped every one of them while the report went on saying
        `files.restored`.

        **Their fixes are not read here**, any more than their samples are: the rows are stored
        unread and the worker reads them (`read_unread_file_fixes`), deriving the dive's fixes
        then without clearing - so until it does, the dive keeps the ones its document gave.
        """
        digests: list[str] = []
        parser_key: str | None = None
        for planned_file in planned_files:
            if not await self._place_dive_file(
                planned_file, record_uuid=source_uuid, recording_id=recording_id, dive_id=dive_id
            ):
                continue
            digests.append(planned_file.sha256)
            parser_key = parser_key or planned_file.parser_key
        return digests, parser_key

    async def _place_dive_file(
        self, planned: PlannedFile, *, record_uuid: uuid_pkg.UUID, recording_id: int, dive_id: int
    ) -> bool:
        """Store one dive-computer file on a recording. Returns whether the recording now holds it."""
        stored = await self._store_blob(
            planned, kind=DIVE_FILE_KEY_KIND, collection="dives", record_uuid=record_uuid, sniff=False
        )
        if stored is None:
            return False
        await self._insert_dive_file(stored, planned, recording_id=recording_id, dive_id=dive_id)
        return True

    async def _insert_dive_file(
        self, stored: _StoredBlob, planned: PlannedFile, *, recording_id: int, dive_id: int
    ) -> None:
        await self._db.execute(
            insert(DiveFile).values(
                user_id=self._user_id,
                recording_id=recording_id,
                dive_id=dive_id,
                sha256=stored.digest,
                content_type=stored.content_type,
                byte_size=stored.byte_size,
                stored_byte_size=stored.stored_byte_size,
                original_filename=planned.original_filename,
                parser_key=planned.parser_key or IMPORT_PARSER_KEY,
                storage_key=stored.storage_key,
                uuid=uuid7(),
                created_at=self._now,
                descriptor_vendor=None if planned.descriptor is None else planned.descriptor.vendor,
                descriptor_product=None if planned.descriptor is None else planned.descriptor.product,
                descriptor_model=None if planned.descriptor is None else planned.descriptor.model,
                fallback_start=planned.fallback_start,
            )
        )

    async def _write_recording_matches(self) -> None:
        """Apply the incoming recordings that belong to dives the caller already has.

        **After every dive is written**, which is what stops a match landing on a dive this
        same file created: the gates ran against the logbook as it was when the plan was
        made - before this file, and after any file of the same import that came before it -
        so every `dive_id` here is a row that predates this file, and walking this list last
        keeps the write in the same order the plan reasoned in.

        A **fill** writes no recording row. It fills the stored recording's blanks - its
        device columns, its settings, its readouts, its start, the two figures the gates
        compare - and, where that recording had no samples at all, its profile. Nothing the
        diver can edit is ever overwritten, which is the whole rule: the diver may have
        corrected any of it, and a fill that won an argument with an edit would be the silent
        loss this repository already refuses on the backfill path. Samples are not such a
        value, and richer ones replace the recording's profile and the gate figures read off it
        (`PlannedRecordingMatch.replaces_profile`). A fill that brings the imported file itself
        is the one exception, and it is the form's: the recording is derived from its files, a
        second file of one recording filling and never overwriting, the dive's cylinders among
        them. What the document says of the dive is `_write_dive_fills`'.

        An **attach** appends a recording to that dive, after its last. It touches none of
        the dive's own figures - those are the primary recording's - and it maps its
        cylinder labels onto the dive's own list, because `gas_number` is dive-scoped and a
        second computer numbers its tanks its own way, filling the blanks of the rows it pairs
        with: the cylinders are the dive's, not the primary recording's.

        **Once every match is written**, an attached recording whose computer stands before the
        primary's in the account's order of dive computers moves to the front, as *Show by
        default* would move it after the file (`show_first_by_default`).
        """
        attached: list[tuple[int, int]] = []
        for index, match in enumerate(self._plan.recording_matches):
            if match.kind == "attach":
                files, recording_id = await self._attach_recording(match)
                self._match_files.append(files)
                attached.append((index, recording_id))
            elif match.kind == "belong":
                self.match_ordinals.append(match.ordinal or 0)
                self._match_files.append(await self._join_recording(match))
            else:
                self.match_ordinals.append(match.ordinal or 0)
                self._match_files.append(await self._fill_recording(match))
        for index, recording_id in attached:
            match = self._plan.recording_matches[index]
            moved = await show_first_by_default(
                self._db, user_id=self._user_id, dive_id=match.dive_id, recording_id=recording_id
            )
            if moved is not None:
                self._shown_first(index, moved)

    async def _attach_recording(self, match: PlannedRecordingMatch) -> tuple[int, int]:
        """Append the match's recording to its dive. Returns how many files it stored, and the
        recording's row id.

        An arrival, so the dive's blank cylinders fill from the ones it pairs with. A
        recording holding the imported file is labelled and filled by the re-derivation, as
        the form's attach does it, and doing it here too would map it twice; one without
        pairs, fills and appends on the same terms, with samples or without.
        """
        ordinal = await next_ordinal(self._db, dive_id=match.dive_id)
        self.match_ordinals.append(ordinal)
        stored_mixtures = await get_mixtures_for_dive(db=self._db, dive_id=match.dive_id)
        planned = match.recording
        if planned.kept is None and match.mixtures:
            # The document's links are source uuids; the dive's stored rows link by the items'
            # own, so each is translated to its row's before the pairing compares them.
            vessels = await self._stored_uuids([row.get("gear_item_uuid") for row in match.mixtures])
            mapping, cylinders = relabel_gas_numbers(
                [
                    LinkedCylinder(**{**row, "gear_item_uuid": vessels.get(row.get("gear_item_uuid"))})
                    for row in match.mixtures
                ],
                stored_mixtures,
                fill=True,
            )
            self._paired.add((match.source_uuid, match.dive_id))
            if planned.profile is not None:
                remapped = apply_gas_mapping(planned.profile.profile, mapping)
                if remapped is not None:
                    planned = replace(planned, profile=replace(planned.profile, profile=remapped))
            if cylinders is not None:
                await replace_mixtures_for_dive(
                    db=self._db,
                    dive_id=match.dive_id,
                    mixtures=cylinders,
                    commit=False,
                    gear_item_ids=await vessel_ids_for_dive(self._db, cylinders, dive_id=match.dive_id),
                )
        if planned.kept is not None:
            self._paired.add((match.source_uuid, match.dive_id))
        record = PlannedRecord(action=Action.CREATE, source_uuid=match.source_uuid, uuid=match.source_uuid)
        recording_id = await self._write_recording(record, match.dive_id, planned, ordinal=ordinal)
        return await self._files_on(recording_id), recording_id

    def _shown_first(self, moved_index: int, moved: int) -> None:
        """Follow the attach at `moved_index` moving its recording from `moved` to the front:
        every match of this file on that dive whose recording stood ahead of it is one place on."""
        match = self._plan.recording_matches[moved_index]
        for index, ordinal in enumerate(self.match_ordinals):
            if (
                index != moved_index
                and self._plan.recording_matches[index].dive_id == match.dive_id
                and ordinal < moved
            ):
                self.match_ordinals[index] = ordinal + 1
        self.match_ordinals[moved_index] = 0
        self.shown_by_default.append(
            ShownByDefault(dive_id=match.dive_id, ordinal=moved, source_uuid=match.source_uuid)
        )

    async def _stored_uuids(self, sources: list[uuid_pkg.UUID | None]) -> dict[uuid_pkg.UUID | None, uuid_pkg.UUID]:
        """The public uuid of the gear row each source uuid was written or matched to."""
        ids = {source: row_id for source in sources if (row_id := self._id("gear", source)) is not None}
        if not ids:
            return {}
        rows = await self._db.execute(select(GearItem.id, GearItem.uuid).where(GearItem.id.in_(set(ids.values()))))
        uuid_by_id = {row.id: row.uuid for row in rows}
        return {source: uuid_by_id[row_id] for source, row_id in ids.items() if row_id in uuid_by_id}

    async def _files_on(self, recording_id: int) -> int:
        return int(
            (await self._db.execute(select(func.count()).where(DiveFile.recording_id == recording_id))).scalar_one()
        )

    async def _join_recording(self, match: PlannedRecordingMatch) -> int:
        """Store on a stored recording the files of a document recording that is already it.
        Returns how many it stored.

        The archive's and the imported file alike, unread, as an archive's files of a fill are:
        nothing of the recording is filled or re-derived from a reading of one record of a merged
        dive, and the worker reads their fixes as it reads any unread file. What the document says
        of the dive itself is `_write_dive_fills`'.
        """
        if match.recording_id is None:  # pragma: no cover - a `belong` always names one
            return 0
        planned = match.recording
        files = [*planned.files, *(() if planned.kept is None else (planned.kept,))]
        digests, _ = await self._write_recording_files(
            match.source_uuid, recording_id=match.recording_id, dive_id=match.dive_id, planned_files=files
        )
        return len(digests)

    async def _fill_recording(self, match: PlannedRecordingMatch) -> int:
        """Fill a stored recording from a second reading of it. Returns how many files it stored."""
        planned = match.recording
        if match.recording_id is None:  # pragma: no cover - a `fill` always names one
            return 0
        # Read before `fill_start` can give a start-less recording one: the form's attach
        # places a joining file against the recording as it was, and so does this.
        origin = await recording_start(self._db, recording_id=match.recording_id)

        await fill_device_fields(
            self._db,
            recording_id=match.recording_id,
            device=ParsedDevice(**{member: planned.device.get(column) for member, column in DEVICE_COLUMNS.items()}),
        )
        # The same fill-only rule for the two settings, through the same helper the attach
        # path uses: this document is a second reading of a record the logbook already holds,
        # so it contributes what the stored recording has no value for and overwrites nothing.
        #
        # Rebuilt as the parsed shapes because that is what the fill takes, and the round trip
        # is safe rather than lossy: the planner has already bounded every member and dropped
        # the gradient-factor pair unless it is whole and in order, so `ParsedDecoModel`'s own
        # validators have nothing left to reject.
        await fill_recording_settings(
            self._db,
            recording_id=match.recording_id,
            mode=None if planned.mode is None else DiveMode(planned.mode),
            deco_model=ParsedDecoModel(
                **{member: planned.deco_model.get(column) for member, column in DECO_MODEL_COLUMNS.items()}
            ),
            salinity=None if planned.salinity is None else Salinity(planned.salinity),
        )
        await fill_start(
            self._db,
            recording_id=match.recording_id,
            start_time=planned.start_time,
            utc_offset_minutes=planned.utc_offset_minutes,
        )

        # **The archive's bytes go onto the stored recording**, which is the one thing a fill
        # writes rather than fills: a file is not a value that can already be there. This is
        # the second export of a record the logbook already holds - the case a recording
        # exists to make representable - so it joins that recording's files exactly as it
        # would through the attach route. The planner has already counted these as restored
        # and claimed their digests, so dropping them here reported bytes as stored that were
        # never written.
        #
        # The stored profile is not re-derived from them. Its `source_sha256` no longer names
        # what the recording holds, which makes it a `backfill_profiles` candidate - and
        # re-deriving from the newly arrived bytes is that script's job, an archive's files
        # being written as the archive describes them.
        digests, _ = await self._write_recording_files(
            match.source_uuid,
            recording_id=match.recording_id,
            dive_id=match.dive_id,
            planned_files=planned.files,
        )
        # **The imported file itself joins the recording as a second file joins it on the
        # dive form**, and everything read off the recording is then derived from its files -
        # the profile of a file-less recording replaced by the file's where it is as rich, as the
        # form's attach replaces it.
        if planned.kept is not None and await self._keep(
            planned.kept,
            record_uuid=match.source_uuid,
            recording_id=match.recording_id,
            dive_id=match.dive_id,
            ordinal=match.ordinal or 0,
            origin=origin,
            change=RecordingChange.JOINED,
        ):
            self._paired.add((match.source_uuid, match.dive_id))
            return len(digests) + 1

        # The recording's own readouts: they are this device's figures, whichever position it
        # holds on the dive.
        await fill_readouts(self._db, recording_id=match.recording_id, readouts=planned.readouts)
        # The gate figures are the samples', so samples replacing the stored ones rewrite them;
        # otherwise they fill as every other column of the recording does.
        write_figures = store_gate_figures if match.replaces_profile else fill_gate_figures
        await write_figures(
            self._db, recording_id=match.recording_id, duration=planned.duration, max_depth=planned.max_depth
        )
        if planned.profile is not None and (
            match.replaces_profile or await get_existing_profile(self._db, recording_id=match.recording_id) is None
        ):
            # Samples for a record that had none - a device-only recording an older document
            # created, meeting the document that carries its curves - or richer than the ones
            # it has, which the planner decided (`replaces_stored_profile`). Two readings of
            # one sensor are never merged: one of them is kept whole.
            await store_profile(
                self._db,
                recording_id=match.recording_id,
                dive_id=match.dive_id,
                profile=planned.profile.profile,
                source_sha256=_payload_digest(planned.profile),
                parser_key=IMPORT_PARSER_KEY,
                reader_version=None,
                commit=False,
                duration=planned.profile.duration,
            )

        return len(digests)

    async def _write_dive_fills(self) -> None:
        """Land what each matched document dive says of itself on the stored dive it reached.

        **The stored dive takes each member it leaves empty, and keeps every one it holds** - a
        NULL, a blank text, a list with no entry and a reference not set being empty. Nothing is
        overwritten or removed, and the dive's own start, dive time and number are never a
        fill's. A list is taken whole or not at all: a dive with two sites of the diver's
        choosing gains no third from a document. The cost, accepted, is that a value the diver
        cleared fills again when the same document is imported again, on whichever of the dive's
        recordings the match reached.

        The fixes go through `fill_tech_scalars`, which writes none to a dive holding a file read
        for them; the cylinders, where the dive has none, are the document's list, and otherwise
        fill the blanks of the rows they pair with (`fill_dive_mixtures`, a pair by position trusted
        only from a reading of the primary recording) - unless a recording of
        the same document dive already paired them with the dive's own. An average depth that
        would sit below the dive's maximum is not taken, nor a maximum above its average.
        """
        for fill in self._plan.dive_fills:
            await self._fill_dive(fill)

    async def _fill_dive(self, fill: PlannedDiveFill) -> None:
        dive_id = fill.dive_id
        stored = (await self._db.execute(select(Dive).where(Dive.id == dive_id))).scalar_one()
        values = {
            name: value
            for name, value in fill.values.items()
            if name not in _NEVER_FILLED
            and name not in TECH_SCALAR_FIELDS
            and not _empty(value)
            and _empty(getattr(stored, name))
        }
        references = {
            "trip_id": self._id("trips", fill.children.get("trip_uuid")),
            "course_id": self._id("courses", fill.children.get("course_uuid")),
            "contact_id": self._id("contacts", fill.children.get("contact_uuid")),
        }
        values.update(
            {
                name: row_id
                for name, row_id in references.items()
                if row_id is not None and getattr(stored, name) is None
            }
        )
        deepest, average = values.get("max_depth", stored.max_depth), values.get("avg_depth", stored.avg_depth)
        if deepest is not None and average is not None and average > deepest:
            values.pop("avg_depth" if "avg_depth" in values else "max_depth")
        if values:
            await self._db.execute(update(Dive).where(Dive.id == dive_id).values(**values))
        for name, sentence in fill.worked_out.items():
            if name in values:
                self._note(ImportNoteCode.VALUE_DERIVED, sentence, collection="dives", uuid=fill.source_uuid)
        await fill_tech_scalars(
            self._db, dive_id=dive_id, scalars={name: fill.values.get(name) for name in TECH_SCALAR_FIELDS}
        )

        children = fill.children
        if (site_ids := self._ids_for("sites", children.get("site_uuids") or [])) and not await _holds(
            self._db, DiveDiveSite, dive_id
        ):
            await replace_dive_sites_for_dive(db=self._db, dive_id=dive_id, dive_site_ids=site_ids, commit=False)
        if (gear_ids := self._ids_for("gear", children.get("gear_uuids") or [])) and not await _holds(
            self._db, DiveGearItem, dive_id
        ):
            await replace_gear_items_for_dive(db=self._db, dive_id=dive_id, gear_item_ids=gear_ids, commit=False)
        if (sightings := children.get("sightings") or []) and not await _holds(self._db, DiveSpecies, dive_id):
            await replace_species_for_dive(db=self._db, dive_id=dive_id, sightings=sightings, commit=False)
        if (people := self._people(children)) and not await _holds(self._db, DivePerson, dive_id):
            await replace_people_for_dive(self._db, dive_id, people, commit=False)
        if (tags := children.get("tags") or []) and not await _holds(self._db, DiveTag, dive_id):
            await replace_tags_for_dive(self._db, dive_id, [self._tag_ids[name] for name in tags], commit=False)
        rows = children.get("mixtures") or []
        if rows and (fill.source_uuid, dive_id) not in self._paired:
            if await _holds(self._db, DiveMixture, dive_id):
                await fill_dive_mixtures(
                    self._db,
                    dive_id=dive_id,
                    parsed=[DiveMixtureSchema(**row) for row in rows],
                    primary=fill.on_primary,
                )
            else:
                mixtures = [DiveMixtureCreate(**row) for row in rows]
                await replace_mixtures_for_dive(
                    db=self._db,
                    dive_id=dive_id,
                    mixtures=mixtures,
                    commit=False,
                    gear_item_ids=self._vessel_ids(mixtures),
                )
        if (conditions := children.get("conditions")) is not None and not await _holds(
            self._db, DiveConditions, dive_id
        ):
            # After the dive's own members, which the record is checked against as they now stand.
            await self._db.refresh(stored)
            await restore_conditions(
                self._db, dive_id, conditions, {name: getattr(stored, name) for name in FILLABLE_CONDITIONS}
            )

    async def _settle_clocks(self) -> None:
        """Every dive whose recordings this import changed - one it created with more than one,
        one a recording landed on - works out its computers' clocks again, its time following them
        (`settle_clocks`). A dive created with one recording has nothing to measure it against."""
        dive_ids = {
            self.dive_id(record.source_uuid)
            for record in self._plan.writable("dives")
            if len(record.children.get("recordings") or []) > 1
        }
        dive_ids.update(match.dive_id for match in self._plan.recording_matches)
        for dive_id in sorted(dive_ids):
            await settle_clocks(self._db, dive_id=dive_id)

    def _stale_schedule(self, schedule_id: int | None) -> None:
        """Mark one schedule as needing its due dates recomputed. Deduped, order kept."""
        if schedule_id is not None and schedule_id not in self._schedule_ids:
            self._schedule_ids.append(schedule_id)

    async def _recalculate(self) -> None:
        """Every derived member, from what this import actually wrote.

        Recomputed rather than imported, per spec §5.7 and the app's own derived-state rule:
        the destination's view of the underlying records is the only thing that can make
        these true, and a restored account whose dashboard reads zero dives is what skipping
        them ships. The service schedules come last because each one's next due date is a
        function of the service *records* this import just created - and the set is every
        schedule this import *touched*, which is not the same as every schedule it wrote: a
        record landing on a rule the caller already had moves that rule's dates too.
        """
        await recalculate_dive_stats(self._db, user_id=self._user_id, commit=False)
        await recalculate_gear_dive_counts(self._db, user_id=self._user_id, commit=False)
        # Before the schedules: an hours arm's baseline is a time snapshot this fills.
        await reconstruct_dive_time_snapshots(
            self._db, schedule_ids=self._reconstruct_schedule_ids, record_ids=self._reconstruct_record_ids
        )
        for schedule_id in self._schedule_ids:
            await recalculate_service_schedule(self._db, schedule_id, commit=False)


# What a dive fill never writes: who owns the dive, when it was made, its number, and its own
# start and dive time, which are the dive's whatever another record of it says.
_NEVER_FILLED = frozenset(
    {
        "user_id",
        "created_at",
        "dive_number",
        "start_time",
        "utc_offset_minutes",
        "start_date_only",
        "submerged_time",
    }
)


def _empty(value: Any) -> bool:
    """Whether a dive's member holds nothing: a NULL, or a text with nothing but spaces in it."""
    return value is None or (isinstance(value, str) and not value.strip())


async def _holds(db: AsyncSession, model: Any, dive_id: int) -> bool:
    """Whether a dive holds any row of one of its lists."""
    return (await db.execute(select(model.dive_id).where(model.dive_id == dive_id).limit(1))).first() is not None


def _payload_digest(planned: PlannedProfile) -> str:
    """A provenance digest for a profile that arrived with no file behind it.

    Unwraps the `PlannedProfile` and defers to `profile_payload_digest`, which the merge
    writes its own folded samples under: the two are the same question - what does a profile
    no file produced record as its source? - and two hashes of one payload would be two
    things to keep in step.
    """
    return profile_payload_digest(planned.profile)


async def write_import(
    db: AsyncSession,
    *,
    user_id: int,
    loaded: LoadedImport,
    plan: ImportPlan,
    staged: StagedFiles | None = None,
) -> WrittenImport:
    """Write everything the plan describes. Does **not** commit - the caller owns that.

    `staged` is where an import of several files holds back the objects it stores until the
    whole import has fitted the account; left out, this file's objects are written before
    this returns, ahead of the caller's commit.
    """
    holding = StagedFiles() if staged is None else staged
    writer = _Writer(db, user_id=user_id, loaded=loaded, plan=plan, staged=holding)
    await writer.write()
    if staged is None:
        await holding.write(db)
    return WrittenImport(
        dive_ids={record.source_uuid: writer.dive_id(record.source_uuid) for record in plan.writable("dives")},
        match_files=writer.match_files,
        match_ordinals=writer.match_ordinals,
        shown_by_default=writer.shown_by_default,
    )
