"""Logbook import: `services/logbook_import/`, end to end against real Postgres.

**The corpus is the app's own export.** Every round-trip test below builds a logbook with
the ordinary generators, streams it through the *real* `write_divejson`, and imports the
bytes back - so what is under test is the pair, not a hand-written fixture that could
drift from either half. A fixture would also have to be re-written every time the writer
gains a member, which is precisely when a round trip is worth having.

Postgres-backed rather than mocked, and the reasons are the same three the feature's own
invariants turn on. The uuid rules read `user_id` off real rows across
three accounts. The uniqueness resolutions are decided by real indexes -
`ux_dive_site_user_id_name_location_lower` is a functional index on `lower()` and
`coalesce()`, which no mock can be wrong about. And "all or nothing in rows" is a claim
about a transaction.

The hand-written documents that do appear are the cases the writer cannot produce: a
document from a *later* minor version, one carrying a value this app refuses, one whose
`started_at` has no offset. Those are the reader's obligations rather than the round
trip's, and the reference implementation is by construction unable to exercise them.
"""

import base64
import hashlib
import io
import json
import re
import shutil
import sys
import uuid as uuid_pkg
import zipfile
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import AsyncMock, MagicMock

import divejson
import pytest
import pytest_asyncio
from fastapi import UploadFile
from PIL import Image
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, undefer
from uuid6 import uuid7

from src.app.api.v1 import dives as dives_module
from src.app.core.exceptions.http_exceptions import UnprocessableEntityException
from src.app.core.schemas import NOTES_MAX_LENGTH
from src.app.core.security import create_dive_file_token
from src.app.crud.crud_checkin_details import read_checkin_details
from src.app.models.account_disconnect import AccountDisconnect
from src.app.models.certification import Certification
from src.app.models.certification_file import CertificationFile
from src.app.models.checkin_details import (
    CheckinAgencyMembership,
    CheckinDetails,
    CheckinEmergencyContact,
    CheckinInsurancePolicy,
)
from src.app.models.contact import Contact
from src.app.models.course import Course
from src.app.models.course_person import CoursePerson
from src.app.models.dive import Dive
from src.app.models.dive_dive_site import DiveDiveSite
from src.app.models.dive_file import DiveFile
from src.app.models.dive_gear_item import DiveGearItem
from src.app.models.dive_mixture import DiveMixture
from src.app.models.dive_person import DivePerson
from src.app.models.dive_profile import DiveProfile
from src.app.models.dive_recording import DiveRecording
from src.app.models.dive_site import DiveSite
from src.app.models.dive_site_tag import DiveSiteTag
from src.app.models.dive_species import DiveSpecies
from src.app.models.dive_tag import DiveTag
from src.app.models.gear_item import GearItem
from src.app.models.gear_service_record import GearServiceRecord
from src.app.models.gear_service_schedule import GearServiceSchedule
from src.app.models.gear_set import GearSet
from src.app.models.gear_set_item import GearSetItem
from src.app.models.person import Person
from src.app.models.saved_site import SavedSite
from src.app.models.species import Species
from src.app.models.tag import Tag
from src.app.models.trip import Trip
from src.app.models.trip_part import TripPart
from src.app.models.trip_person import TripPerson
from src.app.models.user_picture import UserPicture
from src.app.schemas.certification import CertificationAgency
from src.app.schemas.checkin_details import MAX_EMERGENCY_CONTACTS, CheckinDetailsRead
from src.app.schemas.dive import DiveUpdateRequest
from src.app.schemas.logbook_import import (
    ImportCheckInSubmission,
    ImportNoteCode,
    ImportPortraitChoice,
)
from src.app.schemas.user_picture import PictureCrop, PictureKind
from src.app.services import blob_store, certification_files, dive_reader, libdivecomputer
from src.app.services import dive_files as dive_files_module
from src.app.services.dive_files import store_recording_file
from src.app.services.dive_profiles import (
    IMPORT_PARSER_KEY,
    MAX_LABEL_CHARS,
    MAX_POINTS_PER_CHANNEL,
    MERGE_PARSER_KEY,
    READER_VERSION,
    backfill_profiles,
)
from src.app.services.export import load_export_bundle, write_divejson, write_uddf
from src.app.services.export.archive import DIVEJSON_NAME, write_archive
from src.app.services.export.paths import plan_archive_paths
from src.app.services.libdivecomputer import LIBDIVECOMPUTER
from src.app.services.logbook_import import (
    ImportTooLargeError,
    UnsupportedImportError,
    parse_document,
    plan_import,
    write_import,
)
from src.app.services.logbook_import import planner as planner_module
from src.app.services.logbook_import import reader as import_reader
from src.app.services.logbook_import import writer as writer_module
from src.app.services.logbook_import.planner import (
    _GEAR_BOUNDS,
    _MIXTURE_BOUNDS,
    _SCHEDULE_BOUNDS,
    _SIGHTING_BOUNDS,
    _SITE_BOUNDS,
    DIVE_BOUNDS,
)
from src.app.services.logbook_import.reader import DuplicateMemberError, MalformedImportError
from src.app.services.recording_shape import READOUT_BOUNDS
from src.app.services.user_pictures import PORTRAIT_FRAME, recrop_picture, store_picture
from tests.conftest import db_available
from tests.helpers.generators import (
    create_certification,
    create_contact,
    create_course,
    create_dive,
    create_dive_recording,
    create_dive_site,
    create_gear_item,
    create_gear_service_record,
    create_gear_service_schedule,
    create_gear_set,
    create_person,
    create_species,
    create_tag,
    create_trip,
    create_user,
    save_dive_site,
)
from tests.helpers.images import gif, phone_jpeg
from tests.helpers.import_parts import load_one

pytestmark = pytest.mark.skipif(not db_available(), reason="Postgres is not reachable")


# ------------------------------------------------------------------ plumbing


def _upload(data: bytes, filename: str = "logbook.divejson") -> UploadFile:
    return UploadFile(file=io.BytesIO(data), filename=filename, size=len(data))


async def _export(db: AsyncSession, user_id: int, *, archive_paths: bool = False) -> bytes:
    bundle = await load_export_bundle(db, user_id=user_id)
    paths = plan_archive_paths(bundle) if archive_paths else None
    exported_at = datetime.now(UTC)
    chunks = [chunk async for chunk in write_divejson(db, bundle, exported_at=exported_at, paths=paths)]
    return b"".join(chunks)


async def _patch_start_time(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, owner: Any, dive_uuid: uuid_pkg.UUID, start_time: str
) -> None:
    """Drive the real `PATCH /dive/{uuid}` against a dive this module imported.

    Only the two Redis invalidators are stubbed; the ownership fetch, the offset rule and
    the UPDATE all run for real, because what these two tests claim is about the endpoint.
    `test_dive_start_time.py` pins `split_updated_start_time` on its own.
    """
    for name in (
        "invalidate_dive_caches",
        "invalidate_gear_caches",
        "invalidate_trip_caches",
        "invalidate_dive_site_caches",
        "invalidate_contact_caches",
        "invalidate_course_caches",
    ):
        monkeypatch.setattr(dives_module, name, AsyncMock())
    await dives_module.patch_dive(
        request=MagicMock(),
        uuid=dive_uuid,
        values=DiveUpdateRequest.model_validate({"start_time": start_time}),
        current_user={"id": owner.id, "uuid": owner.uuid},
        db=db,
    )


async def _review(db: AsyncSession, user_id: int, data: bytes, filename: str = "logbook.divejson") -> Any:
    with await load_one(data, filename) as loaded:
        return await plan_import(db, user_id=user_id, loaded=loaded)


async def _apply(
    db: AsyncSession,
    user_id: int,
    data: bytes,
    filename: str = "logbook.divejson",
    check_in: ImportCheckInSubmission | None = None,
    portrait: ImportPortraitChoice | None = None,
) -> Any:
    """Plan and write in one transaction, exactly as `POST /imports` does.

    The species pre-pass is deliberately absent: it makes an outbound call, and every
    species in these tests is either already in the catalog or meant to be reported as
    unresolvable. `resolution_ran=True` is what tells the planner to say so.
    """
    with await load_one(data, filename) as loaded:
        plan = await plan_import(
            db,
            user_id=user_id,
            loaded=loaded,
            resolution_ran=True,
            check_in=check_in,
            portrait=portrait,
            claim_connections=True,
        )
        await write_import(db, user_id=user_id, loaded=loaded, plan=plan)
        await db.commit()
        return plan


def _counts(plan: Any) -> dict[str, tuple[int, int, int, int]]:
    return {
        report.collection: (report.created, report.linked, 0, report.skipped) for report in plan.collection_reports()
    }


def _codes(plan: Any) -> set[ImportNoteCode]:
    return {note.code for note in plan.notes}


def _worms(species: dict[str, Any]) -> int:
    """The AphiaID a species' one `worms` entry names, as the export wrote it."""
    [identifier] = [entry["identifier"] for entry in species["external_ids"] if entry["registry"] == "worms"]
    return int(identifier)


def _name_in_worms(species: dict[str, Any], aphia_id: int) -> None:
    species["external_ids"] = [{"registry": "worms", "identifier": str(aphia_id)}]


def _seed_logbook(db: Session) -> Any:
    """One diver with something in every collection the envelope carries.

    Deliberately not the minimum: the round trip is only worth running over a document
    that exercises the reference chains - a dive that names a trip, a course, two sites and
    a gear item, a gear set over that item, a schedule on it and a record against the
    schedule.
    """
    user = create_user(db)
    trip = create_trip(db, user)
    course = create_course(db, user)
    site_a = create_dive_site(db, user)
    site_b = create_dive_site(db, user)
    item = create_gear_item(db, user)
    gear_set = create_gear_set(db, user)
    schedule = create_gear_service_schedule(db, user, item)
    create_gear_service_record(db, user, item, schedule=schedule)
    create_certification(db, user, course=course)
    species = create_species(db)
    dive = create_dive(db, user, trip=trip, course=course)
    db.add(DiveMixture(dive_id=dive.id, volume=12.0, oxygen=32.0, helium=0.0, start_pressure=200.0, end_pressure=60.0))
    db.commit()

    db.add_all(
        [
            DiveDiveSite(dive_id=dive.id, dive_site_id=site_a.id, position=0),
            DiveDiveSite(dive_id=dive.id, dive_site_id=site_b.id, position=1),
            DiveGearItem(dive_id=dive.id, gear_item_id=item.id, position=0),
            DiveSpecies(dive_id=dive.id, species_id=species.id, position=0, count=3, notes="On the cleaning station."),
            GearSetItem(gear_set_id=gear_set.id, gear_item_id=item.id, position=0),
        ]
    )
    db.commit()
    return user


@pytest_asyncio.fixture
async def seeded(db: Session, async_db: AsyncSession) -> Any:
    user = _seed_logbook(db)
    return user, await _export(async_db, user.id)


# ------------------------------------------------------- converted uploads

UDDF_CORPUS = Path(__file__).parent / "fixtures" / "uddf" / "demo-account.uddf"


async def _convert_and_plan(
    db: AsyncSession, user_id: int, data: bytes, moment: datetime, monkeypatch: pytest.MonkeyPatch
) -> tuple[dict, Any]:
    """One conversion, stamped with a chosen `exported_at`, plus the plan it produces."""
    monkeypatch.setattr(import_reader, "_conversion_moment", lambda: moment)
    with await load_one(data, "demo-account.uddf") as loaded:
        assert loaded.conversion is not None
        return loaded.conversion.document, await plan_import(db, user_id=user_id, loaded=loaded)


class TestConvertedUploads:
    """A logbook this app did not write, through the same four stages.

    The corpus is `tests/fixtures/uddf/demo-account.uddf` - a real download of a whole demo
    account out of this app's own UDDF writer - because it is the only captured
    dive-computer-shaped document this repository has and it exercises the widest document
    the converter will meet here. The library's own fixtures cover the readers themselves.
    """

    @pytest.mark.asyncio
    async def test_a_uddf_logbook_imports(self, db: Session, async_db: AsyncSession) -> None:
        user = create_user(db)

        plan = await _apply(async_db, user.id, UDDF_CORPUS.read_bytes(), "demo-account.uddf")

        created = _counts(plan)["dives"][0]
        assert created > 0
        stored = (await async_db.execute(select(Dive).where(Dive.user_id == user.id))).scalars().all()
        assert len(stored) == created

    @pytest.mark.asyncio
    async def test_a_converted_upload_keeps_the_numbers_its_source_gave_it(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """The reader's half of the `divejson` floor.

        The converter runs on the request path, so the member its readers write has to be
        the member `ImportDive` declares. A package resolved below the floor is caught on
        the writer's side by the conformance tests, which validate against the installed
        schema; nothing but this covers the reader, where the failure is each of these
        eight dives arriving with no number rather than an error - invisible to every
        other assertion in this class, both of which count rather than read.
        """
        user = create_user(db)

        await _apply(async_db, user.id, UDDF_CORPUS.read_bytes(), "demo-account.uddf")

        numbers = (await async_db.execute(select(Dive.dive_number).where(Dive.user_id == user.id))).scalars().all()
        assert sorted(numbers) == [38, 39, 40, 41, 42, 43, 44, 45]

    @pytest.mark.asyncio
    async def test_converting_twice_plans_identically(
        self, db: Session, async_db: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Why the apply can re-convert instead of keeping the upload's result.

        `exported_at` is the one value in a converted document that is not a function of the
        source, and nothing downstream reads it - which is what makes the token over the
        *uploaded* bytes an honest receipt. Everything else is frozen namespaces, `uuid5`
        identities and positional fallback in document order, so a conversion an hour later
        is the same document and the same plan.
        """
        user = create_user(db)
        source = UDDF_CORPUS.read_bytes()

        morning, plan_a = await _convert_and_plan(
            async_db, user.id, source, datetime(2026, 4, 17, 9, 0, tzinfo=UTC), monkeypatch
        )
        evening, plan_b = await _convert_and_plan(
            async_db, user.id, source, datetime(2026, 9, 7, 18, 30, tzinfo=UTC), monkeypatch
        )

        assert morning["exported_at"] != evening["exported_at"], "the two runs must differ somewhere"
        assert divejson.compared(morning) == divejson.compared(evening)
        assert _counts(plan_a) == _counts(plan_b)
        assert [(note.code, note.collection, note.uuid, note.message) for note in plan_a.notes] == [
            (note.code, note.collection, note.uuid, note.message) for note in plan_b.notes
        ]
        assert plan_a.file_report() == plan_b.file_report()


# ------------------------------------------------------------------ the round trip


class TestTheRoundTrip:
    """Export a logbook, import it into a second account, and check what arrived.

    The cross-account case rather than the same-account one on purpose: it is the branch
    where every uuid is somebody else's, so it exercises the remap rule *and* the reference
    rewriting that has to follow it. Same-account import is idempotence, below.
    """

    @pytest.mark.asyncio
    async def test_every_collection_arrives_once(self, seeded: Any, db: Session, async_db: AsyncSession) -> None:
        _, document = seeded
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, document)

        counts = _counts(plan)
        assert counts["dives"] == (1, 0, 0, 0)
        assert counts["trips"] == (1, 0, 0, 0)
        assert counts["sites"] == (2, 0, 0, 0)
        assert counts["gear"] == (1, 0, 0, 0)
        assert counts["gear_sets"] == (1, 0, 0, 0)
        assert counts["gear_service_schedules"] == (1, 0, 0, 0)
        assert counts["gear_service_records"] == (1, 0, 0, 0)
        assert counts["certifications"] == (1, 0, 0, 0)

        dives = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().all()
        assert len(dives) == 1
        assert dives[0].trip_id is not None

    @pytest.mark.asyncio
    async def test_a_site_arrives_on_the_list_with_its_notes_and_its_date(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        source, destination = create_user(db), create_user(db)
        saved = db.execute(
            select(SavedSite).where(SavedSite.dive_site_id == create_dive_site(db, source).id)
        ).scalar_one()
        saved.notes, saved.created_at = "Gate code 1234", datetime(2024, 3, 1, 9, 30, tzinfo=UTC)
        db.commit()

        await _apply(async_db, destination.id, await _export(async_db, source.id))

        arrived = (await async_db.execute(select(SavedSite).where(SavedSite.user_id == destination.id))).scalar_one()
        assert (arrived.notes, arrived.created_at) == (saved.notes, saved.created_at)
        assert await async_db.scalar(select(DiveSite.user_id).where(DiveSite.id == arrived.dive_site_id)) == (
            destination.id
        )

    @pytest.mark.asyncio
    async def test_a_second_export_of_the_destination_says_the_same_thing(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """The strongest single assertion this feature has: the destination's own export is
        semantically the document that built it, up to identity and the members a bare
        document cannot carry."""
        _, document = seeded
        destination = create_user(db)
        await _apply(async_db, destination.id, document)

        re_exported = parse_document(await _export(async_db, destination.id))
        issues = divejson.validate_document(re_exported)
        assert not issues, [str(issue) for issue in issues]

        original = parse_document(document)
        for collection in ("dives", "trips", "sites", "gear", "gear_sets", "certifications"):
            assert len(re_exported[collection]) == len(original[collection]), collection

        source_dive, restored_dive = original["dives"][0], re_exported["dives"][0]
        for member in ("number", "started_at", "submerged_time", "max_depth", "avg_depth", "created_at"):
            assert restored_dive.get(member) == source_dive.get(member), member
        assert len(restored_dive["site_uuids"]) == 2
        assert restored_dive["cylinders"] == source_dive["cylinders"]
        # The catalog row is this instance's either way, so the sighting names the same one.
        assert restored_dive["sightings"] == source_dive["sightings"]

    @pytest.mark.asyncio
    async def test_uuids_are_remapped_because_they_belong_to_the_source(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """The cross-account cause, isolated: nothing in this document is a duplicate, so
        the *other* remap code must not appear. Which code comes out is the contract - the
        two differ in where a reference to the old identifier lands."""
        source_user, document = seeded
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, document)

        codes = _codes(plan)
        assert ImportNoteCode.RECORD_REMAPPED_REFERENCES_FOLLOW in codes
        assert ImportNoteCode.RECORD_REMAPPED_REFERENCES_STAY not in codes
        original = parse_document(document)
        source_uuids = {uuid_pkg.UUID(dive["uuid"]) for dive in original["dives"]}
        destination_uuids = set(
            (await async_db.execute(select(Dive.uuid).where(Dive.user_id == destination.id))).scalars()
        )
        assert not (source_uuids & destination_uuids)
        # And the source is untouched, which is the half a remap exists to protect.
        assert (
            await async_db.execute(select(Dive.uuid).where(Dive.user_id == source_user.id))
        ).scalars().all() == list(source_uuids)


class TestIdempotence:
    """Importing a document twice creates nothing the second time - **where uuids can
    carry that**, which is the account that owns them."""

    @pytest.mark.asyncio
    async def test_importing_a_logbook_into_its_own_account_creates_nothing(
        self, seeded: Any, async_db: AsyncSession
    ) -> None:
        user, document = seeded
        before = len((await async_db.execute(select(Dive.id).where(Dive.user_id == user.id))).scalars().all())

        plan = await _apply(async_db, user.id, document)

        counts = _counts(plan)
        assert counts["dives"] == (0, 1, 0, 0)
        assert counts["sites"] == (0, 2, 0, 0)
        assert all(created == 0 for created, _, _, _ in counts.values())
        after = len((await async_db.execute(select(Dive.id).where(Dive.user_id == user.id))).scalars().all())
        assert after == before

    @pytest.mark.asyncio
    async def test_a_course_exported_without_its_status_links(self, db: Session, async_db: AsyncSession) -> None:
        """A stored status the format has no word for exports as no status, and the course
        still matches the caller's row rather than leaving its dive's reference unresolved."""
        user = _seed_logbook(db)
        course = db.query(Course).filter(Course.user_id == user.id).one()
        course.status = "audited"
        db.commit()
        document = await _export(async_db, user.id)
        assert "status" not in json.loads(document)["courses"][0]

        plan = await _apply(async_db, user.id, document)

        assert _counts(plan)["courses"] == (0, 1, 0, 0)
        assert ImportNoteCode.REFERENCE_UNRESOLVED not in _codes(plan)

    @pytest.mark.parametrize(
        ("collection", "member"),
        [
            ("courses", "status"),
            ("courses", "name"),
            ("certifications", "agency"),
            ("dives", "started_at"),
            ("sites", "name"),
            ("trips", "name"),
            ("gear", "name"),
            ("gear_sets", "name"),
            ("gear_service_schedules", "type"),
            ("gear_service_records", "type"),
        ],
    )
    @pytest.mark.asyncio
    async def test_the_callers_own_record_links_whatever_it_lacks(
        self, seeded: Any, async_db: AsyncSession, collection: str, member: str
    ) -> None:
        """A live row of the caller's under the document's uuid is a link before anything
        about the record's values is asked: nothing is written for it, so a member this app
        would need to create the record costs nothing and is not reported."""
        user, document = seeded
        parsed = json.loads(document)
        record = parsed[collection][0]
        del record[member]

        plan = await _review(async_db, user.id, json.dumps(parsed).encode())

        assert _counts(plan)[collection] == (0, len(parsed[collection]), 0, 0)
        notes = [note.code for note in plan.notes if note.uuid == uuid_pkg.UUID(record["uuid"])]
        assert notes == [ImportNoteCode.RECORD_LINKED]

    @pytest.mark.asyncio
    async def test_a_cross_account_import_run_twice_creates_nothing_the_second_time(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """Another account's identifiers mean nothing here, so the first import gives every
        record a new one - and the second finds each by what it says: the dive by its time, the
        card, the course and the service record by their descriptions, the rest by name."""
        _, document = seeded
        destination = create_user(db)
        await _apply(async_db, destination.id, document)

        second = await _apply(async_db, destination.id, document)

        assert {collection: created for collection, (created, _, _, _) in _counts(second).items()} == dict.fromkeys(
            _counts(second), 0
        )
        for model in (Dive, Certification, Course, GearServiceRecord):
            assert len((await async_db.execute(select(model.id).where(model.user_id == destination.id))).all()) == 1
        # Nothing of these was imported under any identifier, new or not.
        assert not [
            note
            for note in second.notes
            if note.code is ImportNoteCode.RECORD_REMAPPED_REFERENCES_FOLLOW
            and note.collection in {"dives", "certifications", "courses", "gear_service_records"}
        ]

    @pytest.mark.asyncio
    async def test_a_record_under_a_new_identifier_is_told_nothing_of_whose_the_old_one_was(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded

        plan = await _review(async_db, create_user(db).id, document)

        said = {note.message for note in plan.notes if note.code is ImportNoteCode.RECORD_REMAPPED_REFERENCES_FOLLOW}
        assert said == {
            "This record was imported under a new identifier, and every reference to it was updated to match."
        }
        assert not any("account" in message.lower() for message in said)


_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

# The collections this change made hard-deleting, by the model their records become.
_DELETED: dict[str, Any] = {
    "dives": Dive,
    "certifications": Certification,
    "gear_service_records": GearServiceRecord,
}


def _renamed(document: bytes) -> tuple[bytes, dict[str, str]]:
    """The document with every uuid it carries replaced, consistently, by a fresh one: another
    account's copy of the same logbook, and the way back to the original's uuids."""
    fresh: dict[str, str] = {}

    def rename(found: re.Match[str]) -> str:
        return fresh.setdefault(found.group(0), str(uuid_pkg.uuid4()))

    text = _UUID.sub(rename, document.decode())
    return text.encode(), {new: old for old, new in fresh.items()}


async def _delete_through_the_api(db: AsyncSession, collection: str, uuid: uuid_pkg.UUID) -> None:
    """What the collection's `DELETE` route does to its row, its Redis aside. Commits."""
    if collection == "dives":
        dive_id = (await db.execute(select(Dive.id).where(Dive.uuid == uuid))).scalar_one()
        await dive_files_module.delete_dive(db, dive_id=dive_id)
    elif collection == "certifications":
        certification_id = (await db.execute(select(Certification.id).where(Certification.uuid == uuid))).scalar_one()
        await certification_files.delete_certification(db, certification_id=certification_id)
    else:
        await db.execute(delete(GearServiceRecord).where(GearServiceRecord.uuid == uuid))
    await db.commit()


def _said(plan: Any, back: dict[str, str]) -> list[tuple[Any, ...]]:
    """What a plan said, its uuids read as the original document's."""
    return [
        (note.code, note.collection, None if note.uuid is None else back.get(str(note.uuid)), note.message)
        for note in plan.notes
    ]


class TestADeletedRecordIsNothingToAnImport:
    """A record the caller deleted does not exist to an import: its row is gone, so imported
    again it is created under the uuid its document gives it, and then links."""

    @pytest.mark.asyncio
    async def test_a_deleted_dive_is_created_again_and_then_links(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        user, document = seeded
        dive = db.query(Dive).filter(Dive.user_id == user.id).one()
        dive_id, dive_uuid = dive.id, dive.uuid
        await _delete_through_the_api(async_db, "dives", dive_uuid)

        plan = await _apply(async_db, user.id, document)
        again = await _apply(async_db, user.id, document)

        assert _counts(plan)["dives"] == (1, 0, 0, 0)
        assert ImportNoteCode.RECORD_SKIPPED not in _codes(plan)
        assert _counts(again)["dives"] == (0, 1, 0, 0)
        [created] = (await async_db.execute(select(Dive.id, Dive.uuid).where(Dive.user_id == user.id))).all()
        assert created.uuid == dive_uuid
        assert created.id != dive_id

    @pytest.mark.asyncio
    async def test_a_deleted_certification_and_service_record_are_created_again_and_then_link(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """Every collection whose delete this change made real, not dives alone."""
        user, document = seeded
        uuids = {
            "certifications": db.query(Certification.uuid).filter(Certification.user_id == user.id).scalar(),
            "gear_service_records": db.query(GearServiceRecord.uuid)
            .filter(GearServiceRecord.user_id == user.id)
            .scalar(),
        }
        for collection, uuid in uuids.items():
            await _delete_through_the_api(async_db, collection, uuid)

        plan = await _apply(async_db, user.id, document)
        again = await _apply(async_db, user.id, document)

        for collection, uuid in uuids.items():
            assert _counts(plan)[collection] == (1, 0, 0, 0)
            assert _counts(again)[collection] == (0, 1, 0, 0)
            model = _DELETED[collection]
            assert (await async_db.execute(select(model.uuid).where(model.user_id == user.id))).scalars().all() == [
                uuid
            ]

    @pytest.mark.parametrize("collection", list(_DELETED))
    @pytest.mark.asyncio
    async def test_the_same_import_with_the_deleted_row_or_without_it(
        self, seeded: Any, db: Session, async_db: AsyncSession, collection: str
    ) -> None:
        """Two accounts holding the same logbook under uuids of their own, but for one record:
        one deleted it through the api, and the other never had it. The same import into each
        reads and writes the same, apart from ids the database mints."""
        _, document = seeded
        deleted_here, never_had = create_user(db), create_user(db)
        mine, back_mine = _renamed(document)
        theirs, back_theirs = _renamed(document)
        [record] = json.loads(mine)[collection]
        await _apply(async_db, deleted_here.id, mine)
        await _delete_through_the_api(async_db, collection, uuid_pkg.UUID(record["uuid"]))
        without = json.loads(theirs)
        without[collection] = []
        await _apply(async_db, never_had.id, json.dumps(without).encode())

        here = await _apply(async_db, deleted_here.id, mine)
        there = await _apply(async_db, never_had.id, theirs)

        assert _counts(here) == _counts(there)
        assert _counts(here)[collection] == (1, 0, 0, 0)
        assert here.file_report() == there.file_report()
        assert _said(here, back_mine) == _said(there, back_theirs)
        [made_here] = here.writable(collection)
        [made_there] = there.writable(collection)
        assert back_mine[str(made_here.uuid)] == back_theirs[str(made_there.uuid)]

        def written(values: dict[str, Any]) -> dict[str, Any]:
            return {name: value for name, value in values.items() if name != "id" and not name.endswith("_id")}

        assert written(made_here.values) == written(made_there.values)
        model = _DELETED[collection]
        rows = (await async_db.execute(select(model.uuid).where(model.user_id == deleted_here.id))).scalars().all()
        assert [str(uuid) for uuid in rows] == [record["uuid"]]

    @pytest.mark.asyncio
    async def test_another_account_s_deleted_dive_leaves_its_uuid_free(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        user, document = seeded
        dive_uuid = db.query(Dive.uuid).filter(Dive.user_id == user.id).scalar()
        await _delete_through_the_api(async_db, "dives", dive_uuid)
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, document)

        assert _counts(plan)["dives"] == (1, 0, 0, 0)
        assert [record.uuid for record in plan.writable("dives")] == [dive_uuid]
        assert not [note for note in plan.notes if note.collection == "dives"]

    @pytest.mark.asyncio
    async def test_a_deleted_dive_s_file_imported_again_is_stored_again_on_the_new_dive(
        self, db: Session, async_db: AsyncSession, tmp_path: Any, monkeypatch: Any
    ) -> None:
        """The account's own archive, re-imported after the dive was deleted: its file went with
        it, so the archive's copy is stored on the new dive, once, and nothing says it is stored
        elsewhere."""
        monkeypatch.setattr(blob_store, "storage_root", lambda: tmp_path)
        user = create_user(db)
        payload = b'{"deleted": "with its file"}'
        dive, digest = await _dive_with_a_file(db, async_db, user, payload)
        archive = await _own_archive(async_db, user.id, payload)
        dive_id = dive.id
        await _delete_through_the_api(async_db, "dives", dive.uuid)

        plan = await _apply(async_db, user.id, archive, filename="logbook.zip")

        assert _counts(plan)["dives"] == (1, 0, 0, 0)
        assert (plan.files_restored, plan.files_skipped) == (1, 0)
        assert ImportNoteCode.FILE_SKIPPED not in _codes(plan)
        [created] = (await async_db.execute(select(Dive.id).where(Dive.user_id == user.id))).scalars().all()
        stored = (
            (
                await async_db.execute(
                    select(DiveFile.dive_id).where(DiveFile.user_id == user.id, DiveFile.sha256 == digest)
                )
            )
            .scalars()
            .all()
        )
        assert stored == [created]
        assert created != dive_id


async def _archive_with_a_card(db: Session, async_db: AsyncSession, card: bytes) -> bytes:
    """Another account's archive whose one certification's front is `card`, stored as an
    export made before uploads were stripped would carry it."""
    source = create_user(db)
    certification = create_certification(db, source)
    digest = hashlib.sha256(card).hexdigest()
    key = blob_store.new_key("certification-files", sha256=digest)
    await blob_store.put(key, card)
    db.add(
        CertificationFile(
            certification_id=certification.id,
            side="front",
            content_type="image/jpeg",
            byte_size=len(card),
            original_filename="front.jpg",
            sha256=digest,
            storage_key=key,
        )
    )
    db.commit()
    document = await _export(async_db, source.id, archive_paths=True)
    member = parse_document(document)["certifications"][0]["front_file"]["archive_path"]
    return _zip_of(document, {member: card})


class TestAnImportedCardIsStrippedAsAnUploadIs:
    """A check-in link serves the card to whoever holds the link, so the location a phone
    photo carries does not come back with an archive made before uploads were stripped."""

    @pytest.mark.asyncio
    async def test_the_stored_card_keeps_the_image_and_drops_the_location(
        self, db: Session, async_db: AsyncSession, tmp_path: Any, monkeypatch: Any
    ) -> None:
        monkeypatch.setattr(blob_store, "storage_root", lambda: tmp_path)
        card = phone_jpeg()
        archive = await _archive_with_a_card(db, async_db, card)
        destination = create_user(db)
        hopped: list[Any] = []
        real = writer_module.run_in_threadpool

        async def spy(func: Any, *args: Any, **kwargs: Any) -> Any:
            hopped.append(func)
            return await real(func, *args, **kwargs)

        monkeypatch.setattr(writer_module, "run_in_threadpool", spy)

        plan = await _apply(async_db, destination.id, archive, filename="logbook.zip")

        assert plan.files_restored == 1
        row = (
            (
                await async_db.execute(
                    select(CertificationFile)
                    .join(Certification, Certification.id == CertificationFile.certification_id)
                    .where(Certification.user_id == destination.id)
                )
            )
            .scalars()
            .one()
        )
        stored = await blob_store.get(row.storage_key)
        assert b"PhoneMaker" not in stored
        with Image.open(io.BytesIO(stored)) as kept, Image.open(io.BytesIO(card)) as imported:
            assert kept.getexif().get(0x8825) is None, "the GPS block survived"
            assert kept.convert("RGB").tobytes() == imported.convert("RGB").tobytes()
        assert row.sha256 == hashlib.sha256(stored).hexdigest() != hashlib.sha256(card).hexdigest()
        assert row.storage_key.endswith(f"_{row.sha256}")
        assert row.byte_size == len(stored)
        assert any(getattr(func, "func", None) is certification_files.strip_card_image for func in hopped)

    @pytest.mark.asyncio
    async def test_a_damaged_card_is_skipped_and_the_certification_kept(
        self, db: Session, async_db: AsyncSession, tmp_path: Any, monkeypatch: Any
    ) -> None:
        monkeypatch.setattr(blob_store, "storage_root", lambda: tmp_path)
        archive = await _archive_with_a_card(db, async_db, phone_jpeg()[:200])
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, archive, filename="logbook.zip")

        assert _counts(plan)["certifications"] == (1, 0, 0, 0)
        assert (plan.files_restored, plan.files_skipped) == (0, 1)
        assert ImportNoteCode.FILE_SKIPPED in _codes(plan)


class TestUniquenessNeverFailsAnImport:
    """No uniqueness rule anywhere 500s an import - the caller's existing row wins and the
    document's record links to it."""

    @pytest.mark.asyncio
    async def test_a_site_of_the_same_name_links_rather_than_duplicating(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        destination = create_user(db)
        original = parse_document(document)
        clash = original["sites"][0]
        _site_of(db, destination, clash["name"], (clash.get("location") or {}).get("name"))

        plan = await _apply(async_db, destination.id, document)

        created, linked, _, _ = _counts(plan)["sites"]
        assert (created, linked) == (1, 1)
        assert (
            len((await async_db.execute(select(DiveSite.id).where(DiveSite.user_id == destination.id))).scalars().all())
            == 2
        )

    @pytest.mark.asyncio
    async def test_a_dive_referencing_a_linked_site_reaches_the_existing_row(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        destination = create_user(db)
        original = parse_document(document)
        clash = original["sites"][0]
        existing = _site_of(db, destination, clash["name"], (clash.get("location") or {}).get("name"))

        await _apply(async_db, destination.id, document)

        dive = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        linked_ids = set(
            (await async_db.execute(select(DiveDiveSite.dive_site_id).where(DiveDiveSite.dive_id == dive.id))).scalars()
        )
        assert existing.id in linked_ids

    @pytest.mark.asyncio
    async def test_two_records_of_one_document_with_one_name_become_one_row(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        destination = create_user(db)
        parsed = json.loads(document)
        twin = dict(parsed["sites"][0])
        twin["uuid"] = str(uuid7())
        parsed["sites"].append(twin)
        parsed["dives"][0]["site_uuids"].append(twin["uuid"])

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        created, linked, _, _ = _counts(plan)["sites"]
        assert (created, linked) == (2, 1)

    @pytest.mark.asyncio
    async def test_names_are_keyed_and_stored_as_a_write_trims_them(self, db: Session, async_db: AsyncSession) -> None:
        """ "Blue Hole " is the "Blue Hole" already there, as a save through the API would
        have it - not a second site beside it that the next save of it refuses."""
        destination = create_user(db)
        _site_of(db, destination, "Blue Hole", "Dahab")
        item_uuid = str(uuid7())
        document = json.dumps(
            {
                "format": "divejson",
                "version": "1.0",
                "sites": [{"uuid": str(uuid7()), "name": "Blue Hole ", "location": {"name": " Dahab"}}],
                "trips": [{"uuid": str(uuid7()), "name": " Red Sea 2026 "}],
                "contacts": [{"uuid": str(uuid7()), "name": "Blue Ocean Dive Center  "}],
                "gear": [{"uuid": item_uuid, "name": " Wing ", "brand": "   "}],
                "gear_sets": [{"uuid": str(uuid7()), "name": "Sidemount ", "gear_uuids": [item_uuid]}],
                "gear_service_schedules": [
                    {
                        "uuid": str(uuid7()),
                        "gear_uuid": item_uuid,
                        "type": "service",
                        "label": "  ",
                        "starts_on": "2026-01-01",
                        "interval_months": 12,
                    }
                ],
            }
        ).encode()

        plan = await _apply(async_db, destination.id, document)

        assert _counts(plan)["sites"] == (0, 1, 0, 0)
        assert [site.name for site in await _sites_of(async_db, destination.id)] == ["Blue Hole"]
        trip = (await async_db.execute(select(Trip).where(Trip.user_id == destination.id))).scalars().one()
        contact = (await async_db.execute(select(Contact).where(Contact.user_id == destination.id))).scalars().one()
        item = (await async_db.execute(select(GearItem).where(GearItem.user_id == destination.id))).scalars().one()
        gear_set = (await async_db.execute(select(GearSet).where(GearSet.user_id == destination.id))).scalars().one()
        schedule = (
            (await async_db.execute(select(GearServiceSchedule).where(GearServiceSchedule.gear_item_id == item.id)))
            .scalars()
            .one()
        )
        assert (trip.name, contact.name, item.name, item.brand, gear_set.name, schedule.label) == (
            "Red Sea 2026",
            "Blue Ocean Dive Center",
            "Wing",
            None,
            "Sidemount",
            None,
        )

    @pytest.mark.asyncio
    async def test_a_site_that_links_by_name_reports_nothing_dropped_from_it(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """Its locality is read for the key, but a linked site writes nothing, so a position
        that would have been dropped from it was dropped from nothing."""
        destination = create_user(db)
        _site_of(db, destination, "Blue Hole", "Dahab")
        location = {"name": "Dahab", "position": {"latitude": 200, "longitude": 0}}
        linked = _site_document({"name": "Blue Hole", "location": location})
        created = _site_document({"name": "Canyon", "location": location})

        linking = await _review(async_db, destination.id, linked)
        creating = await _review(async_db, destination.id, created)

        assert _counts(linking)["sites"] == (0, 1, 0, 0)
        assert ImportNoteCode.VALUE_DROPPED not in _codes(linking)
        assert ImportNoteCode.VALUE_DROPPED in _codes(creating)


async def _dive_with_a_file(db: Session, async_db: AsyncSession, user: Any, payload: bytes) -> tuple[Dive, str]:
    """One dive of `user`'s holding `payload` as a stored file, and the file's digest."""
    dive = create_dive(db, user)
    digest = hashlib.sha256(payload).hexdigest()
    key = blob_store.new_key("dive-files", sha256=digest)
    stored_byte_size = await blob_store.put(key, payload)
    db.add(
        DiveFile(
            user_id=user.id,
            recording_id=create_dive_recording(db, user, dive).id,
            dive_id=dive.id,
            sha256=digest,
            content_type="application/json",
            byte_size=len(payload),
            stored_byte_size=stored_byte_size,
            original_filename="dive.json",
            parser_key="suunto_json",
            storage_key=key,
        )
    )
    db.commit()
    return dive, digest


async def _own_archive(async_db: AsyncSession, user_id: int, payload: bytes) -> bytes:
    """`user_id`'s export as an archive carrying `payload` as its one dive's file."""
    document = await _export(async_db, user_id, archive_paths=True)
    member = parse_document(document)["dives"][0]["recordings"][0]["source_files"][0]["archive_path"]
    return _zip_of(document, {member: payload})


class TestFilesFollowTheirBytes:
    """A file row's existence is this repo's claim that the bytes exist, so a bare document
    creates none and the archive is what puts them back."""

    @pytest.mark.asyncio
    async def test_a_bare_document_reports_its_files_and_creates_no_rows(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        user = _seed_logbook(db)
        dive = db.query(Dive).filter(Dive.user_id == user.id).one()
        db.add(
            DiveFile(
                user_id=user.id,
                recording_id=create_dive_recording(db, user, dive).id,
                dive_id=dive.id,
                sha256="a" * 64,
                content_type="application/json",
                byte_size=3,
                stored_byte_size=3,
                original_filename="dive.json",
                parser_key="suunto_json",
                storage_key=f"dive-files/{uuid7().hex}",
            )
        )
        db.commit()
        document = await _export(async_db, user.id)
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, document)

        assert plan.files_referenced == 1
        assert plan.files_not_contained == 1
        assert plan.files_restored == 0
        assert ImportNoteCode.FILE_NOT_CONTAINED in _codes(plan)
        assert (
            not (await async_db.execute(select(DiveFile.id).where(DiveFile.user_id == destination.id))).scalars().all()
        )

    @pytest.mark.asyncio
    async def test_an_archive_restores_the_bytes_and_verifies_their_digest(
        self, db: Session, async_db: AsyncSession, tmp_path: Any, monkeypatch: Any
    ) -> None:
        from src.app.services import blob_store

        monkeypatch.setattr(blob_store, "storage_root", lambda: tmp_path)
        user = _seed_logbook(db)
        dive = db.query(Dive).filter(Dive.user_id == user.id).one()
        payload = b'{"hello": "dive"}'
        digest = hashlib.sha256(payload).hexdigest()
        key = blob_store.new_key("dive-files", sha256=digest)
        stored_byte_size = await blob_store.put(key, payload)
        db.add(
            DiveFile(
                user_id=user.id,
                recording_id=create_dive_recording(db, user, dive).id,
                dive_id=dive.id,
                sha256=digest,
                content_type="application/json",
                byte_size=len(payload),
                stored_byte_size=stored_byte_size,
                original_filename="dive.json",
                parser_key="suunto_json",
                storage_key=key,
            )
        )
        db.commit()

        archive = _zip_of(await _export(async_db, user.id, archive_paths=True), {})
        member = parse_document(_document_of(archive))["dives"][0]["recordings"][0]["source_files"][0]["archive_path"]
        archive = _zip_of(await _export(async_db, user.id, archive_paths=True), {member: payload})
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, archive, filename="logbook.zip")

        assert plan.files_restored == 1
        stored = (await async_db.execute(select(DiveFile).where(DiveFile.user_id == destination.id))).scalars().one()
        assert stored.sha256 == digest
        assert await blob_store.get(stored.storage_key) == payload
        assert stored.stored_byte_size == (tmp_path / stored.storage_key).stat().st_size

    @pytest.mark.asyncio
    async def test_a_restored_file_this_build_reads_makes_its_recording_a_backfill_candidate(
        self, db: Session, async_db: AsyncSession, tmp_path: Any, monkeypatch: Any
    ) -> None:
        """The profile an archive restore keeps is the document's, which no reader of this
        instance produced, so its reader version is NULL - and the restored file beside it is
        one this build reads, so the next backfill re-reads the recording from it."""
        from src.app.services import blob_store

        monkeypatch.setattr(blob_store, "storage_root", lambda: tmp_path)
        source = create_user(db)
        dive = create_dive(db, source)
        content = (Path(__file__).parent / "fixtures" / "dive_files" / "suunto-ocean-2026.json").read_bytes()
        await store_recording_file(
            async_db,
            user_id=source.id,
            user_uuid=source.uuid,
            dive_id=dive.id,
            upload=_upload(content, "dive.json"),
            file_token=create_dive_file_token(
                user_uuid=source.uuid, sha256=hashlib.sha256(content).hexdigest(), parser_key="suunto_json"
            ),
        )
        document = await _export(async_db, source.id, archive_paths=True)
        member = parse_document(document)["dives"][0]["recordings"][0]["source_files"][0]["archive_path"]
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, _zip_of(document, {member: content}), filename="logbook.zip")
        monkeypatch.setattr("src.app.services.cache_invalidation.invalidate_dive_caches", AsyncMock())
        monkeypatch.setattr("src.app.services.cache_invalidation.invalidate_gear_caches", AsyncMock())

        assert plan.files_restored == 1
        restored = select(DiveProfile.parser_key, DiveProfile.reader_version).where(
            DiveProfile.dive_id.in_(select(Dive.id).where(Dive.user_id == destination.id))
        )
        assert (await async_db.execute(restored)).one() == ("suunto_json", None)

        await backfill_profiles(async_db)

        assert (await async_db.execute(restored)).one() == ("suunto_json", READER_VERSION)

    @pytest.mark.asyncio
    async def test_bytes_that_do_not_match_their_digest_are_skipped(
        self, db: Session, async_db: AsyncSession, tmp_path: Any, monkeypatch: Any
    ) -> None:
        from src.app.services import blob_store

        monkeypatch.setattr(blob_store, "storage_root", lambda: tmp_path)
        user = _seed_logbook(db)
        dive = db.query(Dive).filter(Dive.user_id == user.id).one()
        payload = b'{"hello": "dive"}'
        digest = hashlib.sha256(payload).hexdigest()
        key = blob_store.new_key("dive-files", sha256=digest)
        stored_byte_size = await blob_store.put(key, payload)
        db.add(
            DiveFile(
                user_id=user.id,
                recording_id=create_dive_recording(db, user, dive).id,
                dive_id=dive.id,
                sha256=digest,
                content_type="application/json",
                byte_size=len(payload),
                stored_byte_size=stored_byte_size,
                original_filename="dive.json",
                parser_key="suunto_json",
                storage_key=key,
            )
        )
        db.commit()
        document = await _export(async_db, user.id, archive_paths=True)
        member = parse_document(document)["dives"][0]["recordings"][0]["source_files"][0]["archive_path"]
        archive = _zip_of(document, {member: b"not the bytes the manifest names"})
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, archive, filename="logbook.zip")

        assert plan.files_restored == 0
        assert plan.files_skipped == 1
        assert ImportNoteCode.FILE_SKIPPED in _codes(plan)
        assert (
            not (await async_db.execute(select(DiveFile.id).where(DiveFile.user_id == destination.id))).scalars().all()
        )

    @pytest.mark.asyncio
    async def test_re_importing_the_accounts_own_archive_names_no_file_as_missing(
        self, db: Session, async_db: AsyncSession, tmp_path: Any, monkeypatch: Any
    ) -> None:
        """Every record links, so nothing is written - but the archive carries every file's
        bytes, and "not contained" is the figure that tells the diver to import the archive."""
        monkeypatch.setattr(blob_store, "storage_root", lambda: tmp_path)
        user = create_user(db)
        payload = b'{"already": "here"}'
        await _dive_with_a_file(db, async_db, user, payload)
        archive = await _own_archive(async_db, user.id, payload)

        plan = await _apply(async_db, user.id, archive, filename="logbook.zip")

        assert _counts(plan)["dives"] == (0, 1, 0, 0)
        assert (plan.files_referenced, plan.files_restored, plan.files_not_contained, plan.files_skipped) == (
            1,
            0,
            0,
            1,
        )

    @pytest.mark.asyncio
    async def test_a_skipped_dive_claims_no_file_a_later_dive_carries(
        self, db: Session, async_db: AsyncSession, tmp_path: Any, monkeypatch: Any
    ) -> None:
        """A dive skipped for having no dive time writes no file, so its copy is not counted
        restored, and the digest stays free for the next dive carrying the same bytes."""
        monkeypatch.setattr(blob_store, "storage_root", lambda: tmp_path)
        payload = b'{"one": "file, two dives"}'
        stored = {"archive_path": "files/dive.json", "sha256": hashlib.sha256(payload).hexdigest()}
        document = json.dumps(
            {
                "format": "divejson",
                "version": "1.0",
                "dives": [
                    {
                        "uuid": str(uuid7()),
                        "started_at": "2026-06-01T09:00:00+02:00",
                        "recordings": [{"source_files": [stored]}],
                    },
                    {
                        "uuid": str(uuid7()),
                        "started_at": "2026-06-02T09:00:00+02:00",
                        "submerged_time": 1800,
                        "recordings": [{"source_files": [stored]}],
                    },
                ],
            }
        ).encode()
        destination = create_user(db)

        plan = await _apply(
            async_db, destination.id, _zip_of(document, {"files/dive.json": payload}), filename="logbook.zip"
        )

        assert _counts(plan)["dives"] == (1, 0, 0, 1)
        assert (plan.files_referenced, plan.files_restored, plan.files_skipped) == (2, 1, 1)
        dive = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        assert dive.submerged_time == 1800
        assert (
            await async_db.execute(select(DiveFile.dive_id).where(DiveFile.user_id == destination.id))
        ).scalars().all() == [dive.id]

    @pytest.mark.asyncio
    async def test_a_skipped_certification_still_counts_the_cards_it_names(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        card = {"archive_path": "files/front.jpg", "sha256": "c" * 64}
        document = json.dumps(
            {
                "format": "divejson",
                "version": "1.0",
                "certifications": [
                    {"uuid": str(uuid7()), "agency": "padi", "front_file": card},
                    {"uuid": str(uuid7()), "name": "Open Water Diver", "back_file": card},
                ],
            }
        ).encode()
        destination = create_user(db)

        bare = await _review(async_db, destination.id, document)
        archived = await _review(async_db, destination.id, _zip_of(document, {}), filename="logbook.zip")

        assert _counts(bare)["certifications"] == (0, 0, 0, 2)
        assert (bare.files_referenced, bare.files_not_contained, bare.files_skipped) == (2, 2, 0)
        assert (archived.files_referenced, archived.files_not_contained, archived.files_skipped) == (2, 0, 2)


def _zip_of(document: bytes, members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(DIVEJSON_NAME, document)
        for name, payload in members.items():
            archive.writestr(name, payload)
    return buffer.getvalue()


def _document_of(archive: bytes) -> bytes:
    with zipfile.ZipFile(io.BytesIO(archive)) as opened:
        return opened.read(DIVEJSON_NAME)


PERDIX_ORIGINAL = Path(__file__).parent / "fixtures" / "dive_files" / "shearwater-perdix-3_D9772626_2026-10-26T1503.bin"
PERDIX_START = datetime(2026, 10, 26, 15, 3, 23, tzinfo=UTC)
PERDIX_TAG: dict[str, object] = {"vendor": "Shearwater", "product": "Perdix 3", "model": 14}


class TestADiveComputerOriginalKeepsItsTag:
    """The iOS app tags each downloaded dive's bytes with libdivecomputer's descriptor of the
    computer, and the restore keeps it on the row: without it nothing can ever read the file."""

    @staticmethod
    async def _seed(db: Session, *, fallback_start: datetime | None = None) -> tuple[Any, bytes]:
        user = create_user(db)
        dive = create_dive(db, user)
        # Where the original says it starts: a re-read lays the samples on the recording's
        # axis by the offset between the two.
        recording = create_dive_recording(db, user, dive)
        recording.start_time, recording.utc_offset_minutes = PERDIX_START, None
        db.commit()
        payload = PERDIX_ORIGINAL.read_bytes()
        digest = hashlib.sha256(payload).hexdigest()
        key = blob_store.new_key("dive-files", sha256=digest)
        db.add(
            DiveFile(
                user_id=user.id,
                recording_id=recording.id,
                dive_id=dive.id,
                sha256=digest,
                content_type="application/octet-stream",
                byte_size=len(payload),
                stored_byte_size=await blob_store.put(key, payload),
                original_filename=PERDIX_ORIGINAL.name,
                parser_key=LIBDIVECOMPUTER,
                storage_key=key,
                descriptor_vendor="Shearwater",
                descriptor_product="Perdix 3",
                descriptor_model=14,
                fallback_start=fallback_start,
            )
        )
        db.commit()
        return user, payload

    @staticmethod
    async def _restore(
        db: Session, async_db: AsyncSession, document: dict[str, Any], payload: bytes
    ) -> tuple[Any, DiveFile]:
        member = document["dives"][0]["recordings"][0]["source_files"][0]["archive_path"]
        destination = create_user(db)
        plan = await _apply(
            async_db, destination.id, _zip_of(json.dumps(document).encode(), {member: payload}), filename="logbook.zip"
        )
        assert plan.files_restored == 1
        stored = (await async_db.execute(select(DiveFile).where(DiveFile.user_id == destination.id))).scalars().one()
        return destination, stored

    @pytest.mark.asyncio
    async def test_the_export_writes_the_tag_and_the_restore_keeps_it(
        self, db: Session, async_db: AsyncSession, tmp_path: Any, monkeypatch: Any
    ) -> None:
        """An account moved between instances keeps its originals read, and the tag goes out in
        the shape the phone writes it, a fallback start as an offset-aware instant."""
        monkeypatch.setattr(blob_store, "storage_root", lambda: tmp_path)
        monkeypatch.setattr(libdivecomputer, "_installed", lambda: ("/bin/false", "0.1.0+1b201bb"))
        fallback = datetime(2026, 10, 2, 8, 36, tzinfo=UTC)
        source, payload = await self._seed(db, fallback_start=fallback)

        document = parse_document(await _export(async_db, source.id, archive_paths=True))
        stored_file = document["dives"][0]["recordings"][0]["source_files"][0]
        assert stored_file["extensions"]["opendiving"] == {
            "parser_key": LIBDIVECOMPUTER,
            "descriptor": PERDIX_TAG,
            "fallback_start": "2026-10-02T08:36:00+00:00",
        }
        stored_file["extensions"]["opendiving"]["fallback_start"] = "2026-10-02T11:36:00+03:00"

        _, restored = await self._restore(db, async_db, document, payload)

        assert (restored.parser_key, restored.content_type) == (LIBDIVECOMPUTER, "application/octet-stream")
        assert (restored.descriptor_vendor, restored.descriptor_product, restored.descriptor_model) == (
            "Shearwater",
            "Perdix 3",
            14,
        )
        assert restored.fallback_start == fallback

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "tag",
        [
            {"parser_key": LIBDIVECOMPUTER},
            {"parser_key": LIBDIVECOMPUTER, "descriptor": {"vendor": "Shearwater", "product": "Perdix 3"}},
            {"parser_key": LIBDIVECOMPUTER, "descriptor": "Shearwater Perdix 3", "fallback_start": "2026-10-02"},
        ],
    )
    async def test_a_tag_with_no_usable_descriptor_restores_as_an_unread_original(
        self, db: Session, async_db: AsyncSession, tmp_path: Any, monkeypatch: Any, tag: dict[str, Any]
    ) -> None:
        monkeypatch.setattr(blob_store, "storage_root", lambda: tmp_path)
        monkeypatch.setattr(libdivecomputer, "_installed", lambda: ("/bin/false", "0.1.0+1b201bb"))
        source, payload = await self._seed(db)
        document = parse_document(await _export(async_db, source.id, archive_paths=True))
        document["dives"][0]["recordings"][0]["source_files"][0]["extensions"]["opendiving"] = tag

        _, restored = await self._restore(db, async_db, document, payload)

        assert (restored.parser_key, restored.content_type) == (IMPORT_PARSER_KEY, "application/octet-stream")
        assert (restored.descriptor_vendor, restored.descriptor_model, restored.fallback_start) == (None, None, None)

    @pytest.mark.asyncio
    async def test_an_api_with_no_reader_still_keeps_the_tag(
        self, db: Session, async_db: AsyncSession, tmp_path: Any, monkeypatch: Any
    ) -> None:
        """The bytes cannot give the tag back, so dropping it here would leave an original no
        reader installed later could ever read."""
        monkeypatch.setattr(blob_store, "storage_root", lambda: tmp_path)
        source, payload = await self._seed(db)
        document = parse_document(await _export(async_db, source.id, archive_paths=True))
        monkeypatch.setattr(libdivecomputer, "_installed", lambda: None)

        _, restored = await self._restore(db, async_db, document, payload)

        assert (restored.parser_key, restored.descriptor_vendor) == (LIBDIVECOMPUTER, "Shearwater")

    @pytest.mark.asyncio
    @pytest.mark.skipif(shutil.which(libdivecomputer.CLI) is None, reason="no divejson-raw on PATH")
    @pytest.mark.skipif(sys.platform != "linux", reason="the reader's address-space ceiling is set the Linux way")
    async def test_the_backfill_reads_a_restored_original_and_names_its_reader(
        self, db: Session, async_db: AsyncSession, tmp_path: Any, monkeypatch: Any
    ) -> None:
        monkeypatch.setattr(blob_store, "storage_root", lambda: tmp_path)
        monkeypatch.setattr("src.app.services.cache_invalidation.invalidate_dive_caches", AsyncMock())
        monkeypatch.setattr("src.app.services.cache_invalidation.invalidate_gear_caches", AsyncMock())
        source, payload = await self._seed(db)
        document = parse_document(await _export(async_db, source.id, archive_paths=True))
        destination, _ = await self._restore(db, async_db, document, payload)

        # The database is shared, so the run's counts are other tests' too: the destination's
        # profile is the assertion.
        await backfill_profiles(async_db, parser_key=LIBDIVECOMPUTER)

        profile = select(
            DiveProfile.uuid, DiveProfile.parser_key, DiveProfile.reader_version, DiveProfile.max_depth_cm
        ).where(DiveProfile.dive_id.in_(select(Dive.id).where(Dive.user_id == destination.id)))
        read = (await async_db.execute(profile)).one()
        assert tuple(read)[1:] == (LIBDIVECOMPUTER, libdivecomputer.cli_version(), 4770)

        await backfill_profiles(async_db, parser_key=LIBDIVECOMPUTER)

        assert (await async_db.execute(profile)).one() == read


class TestProfiles:
    """A dive imported with a profile serves the profile the source served."""

    @pytest.mark.asyncio
    async def test_the_samples_and_the_span_survive(self, db: Session, async_db: AsyncSession) -> None:
        user = _seed_logbook(db)
        dive = db.query(Dive).filter(Dive.user_id == user.id).one()
        db.add(
            DiveProfile(
                recording_id=create_dive_recording(db, user, dive).id,
                dive_id=dive.id,
                source_sha256="b" * 64,
                parser_key="suunto_json",
                extractor_version=3,
                duration=2400,
                depth_sample_count=3,
                data={
                    "depth": {"t": [0, 10, 20], "v": [100, 500, 300]},
                    # A marker past the last sample, which spec §6.4 blesses and which the
                    # app produces by design - the case that made the spec move.
                    "events": [{"t": 2430, "type": "bookmark"}],
                },
            )
        )
        db.commit()
        document = await _export(async_db, user.id)
        destination = create_user(db)

        await _apply(async_db, destination.id, document)

        imported_dive = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        profile = (
            (await async_db.execute(select(DiveProfile).where(DiveProfile.dive_id == imported_dive.id))).scalars().one()
        )
        assert profile.duration == 2400
        assert profile.depth_sample_count == 3
        assert profile.event_count == 1
        assert profile.parser_key == "divejson_import"

    @pytest.mark.asyncio
    async def test_a_channel_whose_times_go_backwards_is_dropped_and_the_dive_is_not(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["recordings"] = [
            {"profile": {"duration": 30, "depth": {"times": [0, 20, 10], "values": [1, 2, 3]}}}
        ]
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["dives"] == (1, 0, 0, 0)
        assert ImportNoteCode.VALUE_DROPPED in _codes(plan)
        imported = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        assert (
            not (await async_db.execute(select(DiveProfile.id).where(DiveProfile.dive_id == imported.id)))
            .scalars()
            .all()
        )


class TestTheDecompressionMembersRoundTrip:
    """Export a dive carrying every new member, import it, and read back what arrived.

    The invariant the decompression members exist for, and the only test here that
    exercises the whole loop - the storage, the writer's member names and scales, the
    reader's schemas and the planner's re-validation - against one another rather than each
    against an assertion.
    """

    PROFILE = {
        "depth": {"t": [0, 10, 20], "v": [100, 5200, 300]},
        "heart_rate": {"t": [0, 10, 20], "v": [72, 101, 95]},
        "ndl": {"t": [0, 10, 20], "v": [5940, 0, 1260]},
        "tts": {"t": [10], "v": [268]},
        "ppo2": {"t": [0, 20], "v": [34, 96]},
        "cns": {"t": [20], "v": [800]},
        # Past 100, which is a real reading - a clamping reader fails here rather than
        # passing quietly.
        "gradient_factor": {"t": [10, 20], "v": [17, 398]},
        "surface_gradient_factor": {"t": [20], "v": [116]},
        "events": [{"t": 10, "type": "ceiling_violation", "label": "Ceiling Broken"}],
    }

    @staticmethod
    async def _profile(async_db: AsyncSession, dive_id: int) -> Any:
        """The stored profile with its payload loaded.

        `data` is `deferred`, so reading it off an ORM instance inside an async session is a
        lazy load on a sync connection - which raises rather than fetching. `undefer` is the
        same opt-in `load_profile` uses in `services/dive_profiles.py`.
        """
        return (
            (
                await async_db.execute(
                    select(DiveProfile).where(DiveProfile.dive_id == dive_id).options(undefer(DiveProfile.data))
                )
            )
            .scalars()
            .one()
        )

    def _seed(self, db: Session) -> tuple[Any, Any]:
        user = _seed_logbook(db)
        dive = db.query(Dive).filter(Dive.user_id == user.id).one()
        recording = create_dive_recording(db, user, dive)
        db.execute(
            update(DiveRecording)
            .where(DiveRecording.id == recording.id)
            .values(
                mode="closed_circuit",
                deco_algorithm="buhlmann",
                deco_name="ZHL-16C",
                deco_gf_low=50,
                deco_gf_high=85,
                deco_conservatism=-1,
            )
        )
        db.add(
            DiveProfile(
                recording_id=recording.id,
                dive_id=dive.id,
                source_sha256="c" * 64,
                parser_key="suunto_json",
                extractor_version=4,
                duration=20,
                depth_sample_count=3,
                data=self.PROFILE,
            )
        )
        db.commit()
        return user, dive

    @pytest.mark.asyncio
    async def test_every_channel_arrives_sample_for_sample(self, db: Session, async_db: AsyncSession) -> None:
        user, _ = self._seed(db)
        document = await _export(async_db, user.id)
        destination = create_user(db)

        await _apply(async_db, destination.id, document)

        imported = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        profile = await self._profile(async_db, imported.id)
        for channel, series in self.PROFILE.items():
            if channel != "events":
                assert profile.data[channel] == series, channel

    @pytest.mark.asyncio
    async def test_the_summary_extremes_are_re_derived_from_the_samples(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """The importer stores samples, never a document's own summary - so the columns
        `channels` is derived from come out of the readings that arrived."""
        user, _ = self._seed(db)
        document = await _export(async_db, user.id)
        destination = create_user(db)

        await _apply(async_db, destination.id, document)

        imported = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        profile = await self._profile(async_db, imported.id)
        assert profile.min_ndl_s == 0
        assert profile.max_tts_s == 268
        assert profile.max_ppo2_bar100 == 96
        assert profile.max_cns_pct10 == 800
        assert profile.max_gradient_factor_pct == 398
        assert profile.max_surface_gradient_factor_pct == 116
        # DiveJSON carries no average, so the figure is the arriving readings' own: 268 / 3.
        assert (profile.max_heart_rate_bpm, profile.avg_heart_rate_bpm) == (101, 89)

    @pytest.mark.asyncio
    async def test_the_recordings_mode_and_model_arrive_whole(self, db: Session, async_db: AsyncSession) -> None:
        user, _ = self._seed(db)
        document = await _export(async_db, user.id)
        destination = create_user(db)

        await _apply(async_db, destination.id, document)

        imported = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        recording = (
            (await async_db.execute(select(DiveRecording).where(DiveRecording.dive_id == imported.id))).scalars().one()
        )
        assert recording.mode == "closed_circuit"
        assert (recording.deco_algorithm, recording.deco_name) == ("buhlmann", "ZHL-16C")
        assert (recording.deco_gf_low, recording.deco_gf_high) == (50, 85)
        assert recording.deco_conservatism == -1

    @pytest.mark.asyncio
    async def test_an_inverted_gradient_factor_pair_drops_both_halves_and_keeps_the_dive(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """Enforced on the import path rather than left to the `CheckConstraint`: an
        `IntegrityError` inside the import transaction takes every dive in the archive with
        it, and neither number says which of the two is wrong."""
        _, document = seeded
        parsed = json.loads(document)
        # With a device, because §3's rule 4 counts no setting - a recording carrying only a
        # model describes nothing and is dropped whole.
        parsed["dives"][0]["recordings"] = [
            {"device": {"brand": "Shearwater"}, "deco_model": {"gf_low": 85, "gf_high": 50, "name": "ZHL-16C"}}
        ]
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["dives"] == (1, 0, 0, 0)
        assert ImportNoteCode.VALUE_DROPPED in _codes(plan)
        imported = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        recording = (
            (await async_db.execute(select(DiveRecording).where(DiveRecording.dive_id == imported.id))).scalars().one()
        )
        assert (recording.deco_gf_low, recording.deco_gf_high) == (None, None)
        assert recording.deco_name == "ZHL-16C"

    @pytest.mark.asyncio
    async def test_one_gradient_factor_without_its_pair_names_no_setting(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["recordings"] = [
            {"device": {"brand": "Shearwater"}, "deco_model": {"gf_low": 50, "name": "ZHL-16C"}}
        ]
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert ImportNoteCode.VALUE_DROPPED in _codes(plan)
        imported = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        recording = (
            (await async_db.execute(select(DiveRecording).where(DiveRecording.dive_id == imported.id))).scalars().one()
        )
        assert (recording.deco_gf_low, recording.deco_gf_high) == (None, None)

    @pytest.mark.asyncio
    async def test_a_recording_carrying_only_settings_describes_nothing(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """§3's rule 4 counts `device`, `profile`, `source_files` and a readout, and the spec
        says outright that the settings are not on its list: a mode, a model or a salinity
        with nothing recorded behind it is a setting nothing recorded a dive with. The dive
        still imports."""
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["recordings"] = [
            {"mode": "gauge", "deco_model": {"algorithm": "buhlmann"}, "salinity": "en13319"}
        ]
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["dives"] == (1, 0, 0, 0)
        imported = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        assert not (
            (await async_db.execute(select(DiveRecording.id).where(DiveRecording.dive_id == imported.id)))
            .scalars()
            .all()
        )

    @pytest.mark.asyncio
    async def test_a_mode_this_build_does_not_know_reads_as_absent(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """Spec §5.6: a value from a later minor version reads as *not recorded*, and a
        reader must never fall back to open circuit. The rest of the recording survives."""
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["recordings"] = [{"mode": "rebreather", "device": {"brand": "Shearwater"}}]
        destination = create_user(db)

        await _apply(async_db, destination.id, json.dumps(parsed).encode())

        imported = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        recording = (
            (await async_db.execute(select(DiveRecording).where(DiveRecording.dive_id == imported.id))).scalars().one()
        )
        assert recording.mode is None
        assert recording.device_brand == "Shearwater"

    @pytest.mark.asyncio
    async def test_a_negative_reading_drops_the_channel_and_keeps_the_dive(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """§6.4 floors all six at zero, and a negative is what several devices write to mean
        "no figure" - so a document carrying one is not a document to store verbatim. The
        whole channel goes, because there is no half of a series to keep."""
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["recordings"] = [
            {
                "profile": {
                    "duration": 20,
                    "depth": {"times": [0, 10], "values": [100, 5200]},
                    "ndl": {"times": [0, 10], "values": [5940, -1]},
                }
            }
        ]
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert ImportNoteCode.VALUE_DROPPED in _codes(plan)
        imported = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        profile = await self._profile(async_db, imported.id)
        assert "ndl" not in profile.data
        assert profile.data["depth"]["v"] == [100, 5200]

    @pytest.mark.asyncio
    async def test_a_zero_heart_rate_drops_the_channel_and_keeps_the_dive(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """The format floors the heart rate at 1, a zero being a sensor's absent-marker, and the
        import validates with its own models rather than the schema - so the floor is held here,
        and the note says zero rather than negative."""
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["recordings"] = [
            {
                "profile": {
                    "duration": 20,
                    "depth": {"times": [0, 10], "values": [100, 5200]},
                    "heart_rate": {"times": [0, 10], "values": [72, 0]},
                }
            }
        ]
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert any(
            note.code is ImportNoteCode.VALUE_DROPPED and "heart rate readings included a zero" in note.message
            for note in plan.notes
        )
        imported = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        profile = await self._profile(async_db, imported.id)
        assert "heart_rate" not in profile.data
        assert (profile.max_heart_rate_bpm, profile.avg_heart_rate_bpm) == (None, None)
        assert profile.data["depth"]["v"] == [100, 5200]

    @pytest.mark.asyncio
    async def test_the_average_heart_rate_is_over_every_reading_the_document_carried(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """Past the cap, which keeps each bucket's extremes: a mean over the stored points would
        be a mean of peaks and troughs. A resting 60 with a 150 every hundredth reading puts the
        two a long way apart."""
        _, document = seeded
        readings = [150 if second % 100 == 0 else 60 for second in range(3_000)]
        parsed = json.loads(document)
        parsed["dives"][0]["recordings"] = [
            {
                "profile": {
                    "duration": 3_000_000,
                    "depth": {"times": [0, 3_000_000], "values": [100, 5200]},
                    "heart_rate": {"times": [second * 1000 for second in range(3_000)], "values": readings},
                }
            }
        ]
        destination = create_user(db)

        await _apply(async_db, destination.id, json.dumps(parsed).encode())

        imported = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        profile = await self._profile(async_db, imported.id)
        stored = profile.data["heart_rate"]["v"]
        assert len(stored) <= MAX_POINTS_PER_CHANNEL
        assert profile.avg_heart_rate_bpm == round(sum(readings) / len(readings)) == 61
        assert round(sum(stored) / len(stored)) != profile.avg_heart_rate_bpm
        assert profile.max_heart_rate_bpm == 150

    @pytest.mark.asyncio
    async def test_a_negative_depth_is_kept_because_depth_is_not_one_of_the_six(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """The floor is per channel rather than blanket: a temperature below zero is
        ordinary, and a depth of zero at the surface is what a Suunto Ocean records."""
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["recordings"] = [
            {
                "profile": {
                    "duration": 10,
                    "depth": {"times": [0, 10], "values": [0, 5200]},
                    "temperature": {"times": [0], "values": [-150]},
                }
            }
        ]
        destination = create_user(db)

        await _apply(async_db, destination.id, json.dumps(parsed).encode())

        imported = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        profile = await self._profile(async_db, imported.id)
        assert profile.data["temperature"]["v"] == [-150]

    @pytest.mark.asyncio
    async def test_an_event_with_no_type_reads_back_as_unclassified(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """The absent `type` §6.6 spells "unclassified" with, read back as `other` - the
        storage spelling of the same fact. An unknown one from a later minor version takes
        the same path, because `_unknown_is_absent` has already made it absent."""
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["recordings"] = [
            {
                "profile": {
                    "duration": 10,
                    "depth": {"times": [0, 10], "values": [100, 5200]},
                    "events": [
                        {"time": 1, "label": "Ceiling Broken"},
                        {"time": 2, "type": "bailout", "label": "Bailout"},
                        {"time": 3, "type": "ppo2_high", "label": "PO2 High"},
                    ],
                }
            }
        ]
        destination = create_user(db)

        await _apply(async_db, destination.id, json.dumps(parsed).encode())

        imported = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        profile = await self._profile(async_db, imported.id)
        assert [(event["type"], event.get("label")) for event in profile.data["events"]] == [
            ("other", "Ceiling Broken"),
            ("other", "Bailout"),
            ("ppo2_high", "PO2 High"),
        ]

    @pytest.mark.asyncio
    async def test_an_event_label_longer_than_this_app_stores_is_cut_rather_than_refused(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """The format leaves `label` unbounded, so a long one is a conforming document."""
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["recordings"] = [
            {
                "profile": {
                    "duration": 10,
                    "depth": {"times": [0, 10], "values": [100, 5200]},
                    "events": [{"time": 1, "label": "A" * 400}],
                }
            }
        ]
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert ImportNoteCode.VALUE_DROPPED in _codes(plan)
        imported = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        profile = await self._profile(async_db, imported.id)
        assert [event["label"] for event in profile.data["events"]] == ["A" * MAX_LABEL_CHARS]

    @pytest.mark.asyncio
    async def test_an_event_that_is_neither_classified_nor_labelled_is_dropped(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """§6.6 makes `label` REQUIRED where `type` is absent, because an event that is
        neither carries no information at all."""
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["recordings"] = [
            {
                "profile": {
                    "duration": 10,
                    "depth": {"times": [0, 10], "values": [100, 5200]},
                    "events": [{"time": 1}, {"time": 2, "type": "bookmark"}],
                }
            }
        ]
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert ImportNoteCode.VALUE_DROPPED in _codes(plan)
        imported = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        profile = await self._profile(async_db, imported.id)
        assert [event["type"] for event in profile.data["events"]] == ["bookmark"]


class TestSpeciesLinks:
    """The catalog is global and ownerless, so a sighting is the one reference an import can
    lose without losing the dive - and the one whose *review* has to say something the
    apply will agree with."""

    @pytest.mark.asyncio
    async def test_a_species_already_in_the_catalog_links_by_its_worms_entry(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """Never by uuid: a uuid means nothing across instances, a `worms` entry names the
        same animal everywhere (spec §6.11). The destination gets the *catalog's* row,
        whatever uuid the document called it."""
        _, document = seeded
        parsed = json.loads(document)
        aphia_id = _worms(parsed["species"][0])
        parsed["species"][0]["uuid"] = str(uuid7())
        parsed["dives"][0]["sightings"] = [{"species_uuid": parsed["species"][0]["uuid"]}]
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["species"] == (0, 1, 0, 0)
        catalog_id = (await async_db.execute(select(Species.id).where(Species.aphia_id == aphia_id))).scalars().one()
        dive = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        linked = set(
            (await async_db.execute(select(DiveSpecies.species_id).where(DiveSpecies.dive_id == dive.id))).scalars()
        )
        assert linked == {catalog_id}

    @pytest.mark.asyncio
    async def test_a_review_does_not_claim_a_pending_lookup_was_dropped(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """The review counts an unknown AphiaID as one it *will* look up. A per-dive note
        saying the sighting "was not imported" would contradict that in the same report -
        and would spend one note per dive against the cap for a logbook full of new
        species."""
        _, document = seeded
        parsed = json.loads(document)
        _name_in_worms(parsed["species"][0], 900_000_000 + int(uuid7().hex[-6:], 16))
        destination = create_user(db)

        plan = await _review(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["species"] == (1, 0, 0, 0)
        assert not [
            note for note in plan.notes if note.collection == "dives" and note.code is ImportNoteCode.SPECIES_UNRESOLVED
        ]

    @pytest.mark.asyncio
    async def test_an_unresolvable_species_drops_the_sighting_and_keeps_the_dive(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """The apply's answer, where the lookup really has run and come back empty."""
        _, document = seeded
        parsed = json.loads(document)
        _name_in_worms(parsed["species"][0], 900_000_000 + int(uuid7().hex[-6:], 16))
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["dives"] == (1, 0, 0, 0)
        assert _counts(plan)["species"] == (0, 0, 0, 1)
        assert ImportNoteCode.SPECIES_UNRESOLVED in _codes(plan)
        dive = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        assert (
            not (await async_db.execute(select(DiveSpecies.species_id).where(DiveSpecies.dive_id == dive.id)))
            .scalars()
            .all()
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "external_ids",
        [
            pytest.param([{"registry": "inaturalist", "identifier": "47178"}], id="another registry alone"),
            pytest.param([{"registry": "worms", "identifier": "urn:lsid:marinespecies.org:taxname:127160"}], id="lsid"),
            pytest.param([{"registry": "worms", "identifier": "0127160"}], id="leading zero"),
            pytest.param(
                [{"registry": "worms", "identifier": "127160"}, {"registry": "worms", "identifier": "154712"}],
                id="two worms entries",
            ),
            pytest.param([{"registry": "worms", "identifier": str(2**31)}], id="past the column"),
            pytest.param([], id="none"),
        ],
    )
    async def test_a_species_with_no_single_worms_entry_is_skipped_and_its_sighting_dropped(
        self, seeded: Any, db: Session, async_db: AsyncSession, external_ids: list[dict[str, str]]
    ) -> None:
        """The `worms` entry is the one identity this app matches on, and it must name one
        AphiaID the catalog column can hold: two would be two WoRMS records, and which one a
        list the format calls unordered put first decides nothing. The dive imports."""
        _, document = seeded
        parsed = json.loads(document)
        parsed["species"][0]["external_ids"] = external_ids
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["dives"] == (1, 0, 0, 0)
        assert _counts(plan)["species"] == (0, 0, 0, 1)
        assert any("WoRMS entry" in note.message for note in plan.notes if note.collection == "species")
        assert await self._sightings(async_db, destination.id) == []

    @pytest.mark.asyncio
    async def test_an_export_carrying_aphia_id_on_its_species_keeps_its_dives_and_drops_their_sightings(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """A logbook exported before species carried `external_ids` names each by `aphia_id`,
        a member the format no longer has. It is ignored like any unknown member, never read
        as a `worms` entry, so the species takes the skip path."""
        _, document = seeded
        parsed = json.loads(document)
        species = parsed["species"][0]
        species["aphia_id"] = _worms(species)
        species["wikidata_qid"] = "Q1126155"
        del species["external_ids"]
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["dives"] == (1, 0, 0, 0)
        assert _counts(plan)["species"] == (0, 0, 0, 1)
        assert ImportNoteCode.SPECIES_UNRESOLVED in _codes(plan)
        assert await self._sightings(async_db, destination.id) == []

    @staticmethod
    async def _sightings(db: AsyncSession, user_id: int) -> list[tuple[int, int | None, str]]:
        dive = (await db.execute(select(Dive).where(Dive.user_id == user_id))).scalars().one()
        rows = await db.execute(
            select(DiveSpecies.species_id, DiveSpecies.count, DiveSpecies.notes)
            .where(DiveSpecies.dive_id == dive.id)
            .order_by(DiveSpecies.position)
        )
        return [(species_id, count, notes) for species_id, count, notes in rows]

    @pytest.mark.asyncio
    async def test_a_count_and_a_note_arrive_with_the_sighting(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        parsed = json.loads(document)
        catalog_id = (
            (await async_db.execute(select(Species.id).where(Species.aphia_id == _worms(parsed["species"][0]))))
            .scalars()
            .one()
        )
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, document)

        assert await self._sightings(async_db, destination.id) == [(catalog_id, 3, "On the cleaning station.")]
        assert ImportNoteCode.VALUE_DROPPED not in _codes(plan)

    @pytest.mark.asyncio
    async def test_a_sighting_with_neither_is_seen_not_counted(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """A null count - never `1` - and the empty note the column spells absence with."""
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["sightings"] = [{"species_uuid": parsed["species"][0]["uuid"]}]
        destination = create_user(db)

        await _apply(async_db, destination.id, json.dumps(parsed).encode())

        [(_, count, notes)] = await self._sightings(async_db, destination.id)
        assert (count, notes) == (None, "")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("count", [0, -2, 2**31])
    async def test_a_count_the_column_cannot_hold_is_dropped_and_the_sighting_kept(
        self, seeded: Any, db: Session, async_db: AsyncSession, count: int
    ) -> None:
        """The format floors a count above zero and caps it nowhere; either way the value goes
        with a line, and the species it was a count of stays on the dive."""
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["sightings"][0]["count"] = count
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        [(_, stored_count, notes)] = await self._sightings(async_db, destination.id)
        assert (stored_count, notes) == (None, "On the cleaning station.")
        assert [note.message for note in plan.notes if "The count" in note.message] == [
            f"The count was dropped: a sighting's count must be between 1 and {2**31 - 1}"
        ]

    @staticmethod
    async def _quantities(db: AsyncSession, user_id: int) -> list[tuple[int | None, str | None]]:
        dive = (await db.execute(select(Dive).where(Dive.user_id == user_id))).scalars().one()
        rows = await db.execute(
            select(DiveSpecies.count, DiveSpecies.abundance)
            .where(DiveSpecies.dive_id == dive.id)
            .order_by(DiveSpecies.position)
        )
        return [(count, abundance) for count, abundance in rows]

    @pytest.mark.asyncio
    async def test_a_band_arrives_with_the_sighting(self, seeded: Any, db: Session, async_db: AsyncSession) -> None:
        _, document = seeded
        parsed = json.loads(document)
        sighting = parsed["dives"][0]["sightings"][0]
        del sighting["count"]
        sighting["abundance"] = "many"
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert await self._quantities(async_db, destination.id) == [(None, "many")]
        assert ImportNoteCode.VALUE_DROPPED not in _codes(plan)

    @pytest.mark.asyncio
    async def test_a_band_outside_the_vocabulary_reads_as_absent(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """A later minor version may add a band (§5.6); the sighting stays, seen and not counted."""
        _, document = seeded
        parsed = json.loads(document)
        sighting = parsed["dives"][0]["sightings"][0]
        del sighting["count"]
        sighting["abundance"] = "teeming"
        destination = create_user(db)

        await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert await self._quantities(async_db, destination.id) == [(None, None)]

    @pytest.mark.asyncio
    async def test_a_sighting_carrying_a_count_and_a_band_keeps_the_count(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """The format forbids the pair and a reader never validates; the count is the finer
        fact, so the band goes with a line and the sighting keeps its note."""
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["sightings"][0]["abundance"] = "few"
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        [(_, count, notes)] = await self._sightings(async_db, destination.id)
        assert (count, notes) == (3, "On the cleaning station.")
        assert await self._quantities(async_db, destination.id) == [(3, None)]
        assert [note.message for note in plan.notes if note.code is ImportNoteCode.VALUE_DROPPED] == [
            "The abundance band was dropped: a sighting carries a count or a band, and the count was kept"
        ]

    @pytest.mark.asyncio
    async def test_a_count_the_column_cannot_hold_leaves_the_band_beside_it_standing(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        parsed = json.loads(document)
        sighting = parsed["dives"][0]["sightings"][0]
        sighting["count"] = 0
        sighting["abundance"] = "few"
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert await self._quantities(async_db, destination.id) == [(None, "few")]
        assert [note.message for note in plan.notes if note.code is ImportNoteCode.VALUE_DROPPED] == [
            f"The count was dropped: a sighting's count must be between 1 and {2**31 - 1}"
        ]

    @pytest.mark.asyncio
    async def test_a_note_past_the_cap_is_cut_with_a_line(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["sightings"][0]["notes"] = "x" * (NOTES_MAX_LENGTH + 5)
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        [(_, count, notes)] = await self._sightings(async_db, destination.id)
        assert (count, len(notes)) == (3, NOTES_MAX_LENGTH)
        assert any("notes ran past" in note.message for note in plan.notes if note.collection == "dives")

    @pytest.mark.asyncio
    async def test_a_species_named_twice_keeps_the_first_sighting_and_reports_the_second(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """Twice by one uuid, which breaks the format's rule, and once more through a second
        species record carrying the same `worms` entry - one taxon, which the format leaves to
        the reader, and this app reads a dive as recording it once. Both reach one catalog
        row, and the first sighting is kept whole rather than folded with the others."""
        _, document = seeded
        parsed = json.loads(document)
        species = parsed["species"][0]
        alias = {**species, "uuid": str(uuid7()), "scientific_name": "Alias of the first"}
        parsed["species"].append(alias)
        parsed["dives"][0]["sightings"] = [
            {"species_uuid": species["uuid"], "count": 3, "notes": "First."},
            {"species_uuid": species["uuid"], "count": 5, "notes": "Second."},
            {"species_uuid": alias["uuid"], "count": 7},
        ]
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        [(_, count, notes)] = await self._sightings(async_db, destination.id)
        assert (count, notes) == (3, "First.")
        dropped = [note.message for note in plan.notes if note.code is ImportNoteCode.VALUE_DROPPED]
        assert dropped == [
            f"A second sighting of {species['scientific_name']} was dropped: a dive records each species once, and "
            "the first was kept",
            "A second sighting of Alias of the first was dropped: a dive records each species once, and the first "
            "was kept",
        ]

    @pytest.mark.asyncio
    async def test_a_review_reports_a_repeat_the_apply_will_drop(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """Keyed on the AphiaID, so a species the pre-pass has not looked up yet is caught
        before there is a row to compare."""
        _, document = seeded
        parsed = json.loads(document)
        species = parsed["species"][0]
        _name_in_worms(species, 900_000_000 + int(uuid7().hex[-6:], 16))
        parsed["dives"][0]["sightings"] = [{"species_uuid": species["uuid"]}, {"species_uuid": species["uuid"]}]
        destination = create_user(db)

        plan = await _review(async_db, destination.id, json.dumps(parsed).encode())

        assert [note.message for note in plan.notes if note.code is ImportNoteCode.VALUE_DROPPED] == [
            f"A second sighting of {species['scientific_name']} was dropped: a dive records each species once, and "
            "the first was kept"
        ]

    @pytest.mark.asyncio
    async def test_a_pre_sightings_export_lands_its_species_as_sightings(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """Every export this app wrote before sightings spells a dive's species as
        `species_uuids`. Ignored as an undefined member, each would vanish silently; read as
        written, each is a sighting with no count and no note, said once."""
        _, document = seeded
        parsed = json.loads(document)
        dive = parsed["dives"][0]
        dive["species_uuids"] = [sighting["species_uuid"] for sighting in dive.pop("sightings")]
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        [(_, count, notes)] = await self._sightings(async_db, destination.id)
        assert (count, notes) == (None, "")
        assert [note.message for note in plan.notes if note.code is ImportNoteCode.READ_AS_WRITTEN] == [
            "This logbook was written before DiveJSON gave a sighting a count and a note, so the species of 1 dive(s) "
            "were read as sightings with neither."
        ]


class TestTwoSchedulesOnOneNewGearItem:
    """The uniqueness case the existing-row lookup cannot see.

    `ux_gear_service_schedule_item_kind_label` is keyed on `gear_item_id`, which a gear item
    this import is *creating* does not have yet - so the existing-row half of the dedupe has
    nothing to look in. Skipping the within-document half along with it let two schedules of
    one document reach the same index and take the whole import down with an
    `IntegrityError`.
    """

    @pytest.mark.asyncio
    async def test_two_identical_schedules_become_one_row(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        parsed = json.loads(document)
        twin = dict(parsed["gear_service_schedules"][0])
        twin["uuid"] = str(uuid7())
        parsed["gear_service_schedules"].append(twin)
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        created, linked, _, _ = _counts(plan)["gear_service_schedules"]
        assert (created, linked) == (1, 1)
        assert (
            len(
                (
                    await async_db.execute(
                        select(GearServiceSchedule.id).where(GearServiceSchedule.user_id == destination.id)
                    )
                )
                .scalars()
                .all()
            )
            == 1
        )

    @pytest.mark.asyncio
    async def test_two_duplicate_gear_items_collapsing_take_their_schedules_with_them(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """The second shape: the gear items collapse through the alias branch, so two
        schedules that named different gear uuids end up under one row."""
        _, document = seeded
        parsed = json.loads(document)
        gear_twin = dict(parsed["gear"][0])
        gear_twin["uuid"] = str(uuid7())
        parsed["gear"].append(gear_twin)
        schedule_twin = dict(parsed["gear_service_schedules"][0])
        schedule_twin["uuid"] = str(uuid7())
        schedule_twin["gear_uuid"] = gear_twin["uuid"]
        parsed["gear_service_schedules"].append(schedule_twin)
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["gear"] == (1, 1, 0, 0)
        created, linked, _, _ = _counts(plan)["gear_service_schedules"]
        assert (created, linked) == (1, 1)

    @pytest.mark.asyncio
    async def test_two_gear_records_linking_to_one_existing_item_share_its_schedule_slot(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """The third shape, and the one an alias key on the *document's* uuid misses.

        When the destination already owns a matching gear item, two document gear records
        both take `_claim_unique`'s existing-row branch - which returns a link with a row id
        and **no** `canonical_source_uuid`, so `_reference` hands back two different uuids
        for one row. Their schedules have to collapse on the row, not on the document.
        """
        _, document = seeded
        parsed = json.loads(document)
        original = parsed["gear"][0]
        destination = create_user(db)
        db.add(GearItem(user_id=destination.id, name=original["name"], brand=original.get("brand"), notes=""))
        db.commit()
        gear_twin = dict(original)
        gear_twin["uuid"] = str(uuid7())
        parsed["gear"].append(gear_twin)
        schedule_twin = dict(parsed["gear_service_schedules"][0])
        schedule_twin["uuid"] = str(uuid7())
        schedule_twin["gear_uuid"] = gear_twin["uuid"]
        parsed["gear_service_schedules"].append(schedule_twin)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["gear"] == (0, 2, 0, 0)
        created, linked, _, _ = _counts(plan)["gear_service_schedules"]
        assert (created, linked) == (1, 1)
        assert (
            len(
                (
                    await async_db.execute(
                        select(GearServiceSchedule.id).where(GearServiceSchedule.user_id == destination.id)
                    )
                )
                .scalars()
                .all()
            )
            == 1
        )


class TestTheOffsetUnknownState:
    """The one state only this endpoint can create, and the one no other suite covers.

    A dive whose source recorded no offset stores its wall clock with a NULL
    `utc_offset_minutes` and reads back offset-less - not converted, not stamped with
    anything. Round-tripped through the real writer, because the failure this pins is
    silent: a fabricated offset looks exactly like a real one.

    Creating the state is still this endpoint's alone, and the last three tests are the
    boundary of that: a dive that already has none keeps it through an edit of its own wall
    clock, one that has an offset cannot be stripped of it, and a create still refuses an
    offsetless value outright.
    """

    @pytest.mark.asyncio
    async def test_an_offset_less_start_time_round_trips_unchanged(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["started_at"] = "2026-04-17T11:49:23"
        destination = create_user(db)

        await _apply(async_db, destination.id, json.dumps(parsed).encode())

        stored = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        assert stored.utc_offset_minutes is None
        assert stored.start_time.replace(tzinfo=None) == datetime(2026, 4, 17, 11, 49, 23)

        re_exported = parse_document(await _export(async_db, destination.id))
        assert re_exported["dives"][0]["started_at"] == "2026-04-17T11:49:23"
        issues = divejson.validate_document(re_exported)
        assert not issues, [str(issue) for issue in issues]

    @pytest.mark.asyncio
    async def test_the_column_readers_do_not_fault_on_it(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """`dive_activity` and the species life list read `utc_offset_minutes` directly
        rather than through `combine_start_time`, so a NULL surfaces there as a wrong
        calendar day or an aggregate fault rather than as a visible wrong offset."""
        from src.app.services.dive_activity import dive_activity
        from src.app.services.species_life_list import species_life_list

        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["started_at"] = "2026-04-17T23:49:23"
        destination = create_user(db)
        await _apply(async_db, destination.id, json.dumps(parsed).encode())

        activity = await dive_activity(async_db, destination.id)

        assert [(point.year, point.month, point.day) for point in activity] == [(2026, 4, 17)]
        # The life list is the sharper of the two: it aggregates the offset column through
        # `array_agg(..., type_=ARRAY(Integer))[1]`, so it needs a real sighting on a real
        # offset-less dive to exercise the NULL at all - and `_seed_logbook` gives it one.
        life_list = await species_life_list(async_db, user_id=destination.id, offset=0, limit=10)
        assert life_list["total_count"] == 1
        entry = life_list["data"][0]
        assert entry["first_seen"].utcoffset() is None
        assert entry["first_seen"].hour == 23

    @pytest.mark.asyncio
    async def test_the_write_api_still_demands_an_offset_to_create_a_dive(self) -> None:
        """The requirement became a write-side rule, not a deleted one - and creating is
        still the half where it is absolute, which is what keeps import the only origin of
        the state."""
        from pydantic import ValidationError

        from src.app.schemas.dive import DiveCreate, DiveRead

        with pytest.raises(ValidationError):
            DiveCreate(dive_number=1, start_time=datetime(2026, 4, 17, 11, 49), submerged_time=60)
        # And the read shape serves what is stored - a bare date included.
        assert DiveRead.model_fields["start_time"].annotation == datetime | date

    @pytest.mark.asyncio
    async def test_the_write_api_takes_back_the_offsetless_value_it_exported(
        self, seeded: Any, db: Session, async_db: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The round trip does not close at the export: a value this app writes into its
        own document has to be one its own dive-write API accepts, or the
        reference-implementation claim is only true one way. So `PATCH /dive/{uuid}` takes
        the offsetless `started_at` back, leaves the offset NULL, and the re-export still
        carries the corrected wall clock with no offset on it.
        """
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["started_at"] = "2026-04-17T11:49:23"
        destination = create_user(db)
        await _apply(async_db, destination.id, json.dumps(parsed).encode())
        stored = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()

        await _patch_start_time(async_db, monkeypatch, destination, stored.uuid, "2026-04-17T12:15:00")

        await async_db.refresh(stored)
        assert stored.utc_offset_minutes is None
        assert stored.start_time.replace(tzinfo=None) == datetime(2026, 4, 17, 12, 15, 0)
        re_exported = parse_document(await _export(async_db, destination.id))
        assert re_exported["dives"][0]["started_at"] == "2026-04-17T12:15:00"

    @pytest.mark.asyncio
    async def test_an_update_may_not_take_the_offset_off_a_dive_that_has_one(
        self, seeded: Any, db: Session, async_db: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The other half of the asymmetry, and the reason it is one: were an edit allowed
        to drop an offset, editing would be a second way to bring the unknown state into
        existence and this endpoint would stop being its only origin."""
        _, document = seeded
        destination = create_user(db)
        await _apply(async_db, destination.id, document)
        stored = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        assert stored.utc_offset_minutes is not None

        with pytest.raises(UnprocessableEntityException, match="already unknown"):
            await _patch_start_time(async_db, monkeypatch, destination, stored.uuid, "2026-04-17T12:15:00")

        await async_db.refresh(stored)
        assert stored.utc_offset_minutes is not None


class TestTheDateOnlyState:
    """The fourth state, and import's alone to begin: a dive whose source recorded its day and
    no time of day. Stored as that day with no clock and no offset, read back as the bare
    date, and carried through an edit that sends it back - the offset-unknown state's rules,
    one level down."""

    @staticmethod
    async def _date_only(seeded: Any, db: Session, async_db: AsyncSession) -> tuple[Any, Dive]:
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["started_at"] = "2002-06-18"
        destination = create_user(db)
        await _apply(async_db, destination.id, json.dumps(parsed).encode())
        stored = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        return destination, stored

    @pytest.mark.asyncio
    async def test_a_bare_date_round_trips_unchanged(self, seeded: Any, db: Session, async_db: AsyncSession) -> None:
        destination, stored = await self._date_only(seeded, db, async_db)

        assert (stored.start_time, stored.utc_offset_minutes, stored.start_date_only) == (
            datetime(2002, 6, 18, tzinfo=UTC),
            None,
            True,
        )
        re_exported = parse_document(await _export(async_db, destination.id))
        assert re_exported["dives"][0]["started_at"] == "2002-06-18"
        issues = divejson.validate_document(re_exported)
        assert not issues, [str(issue) for issue in issues]

    @pytest.mark.asyncio
    async def test_the_column_readers_report_its_day_and_no_clock(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        from src.app.services.dive_activity import dive_activity
        from src.app.services.species_life_list import species_life_list

        destination, _ = await self._date_only(seeded, db, async_db)

        activity = await dive_activity(async_db, destination.id)
        assert [(point.year, point.month, point.day) for point in activity] == [(2002, 6, 18)]
        life_list = await species_life_list(async_db, user_id=destination.id, offset=0, limit=10)
        entry = life_list["data"][0]
        assert (type(entry["first_seen"]), entry["first_seen"], entry["last_seen"]) == (
            date,
            date(2002, 6, 18),
            date(2002, 6, 18),
        )

    @pytest.mark.asyncio
    async def test_the_write_api_takes_back_the_bare_date_it_exported(
        self, seeded: Any, db: Session, async_db: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        destination, stored = await self._date_only(seeded, db, async_db)

        await _patch_start_time(async_db, monkeypatch, destination, stored.uuid, "2002-06-19")

        await async_db.refresh(stored)
        assert (stored.start_time, stored.utc_offset_minutes, stored.start_date_only) == (
            datetime(2002, 6, 19, tzinfo=UTC),
            None,
            True,
        )
        re_exported = parse_document(await _export(async_db, destination.id))
        assert re_exported["dives"][0]["started_at"] == "2002-06-19"

    @pytest.mark.asyncio
    async def test_a_time_typed_ends_the_state(
        self, seeded: Any, db: Session, async_db: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        destination, stored = await self._date_only(seeded, db, async_db)

        await _patch_start_time(async_db, monkeypatch, destination, stored.uuid, "2002-06-18T09:30:00+02:00")

        await async_db.refresh(stored)
        assert (stored.start_time, stored.utc_offset_minutes, stored.start_date_only) == (
            datetime(2002, 6, 18, 7, 30, tzinfo=UTC),
            120,
            False,
        )

    @pytest.mark.asyncio
    async def test_an_update_may_not_take_the_time_off_a_dive_that_has_one(
        self, seeded: Any, db: Session, async_db: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, document = seeded
        destination = create_user(db)
        await _apply(async_db, destination.id, document)
        stored = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()

        with pytest.raises(UnprocessableEntityException, match="time of day is already unknown"):
            await _patch_start_time(async_db, monkeypatch, destination, stored.uuid, "2002-06-18")

        await async_db.refresh(stored)
        assert stored.start_date_only is False


class TestTheReaderRefusesOnlyWhatItMust:
    """415 is "not a document I implement", 422 is "one that is broken", and everything
    readable imports."""

    @pytest.mark.asyncio
    async def test_a_foreign_json_document_is_unsupported(self) -> None:
        with pytest.raises(UnsupportedImportError):
            await load_one(b'{"format": "uddf", "version": "3.2.2"}')

    @pytest.mark.asyncio
    async def test_a_later_major_version_is_unsupported(self) -> None:
        raw = b'{"format": "divejson", "version": "2.0", "exported_at": "2026-01-01T00:00:00Z"}'
        with pytest.raises(UnsupportedImportError):
            await load_one(raw)

    @pytest.mark.asyncio
    async def test_a_later_minor_version_is_read(self, seeded: Any) -> None:
        """§7 makes minor versions additive and §5.6 makes a reader ignore what it does not
        know, so a `1.9` document with an unheard-of member imports as far as 1.0 defines."""
        _, document = seeded
        parsed = json.loads(document)
        parsed["version"] = "1.9"
        parsed["dives"][0]["moon_phase"] = "waxing"
        parsed["extensions"] = {"com.example.divekit": {"mood": "great"}}

        with await load_one(json.dumps(parsed).encode()) as loaded:
            assert loaded.document.version == "1.9"
            assert loaded.document.extensions == {"com.example.divekit": {"mood": "great"}}

    @pytest.mark.asyncio
    async def test_a_duplicate_member_is_refused(self) -> None:
        raw = b'{"format": "divejson", "version": "1.0", "exported_at": "2026-01-01T00:00:00Z", "exported_at": "x"}'
        with pytest.raises(DuplicateMemberError):
            await load_one(raw)

    @pytest.mark.asyncio
    async def test_members_out_of_order_are_still_read(self) -> None:
        """§4's ordering is a writer's obligation and `divejson validate` is where it is
        enforced. A reader refusing an otherwise readable logbook over the order two
        members were written in would be doing the thing this feature exists to end."""
        raw = b'{"exported_at": "2026-01-01T00:00:00Z", "format": "divejson", "version": "1.0"}'
        with await load_one(raw) as loaded:
            assert loaded.document.format == "divejson"

    @pytest.mark.asyncio
    async def test_a_document_past_the_cap_is_refused(self, monkeypatch: Any) -> None:
        from src.app.services.logbook_import import reader

        monkeypatch.setattr(reader, "MAX_DOCUMENT_SIZE", 32)
        with pytest.raises(ImportTooLargeError):
            await load_one(b'{"format": "divejson", "version": "1.0"}' + b" " * 64)

    @pytest.mark.asyncio
    async def test_an_archive_with_no_logbook_member_is_unsupported(self) -> None:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("readme.txt", "not a logbook")
        with pytest.raises(UnsupportedImportError):
            await load_one(buffer.getvalue(), "logbook.zip")

    @pytest.mark.asyncio
    async def test_a_broken_document_is_malformed(self) -> None:
        with pytest.raises(MalformedImportError):
            await load_one(b'{"format": "divejson", "version": "1.0", "dives": "not a list"}')


class TestADocumentWrittenBeforeAPlaceWasAnObject:
    """A dive site's `location` was a string and is now §6.9's object, so an export written
    before that change is genuinely non-conforming and the refusal is the schema working.

    What is *not* free is the sentence. A type error renders a member path and "input
    should be a valid dictionary", which tells a diver nothing they can act on - and this
    is a cause they can act on with one click, because re-exporting from the app produces a
    document that imports clean. `reader.py`'s own rule is that a message names what a
    diver can do something about.
    """

    @staticmethod
    def _with_site_location(location: Any) -> bytes:
        document = {
            "format": "divejson",
            "version": "1.0",
            "exported_at": "2026-06-01T10:00:00Z",
            "sites": [{"uuid": str(uuid7()), "name": "Blue Hole", "location": location}],
        }
        return json.dumps(document).encode()

    @pytest.mark.asyncio
    async def test_a_string_location_is_refused_with_its_cause_and_its_remedy(self) -> None:
        with pytest.raises(MalformedImportError) as caught:
            await load_one(self._with_site_location("Dahab, Egypt"))

        message = str(caught.value)
        assert "before a dive site's location became a structured place" in message
        assert "Export your logbook again" in message
        # The member path on its own is what this sentence exists to replace.
        assert "sites.0.location" not in message

    @pytest.mark.asyncio
    async def test_the_object_form_is_read(self) -> None:
        """The other half of the claim: the refusal is about the old spelling and not about
        sites in general."""
        with await load_one(self._with_site_location({"name": "Dahab, Egypt"})) as loaded:
            assert loaded.document.sites[0].location is not None
            assert loaded.document.sites[0].location.name == "Dahab, Egypt"

    @pytest.mark.asyncio
    async def test_a_places_retired_names_are_ignored_rather_than_refused(self) -> None:
        """`display_name` left the place object, and then `full_name`, but a member a reader
        does not know is ignored (§5.6) rather than fatal - so a part written before either
        change imports as the place its `name` says.
        """
        document = {
            "format": "divejson",
            "version": "1.0",
            "exported_at": "2026-06-01T10:00:00Z",
            "trips": [
                {
                    "uuid": str(uuid7()),
                    "name": "Red Sea",
                    "parts": [
                        {"location": {"name": "Dahab", "display_name": "Dahab, South Sinai, Egypt"}},
                        {"location": {"name": "Nuweiba", "full_name": "Nuweiba, South Sinai, Egypt"}},
                    ],
                }
            ],
        }
        with await load_one(json.dumps(document).encode()) as loaded:
            places = [part.location for part in loaded.document.trips[0].parts]
            assert [None if place is None else place.model_dump() for place in places] == [
                {"name": "Dahab", "position": None, "bbox": None},
                {"name": "Nuweiba", "position": None, "bbox": None},
            ]


class TestTheOldSpellingsAreUndefinedMembers:
    """`dive_number` on a dive and `certification_number` on a certification are members
    this format no longer has, and the reader has no alias for either.

    Every export this app wrote before the rename spells them that way, so this is what
    happens to one: §5.6's answer to a member a reader does not know, which is to ignore it
    and carry on. The dive is left to be numbered as the dive form would number it, as any
    dive with no number is, and the card carries no number - a loss the diver can see and
    fix, rather than a refused logbook.

    The test is here so that the alias stays rejected. Added back as a kindness it would be
    a second spelling the format never had, and one nothing would later remember to remove.
    """

    @staticmethod
    def _in_the_old_spelling(document: bytes) -> bytes:
        """The seeded document with both members written the way a draft-era export wrote
        them."""
        parsed = json.loads(document)
        dive = parsed["dives"][0]
        dive["dive_number"] = dive.pop("number")
        assert dive["dive_number"] > 0, "the fixture has to carry a number for the old spelling to lose"
        parsed["certifications"][0]["certification_number"] = "1234567"
        return json.dumps(parsed).encode()

    @pytest.mark.asyncio
    async def test_both_records_import_without_their_numbers_and_without_a_note(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, self._in_the_old_spelling(document))

        assert _counts(plan)["dives"] == (1, 0, 0, 0)
        assert _counts(plan)["certifications"] == (1, 0, 0, 0)
        assert [str(dive) for dive in plan.unnumbered_dives] == [json.loads(document)["dives"][0]["uuid"]]
        stored_card = (
            (await async_db.execute(select(Certification).where(Certification.user_id == destination.id)))
            .scalars()
            .one()
        )
        assert stored_card.certification_number is None
        assert not [note for note in plan.notes if "number" in note.message.lower()]


class TestADiveSitesLocalityArrivesWhole:
    """The site half of §6.9's object, which `_place` reads for both hosts.

    Worth its own class because the site is where the two positions can be crossed: the
    locality's centre and the pin a diver dropped are different facts (§6.10), and they
    land in differently named columns that a single careless mapping would merge.
    """

    @staticmethod
    def _with_site_location(document: bytes, location: Any) -> bytes:
        parsed = json.loads(document)
        parsed["sites"] = parsed["sites"][:1]
        parsed["sites"][0]["location"] = location
        parsed["sites"][0]["position"] = {"latitude": 28.5717, "longitude": 34.5372}
        parsed["dives"] = []
        return json.dumps(parsed).encode()

    @staticmethod
    async def _site_of(db: AsyncSession, user_id: int) -> DiveSite:
        rows = await db.execute(select(DiveSite).where(DiveSite.user_id == user_id))
        return rows.scalars().one()

    @pytest.mark.asyncio
    async def test_every_member_of_the_place_reaches_its_own_column(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        destination = create_user(db)

        await _apply(
            async_db,
            destination.id,
            self._with_site_location(
                document,
                {
                    "name": "Dahab, Egypt",
                    "position": {"latitude": 28.4949, "longitude": 34.5136},
                    "bbox": {"south": 28.44, "north": 28.54, "west": 34.46, "east": 34.56},
                },
            ),
        )

        site = await self._site_of(async_db, destination.id)
        assert site.location_name == "Dahab, Egypt"
        assert (site.location_latitude, site.location_longitude) == (28.4949, 34.5136)
        assert (site.location_bbox_south, site.location_bbox_north) == (28.44, 28.54)
        # The site's own pin, which the locality's centre must not have overwritten.
        assert (site.latitude, site.longitude) == (28.5717, 34.5372)

    @pytest.mark.asyncio
    async def test_a_locality_with_no_name_is_dropped_and_the_site_stays(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """§6.9 makes `name` REQUIRED, so there is nothing to call this place - and a
        reader salvages, so the site keeps everything else and the loss is reported."""
        _, document = seeded
        destination = create_user(db)

        plan = await _apply(
            async_db,
            destination.id,
            self._with_site_location(document, {"position": {"latitude": 28.4949, "longitude": 34.5136}}),
        )

        site = await self._site_of(async_db, destination.id)
        assert (site.location_name, site.location_latitude) == (None, None)
        # The whole sentence, because the note has to name the locality rather than the
        # site: a report saying "the site's position was dropped" beside a site that kept
        # its pin is the §6.10 confusion, in every import report the app produces.
        dropped = "A dive site's locality had no name, and the place was dropped"
        assert [note for note in plan.notes if note.message == dropped]

    @pytest.mark.asyncio
    async def test_a_typed_locality_arrives_as_a_name_and_nothing_else(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        destination = create_user(db)

        await _apply(async_db, destination.id, self._with_site_location(document, {"name": "Uncle Bert's reef"}))

        site = await self._site_of(async_db, destination.id)
        assert site.location_name == "Uncle Bert's reef"
        assert (site.location_latitude, site.location_bbox_west) == (None, None)


class TestATripArrivesAsItsParts:
    """One `trip_part` row per part the document carries, in the document's own order.

    The planner applies no rule of its own to the dates: which stretch was where is the
    diver's record rather than something to re-derive from a span, and a part the source
    dated at neither end is a real stretch of the trip.
    """

    @staticmethod
    def _with_parts(document: bytes, parts: list[dict[str, Any]]) -> bytes:
        parsed = json.loads(document)
        parsed["trips"][0]["parts"] = parts
        return json.dumps(parsed).encode()

    @staticmethod
    async def _parts_of(db: AsyncSession, user_id: int) -> list[TripPart]:
        trip = (await db.execute(select(Trip).where(Trip.user_id == user_id))).scalars().one()
        rows = await db.execute(select(TripPart).where(TripPart.trip_id == trip.id).order_by(TripPart.position))
        return list(rows.scalars())

    @pytest.mark.asyncio
    async def test_each_part_arrives_with_its_own_dates_and_place(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        destination = create_user(db)

        await _apply(
            async_db,
            destination.id,
            self._with_parts(
                document,
                [
                    {
                        "starts_on": "2026-06-01",
                        "ends_on": "2026-06-05",
                        "location": {
                            "name": "Dahab",
                            "position": {"latitude": 28.5, "longitude": 34.5},
                            "bbox": {"south": 28.4, "north": 28.6, "west": 34.4, "east": 34.6},
                        },
                    },
                    {"starts_on": "2026-06-05", "ends_on": "2026-06-08"},
                    {"location": {"name": "Dahab, Egypt"}},
                ],
            ),
        )

        parts = await self._parts_of(async_db, destination.id)
        assert [part.position for part in parts] == [0, 1, 2]
        # Two parts may name one place: a trip that goes back to Dahab is the shape a
        # sequence of parts exists to record, and nothing here dedupes them.
        assert [part.name for part in parts] == ["Dahab", None, "Dahab, Egypt"]
        assert [(part.start_date, part.end_date) for part in parts] == [
            (date(2026, 6, 1), date(2026, 6, 5)),
            (date(2026, 6, 5), date(2026, 6, 8)),
            (None, None),
        ]
        assert (parts[0].latitude, parts[0].bbox_south, parts[0].bbox_east) == (28.5, 28.4, 34.6)

    @pytest.mark.asyncio
    async def test_a_box_the_geocoder_could_not_have_produced_leaves_the_place_standing(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """South above north has no reading, unlike west above east, which crosses the
        antimeridian. The box goes and the named place stays - it is the nicety."""
        _, document = seeded
        destination = create_user(db)

        plan = await _apply(
            async_db,
            destination.id,
            self._with_parts(
                document,
                [
                    {
                        "location": {
                            "name": "Dahab",
                            "position": {"latitude": 28.5, "longitude": 34.5},
                            "bbox": {"south": 28.6, "north": 28.4, "west": 34.4, "east": 34.6},
                        }
                    }
                ],
            ),
        )

        part = (await self._parts_of(async_db, destination.id))[0]
        assert (part.name, part.latitude, part.bbox_south) == ("Dahab", 28.5, None)
        assert ImportNoteCode.VALUE_DROPPED in _codes(plan)

    @pytest.mark.asyncio
    async def test_a_part_with_neither_a_date_nor_a_place_still_takes_its_turn(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """An empty part conforms (spec §6.9a), and dropping it would renumber the ones
        after it - the diver's order is the record."""
        _, document = seeded
        destination = create_user(db)

        await _apply(
            async_db,
            destination.id,
            self._with_parts(document, [{"location": {"name": "Sharm"}}, {}, {"location": {"name": "Nuweiba"}}]),
        )

        assert [part.name for part in await self._parts_of(async_db, destination.id)] == ["Sharm", None, "Nuweiba"]

    @pytest.mark.asyncio
    async def test_a_part_whose_end_precedes_its_start_loses_the_end_and_says_so(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """`trip_part` carries no check constraint, and a reversed range is a rule the
        format puts on writers - so the reader salvages the part rather than refusing the
        trip, which is what `divejson-py`'s own reader does with the same pair."""
        _, document = seeded
        destination = create_user(db)

        plan = await _apply(
            async_db,
            destination.id,
            self._with_parts(document, [{"starts_on": "2026-06-08", "ends_on": "2026-06-01"}]),
        )

        assert _counts(plan)["trips"] == (1, 0, 0, 0)
        part = (await self._parts_of(async_db, destination.id))[0]
        assert (part.start_date, part.end_date) == (date(2026, 6, 8), None)
        assert ImportNoteCode.VALUE_DROPPED in _codes(plan)

    @pytest.mark.asyncio
    async def test_a_part_whose_place_has_no_name_keeps_its_dates(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """§6.9 makes a location's `name` REQUIRED, so there is nothing to call the place;
        the stretch of the trip it dates is still a stretch of the trip."""
        _, document = seeded
        destination = create_user(db)

        plan = await _apply(
            async_db,
            destination.id,
            self._with_parts(
                document,
                [
                    {
                        "starts_on": "2026-06-01",
                        "ends_on": "2026-06-05",
                        "location": {"position": {"latitude": 28.5, "longitude": 34.5}},
                    }
                ],
            ),
        )

        part = (await self._parts_of(async_db, destination.id))[0]
        assert (part.name, part.latitude) == (None, None)
        assert (part.start_date, part.end_date) == (date(2026, 6, 1), date(2026, 6, 5))
        assert ImportNoteCode.VALUE_DROPPED in _codes(plan)

    @pytest.mark.asyncio
    async def test_a_trip_with_no_parts_imports_and_a_nameless_one_still_does_not(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """A name is the whole of what a trip needs now. `parts` is OPTIONAL in §6.8 and a
        trip whose stretches were never recorded has no span, which is a record."""
        _, document = seeded
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, self._with_parts(document, []))
        assert _counts(plan)["trips"] == (1, 0, 0, 0)
        assert await self._parts_of(async_db, destination.id) == []

        parsed = json.loads(document)
        parsed["trips"][0]["name"] = "   "
        other = create_user(db)
        skipped = await _apply(async_db, other.id, json.dumps(parsed).encode())
        assert _counts(skipped)["trips"] == (0, 0, 0, 1)

    @pytest.mark.asyncio
    async def test_a_document_written_before_parts_arrives_as_a_trip_with_none(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """An export this app wrote before the change spells a trip as a span and a flat
        `locations` list, and nothing distinguishes the two documents - both declare
        version 1.0. §5.6's answer to a member a reader does not know is to ignore it, so
        the trip arrives with its name and notes and no parts, silently. Accepted rather
        than overlooked: a translation would be a second reading of a shape the format no
        longer has, and a note would report a loss on every such file.
        """
        parsed = json.loads(seeded[1])
        trip = parsed["trips"][0]
        del trip["parts"]
        trip |= {"starts_on": "2026-06-01", "ends_on": "2026-06-08", "locations": [{"name": "Dahab"}]}
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["trips"] == (1, 0, 0, 0)
        assert await self._parts_of(async_db, destination.id) == []
        # The remap is this fixture's - the uuid is the source account's. Nothing else is
        # said, which is the point: no value is reported dropped and no record skipped.
        assert {note.code for note in plan.notes if note.collection == "trips"} == {
            ImportNoteCode.RECORD_REMAPPED_REFERENCES_FOLLOW
        }


def _seed_contact_logbook(db: Session) -> Any:
    """A contact named from all five places one can be: a dive, a course, a card, a service
    record and a trip part."""
    user = create_user(db)
    contact = create_contact(db, user, roles=["dive_center", "accommodation"])
    contact.phone = "+20 69 364 0000"
    contact.address_city, contact.address_country = "Dahab", "Egypt"
    contact.latitude, contact.longitude = 28.4931, 34.5164
    trip = create_trip(db, user)
    course = create_course(db, user)
    dive = create_dive(db, user, trip=trip, course=course)
    certification = create_certification(db, user, course=course)
    record = create_gear_service_record(db, user, create_gear_item(db, user))
    for row in (dive, course, certification, record):
        row.contact_id = contact.id
    db.commit()
    db.execute(update(TripPart).where(TripPart.trip_id == trip.id).values(accommodation_contact_id=contact.id))
    db.commit()
    return user, contact


def _legacy(document: bytes, training_center: str) -> bytes:
    """The seeded logbook as an export made before contacts were records: no `contacts`,
    no references to one, and the course and the card naming their school as a string."""
    parsed = json.loads(document)
    parsed.pop("contacts", None)
    for collection in ("dives", "courses", "certifications", "gear_service_records"):
        for record in parsed[collection]:
            record.pop("contact_uuid", None)
    for trip in parsed["trips"]:
        for part in trip["parts"]:
            part.pop("accommodation_uuid", None)
    parsed["courses"][0]["training_center"] = training_center
    parsed["certifications"][0]["training_center"] = training_center
    return json.dumps(parsed).encode()


class TestContacts:
    @pytest.mark.asyncio
    async def test_a_contact_arrives_once_with_all_five_references(self, db: Session, async_db: AsyncSession) -> None:
        source, contact = _seed_contact_logbook(db)
        contact_name = contact.name
        document = await _export(async_db, source.id)
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, document)

        assert _counts(plan)["contacts"] == (1, 0, 0, 0)
        (imported,) = (await async_db.execute(select(Contact).where(Contact.user_id == destination.id))).scalars().all()
        assert (imported.name, imported.roles, imported.address_country) == (
            contact_name,
            ["dive_center", "accommodation"],
            "Egypt",
        )
        assert (imported.latitude, imported.longitude) == (28.4931, 34.5164)
        hosts: tuple[type[Dive | Course | Certification | GearServiceRecord], ...] = (
            Dive,
            Course,
            Certification,
            GearServiceRecord,
        )
        for model in hosts:
            row: Any = (await async_db.execute(select(model).where(model.user_id == destination.id))).scalar_one()
            assert row.contact_id == imported.id, model.__name__
        trip = (await async_db.execute(select(Trip).where(Trip.user_id == destination.id))).scalar_one()
        part = (await async_db.execute(select(TripPart).where(TripPart.trip_id == trip.id))).scalar_one()
        assert part.accommodation_contact_id == imported.id

    @pytest.mark.asyncio
    async def test_an_export_made_before_contacts_imports_its_training_center(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """Every backup made before contacts carries its training centers as strings, and the
        format counts them among a diver's identity documents - so one contact per distinct
        string, a school, which the course and the card both name. The review predicts it."""
        _, document = seeded
        legacy = _legacy(document, "Blue Ocean")
        destination = create_user(db)

        review = await _review(async_db, destination.id, legacy)
        # A review predicts; it creates nothing.
        assert (await async_db.execute(select(Contact).where(Contact.user_id == destination.id))).scalars().all() == []
        plan = await _apply(async_db, destination.id, legacy)

        assert _counts(review)["contacts"] == _counts(plan)["contacts"] == (1, 0, 0, 0)
        (contact,) = (await async_db.execute(select(Contact).where(Contact.user_id == destination.id))).scalars().all()
        assert (contact.name, contact.roles) == ("Blue Ocean", ["school"])
        course = (await async_db.execute(select(Course).where(Course.user_id == destination.id))).scalar_one()
        card = (
            await async_db.execute(select(Certification).where(Certification.user_id == destination.id))
        ).scalar_one()
        assert course.contact_id == card.contact_id == contact.id

    @pytest.mark.asyncio
    async def test_a_training_center_the_diver_already_has_is_linked_not_duplicated(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        destination = create_user(db)
        existing = create_contact(db, destination)
        existing_id, existing_name = existing.id, existing.name

        plan = await _apply(async_db, destination.id, _legacy(document, f" {existing_name.upper()} "))

        assert _counts(plan)["contacts"] == (0, 0, 0, 0)
        course = (await async_db.execute(select(Course).where(Course.user_id == destination.id))).scalar_one()
        assert course.contact_id == existing_id

    @pytest.mark.asyncio
    async def test_what_the_app_would_refuse_is_dropped_and_the_contact_kept(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """The format's email check is an `@` and its link takes any scheme; the app's are
        stricter, and one bad listing must not fail a logbook. An unknown role is dropped from
        the set and the rest kept (§5.6's list rule), and an address with no country goes."""
        _, document = seeded
        parsed = json.loads(document)
        contact_uuid = str(uuid7())
        parsed["contacts"] = [
            {
                "uuid": contact_uuid,
                "name": "Blue Ocean",
                "roles": ["resort", "shop", "shop"],
                "email": "info@",
                "links": [{"url": "blueocean.example"}, {"url": "https://blueocean.example/", "label": "Site"}],
                "phone": "+20 69 364 0000",
                "address": {"city": "Dahab"},
            }
        ]
        parsed["dives"][0]["contact_uuid"] = contact_uuid
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        messages = [note.message for note in plan.notes if note.collection == "contacts"]
        assert any("email" in message for message in messages)
        assert any(message.startswith("Link 1 ") for message in messages)
        assert any("no country" in message for message in messages)
        contact = (await async_db.execute(select(Contact).where(Contact.user_id == destination.id))).scalar_one()
        assert (contact.roles, contact.email, contact.links, contact.phone) == (
            ["shop"],
            None,
            [{"url": "https://blueocean.example/", "label": "Site"}],
            "+20 69 364 0000",
        )
        assert contact.address_city is None
        dive = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalar_one()
        assert dive.contact_id == contact.id

    @pytest.mark.asyncio
    async def test_a_position_outside_the_world_is_dropped_and_the_contact_kept(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """Through the planner's one position reader, the site's and the dive's."""
        _, document = seeded
        parsed = json.loads(document)
        parsed["contacts"] = [
            {"uuid": str(uuid7()), "name": "Blue Ocean", "position": {"latitude": 200, "longitude": 34.5}}
        ]
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        dropped = "The contact's position was outside the world, and was dropped"
        assert [note for note in plan.notes if note.collection == "contacts" and note.message == dropped]
        contact = (await async_db.execute(select(Contact).where(Contact.user_id == destination.id))).scalar_one()
        assert (contact.name, contact.latitude, contact.longitude) == ("Blue Ocean", None, None)

    @pytest.mark.asyncio
    async def test_half_a_position_is_a_malformed_document(self) -> None:
        """`ImportPosition` requires both halves, as it does for a site: half a coordinate is
        unrepresentable in the format, so the document is refused rather than salvaged."""
        document = {
            "format": "divejson",
            "version": "1.0",
            "exported_at": "2026-06-01T10:00:00Z",
            "contacts": [{"uuid": str(uuid7()), "name": "Blue Ocean", "position": {"latitude": 28.4931}}],
        }

        with pytest.raises(MalformedImportError):
            await load_one(json.dumps(document).encode())

    @pytest.mark.asyncio
    async def test_a_part_staying_somewhere_the_document_does_not_define_imports_without_it(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        parsed = json.loads(document)
        parsed["trips"][0]["parts"][0]["accommodation_uuid"] = str(uuid7())
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["trips"] == (1, 0, 0, 0)
        assert ImportNoteCode.REFERENCE_UNRESOLVED in _codes(plan)
        trip = (await async_db.execute(select(Trip).where(Trip.user_id == destination.id))).scalar_one()
        part = (await async_db.execute(select(TripPart).where(TripPart.trip_id == trip.id))).scalar_one()
        assert part.accommodation_contact_id is None

    @pytest.mark.asyncio
    async def test_two_contacts_of_one_name_in_a_document_are_two(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """An account may hold two contacts of one name, and exports them as two."""
        _, document = seeded
        parsed = json.loads(document)
        first, second = str(uuid7()), str(uuid7())
        parsed["contacts"] = [{"uuid": first, "name": "Blue Ocean"}, {"uuid": second, "name": "BLUE OCEAN"}]
        parsed["dives"][0]["contact_uuid"] = second
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["contacts"] == (2, 0, 0, 0)
        dive = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalar_one()
        named = await async_db.scalar(select(Contact).where(Contact.id == dive.contact_id))
        assert named is not None and named.name == "BLUE OCEAN"

    @pytest.mark.asyncio
    async def test_registry_entries_arrive_and_one_out_of_form_is_dropped(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        parsed = json.loads(document)
        entry = {"registry": "openstreetmap", "identifier": "node/33755515"}
        parsed["contacts"] = [
            {
                "uuid": str(uuid7()),
                "name": "Lighthouse Dive Centre",
                "external_ids": [entry, entry, {"registry": "openstreetmap", "identifier": "33755515"}],
            }
        ]
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert any("registry entry" in note.message for note in plan.notes if note.collection == "contacts")
        contact = (await async_db.execute(select(Contact).where(Contact.user_id == destination.id))).scalar_one()
        assert contact.external_ids == [entry]

    @pytest.mark.asyncio
    async def test_a_contact_s_registry_entries_survive_the_round_trip(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        source, contact = _seed_contact_logbook(db)
        contact.external_ids = [{"registry": "openstreetmap", "identifier": "node/33755515"}]
        db.commit()
        document = await _export(async_db, source.id)
        assert divejson.validate_document(json.loads(document)) == []
        destination = create_user(db)

        await _apply(async_db, destination.id, document)

        imported = (await async_db.execute(select(Contact).where(Contact.user_id == destination.id))).scalar_one()
        assert imported.external_ids == [{"registry": "openstreetmap", "identifier": "node/33755515"}]

    @pytest.mark.asyncio
    async def test_two_contacts_of_one_name_round_trip_as_two_and_once(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """Each named by a dive of its own, into another account, and the same file again there."""
        source = create_user(db)
        dahab, hurghada = create_contact(db, source), create_contact(db, source)
        hurghada.name = dahab.name
        first, second = create_dive(db, source), create_dive(db, source)
        first.contact_id, second.contact_id = dahab.id, hurghada.id
        db.commit()
        document = await _export(async_db, source.id)
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, document)
        again = await _apply(async_db, destination.id, document)

        assert _counts(plan)["contacts"] == (2, 0, 0, 0)
        assert _counts(again)["contacts"][0] == 0
        contacts = (await async_db.execute(select(Contact.id).where(Contact.user_id == destination.id))).scalars()
        dives = (await async_db.execute(select(Dive.contact_id).where(Dive.user_id == destination.id))).scalars()
        assert set(contacts.all()) == set(dives.all())

    @pytest.mark.asyncio
    async def test_a_contact_stating_a_name_alone_is_the_diver_s_of_that_name(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        destination = create_user(db)
        mine = _stored_contact(db, destination, "Blue Ocean", city="Dahab", country="Egypt", osm="node/1")
        mine_id = mine.id
        parsed = json.loads(document)
        contact_uuid = str(uuid7())
        parsed["contacts"] = [{"uuid": contact_uuid, "name": " blue ocean "}]
        parsed["dives"][0]["contact_uuid"] = contact_uuid

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["contacts"] == (0, 1, 0, 0)
        dive = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalar_one()
        assert dive.contact_id == mine_id

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("stated", "linked"),
        [
            ({"address": {"city": "Hurghada", "country": "Egypt"}}, False),
            ({"address": {"country": "egypt"}}, True),
            ({"address": {"city": "DAHAB", "country": "Indonesia"}}, False),
            ({"address": {"city": "Dahab", "country": " Egypt "}}, True),
            ({"external_ids": [{"registry": "openstreetmap", "identifier": "node/2"}]}, False),
            ({"external_ids": [{"registry": "openstreetmap", "identifier": "node/1"}]}, True),
            ({"external_ids": [{"registry": "wikidata", "identifier": "Q42"}]}, True),
            ({"address": {"city": "Dahab", "country": "Egypt"}, "phone": "+1 555 0100", "links": []}, True),
        ],
        ids=[
            "a city both state differs",
            "a city only one states",
            "a country both state differs",
            "the same city and country",
            "an entry of one registry each and none shared",
            "a shared entry",
            "entries of different registries",
            "a phone is not compared",
        ],
    )
    async def test_what_both_state_keeps_two_of_one_name_apart(
        self, seeded: Any, db: Session, async_db: AsyncSession, stated: dict[str, Any], linked: bool
    ) -> None:
        _, document = seeded
        destination = create_user(db)
        mine = _stored_contact(db, destination, "Blue Ocean", city="Dahab", country="Egypt", osm="node/1")
        mine_id = mine.id
        parsed = json.loads(document)
        contact_uuid = str(uuid7())
        parsed["contacts"] = [{"uuid": contact_uuid, "name": "Blue Ocean", **stated}]
        parsed["dives"][0]["contact_uuid"] = contact_uuid

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["contacts"] == ((0, 1, 0, 0) if linked else (1, 0, 0, 0))
        dive = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalar_one()
        assert (dive.contact_id == mine_id) is linked

    @pytest.mark.asyncio
    async def test_of_two_of_one_name_the_one_agreeing_on_more_then_the_older_is_taken(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        destination = create_user(db)
        bare = _stored_contact(db, destination, "Blue Ocean", created_at=datetime(2026, 1, 1, tzinfo=UTC))
        placed = _stored_contact(
            db, destination, "Blue Ocean", city="Dahab", country="Egypt", created_at=datetime(2026, 2, 1, tzinfo=UTC)
        )
        bare_id, placed_id = bare.id, placed.id
        parsed = json.loads(document)
        located, unlocated = str(uuid7()), str(uuid7())
        # The unlocated one first, so the located one is matched second and still finds its twin.
        parsed["contacts"] = [
            {"uuid": unlocated, "name": "Blue Ocean"},
            {"uuid": located, "name": "Blue Ocean", "address": {"city": "Dahab", "country": "Egypt"}},
        ]

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["contacts"] == (0, 2, 0, 0)
        assert plan.records["contacts"][uuid_pkg.UUID(located)].row_id == placed_id
        assert plan.records["contacts"][uuid_pkg.UUID(unlocated)].row_id == bare_id

    @pytest.mark.asyncio
    async def test_a_training_center_names_the_older_of_two_of_its_name(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        destination = create_user(db)
        newer = _stored_contact(db, destination, "Blue Ocean", created_at=datetime(2026, 2, 1, tzinfo=UTC))
        older = _stored_contact(db, destination, "Blue Ocean", created_at=datetime(2026, 1, 1, tzinfo=UTC))
        assert newer.id != older.id
        older_id = older.id

        plan = await _apply(async_db, destination.id, _legacy(document, "Blue Ocean"))

        assert _counts(plan)["contacts"] == (0, 0, 0, 0)
        course = (await async_db.execute(select(Course).where(Course.user_id == destination.id))).scalar_one()
        assert course.contact_id == older_id


def _stored_contact(
    db: Session,
    user: Any,
    name: str,
    *,
    city: str | None = None,
    country: str | None = None,
    osm: str | None = None,
    created_at: datetime | None = None,
) -> Contact:
    contact = create_contact(db, user)
    contact.name, contact.address_city, contact.address_country = name, city, country
    contact.external_ids = [] if osm is None else [{"registry": "openstreetmap", "identifier": osm}]
    if created_at is not None:
        contact.created_at = created_at
    db.commit()
    return contact


def _seed_people_logbook(db: Session) -> Any:
    """Two people named from all four places one can be - a dive, a trip, a course and a card -
    one of them connected to another account on this instance."""
    user, friend = create_user(db), create_user(db)
    alex = create_person(db, user, name="Alex Moreno", connected_to=friend)
    sam = create_person(db, user, name="Sam")
    sam.email, sam.phone, sam.notes = "sam@example.com", "+34 600 000 000", "Shoots video."
    trip = create_trip(db, user)
    course = create_course(db, user)
    dive = create_dive(db, user, trip=trip, course=course)
    certification = create_certification(db, user, course=course)
    certification.instructor_id = alex.id
    db.add_all(
        [
            DivePerson(dive_id=dive.id, person_id=sam.id, position=0, role="buddy"),
            DivePerson(dive_id=dive.id, person_id=alex.id, position=1, role="guide"),
            TripPerson(trip_id=trip.id, person_id=sam.id, position=0, role="companion"),
            CoursePerson(course_id=course.id, person_id=alex.id, position=0, role="instructor"),
        ]
    )
    db.commit()
    return user, friend, alex


async def _people_of(db: AsyncSession, user_id: int) -> dict[str, Person]:
    rows = (await db.execute(select(Person).where(Person.user_id == user_id))).scalars().all()
    return {person.name: person for person in rows}


def _with_people(document: bytes, records: list[dict[str, Any]], on_dive: list[dict[str, Any]] | None = None) -> bytes:
    """The document with these `people`, and the first dive naming `on_dive` of them."""
    parsed = json.loads(document)
    parsed["people"] = records
    if on_dive is not None:
        parsed["dives"][0]["people"] = on_dive
    return json.dumps(parsed).encode()


def _account_entry(user: Any) -> dict[str, Any]:
    return {"opendiving": {"user_uuid": str(user.uuid)}}


class TestPeople:
    @pytest.fixture(autouse=True)
    def _limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The connect limit's Redis, stubbed as *"The local suite has no Redis"* in DECISIONS.md
        says of any handler that reaches it: a real client is bound to the loop that opened it,
        and each test runs on its own. A test about the limit patches these itself."""
        monkeypatch.setattr(planner_module, "connect_budget_remaining", AsyncMock(return_value=10))
        monkeypatch.setattr(planner_module, "claim_connect_slot", AsyncMock(return_value=True))

    @pytest.mark.asyncio
    async def test_people_arrive_once_with_every_reference_and_role(self, db: Session, async_db: AsyncSession) -> None:
        source, friend, _ = _seed_people_logbook(db)
        document = await _export(async_db, source.id)
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, document)

        assert _counts(plan)["people"] == (2, 0, 0, 0)
        people = await _people_of(async_db, destination.id)
        alex, sam = people["Alex Moreno"], people["Sam"]
        assert (sam.email, sam.phone, sam.notes) == ("sam@example.com", "+34 600 000 000", "Shoots video.")
        dive = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalar_one()
        on_dive = (
            await async_db.execute(
                select(DivePerson.person_id, DivePerson.role)
                .where(DivePerson.dive_id == dive.id)
                .order_by(DivePerson.position)
            )
        ).all()
        assert [(row.person_id, row.role) for row in on_dive] == [(sam.id, "buddy"), (alex.id, "guide")]
        trip = (await async_db.execute(select(Trip).where(Trip.user_id == destination.id))).scalar_one()
        on_trip = (
            await async_db.execute(select(TripPerson.person_id, TripPerson.role).where(TripPerson.trip_id == trip.id))
        ).one()
        assert tuple(on_trip) == (sam.id, "companion")
        course = (await async_db.execute(select(Course).where(Course.user_id == destination.id))).scalar_one()
        on_course = (
            await async_db.execute(
                select(CoursePerson.person_id, CoursePerson.role).where(CoursePerson.course_id == course.id)
            )
        ).one()
        assert tuple(on_course) == (alex.id, "instructor")
        card = (
            await async_db.execute(select(Certification).where(Certification.user_id == destination.id))
        ).scalar_one()
        assert card.instructor_id == alex.id
        # The export's producer entry names the friend's account, which the importer may connect.
        assert alex.connected_user_id == friend.id
        (connected,) = [note for note in plan.notes if note.code is ImportNoteCode.ACCOUNT_CONNECTED]
        assert f"@{friend.username}" in connected.message
        assert connected.code.value == "account_connected"

    @pytest.mark.asyncio
    async def test_a_restore_connects_a_deleted_person_again(self, db: Session, async_db: AsyncSession) -> None:
        """A hard-deleted row has nothing to restore, so the person is created again - and
        connected, the tie being the one thing of it the export kept under this app's key."""
        source, friend, alex = _seed_people_logbook(db)
        document = await _export(async_db, source.id)
        await async_db.execute(delete(Person).where(Person.id == alex.id))
        await async_db.commit()

        plan = await _apply(async_db, source.id, document)

        assert _counts(plan)["people"] == (1, 1, 0, 0)
        assert (await _people_of(async_db, source.id))["Alex Moreno"].connected_user_id == friend.id

    @pytest.mark.asyncio
    @pytest.mark.parametrize("case", ["nobody", "the importer", "not our entry"])
    async def test_an_entry_that_names_no_account_to_connect_brings_the_person_not_connected(
        self, case: str, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        destination = create_user(db)
        entry: Any = {
            "nobody": {"user_uuid": str(uuid7())},
            "the importer": {"user_uuid": str(destination.uuid)},
            "not our entry": {"user_uuid": 7},
        }[case]
        person = {"uuid": str(uuid7()), "name": "Alex", "extensions": {"opendiving": entry}}

        plan = await _apply(async_db, destination.id, _with_people(document, [person]))

        assert _counts(plan)["people"] == (1, 0, 0, 0)
        assert (await _people_of(async_db, destination.id))["Alex"].connected_user_id is None
        assert ImportNoteCode.ACCOUNT_CONNECTED not in _codes(plan)
        dropped = [
            note for note in plan.notes if note.collection == "people" and note.code is ImportNoteCode.VALUE_DROPPED
        ]
        assert len(dropped) == (0 if case == "not our entry" else 1)

    @pytest.mark.asyncio
    async def test_an_account_claims_the_person_before_a_name_does(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """A person whose entry names an account another of the caller's people is connected to
        is that person, whatever its name says - and two such entries in one document are one."""
        _, document = seeded
        destination, friend = create_user(db), create_user(db)
        mine = create_person(db, destination, name="Alex M.", connected_to=friend)
        mine_id = mine.id
        first, second = str(uuid7()), str(uuid7())
        people = [
            {"uuid": first, "name": "Alexandra", "extensions": _account_entry(friend)},
            {"uuid": second, "name": "A. Moreno", "extensions": _account_entry(friend)},
        ]
        document = _with_people(document, people, on_dive=[{"person_uuid": second, "role": "buddy"}])

        plan = await _apply(async_db, destination.id, document)

        assert _counts(plan)["people"] == (0, 2, 0, 0)
        assert list(await _people_of(async_db, destination.id)) == ["Alex M."]
        dive = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalar_one()
        on_dive = (
            await async_db.execute(select(DivePerson.person_id).where(DivePerson.dive_id == dive.id))
        ).scalar_one()
        assert on_dive == mine_id

    @pytest.mark.asyncio
    async def test_two_entries_naming_one_account_are_one_person(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """The second is claimed by the first's account, not by its name, and is not a second
        tie to count."""
        _, document = seeded
        destination, friend = create_user(db), create_user(db)
        first, second = str(uuid7()), str(uuid7())
        people = [
            {"uuid": first, "name": "Alexandra", "extensions": _account_entry(friend)},
            {"uuid": second, "name": "A. Moreno", "extensions": _account_entry(friend)},
        ]

        plan = await _apply(async_db, destination.id, _with_people(document, people, on_dive=[{"person_uuid": second}]))

        assert _counts(plan)["people"] == (1, 1, 0, 0)
        (person,) = (await _people_of(async_db, destination.id)).values()
        assert (person.name, person.connected_user_id) == ("Alexandra", friend.id)
        dive = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalar_one()
        on_dive = (
            await async_db.execute(select(DivePerson.person_id).where(DivePerson.dive_id == dive.id))
        ).scalar_one()
        assert on_dive == person.id

    @pytest.mark.asyncio
    async def test_the_review_spends_nothing_and_says_what_is_past_the_limit(
        self, seeded: Any, db: Session, async_db: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, document = seeded
        destination, one, two = create_user(db), create_user(db), create_user(db)
        people = [
            {"uuid": str(uuid7()), "name": "One", "extensions": _account_entry(one)},
            {"uuid": str(uuid7()), "name": "Two", "extensions": _account_entry(two)},
        ]
        claim = AsyncMock(return_value=True)
        monkeypatch.setattr(planner_module, "connect_budget_remaining", AsyncMock(return_value=1))
        monkeypatch.setattr(planner_module, "claim_connect_slot", claim)

        review = await _review(async_db, destination.id, _with_people(document, people))

        claim.assert_not_awaited()
        notes = [note for note in review.notes if note.collection == "people"]
        assert [note.code for note in notes] == [ImportNoteCode.ACCOUNT_CONNECTED, ImportNoteCode.VALUE_DROPPED]
        assert "will be connected" in notes[0].message
        assert await _people_of(async_db, destination.id) == {}

    @pytest.mark.asyncio
    async def test_the_apply_claims_a_slot_per_tie_and_drops_what_it_is_refused(
        self, seeded: Any, db: Session, async_db: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An exhausted window drops that tie with its note rather than failing the import."""
        _, document = seeded
        destination, one, two = create_user(db), create_user(db), create_user(db)
        people = [
            {"uuid": str(uuid7()), "name": "One", "extensions": _account_entry(one)},
            {"uuid": str(uuid7()), "name": "Two", "extensions": _account_entry(two)},
        ]
        claim = AsyncMock(side_effect=[True, False])
        monkeypatch.setattr(planner_module, "claim_connect_slot", claim)

        plan = await _apply(async_db, destination.id, _with_people(document, people))

        assert claim.await_count == 2
        people_here = await _people_of(async_db, destination.id)
        assert (people_here["One"].connected_user_id, people_here["Two"].connected_user_id) == (one.id, None)
        assert _counts(plan)["people"] == (2, 0, 0, 0)

    @pytest.mark.asyncio
    async def test_an_account_that_disconnected_the_importer_is_an_account_not_here(
        self, seeded: Any, db: Session, async_db: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Nothing connects, nothing of the limit is spent, and the note is the one an id naming
        no account gets, word for word, so the importer is not told of the disconnect."""
        _, document = seeded
        destination, gone, unknown = create_user(db), create_user(db), uuid7()
        db.add(AccountDisconnect(user_id=gone.id, disconnected_user_id=destination.id))
        db.commit()
        people = [
            {"uuid": str(uuid7()), "name": "Gone", "extensions": _account_entry(gone)},
            {"uuid": str(uuid7()), "name": "Unknown", "extensions": {"opendiving": {"user_uuid": str(unknown)}}},
        ]
        claim = AsyncMock(return_value=True)
        monkeypatch.setattr(planner_module, "claim_connect_slot", claim)

        plan = await _apply(async_db, destination.id, _with_people(document, people))

        claim.assert_not_awaited()
        assert (await _people_of(async_db, destination.id))["Gone"].connected_user_id is None
        first, second = [note.message for note in plan.notes if note.collection == "people"]
        assert first == second

    @pytest.mark.asyncio
    async def test_an_export_made_before_people_names_the_instructor_the_diver_has(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """Every backup made before people carries its instructors as strings, and a name the
        diver already has is that person, listed on the course and named by the card. The
        review predicts the same."""
        _, document = seeded
        parsed = json.loads(document)
        parsed.pop("people", None)
        parsed["courses"][0].pop("people", None)
        parsed["certifications"][0].pop("instructor_uuid", None)
        parsed["courses"][0]["instructor_name"] = " jae kim "
        parsed["certifications"][0]["instructor_name"] = "Jae Kim"
        legacy = json.dumps(parsed).encode()
        destination = create_user(db)
        existing = create_person(db, destination, name="JAE KIM")
        existing_id = existing.id

        review = await _review(async_db, destination.id, legacy)
        plan = await _apply(async_db, destination.id, legacy)

        assert _counts(review)["people"] == _counts(plan)["people"] == (0, 0, 0, 0)
        course = (await async_db.execute(select(Course).where(Course.user_id == destination.id))).scalar_one()
        card = (
            await async_db.execute(select(Certification).where(Certification.user_id == destination.id))
        ).scalar_one()
        listed = (
            await async_db.execute(
                select(CoursePerson.person_id, CoursePerson.role).where(CoursePerson.course_id == course.id)
            )
        ).one()
        assert tuple(listed) == (existing_id, "instructor")
        assert card.instructor_id == existing_id

    @pytest.mark.asyncio
    async def test_a_new_legacy_instructor_is_one_new_person(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        parsed = json.loads(document)
        parsed.pop("people", None)
        parsed["courses"][0].pop("people", None)
        parsed["certifications"][0].pop("instructor_uuid", None)
        parsed["courses"][0]["instructor_name"] = "Jae Kim"
        parsed["certifications"][0]["instructor_name"] = "JAE KIM"
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["people"] == (1, 0, 0, 0)
        (person,) = (await _people_of(async_db, destination.id)).values()
        card = (
            await async_db.execute(select(Certification).where(Certification.user_id == destination.id))
        ).scalar_one()
        assert (person.name, card.instructor_id) == ("Jae Kim", person.id)

    @pytest.mark.asyncio
    async def test_a_person_the_document_does_not_define_leaves_the_dive_without_it(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        destination = create_user(db)

        plan = await _apply(
            async_db, destination.id, _with_people(document, [], on_dive=[{"person_uuid": str(uuid7())}])
        )

        assert _counts(plan)["dives"] == (1, 0, 0, 0)
        assert ImportNoteCode.REFERENCE_UNRESOLVED in _codes(plan)

    @pytest.mark.asyncio
    async def test_two_people_named_alike_are_one_and_a_bad_email_is_dropped(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        first, second = str(uuid7()), str(uuid7())
        people = [{"uuid": first, "name": " Sam ", "email": "sam@"}, {"uuid": second, "name": "SAM"}]
        destination = create_user(db)
        document = _with_people(document, people, on_dive=[{"person_uuid": second, "role": "divemaster"}])

        plan = await _apply(async_db, destination.id, document)

        assert _counts(plan)["people"] == (1, 1, 0, 0)
        (sam,) = (await _people_of(async_db, destination.id)).values()
        assert (sam.name, sam.email) == ("Sam", None)
        dive = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalar_one()
        on_dive = (
            await async_db.execute(select(DivePerson.person_id, DivePerson.role).where(DivePerson.dive_id == dive.id))
        ).one()
        # A role this version's vocabulary does not hold reads as none (§5.6).
        assert tuple(on_dive) == (sam.id, None)


def _seed_tagged_logbook(db: Session) -> Any:
    """A diver with one dive carrying every member of its classification and conditions, two
    tags on it in their own order, and a third tag on no dive."""
    user = create_user(db)
    dive = create_dive(db, user)
    dive.type, dive.rating, dive.air_temperature = "closed_circuit", 4, 24.0
    dive.current, dive.waves, dive.weather = "strong", "slight", "overcast"
    dive.entry_type, dive.boat_name = "boat", "Legend"
    wreck, night = create_tag(db, user, name="Wreck"), create_tag(db, user, name="night dive")
    create_tag(db, user, name="drift")
    db.add_all(
        [DiveTag(dive_id=dive.id, tag_id=wreck.id, position=0), DiveTag(dive_id=dive.id, tag_id=night.id, position=1)]
    )
    db.commit()
    return user


async def _tags_of(db: AsyncSession, user_id: int) -> list[str]:
    return list((await db.execute(select(Tag.name).where(Tag.user_id == user_id).order_by(Tag.name))).scalars())


def _dive_document(dive: dict[str, Any], **document: Any) -> bytes:
    """One hand-written dive, for the values this app's own writer never produces."""
    return json.dumps(
        {
            "format": "divejson",
            "version": "1.0",
            "dives": [
                {"uuid": str(uuid7()), "started_at": "2026-06-01T09:00:00+02:00", "submerged_time": 1800, **dive}
            ],
            **document,
        }
    ).encode()


class TestTheClassificationConditionsAndTags:
    @pytest.mark.asyncio
    async def test_a_round_trip_brings_every_member_and_every_tag_back(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """The tag on no dive comes back from the diver's extension alone, the first value the
        import reads from that block. The report counts no tag row - a tag is a member of a
        dive, not a collection - and the review names every tag it will add instead."""
        document = await _export(async_db, _seed_tagged_logbook(db).id)
        destination = create_user(db)

        review = await _review(async_db, destination.id, document)
        plan = await _apply(async_db, destination.id, document)

        (note,) = [note for note in review.notes if note.code is ImportNoteCode.TAGS_CREATED]
        assert note.message == 'This import adds these tags to your list: "Wreck", "night dive", "drift".'
        assert "tags" not in _counts(plan)
        assert await _tags_of(async_db, destination.id) == ["drift", "night dive", "Wreck"]
        dive = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalar_one()
        assert (dive.type, dive.rating, dive.air_temperature) == ("closed_circuit", 4, 24.0)
        assert (dive.current, dive.waves, dive.weather) == ("strong", "slight", "overcast")
        assert (dive.entry_type, dive.boat_name) == ("boat", "Legend")
        on_dive = (
            await async_db.execute(
                select(Tag.name)
                .join(DiveTag, DiveTag.tag_id == Tag.id)
                .where(DiveTag.dive_id == dive.id)
                .order_by(DiveTag.position)
            )
        ).scalars()
        assert list(on_dive) == ["Wreck", "night dive"]

    @pytest.mark.asyncio
    async def test_a_tag_the_account_already_has_is_used_under_its_own_spelling(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        document = await _export(async_db, _seed_tagged_logbook(db).id)
        destination = create_user(db)
        create_tag(db, destination, name="WRECK")

        plan = await _apply(async_db, destination.id, document)

        assert await _tags_of(async_db, destination.id) == ["drift", "night dive", "WRECK"]
        (note,) = [note for note in plan.notes if note.code is ImportNoteCode.TAGS_CREATED]
        assert '"Wreck"' not in note.message

    @pytest.mark.asyncio
    async def test_what_the_app_cannot_hold_is_dropped_and_the_dive_is_not(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """The import validates no schema of its own, so the read model's rules are restated:
        each tag trimmed, a blank one dropped, an over-long one dropped and noted, two that
        fold to one kept once; a rating off the five steps noted; an unknown vocabulary value
        absent (§5.6); a blank boat name gone."""
        destination = create_user(db)
        document = _dive_document(
            {
                "tags": ["  night ", "\u3000", "x" * 65, "Night", "Großes Riff", "GROSSES RIFF"],
                "rating": 7,
                "type": "gauge",
                "current": "whirlpool",
                "boat_name": "   ",
                "air_temperature": 21.5,
            }
        )

        plan = await _apply(async_db, destination.id, document)

        dive = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalar_one()
        assert (dive.rating, dive.type, dive.current, dive.boat_name, dive.air_temperature) == (
            None,
            None,
            None,
            None,
            21.5,
        )
        assert await _tags_of(async_db, destination.id) == ["Großes Riff", "night"]
        dropped = [note.message for note in plan.notes if note.code is ImportNoteCode.VALUE_DROPPED]
        assert any("rating" in message for message in dropped)
        assert any("tag longer than 64" in message for message in dropped)

    @pytest.mark.asyncio
    async def test_a_diver_block_carrying_only_tags_applies_nothing_it_would_have_to_report(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """`DIVER_NOT_APPLIED` says the name and the settings are not applied, so it fires on
        those - never on a block that carries the tag list alone, which is read."""
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, _diver_document(extensions={"opendiving": {"tags": ["drift"]}}))

        assert ImportNoteCode.DIVER_NOT_APPLIED not in _codes(plan)
        assert await _tags_of(async_db, destination.id) == ["drift"]


def _site_of(db: Session, user: Any, name: str, location_name: str | None) -> DiveSite:
    site = DiveSite(user_id=user.id, name=name, location_name=location_name)
    db.add(site)
    db.commit()
    db.refresh(site)
    save_dive_site(db, site)
    return site


def _site_document(*sites: dict[str, Any]) -> bytes:
    """Hand-written sites, each with a fresh uuid unless it names one."""
    return json.dumps(
        {"format": "divejson", "version": "1.0", "sites": [{"uuid": str(uuid7()), **site} for site in sites]}
    ).encode()


async def _sites_of(db: AsyncSession, user_id: int) -> list[DiveSite]:
    return list((await db.execute(select(DiveSite).where(DiveSite.user_id == user_id))).scalars())


def _entry() -> dict[str, str]:
    """A registry entry no other test's sites carry, these rows outliving every run."""
    return {"registry": "openstreetmap", "identifier": f"node/{uuid7().int % 10**12 + 1}"}


class TestASiteSMembersAndItsRegistryEntries:
    @pytest.mark.asyncio
    async def test_a_round_trip_brings_every_member_and_every_tag_back(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """A created site carries every member the document gives it, and the tags it names
        join the note that names the tags an import makes."""
        source = create_user(db)
        site = create_dive_site(db, source)
        site.other_names, site.external_ids = ["砂辺"], [_entry()]
        site.depth_from, site.depth_to, site.water_type, site.altitude = 3.0, 18.5, "fresh", 1800
        site.entry_types = ["shore", "boat"]
        cave = create_tag(db, source, name="Cave")
        db.add(DiveSiteTag(dive_site_id=site.id, tag_id=cave.id, position=0))
        db.commit()
        document = await _export(async_db, source.id)
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, document)

        (copy,) = await _sites_of(async_db, destination.id)
        assert (copy.other_names, copy.external_ids) == (["砂辺"], site.external_ids)
        assert (copy.depth_from, copy.depth_to, copy.water_type, copy.altitude) == (3.0, 18.5, "fresh", 1800)
        assert copy.entry_types == ["shore", "boat"]
        on_site = await async_db.execute(
            select(Tag.name).join(DiveSiteTag, DiveSiteTag.tag_id == Tag.id).where(DiveSiteTag.dive_site_id == copy.id)
        )
        assert list(on_site.scalars()) == ["Cave"]
        (note,) = [note for note in plan.notes if note.code is ImportNoteCode.TAGS_CREATED]
        assert '"Cave"' in note.message

    @pytest.mark.asyncio
    async def test_an_entry_on_one_site_each_side_links_them_and_writes_nothing(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """The one key that crosses logbooks, read where it singles a site out on both sides:
        under another uuid and another name, the document's site is the caller's."""
        user = create_user(db)
        held = create_dive_site(db, user)
        entry = _entry()
        held.external_ids = [entry]
        db.commit()
        document = _site_document({"name": "Somebody else's name", "external_ids": [entry], "depth_to": 40})

        plan = await _apply(async_db, user.id, document)

        assert _counts(plan)["sites"] == (0, 1, 0, 0)
        (site,) = await _sites_of(async_db, user.id)
        assert (site.id, site.name, site.depth_to) == (held.id, held.name, None)

    @pytest.mark.asyncio
    async def test_an_entry_two_of_the_caller_s_sites_carry_says_nothing(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """Two sites may share an entry, so it names neither: the import goes on to the name."""
        user = create_user(db)
        entry = _entry()
        for site in (create_dive_site(db, user), create_dive_site(db, user)):
            site.external_ids = [entry]
        db.commit()

        plan = await _apply(async_db, user.id, _site_document({"name": "A third", "external_ids": [entry]}))

        assert _counts(plan)["sites"] == (1, 0, 0, 0)

    @pytest.mark.asyncio
    async def test_an_entry_two_of_the_document_s_sites_carry_links_neither(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """Two sites of one document are never linked to one site on the strength of it."""
        user = create_user(db)
        held = create_dive_site(db, user)
        entry = _entry()
        held.external_ids = [entry]
        db.commit()

        plan = await _apply(
            async_db,
            user.id,
            _site_document(
                {"name": "North entry", "external_ids": [entry]}, {"name": "South entry", "external_ids": [entry]}
            ),
        )

        assert _counts(plan)["sites"] == (2, 0, 0, 0)

    @pytest.mark.asyncio
    async def test_entries_naming_two_of_the_caller_s_sites_fall_through_to_the_name(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        user = create_user(db)
        first, second = create_dive_site(db, user), create_dive_site(db, user)
        one, other = _entry(), _entry()
        first.external_ids, second.external_ids = [one], [other]
        db.commit()

        plan = await _apply(
            async_db,
            user.id,
            _site_document(
                {"name": second.name, "location": {"name": second.location_name}, "external_ids": [one, other]}
            ),
        )

        assert _counts(plan)["sites"] == (0, 1, 0, 0)
        assert {note.message for note in plan.notes if note.collection == "sites"} == {
            "You already have a dive site with this name, so this record was linked to it rather than duplicated."
        }

    @pytest.mark.asyncio
    async def test_what_the_app_cannot_hold_is_dropped_and_the_site_is_not(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """An entry out of its registry's form, a depth range the wrong way round - both ends
        go, as half a position does - and an altitude off the format's range, each named; a
        blank other name, one the name says, a repeated entry and an unknown entry type, each
        dropped saying nothing the record does not."""
        user = create_user(db)
        entry = _entry()
        document = _site_document(
            {
                "name": "Blue Hole",
                "other_names": ["  ", "BLUE HOLE", "El Bells", "el bells"],
                "external_ids": [entry, entry, {"registry": "wikidata", "identifier": "Q0"}],
                "depth_from": 30,
                "depth_to": 10,
                "altitude": 9000,
                "entry_types": ["boat", "zipline", "shore"],
                "water_type": "lava",
            }
        )

        plan = await _apply(async_db, user.id, document)

        (site,) = await _sites_of(async_db, user.id)
        assert site.other_names == ["El Bells"]
        assert site.external_ids == [entry]
        assert (site.depth_from, site.depth_to, site.altitude, site.water_type) == (None, None, None, None)
        assert site.entry_types == ["shore", "boat"]
        dropped = [note.message for note in plan.notes if note.code is ImportNoteCode.VALUE_DROPPED]
        assert len(dropped) == 3
        assert any("wikidata" in message for message in dropped)


class TestNothingInventedNothingFatal:
    @pytest.mark.asyncio
    async def test_a_value_the_database_refuses_is_dropped_and_the_dive_imports(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["recordings"] = [{"surface_pressure": 42.0, "cns_end": 3.0}]
        parsed["dives"][0]["altitude"] = 99999
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["dives"] == (1, 0, 0, 0)
        assert ImportNoteCode.VALUE_DROPPED in _codes(plan)
        stored = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        assert stored.altitude is None
        recording = (
            await async_db.execute(select(DiveRecording).where(DiveRecording.dive_id == stored.id))
        ).scalar_one()
        assert (recording.surface_pressure_bar, recording.cns_end) == (None, 3.0)

    @pytest.mark.asyncio
    async def test_the_widened_surface_pressure_floor_is_storable(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """0.44 bar is ambient pressure at `ck_dive_altitude_range`'s own 6500 m ceiling,
        and the old 0.5 floor refused it."""
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["recordings"] = [{"surface_pressure": 0.44}]
        destination = create_user(db)

        await _apply(async_db, destination.id, json.dumps(parsed).encode())

        stored = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        recording = (
            await async_db.execute(select(DiveRecording).where(DiveRecording.dive_id == stored.id))
        ).scalar_one()
        assert recording.surface_pressure_bar == 0.44

    @pytest.mark.asyncio
    async def test_a_dive_with_no_submerged_time_and_no_profile_is_skipped_not_invented(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        parsed = json.loads(document)
        del parsed["dives"][0]["submerged_time"]
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["dives"] == (0, 0, 0, 1)
        assert ImportNoteCode.RECORD_SKIPPED in _codes(plan)

    @pytest.mark.asyncio
    async def test_a_dive_carrying_duration_is_read_with_it_ignored(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """What this app exported before the member was `submerged_time`: the old key is an
        unknown member, ignored like any other, so a dive with no profile has no figure and is
        skipped as one that never stated it."""
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["duration"] = parsed["dives"][0].pop("submerged_time")
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["dives"] == (0, 0, 0, 1)
        assert any("Nothing was invented for it." in note.message for note in plan.notes)

    @pytest.mark.asyncio
    async def test_a_cylinder_with_no_mix_is_stored_with_its_mix_absent(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """§6.3: absent `oxygen` means not recorded, not 21 - and divers plan gas off these
        numbers, so nothing is assumed. The cylinder itself is real either way, which is
        why it is now stored with the member missing rather than skipped: dropping it lost
        the pressures and the gas number the document *did* carry.

        The inverse of a test that asserted the skip. `dive_mixture.oxygen` was `NOT NULL`
        when it was written, and the skip was the honest answer while it was.
        """
        _, document = seeded
        parsed = json.loads(document)
        del parsed["dives"][0]["cylinders"][0]["oxygen"]
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["dives"] == (1, 0, 0, 0)
        assert ImportNoteCode.RECORD_SKIPPED not in _codes(plan)
        dive = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        stored = (await async_db.execute(select(DiveMixture).where(DiveMixture.dive_id == dive.id))).scalars().all()
        assert [mixture.oxygen for mixture in stored] == [None]
        assert [mixture.volume for mixture in stored] == [parsed["dives"][0]["cylinders"][0]["volume"]]

    @pytest.mark.asyncio
    async def test_a_cylinder_with_no_volume_is_stored_with_its_size_absent(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """The mix-only cylinder: the shape a UDDF `<tankdata>` with a gas link and no
        `<tankvolume>` converts to, and the one this app could not hold at all."""
        _, document = seeded
        parsed = json.loads(document)
        del parsed["dives"][0]["cylinders"][0]["volume"]
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["dives"] == (1, 0, 0, 0)
        assert ImportNoteCode.RECORD_SKIPPED not in _codes(plan)
        dive = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        stored = (await async_db.execute(select(DiveMixture).where(DiveMixture.dive_id == dive.id))).scalars().one()
        assert stored.volume is None
        assert stored.oxygen == parsed["dives"][0]["cylinders"][0]["oxygen"]

    @pytest.mark.asyncio
    async def test_a_cylinder_size_outside_what_this_app_stores_goes_without_the_cylinder(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """A *recorded* member the app cannot hold is still dropped - what changed is that
        the rest of the cylinder no longer goes with it."""
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["cylinders"][0]["volume"] = -3.0
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert ImportNoteCode.VALUE_DROPPED in _codes(plan)
        dive = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        stored = (await async_db.execute(select(DiveMixture).where(DiveMixture.dive_id == dive.id))).scalars().one()
        assert stored.volume is None
        assert stored.oxygen == parsed["dives"][0]["cylinders"][0]["oxygen"]

    @pytest.mark.asyncio
    async def test_a_mix_adding_past_100_percent_loses_both_fractions_and_keeps_the_cylinder(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """Neither fraction says which of them is wrong, so both go - the same answer the
        pressure pair beside it has always given, now that there is somewhere to put it."""
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["cylinders"][0]["oxygen"] = 60.0
        parsed["dives"][0]["cylinders"][0]["helium"] = 50.0
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert ImportNoteCode.VALUE_DROPPED in _codes(plan)
        dive = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        stored = (await async_db.execute(select(DiveMixture).where(DiveMixture.dive_id == dive.id))).scalars().one()
        assert (stored.oxygen, stored.helium) == (None, None)
        assert stored.volume == parsed["dives"][0]["cylinders"][0]["volume"]

    @pytest.mark.asyncio
    async def test_a_documents_end_pressure_of_zero_is_stored_as_zero(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """§6.3: an out-of-gas ascent is a recorded fact in a diver's own record. Only a
        converted file's 0 is read as the absent-marker it is there."""
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["cylinders"][0]["end_pressure"] = 0.0
        destination = create_user(db)

        await _apply(async_db, destination.id, json.dumps(parsed).encode())

        dive = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        stored = (await async_db.execute(select(DiveMixture).where(DiveMixture.dive_id == dive.id))).scalars().one()
        assert (stored.start_pressure, stored.end_pressure) == (200.0, 0.0)

    @pytest.mark.asyncio
    async def test_a_course_with_no_agency_imports_as_one(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """`agency` is OPTIONAL on a course (spec §6.17), so a document that records none
        describes a real course rather than an unreadable one - and the dive logged on it
        keeps the link that a skip would have taken with it."""
        _, document = seeded
        parsed = json.loads(document)
        del parsed["courses"][0]["agency"]
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["courses"] == (1, 0, 0, 0)
        assert ImportNoteCode.RECORD_SKIPPED not in _codes(plan)
        course = (await async_db.execute(select(Course).where(Course.user_id == destination.id))).scalars().one()
        assert (course.agency, course.agency_other) == (None, None)
        dive = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        assert dive.course_id == course.id

    @pytest.mark.asyncio
    async def test_an_unknown_course_agency_reads_as_absent(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """§5.6 already reads it as absent, and absent is now a state the course can hold -
        so the record survives a vocabulary the writer and this reader do not share."""
        _, document = seeded
        parsed = json.loads(document)
        parsed["courses"][0]["agency"] = "frobnicator"
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["courses"] == (1, 0, 0, 0)
        course = (await async_db.execute(select(Course).where(Course.user_id == destination.id))).scalars().one()
        assert course.agency is None

    @pytest.mark.asyncio
    async def test_a_course_claiming_other_with_nothing_to_name_keeps_the_course(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """A malformed pair is not an absent member, and the claim is reported - but the
        answer is the same, because `agency` is OPTIONAL and an OPTIONAL member costs the
        field rather than the diver's course and every dive's link to it."""
        _, document = seeded
        parsed = json.loads(document)
        parsed["courses"][0]["agency"] = "other"
        parsed["courses"][0].pop("agency_other", None)
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["courses"] == (1, 0, 0, 0)
        assert ImportNoteCode.VALUE_DROPPED in _codes(plan)
        course = (await async_db.execute(select(Course).where(Course.user_id == destination.id))).scalars().one()
        assert (course.agency, course.agency_other) == (None, None)

    @pytest.mark.asyncio
    async def test_a_course_naming_an_agency_the_vocabulary_lacks_keeps_both_halves(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """The pair the format does admit, and the one the writer emits unchanged: `other`
        plus the name it stands for."""
        _, document = seeded
        parsed = json.loads(document)
        parsed["courses"][0]["agency"] = "other"
        parsed["courses"][0]["agency_other"] = "FFESSM"
        destination = create_user(db)

        await _apply(async_db, destination.id, json.dumps(parsed).encode())

        course = (await async_db.execute(select(Course).where(Course.user_id == destination.id))).scalars().one()
        assert (course.agency, course.agency_other) == ("other", "FFESSM")

    @pytest.mark.asyncio
    async def test_a_named_agency_drops_a_stray_agency_other(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """The agency is the load-bearing half, and the app's own pairing rule refuses the
        two together - so the name goes and is reported, rather than the course."""
        _, document = seeded
        parsed = json.loads(document)
        parsed["courses"][0]["agency"] = "padi"
        parsed["courses"][0]["agency_other"] = "FFESSM"
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert ImportNoteCode.VALUE_DROPPED in _codes(plan)
        course = (await async_db.execute(select(Course).where(Course.user_id == destination.id))).scalars().one()
        assert (course.agency, course.agency_other) == ("padi", None)

    @pytest.mark.asyncio
    async def test_a_certification_with_no_agency_is_still_skipped(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """The asymmetry this change creates, pinned from the side that does not move:
        §6.16 keeps a card's `agency` REQUIRED, so a card without one is uninterpretable and
        the column behind it is still `NOT NULL`."""
        _, document = seeded
        parsed = json.loads(document)
        del parsed["certifications"][0]["agency"]
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["certifications"] == (0, 0, 0, 1)
        assert ImportNoteCode.RECORD_SKIPPED in _codes(plan)
        assert (
            await async_db.execute(select(Certification).where(Certification.user_id == destination.id))
        ).scalars().all() == []

    @pytest.mark.asyncio
    async def test_an_unknown_gear_type_reads_as_absent(self, seeded: Any, db: Session, async_db: AsyncSession) -> None:
        _, document = seeded
        parsed = json.loads(document)
        parsed["gear"][0]["type"] = "air_horn"
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["gear"] == (1, 0, 0, 0)
        item = (await async_db.execute(select(GearItem).where(GearItem.user_id == destination.id))).scalars().one()
        assert item.type is None

    @pytest.mark.asyncio
    async def test_a_dangling_reference_is_reported_and_the_dive_imports(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["trip_uuid"] = str(uuid7())
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["dives"] == (1, 0, 0, 0)
        assert ImportNoteCode.REFERENCE_UNRESOLVED in _codes(plan)
        stored = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        assert stored.trip_id is None

    @pytest.mark.asyncio
    async def test_a_null_where_a_collection_belongs_reads_as_empty(self) -> None:
        raw = b'{"format": "divejson", "version": "1.0", "exported_at": "2026-01-01T00:00:00Z", "dives": null}'
        with await load_one(raw) as loaded:
            assert loaded.document.dives == []


class TestDerivedState:
    @pytest.mark.asyncio
    async def test_the_dashboard_totals_and_gear_counts_are_recomputed(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        from src.app.models.user_dive_stats import UserDiveStats

        _, document = seeded
        destination = create_user(db)

        await _apply(async_db, destination.id, document)

        stats = (
            (await async_db.execute(select(UserDiveStats).where(UserDiveStats.user_id == destination.id)))
            .scalars()
            .one()
        )
        assert stats.total_dives == 1
        item = (await async_db.execute(select(GearItem).where(GearItem.user_id == destination.id))).scalars().one()
        assert item.dive_count == 1

    @pytest.mark.asyncio
    async def test_a_schedules_due_dates_come_from_the_imported_records(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        destination = create_user(db)

        await _apply(async_db, destination.id, document)

        schedule = (
            (await async_db.execute(select(GearServiceSchedule).where(GearServiceSchedule.user_id == destination.id)))
            .scalars()
            .one()
        )
        record = (
            (await async_db.execute(select(GearServiceRecord).where(GearServiceRecord.user_id == destination.id)))
            .scalars()
            .one()
        )
        assert schedule.last_service_on == record.serviced_on

    @pytest.mark.asyncio
    async def test_a_vessel_fact_or_a_time_snapshot_this_app_cannot_store_goes_alone(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """An unknown material, a working pressure past the band and a time snapshot past a
        million hours each cost the member, never the record."""
        _, document = seeded
        body = json.loads(document)
        body["gear"][0].update(material="titanium", working_pressure=400.0, volume=12.0)
        body["gear_service_schedules"][0]["dive_time_at_start"] = 3600 * 1_000_000 + 1
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(body).encode())

        item = (await async_db.execute(select(GearItem).where(GearItem.user_id == destination.id))).scalar_one()
        schedule = (
            await async_db.execute(select(GearServiceSchedule).where(GearServiceSchedule.user_id == destination.id))
        ).scalar_one()
        assert (item.material, item.working_pressure, item.volume) == (None, None, 12.0)
        assert schedule.dive_time_at_start == 0
        dropped = " ".join(note.message for note in plan.notes if note.code is ImportNoteCode.VALUE_DROPPED)
        assert all(word in dropped for word in ("titanium", "working pressure", "dive time"))

    @pytest.mark.asyncio
    async def test_the_snapshots_import_as_recorded(self, seeded: Any, db: Session, async_db: AsyncSession) -> None:
        """`dive_count_at_start` and `dive_count_at_service` are historical facts with no
        recomputation procedure (spec §5.7), so recomputing them against the destination's
        live counters is the reset-every-baseline failure the distinction exists to
        prevent."""
        user, document = seeded
        source_record = db.query(GearServiceRecord).filter(GearServiceRecord.user_id == user.id).one()
        destination = create_user(db)

        await _apply(async_db, destination.id, document)

        imported = (
            (await async_db.execute(select(GearServiceRecord).where(GearServiceRecord.user_id == destination.id)))
            .scalars()
            .one()
        )
        assert imported.dive_count_at_service == source_record.dive_count_at_service


class TestTwoRecordsClaimingOneIdentifier:
    """A uuid used twice in one collection is two records, and the second is remapped.

    Not conforming - §5.3 makes every uuid in a document unique and the reference corpus
    carries an invalid fixture for it - which is exactly why it gets a reader's answer. The
    failure it replaces is the one shape of loss this module has no other route to: the
    records are accumulated into a dict keyed on the document's uuid, so without the remap
    the second silently overwrote the first, and the first was never written, never counted
    and never mentioned.
    """

    @pytest.mark.asyncio
    async def test_both_records_arrive_and_the_counts_still_add_up(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        parsed = json.loads(document)
        twin = dict(parsed["dives"][0])
        twin["number"] = 99
        twin["started_at"] = "2027-06-01T09:00:00+00:00"
        parsed["dives"].append(twin)
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        created, linked, restored, skipped = _counts(plan)["dives"]
        assert created + linked + restored + skipped == len(parsed["dives"])
        assert created == 2
        assert ImportNoteCode.RECORD_REMAPPED_REFERENCES_STAY in _codes(plan)
        numbers = sorted(
            (await async_db.execute(select(Dive.dive_number).where(Dive.user_id == destination.id))).scalars()
        )
        assert numbers == sorted([parsed["dives"][0]["number"], 99])

    @pytest.mark.asyncio
    async def test_a_skippable_twin_does_not_take_the_good_record_with_it(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """The worse variant: overwriting discarded a complete dive and reported one skip,
        under the *bad* copy's reason."""
        _, document = seeded
        parsed = json.loads(document)
        twin = dict(parsed["dives"][0])
        del twin["started_at"]
        parsed["dives"].append(twin)
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["dives"] == (1, 0, 0, 1)
        assert len((await async_db.execute(select(Dive.id).where(Dive.user_id == destination.id))).scalars().all()) == 1

    @pytest.mark.asyncio
    async def test_the_duplicate_is_the_only_remap_when_the_account_owns_the_identifiers(
        self, seeded: Any, async_db: AsyncSession
    ) -> None:
        """The duplicate-identifier cause, isolated.

        The test above imports into a *second* account, where every uuid is somebody
        else's, so both remap codes fire and neither is pinned by the other's absence.
        Importing into the owning account takes the link branch for every record the
        document already has here, leaving the twin's remap the only one in the report.
        """
        user, document = seeded
        parsed = json.loads(document)
        twin = dict(parsed["dives"][0])
        twin["number"] = 99
        twin["started_at"] = "2027-06-01T09:00:00+00:00"
        parsed["dives"].append(twin)

        plan = await _apply(async_db, user.id, json.dumps(parsed).encode())

        codes = _codes(plan)
        assert ImportNoteCode.RECORD_REMAPPED_REFERENCES_STAY in codes
        assert ImportNoteCode.RECORD_REMAPPED_REFERENCES_FOLLOW not in codes
        assert _counts(plan)["dives"] == (1, 1, 0, 0)
        stayed = [note for note in plan.notes if note.code is ImportNoteCode.RECORD_REMAPPED_REFERENCES_STAY]
        assert len(stayed) == 1
        assert stayed[0].collection == "dives"
        assert stayed[0].uuid == uuid_pkg.UUID(twin["uuid"])

    @pytest.mark.asyncio
    async def test_a_reference_to_the_duplicated_identifier_reaches_the_first_record(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """What the code's name promises, on a collection something actually points at.

        The dive's `trip_uuid` is the duplicated identifier and nothing rewrites it, so it
        has to land on the trip the document defined first while the twin arrives beside it
        under an identifier no reference reaches. Distinct names on purpose: two trips
        sharing one would be the name-dedupe branch instead, which links rather than remaps.
        """
        _, document = seeded
        parsed = json.loads(document)
        twin = dict(parsed["trips"][0])
        twin["name"] = "The twin under a claimed identifier"
        parsed["trips"].append(twin)
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert ImportNoteCode.RECORD_REMAPPED_REFERENCES_STAY in _codes(plan)
        assert _counts(plan)["trips"] == (2, 0, 0, 0)
        trips = {
            trip.name: trip.id
            for trip in (await async_db.execute(select(Trip).where(Trip.user_id == destination.id))).scalars()
        }
        dive = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        assert dive.trip_id == trips[parsed["trips"][0]["name"]]
        assert dive.trip_id != trips[twin["name"]]

    @pytest.mark.asyncio
    async def test_two_sites_sharing_one_identifier_both_arrive(self, db: Session, async_db: AsyncSession) -> None:
        """Two sites sharing one uuid both arrive, each with its own registry entries - the
        second under a new identifier."""
        shared = str(uuid7())
        document = _site_document(
            {"uuid": shared, "name": "First of the pair", "external_ids": [_entry()]},
            {"uuid": shared, "name": "Second of the pair", "external_ids": [_entry()]},
        )
        destination = create_user(db)

        assert _counts(await _review(async_db, destination.id, document))["sites"] == (2, 0, 0, 0)
        plan = await _apply(async_db, destination.id, document)

        assert ImportNoteCode.RECORD_REMAPPED_REFERENCES_STAY in _codes(plan)
        assert sorted(site.name for site in await _sites_of(async_db, destination.id)) == [
            "First of the pair",
            "Second of the pair",
        ]


class TestAServiceRecordOnAScheduleTheImportDidNotWrite:
    """`recalculate_service_schedule` has to run for every schedule the import *touched*.

    A record landing on a rule the caller already had moves that rule's dates exactly as one
    landing on a rule this import created does - `api/v1/gear_service.py` recalculates on
    every record create, update and delete for that reason. Collecting only the schedules
    the import wrote left a linked one carrying a stale `last_service_on`, stale `next_due_*`
    and stale notify state that would go on suppressing a reminder it had already earned.
    """

    @pytest.mark.asyncio
    async def test_a_linked_schedules_due_dates_follow_the_imported_record(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        user, document = seeded
        source_item = db.query(GearItem).filter(GearItem.user_id == user.id).one()
        source_schedule = db.query(GearServiceSchedule).filter(GearServiceSchedule.user_id == user.id).one()
        source_record = db.query(GearServiceRecord).filter(GearServiceRecord.user_id == user.id).one()
        # The destination already owns the same gear item and the same rule - under its own
        # identifiers, so both link through their user-scoped unique indexes rather than
        # through the document's uuids - and has never had it serviced.
        destination = create_user(db)
        item = GearItem(user_id=destination.id, name=source_item.name, brand=source_item.brand, notes="")
        db.add(item)
        db.commit()
        db.refresh(item)
        existing = GearServiceSchedule(
            user_id=destination.id,
            gear_item_id=item.id,
            kind=source_schedule.kind,
            starts_on=source_schedule.starts_on,
            interval_months=source_schedule.interval_months,
        )
        db.add(existing)
        db.commit()
        db.refresh(existing)
        assert existing.last_service_on is None

        plan = await _apply(async_db, destination.id, document)

        assert _counts(plan)["gear_service_schedules"] == (0, 1, 0, 0)
        assert _counts(plan)["gear_service_records"] == (1, 0, 0, 0)
        refreshed = (
            (await async_db.execute(select(GearServiceSchedule).where(GearServiceSchedule.id == existing.id)))
            .scalars()
            .one()
        )
        assert refreshed.last_service_on == source_record.serviced_on
        assert refreshed.next_due_on is not None


class TestTheDiversIdentityAndSettingsAreNeverApplied:
    @pytest.mark.asyncio
    async def test_the_destination_keeps_its_own_identity_and_settings(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        from src.app.models.user import User

        _, document = seeded
        destination = create_user(db)
        before = (
            destination.name,
            destination.username,
            destination.email,
            dict(destination.unit_preferences),
            list(destination.dive_form_hidden_fields),
        )

        plan = await _apply(async_db, destination.id, document)

        assert ImportNoteCode.DIVER_NOT_APPLIED in _codes(plan)
        after = (await async_db.execute(select(User).where(User.id == destination.id))).scalars().one()
        assert (
            after.name,
            after.username,
            after.email,
            dict(after.unit_preferences),
            list(after.dive_form_hidden_fields),
        ) == before

    @pytest.mark.asyncio
    async def test_the_destination_gains_none_of_the_documents_dive_form_presets(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """The presets ride in the `diver` member's extension, whose settings are read,
        reported and never applied - so a restore does not hand this account somebody else's
        idea of which fields to hide. The note says so in as many words; this is the half
        that checks the rows.
        """
        from src.app.models.dive_form_preset import DiveFormPreset

        _, document = seeded
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, document)

        assert ImportNoteCode.DIVER_NOT_APPLIED in _codes(plan)
        presets = (
            (await async_db.execute(select(DiveFormPreset).where(DiveFormPreset.user_id == destination.id)))
            .scalars()
            .all()
        )
        assert list(presets) == []


FILLED_CHECK_IN: dict[str, Any] = {
    "email": "desk@example.org",
    "phone": "+20 100 123 4567",
    "date_of_birth": date(1988, 4, 12),
    "emergency_contacts": [
        {"name": "Grace Hopper", "phone": "+1 202 555 0143", "relationship": "Partner"},
        {"name": "Alan Turing", "phone": None, "relationship": "Father"},
    ],
    "insurance_policies": [
        {"provider": "DAN Europe", "number": "DE-4471902", "expires_on": date(2027, 6, 30)},
        {"provider": "DiveAssure", "number": "DA-1", "expires_on": date(2028, 1, 31)},
    ],
    "agency_memberships": [
        {"agency": "PADI", "number": "2211AB4471", "website": "https://www.padi.com"},
        {"agency": "Verband Deutscher Sporttaucher", "number": None, "website": None},
    ],
}
EMPTY_CHECK_IN = CheckinDetailsRead().model_dump()


def _fill_check_in(db: Session, user: Any, **members: Any) -> None:
    """The account's check-in details as `PATCH /user/checkin-details` would leave them."""
    db.add(
        CheckinDetails(
            user_id=user.id,
            email=members.get("email"),
            phone=members.get("phone"),
            date_of_birth=members.get("date_of_birth"),
        )
    )
    for position, contact in enumerate(members.get("emergency_contacts", [])):
        db.add(CheckinEmergencyContact(user_id=user.id, position=position, **contact))
    for position, policy in enumerate(members.get("insurance_policies", [])):
        db.add(CheckinInsurancePolicy(user_id=user.id, position=position, **policy))
    for position, membership in enumerate(members.get("agency_memberships", [])):
        db.add(CheckinAgencyMembership(user_id=user.id, position=position, **membership))
    db.commit()


async def _check_in(db: AsyncSession, user_id: int) -> dict[str, Any]:
    return (await read_checkin_details(db, user_id=user_id)).model_dump()


def _diver_document(**diver: Any) -> bytes:
    """A document carrying a diver and nothing else, for the shapes this app's own writer
    cannot produce: a contact nobody is named in, a stranger's insurer, a sign-in address."""
    return json.dumps({"format": "divejson", "version": "1.0", "diver": diver}).encode()


def _details(plan: Any) -> dict[str, Any]:
    return {entry.detail: entry for entry in plan.check_in_details}


def _as_proposed(plan: Any) -> ImportCheckInSubmission:
    """Every member the review offered, kept exactly as proposed."""
    return ImportCheckInSubmission.model_validate(
        {detail: entry.model_dump(mode="json")["proposed"] for detail, entry in _details(plan).items()}
    )


def _dropped(plan: Any) -> list[str]:
    return [note.message for note in plan.notes if note.code is ImportNoteCode.CHECK_IN_DETAIL_DROPPED]


class TestTheCheckInDetails:
    """Offered in the review beside the account's own, and written only as submitted.

    The importer cannot tell a restore from a buddy's file, so nothing here is written on
    the document's say-so: a client that shows no section and sends nothing writes nothing.
    """

    @pytest.mark.asyncio
    async def test_the_review_offers_each_member_the_document_carries(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        source = create_user(db)
        _fill_check_in(db, source, **FILLED_CHECK_IN)
        document = await _export(async_db, source.id)
        destination = create_user(db)

        plan = await _review(async_db, destination.id, document)
        details = _details(plan)

        assert list(details) == [
            "email",
            "phone",
            "date_of_birth",
            "emergency_contacts",
            "insurance_policies",
            "agency_memberships",
        ]
        assert {member: entry.account for member, entry in details.items()} == EMPTY_CHECK_IN
        assert {member: entry.model_dump()["proposed"] for member, entry in details.items()} == FILLED_CHECK_IN
        assert plan.check_in_values == {}

    @pytest.mark.asyncio
    async def test_the_apply_writes_exactly_what_was_submitted(self, db: Session, async_db: AsyncSession) -> None:
        source = create_user(db)
        _fill_check_in(db, source, **FILLED_CHECK_IN)
        document = await _export(async_db, source.id)
        destination = create_user(db)
        submission = ImportCheckInSubmission.model_validate(
            {
                "date_of_birth": "1988-04-12",
                "phone": "+20 100 123 4567",
                "emergency_contacts": [{"name": "Grace Hopper", "phone": "+1 202 555 0199"}],
                "insurance_policies": [],
                "agency_memberships": [{"agency": "PADI", "number": "2211AB4471"}],
            }
        )

        plan = await _apply(async_db, destination.id, document, check_in=submission)

        assert await _check_in(async_db, destination.id) == EMPTY_CHECK_IN | {
            "date_of_birth": date(1988, 4, 12),
            "phone": "+20 100 123 4567",
            "emergency_contacts": [{"name": "Grace Hopper", "phone": "+1 202 555 0199", "relationship": None}],
            "agency_memberships": [{"agency": "PADI", "number": "2211AB4471", "website": None}],
        }
        # The empty policy list replaces an empty one, and changes nothing.
        assert [note.code for note in plan.notes].count(ImportNoteCode.CHECK_IN_DETAIL_WRITTEN) == 4

    @pytest.mark.asyncio
    async def test_nothing_submitted_writes_nothing(self, db: Session, async_db: AsyncSession) -> None:
        """What a client that never showed the section sends - and what keeps a shop's
        contact from being overwritten by a buddy's export."""
        source = create_user(db)
        _fill_check_in(db, source, **FILLED_CHECK_IN)
        document = await _export(async_db, source.id)
        destination = create_user(db)
        _fill_check_in(db, destination, emergency_contacts=[{"name": "Ada's sister"}])

        plan = await _apply(async_db, destination.id, document)

        assert await _check_in(async_db, destination.id) == EMPTY_CHECK_IN | {
            "emergency_contacts": [{"name": "Ada's sister", "phone": None, "relationship": None}]
        }
        assert ImportNoteCode.CHECK_IN_DETAIL_WRITTEN not in _codes(plan)

    @pytest.mark.asyncio
    async def test_a_member_left_out_of_the_submission_keeps_the_account_s(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        source = create_user(db)
        _fill_check_in(db, source, **FILLED_CHECK_IN)
        document = await _export(async_db, source.id)
        destination = create_user(db)
        _fill_check_in(db, destination, insurance_policies=[{"provider": "Aqua Med"}])

        await _apply(async_db, destination.id, document, check_in=ImportCheckInSubmission(phone="+20 100 123 4567"))

        after = await _check_in(async_db, destination.id)
        assert (after["phone"], after["insurance_policies"], after["date_of_birth"]) == (
            "+20 100 123 4567",
            [{"provider": "Aqua Med", "number": None, "expires_on": None}],
            None,
        )

    @pytest.mark.asyncio
    async def test_a_member_the_document_does_not_carry_is_not_written(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """A client sending a list back beside a document that carries none must not be able
        to clear or replace the account's."""
        destination = create_user(db)
        _fill_check_in(db, destination, emergency_contacts=[{"name": "Ada's sister"}])
        submission = ImportCheckInSubmission.model_validate({"emergency_contacts": []})

        plan = await _apply(async_db, destination.id, _diver_document(phone="+20 100 123 4567"), check_in=submission)

        assert (await _check_in(async_db, destination.id))["emergency_contacts"][0]["name"] == "Ada's sister"
        assert list(_details(plan)) == ["phone"]

    @pytest.mark.asyncio
    async def test_the_same_submission_twice_writes_nothing_the_second_time(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        source = create_user(db)
        _fill_check_in(db, source, **FILLED_CHECK_IN)
        document = await _export(async_db, source.id)
        destination = create_user(db)
        submission = _as_proposed(await _review(async_db, destination.id, document))

        await _apply(async_db, destination.id, document, check_in=submission)
        second = await _apply(async_db, destination.id, document, check_in=submission)

        assert await _check_in(async_db, destination.id) == FILLED_CHECK_IN
        assert second.check_in_values == {}
        assert ImportNoteCode.CHECK_IN_DETAIL_WRITTEN not in _codes(second)

    @pytest.mark.asyncio
    async def test_each_document_policy_matching_an_account_policy_is_proposed_as_the_account_s(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """Row by row, in the document's order: a row every member of which equals an
        account row's is that row, number included - which is how this app's own UDDF, with
        no slot for a number, comes back - and an account row stands in once."""
        destination = create_user(db)
        _fill_check_in(db, destination, **FILLED_CHECK_IN)
        dan, assure = FILLED_CHECK_IN["insurance_policies"]
        document = _diver_document(
            insurances=[
                {"provider": "DiveAssure"},
                {"provider": "DAN Europe", "expires_on": "2027-06-30"},
                {"provider": "DAN Europe", "expires_on": "2027-06-30"},
                {"provider": "Aqua Med", "number": "DE-4471902"},
            ]
        )

        policies = _details(await _review(async_db, destination.id, document))["insurance_policies"]

        assert policies.model_dump()["account"] == [dan, assure]
        assert policies.model_dump()["proposed"] == [
            assure,
            dan,
            {"provider": "DAN Europe", "number": None, "expires_on": date(2027, 6, 30)},
            {"provider": "Aqua Med", "number": "DE-4471902", "expires_on": None},
        ]

    @pytest.mark.asyncio
    async def test_anchorless_rows_and_rows_past_the_cap_are_dropped_with_a_note(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """One nobody is named in is no contact at all, and does not take a place from a
        real one."""
        destination = create_user(db)
        names = [f"Contact {index}" for index in range(MAX_EMERGENCY_CONTACTS + 1)]
        document = _diver_document(
            emergency_contacts=[{"phone": "+1 202 555 0100"}, *({"name": name} for name in names)],
            insurances=[{"provider": " ", "number": "DE-4471902"}],
        )

        plan = await _review(async_db, destination.id, document)

        assert list(_details(plan)) == ["emergency_contacts"]
        assert [row.name for row in _details(plan)["emergency_contacts"].proposed] == names[:-1]
        assert len(_dropped(plan)) == 3
        assert any(names[-1] in message for message in _dropped(plan))

    @pytest.mark.asyncio
    async def test_the_sign_in_address_in_any_case_is_dropped_with_a_note(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """What every export made before the check-in email existed carries as the diver's
        `email`. Applied by default, it would put the sign-in address on the sheet."""
        destination = create_user(db)

        plan = await _review(async_db, destination.id, _diver_document(email=destination.email.upper()))

        assert "email" not in _details(plan)
        assert any("signs in with" in message for message in _dropped(plan))

    @pytest.mark.asyncio
    async def test_the_sign_in_address_already_the_check_in_email_is_proposed_as_the_account_s(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        destination = create_user(db)
        _fill_check_in(db, destination, email=destination.email)

        plan = await _review(async_db, destination.id, _diver_document(email=destination.email.upper()))

        email = _details(plan)["email"]
        assert (email.account, email.proposed) == (destination.email, destination.email)
        assert _dropped(plan) == []

    @pytest.mark.asyncio
    async def test_an_address_this_app_cannot_store_is_dropped_and_the_apply_goes_ahead(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        destination = create_user(db)
        document = _diver_document(email="not an address", phone="+20 100 123 4567")
        submission = ImportCheckInSubmission(phone="+20 100 123 4567")

        plan = await _apply(async_db, destination.id, document, check_in=submission)

        assert list(_details(plan)) == ["phone"]
        assert any("not one this app can store" in message for message in _dropped(plan))
        assert (await _check_in(async_db, destination.id))["phone"] == "+20 100 123 4567"

    @pytest.mark.asyncio
    async def test_an_address_is_proposed_as_the_route_would_store_it(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        destination = create_user(db)

        plan = await _review(async_db, destination.id, _diver_document(email=" Desk@EXAMPLE.org "))

        assert _details(plan)["email"].proposed == "Desk@example.org"

    @pytest.mark.asyncio
    async def test_an_applied_policy_list_keeps_a_reminder_already_sent(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """The apply writes through the route's own service, so a policy whose provider and
        expiry are unchanged keeps its (stage, date) - a corrected number among them."""
        destination = create_user(db)
        _fill_check_in(db, destination, **FILLED_CHECK_IN)
        db.execute(
            update(CheckinInsurancePolicy)
            .where(CheckinInsurancePolicy.user_id == destination.id)
            .values(notified_stage="expiring_soon", notified_for=CheckinInsurancePolicy.expires_on)
        )
        db.commit()
        dan, assure = FILLED_CHECK_IN["insurance_policies"]
        corrected = dan | {"number": "DE-4471903", "expires_on": "2027-06-30"}
        document = _diver_document(insurances=[corrected])

        await _apply(
            async_db,
            destination.id,
            document,
            check_in=ImportCheckInSubmission.model_validate({"insurance_policies": [corrected]}),
        )

        marks = (
            await async_db.execute(
                select(CheckinInsurancePolicy.number, CheckinInsurancePolicy.notified_stage).where(
                    CheckinInsurancePolicy.user_id == destination.id
                )
            )
        ).all()
        assert [tuple(row) for row in marks] == [("DE-4471903", "expiring_soon")]

    @pytest.mark.asyncio
    async def test_the_app_s_own_uddf_back_in_changes_nothing(self, db: Session, async_db: AsyncSession) -> None:
        """The email, the date of birth, the phone and the policies are offered - each
        policy as the account's own, number and all - and no contact at all, UDDF having no
        slot for one."""
        owner = create_user(db)
        _fill_check_in(db, owner, **FILLED_CHECK_IN)
        bundle = await load_export_bundle(async_db, user_id=owner.id)
        uddf = b"".join([chunk async for chunk in write_uddf(async_db, bundle, exported_at=datetime.now(UTC))])

        review = await _review(async_db, owner.id, uddf, "logbook.uddf")
        plan = await _apply(async_db, owner.id, uddf, "logbook.uddf", check_in=_as_proposed(review))

        assert list(_details(review)) == ["email", "phone", "date_of_birth", "insurance_policies"]
        assert [policy.number for policy in _details(review)["insurance_policies"].proposed] == ["DE-4471902", "DA-1"]
        assert await _check_in(async_db, owner.id) == FILLED_CHECK_IN
        assert ImportNoteCode.CHECK_IN_DETAIL_WRITTEN not in _codes(plan)


# A portrait-orientation phone photo, 480x640 upright, and a crop of it that is not the centred
# one - so a test can tell the carried crop from the fallback.
SOURCE_PORTRAIT = phone_jpeg(size=(640, 480), orientation=6)
SOURCE_CROP = PictureCrop(x=50, y=100, width=350, height=450)
# Another picture altogether, framed by its own centred crop.
OTHER_PORTRAIT = phone_jpeg(size=(320, 240), orientation=None)
OTHER_CROP = PictureCrop(x=67, y=0, width=186, height=240)


async def _give_portrait(db: AsyncSession, user_id: int, data: bytes, crop: PictureCrop) -> None:
    upload = UploadFile(file=io.BytesIO(data), filename="IMG_4471.JPG", size=len(data))
    await store_picture(db, user_id=user_id, frame=PORTRAIT_FRAME, upload=upload, crop=crop)


async def _portrait_row(db: AsyncSession, user_id: int) -> Any:
    return (
        await db.execute(
            select(
                UserPicture.uuid,
                UserPicture.rendition_storage_key,
                UserPicture.rendition_sha256,
                UserPicture.original_storage_key,
                UserPicture.original_sha256,
                UserPicture.original_filename,
                UserPicture.crop_x,
                UserPicture.crop_y,
                UserPicture.crop_width,
                UserPicture.crop_height,
            ).where(UserPicture.user_id == user_id, UserPicture.kind == PictureKind.PORTRAIT.value)
        )
    ).one_or_none()


def _crop_of(row: Any) -> PictureCrop:
    return PictureCrop(x=row.crop_x, y=row.crop_y, width=row.crop_width, height=row.crop_height)


async def _archive(db: AsyncSession, user_id: int) -> bytes:
    """The account's whole-export archive, as `GET /export/archive` builds it."""
    bundle = await load_export_bundle(db, user_id=user_id)
    buffer = await write_archive(db, bundle, exported_at=datetime.now(UTC))
    try:
        return buffer.read()
    finally:
        buffer.close()


def _foreign_archive(member: bytes | None, *, sha256: str | None = None, extensions: Any = None) -> bytes:
    """An archive another producer wrote: a diver whose portrait is `member`."""
    stored: dict[str, Any] = {
        "uuid": str(uuid7()),
        "original_filename": "face.jpg",
        "content_type": "image/jpeg",
        "byte_size": len(member or b""),
        "sha256": sha256 or hashlib.sha256(member or b"").hexdigest(),
        "archive_path": "face.jpg",
    }
    if extensions is not None:
        stored["extensions"] = extensions
    document = json.dumps({"format": "divejson", "version": "1.0", "diver": {"portrait_file": stored}}).encode()
    return _zip_of(document, {} if member is None else {"face.jpg": member})


def _take(offered: str | None) -> ImportPortraitChoice:
    return ImportPortraitChoice(choice="take", account_sha256=offered)


class TestThePortrait:
    """The archive's portrait, offered beside the account's and written only as chosen.

    Never counted among the files, which are the logbook's; the avatar is never imported.
    """

    @pytest.fixture(autouse=True)
    def volume(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        monkeypatch.setattr(blob_store.settings, "FILE_STORAGE_DIR", str(tmp_path))
        return tmp_path

    @pytest.mark.asyncio
    async def test_the_review_offers_the_archive_s_beside_the_account_s(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        source, destination = create_user(db), create_user(db)
        await _give_portrait(async_db, source.id, SOURCE_PORTRAIT, SOURCE_CROP)
        await _give_portrait(async_db, destination.id, OTHER_PORTRAIT, OTHER_CROP)
        archive = await _archive(async_db, source.id)

        plan = await _review(async_db, destination.id, archive, "logbook.zip")
        offer = await plan.portrait_offer()

        assert offer is not None
        assert offer.account_sha256 == (await _portrait_row(async_db, destination.id)).rendition_sha256
        prefix = "data:image/webp;base64,"
        with Image.open(io.BytesIO(base64.b64decode(offer.proposed.removeprefix(prefix)))) as image:
            assert image.size == (280, 360), "drawn at the carried 7:9 crop, reduced to travel inline"
        assert plan.files_referenced == 0

    @pytest.mark.asyncio
    async def test_taking_it_stores_the_archive_s_original_under_its_crop(
        self, db: Session, async_db: AsyncSession, volume: Path
    ) -> None:
        source, destination = create_user(db), create_user(db)
        await _give_portrait(async_db, source.id, SOURCE_PORTRAIT, SOURCE_CROP)
        await _give_portrait(async_db, destination.id, OTHER_PORTRAIT, OTHER_CROP)
        archive = await _archive(async_db, source.id)
        offer = await (await _review(async_db, destination.id, archive, "logbook.zip")).portrait_offer()
        assert offer is not None
        before = await _portrait_row(async_db, destination.id)

        plan = await _apply(async_db, destination.id, archive, "logbook.zip", portrait=_take(offer.account_sha256))

        after = await _portrait_row(async_db, destination.id)
        assert after.original_sha256 == (await _portrait_row(async_db, source.id)).original_sha256
        assert _crop_of(after) == SOURCE_CROP
        assert after.original_filename == "IMG_4471.JPG"
        assert after.uuid != before.uuid
        assert not (volume / before.original_storage_key).exists()
        assert not (volume / before.rendition_storage_key).exists()
        assert ImportNoteCode.CHECK_IN_DETAIL_WRITTEN in _codes(plan)
        assert plan.files_referenced == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "extensions",
        [
            None,
            {"opendiving": {"crop": {"x": 0, "y": 0, "width": 700, "height": 900}}},
            {"opendiving": {"crop": "centre"}},
            {"opendiving": "not an entry"},
        ],
        ids=["no crop", "a crop outside the image", "no rectangle", "no entry"],
    )
    async def test_an_original_without_a_crop_that_fits_gets_the_centred_one(
        self, db: Session, async_db: AsyncSession, extensions: Any
    ) -> None:
        destination = create_user(db)

        await _apply(
            async_db,
            destination.id,
            _foreign_archive(OTHER_PORTRAIT, extensions=extensions),
            "logbook.zip",
            portrait=_take(None),
        )

        row = await _portrait_row(async_db, destination.id)
        assert _crop_of(row) == OTHER_CROP
        assert row.original_filename == "face.jpg"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("choice", ["keep", None])
    async def test_keeping_it_or_sending_no_choice_leaves_the_account_s(
        self, db: Session, async_db: AsyncSession, choice: str | None
    ) -> None:
        """No choice is what the web build before the portrait's row sends - beside the facts
        it does send, which are written."""
        source, destination = create_user(db), create_user(db)
        _fill_check_in(db, source, phone="+20 100 123 4567")
        await _give_portrait(async_db, source.id, SOURCE_PORTRAIT, SOURCE_CROP)
        await _give_portrait(async_db, destination.id, OTHER_PORTRAIT, OTHER_CROP)
        archive = await _archive(async_db, source.id)
        before = await _portrait_row(async_db, destination.id)

        await _apply(
            async_db,
            destination.id,
            archive,
            "logbook.zip",
            check_in=ImportCheckInSubmission(phone="+20 100 123 4567"),
            portrait=None if choice is None else ImportPortraitChoice(choice="keep", account_sha256=None),
        )

        assert await _portrait_row(async_db, destination.id) == before
        assert (await _check_in(async_db, destination.id))["phone"] == "+20 100 123 4567"

    @pytest.mark.asyncio
    async def test_a_portrait_changed_since_the_review_is_kept_with_a_note(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        source, destination = create_user(db), create_user(db)
        await _give_portrait(async_db, source.id, SOURCE_PORTRAIT, SOURCE_CROP)
        archive = await _archive(async_db, source.id)
        offer = await (await _review(async_db, destination.id, archive, "logbook.zip")).portrait_offer()
        assert offer is not None and offer.account_sha256 is None
        await _give_portrait(async_db, destination.id, OTHER_PORTRAIT, OTHER_CROP)
        before = await _portrait_row(async_db, destination.id)

        plan = await _apply(async_db, destination.id, archive, "logbook.zip", portrait=_take(offer.account_sha256))

        assert await _portrait_row(async_db, destination.id) == before
        assert ImportNoteCode.PORTRAIT_KEPT in _codes(plan)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("had_one", [False, True], ids=["an empty slot filled", "a portrait replaced"])
    async def test_one_changed_between_the_plan_and_the_write_is_kept_too(
        self, db: Session, async_db: AsyncSession, had_one: bool
    ) -> None:
        """The statement names the portrait the plan read, so a change that lands in between
        matches nothing, and the files put for the archive's go after the commit."""
        source, destination = create_user(db), create_user(db)
        await _give_portrait(async_db, source.id, SOURCE_PORTRAIT, SOURCE_CROP)
        if had_one:
            await _give_portrait(
                async_db,
                destination.id,
                phone_jpeg(size=(160, 120), orientation=None),
                PictureCrop(x=33, y=0, width=93, height=120),
            )
        archive = await _archive(async_db, source.id)
        seen = await _portrait_row(async_db, destination.id)

        with await load_one(archive, "logbook.zip") as loaded:
            plan = await plan_import(
                async_db,
                user_id=destination.id,
                loaded=loaded,
                resolution_ran=True,
                portrait=_take(None if seen is None else seen.rendition_sha256),
            )
            await _give_portrait(async_db, destination.id, OTHER_PORTRAIT, OTHER_CROP)
            changed = await _portrait_row(async_db, destination.id)
            keys_before = set(blob_store.iter_keys())
            await write_import(async_db, user_id=destination.id, loaded=loaded, plan=plan)
            await async_db.commit()

        assert plan.portrait is not None and plan.portrait.take
        assert await _portrait_row(async_db, destination.id) == changed
        assert ImportNoteCode.PORTRAIT_KEPT in _codes(plan)
        assert set(blob_store.iter_keys()) == keys_before

    @pytest.mark.asyncio
    async def test_a_bare_document_notes_it_and_offers_nothing(self, db: Session, async_db: AsyncSession) -> None:
        source, destination = create_user(db), create_user(db)
        await _give_portrait(async_db, source.id, SOURCE_PORTRAIT, SOURCE_CROP)
        document = await _export(async_db, source.id)

        review = await _review(async_db, destination.id, document)
        plan = await _apply(async_db, destination.id, document, portrait=_take(None))

        assert review.portrait is None
        assert ImportNoteCode.FILE_NOT_CONTAINED in _codes(review)
        assert (review.files_referenced, review.files_not_contained) == (0, 0)
        assert ImportNoteCode.FILE_NOT_CONTAINED in _codes(plan)
        assert await _portrait_row(async_db, destination.id) is None

    @pytest.mark.asyncio
    async def test_this_app_s_own_archive_back_in_changes_nothing(self, db: Session, async_db: AsyncSession) -> None:
        """The original's digest survives the strip, so the archive's is the account's own and
        is not offered; applied twice, the portrait keeps its uuid and its files - and so the
        next export's `portrait_file`."""
        owner = create_user(db)
        await _give_portrait(async_db, owner.id, SOURCE_PORTRAIT, SOURCE_CROP)
        archive = await _archive(async_db, owner.id)
        before = await _portrait_row(async_db, owner.id)

        review = await _review(async_db, owner.id, archive, "logbook.zip")
        first = await _apply(async_db, owner.id, archive, "logbook.zip", portrait=_take(before.rendition_sha256))
        second = await _apply(async_db, owner.id, archive, "logbook.zip", portrait=_take(before.rendition_sha256))

        assert review.portrait is None
        assert await _portrait_row(async_db, owner.id) == before
        for plan in (first, second):
            assert _codes(plan).isdisjoint({ImportNoteCode.CHECK_IN_DETAIL_WRITTEN, ImportNoteCode.PORTRAIT_KEPT})

    @pytest.mark.asyncio
    async def test_its_own_original_under_another_crop_is_a_re_crop(
        self, db: Session, async_db: AsyncSession, volume: Path
    ) -> None:
        owner = create_user(db)
        await _give_portrait(async_db, owner.id, SOURCE_PORTRAIT, SOURCE_CROP)
        archive = await _archive(async_db, owner.id)
        await recrop_picture(
            async_db, user_id=owner.id, frame=PORTRAIT_FRAME, crop=PictureCrop(x=0, y=0, width=420, height=540)
        )
        before = await _portrait_row(async_db, owner.id)
        offer = await (await _review(async_db, owner.id, archive, "logbook.zip")).portrait_offer()
        assert offer is not None

        await _apply(async_db, owner.id, archive, "logbook.zip", portrait=_take(offer.account_sha256))

        after = await _portrait_row(async_db, owner.id)
        assert (after.uuid, after.original_storage_key, after.original_sha256) == (
            before.uuid,
            before.original_storage_key,
            before.original_sha256,
        )
        assert _crop_of(after) == SOURCE_CROP
        assert after.rendition_storage_key != before.rendition_storage_key
        assert not (volume / before.rendition_storage_key).exists()
        assert (volume / after.original_storage_key).exists()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("member", "sha256"),
        [(gif(), None), (OTHER_PORTRAIT, "0" * 64), (None, "0" * 64)],
        ids=["not a JPEG or PNG", "not the bytes the digest names", "missing from the archive"],
    )
    async def test_a_portrait_that_cannot_be_stored_is_noted_and_never_offered(
        self, db: Session, async_db: AsyncSession, member: bytes | None, sha256: str | None
    ) -> None:
        """Noted at the review, where the pipeline first runs, and the apply agrees."""
        destination = create_user(db)
        archive = _foreign_archive(member, sha256=sha256)

        review = await _review(async_db, destination.id, archive, "logbook.zip")
        plan = await _apply(async_db, destination.id, archive, "logbook.zip", portrait=_take(None))

        for report in (review, plan):
            assert report.portrait is None
            assert ImportNoteCode.FILE_SKIPPED in _codes(report)
            assert (report.files_referenced, report.files_skipped) == (0, 0)
        assert await _portrait_row(async_db, destination.id) is None


class TestTheBoundsCensus:
    """A guard, not a test of behaviour: a new single-column bound on a table an import
    writes values into must not be able to land without an import-side counterpart.

    The same shape as
    `test_every_single_column_bound_a_file_can_reach_has_a_parse_side_guard`, and for the
    same reason - a value the database refuses must not take the write it rode in on with
    it. Pair rules are excluded by name: there is no "the bad value" in a pair, so the
    planner handles those on their own terms.
    """

    PAIR_RULES = frozenset(
        {
            "ck_dive_avg_depth_within_max",
            # `_plan_site` drops both ends of an inverted depth range.
            "ck_dive_site_depth_range",
            # An import never writes a Commons row, and a private row carries no provenance.
            "ck_dive_site_owner_provenance",
            "ck_dive_entry_position_pair",
            "ck_dive_exit_position_pair",
            "ck_dive_mixture_oxygen_helium_sum",
            "ck_dive_mixture_pressure_order",
            # `shape_deco_model` drops both halves of an inverted gradient-factor pair.
            "ck_dive_recording_deco_gf_low_within_high",
            # `split_dive_start_time` never pairs the date-only flag with an offset.
            "ck_dive_start_date_only_has_no_offset",
            # `_plan_sightings` drops a band written beside a count.
            "ck_dive_species_count_or_abundance",
            # `_plan_schedule` skips a schedule its bounds leave with no interval.
            "ck_gear_service_schedule_has_an_interval",
        }
    )
    # There used to be a third exclusion here, for the three `dive_mixture` bounds whose
    # columns the record could not exist without - the planner skipped the whole cylinder
    # rather than dropping a value, so no `_MIXTURE_BOUNDS` entry could cover them. Those
    # columns are nullable now and each has its own bound, so the exclusion is gone and the
    # census covers them like everything else.
    #
    # Single-column bounds guarded by `_Planner._position` rather than by `DIVE_BOUNDS`,
    # because a coordinate arrives as a Position object and goes as a pair: dropping half of
    # one would leave a dive pinned to the equator, which `ck_dive_*_position_pair` refuses
    # anyway. Named here rather than silently passing, so a fifth coordinate column would
    # still have to be accounted for.
    POSITION_RULES = frozenset(
        {
            "ck_dive_entry_latitude_range",
            "ck_dive_entry_longitude_range",
            "ck_dive_exit_latitude_range",
            "ck_dive_exit_longitude_range",
        }
    )

    def test_every_bound_the_document_can_reach_has_a_guard(self) -> None:
        guarded = {
            bound.field
            for bounds in (
                DIVE_BOUNDS,
                _MIXTURE_BOUNDS,
                READOUT_BOUNDS,
                _SIGHTING_BOUNDS,
                _SITE_BOUNDS,
                _GEAR_BOUNDS,
                _SCHEDULE_BOUNDS,
            )
            for bound in bounds
        }
        # Column names, mapped onto the wire names the planner reads them under.
        wire = {"surface_pressure_bar": "surface_pressure", "po2_limit": "ppo2_limit"}
        unguarded = []
        # `tuple[Any, ...]` because `Model.__table__` is typed `FromClause` on a precisely
        # typed class, and only `Table` carries `.constraints`.
        models: tuple[Any, ...] = (
            Dive,
            DiveMixture,
            DiveRecording,
            DiveSpecies,
            DiveSite,
            GearItem,
            GearServiceSchedule,
        )
        for model in models:
            table = model.__table__
            for constraint in table.constraints:
                name = getattr(constraint, "name", None)
                excluded = self.PAIR_RULES | self.POSITION_RULES
                if not name or not name.startswith("ck_") or name in excluded:
                    continue
                sqltext = str(getattr(constraint, "sqltext", ""))
                columns = [column.name for column in table.columns if column.name in sqltext]
                if not any(wire.get(column, column) in guarded for column in columns):
                    unguarded.append(name)
        assert not unguarded, (
            "these `CheckConstraint`s have no import-side guard, so a document carrying one of their values "
            f"would fail the whole import instead of losing the value: {sorted(unguarded)}"
        )


class TestAnArchiveThatWillNotInflate:
    """`zipfile` raises three different exceptions for a member it cannot decompress, and
    none of them is a subclass of anything the route translates.

    The commonest by far is the first: a diver zips their export with a password and hands
    it over. Unhandled, that is a 500 from an endpoint whose whole contract is a 415/422/413
    taxonomy - and on the apply path it aborts a half-written import over one bad member.
    """

    @staticmethod
    def _encrypt_flags(archive: bytes) -> bytes:
        """Set the general-purpose "encrypted" bit in both headers of the first member.

        `writestr` overwrites `ZipInfo.flag_bits`, and `zipfile` cannot *write* an encrypted
        member at all, so the flag is patched into the bytes: offset 6 of the local file
        header and offset 8 of the central directory entry. What comes back is a real
        archive that `zipfile` refuses to extract, which is the shape under test.
        """
        raw = bytearray(archive)
        raw[raw.index(b"PK\x03\x04") + 6] |= 0x01
        raw[raw.index(b"PK\x01\x02") + 8] |= 0x01
        return bytes(raw)

    @staticmethod
    def _break_crc(archive: bytes, marker: bytes) -> bytes:
        raw = bytearray(archive)
        raw[raw.index(marker)] ^= 0xFF
        return bytes(raw)

    @pytest.mark.asyncio
    async def test_a_password_protected_archive_is_malformed_not_a_500(self, seeded: Any) -> None:
        _, document = seeded
        archive = self._encrypt_flags(_zip_of(document, {}))

        with pytest.raises(MalformedImportError) as caught:
            await load_one(archive, "logbook.zip")

        assert "password-protected" in str(caught.value)

    @pytest.mark.asyncio
    async def test_a_corrupt_logbook_member_is_malformed_not_a_500(self, seeded: Any) -> None:
        _, document = seeded
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
            archive.writestr(DIVEJSON_NAME, document)

        with pytest.raises(MalformedImportError):
            await load_one(self._break_crc(buffer.getvalue(), b'{"format"'), "logbook.zip")

    @pytest.mark.asyncio
    async def test_a_corrupt_blob_member_skips_the_file_and_keeps_the_dive(
        self, db: Session, async_db: AsyncSession, tmp_path: Any, monkeypatch: Any
    ) -> None:
        from src.app.services import blob_store

        monkeypatch.setattr(blob_store, "storage_root", lambda: tmp_path)
        user = _seed_logbook(db)
        dive = db.query(Dive).filter(Dive.user_id == user.id).one()
        payload = b"AAAABBBBCCCCDDDD"
        digest = hashlib.sha256(payload).hexdigest()
        key = blob_store.new_key("dive-files", sha256=digest)
        stored_byte_size = await blob_store.put(key, payload)
        db.add(
            DiveFile(
                user_id=user.id,
                recording_id=create_dive_recording(db, user, dive).id,
                dive_id=dive.id,
                sha256=digest,
                content_type="application/json",
                byte_size=len(payload),
                stored_byte_size=stored_byte_size,
                original_filename="dive.json",
                parser_key="suunto_json",
                storage_key=key,
            )
        )
        db.commit()
        document = await _export(async_db, user.id, archive_paths=True)
        member = parse_document(document)["dives"][0]["recordings"][0]["source_files"][0]["archive_path"]
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
            archive.writestr(DIVEJSON_NAME, document)
            archive.writestr(member, payload)
        destination = create_user(db)

        plan = await _apply(
            async_db, destination.id, self._break_crc(buffer.getvalue(), payload), filename="logbook.zip"
        )

        assert _counts(plan)["dives"] == (1, 0, 0, 0)
        assert plan.files_restored == 0
        assert plan.files_skipped == 1
        assert (
            not (await async_db.execute(select(DiveFile.id).where(DiveFile.user_id == destination.id))).scalars().all()
        )


class TestNumbersWiderThanTheColumn:
    """The format puts no ceiling on any of its integer members - a dive's `number` is a bare
    `{"type": "integer"}` in the published schema - and `Integer` here is 32 bits.

    So a **conforming** document can carry a number this app's columns cannot, and a
    converter with a unit bug is exactly how one arrives. Unbounded, that is SQLSTATE 22003
    raised from inside the apply transaction: the whole logbook refused over one number,
    which is the failure every other bound in the planner exists to prevent.
    """

    HUGE = 2**31

    @pytest.mark.asyncio
    async def test_an_unstorable_number_leaves_the_dive_unnumbered(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """Numbered afterwards as the dive form would number it, as any dive with no number is."""
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["number"] = self.HUGE
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["dives"] == (1, 0, 0, 0)
        assert ImportNoteCode.VALUE_DROPPED in _codes(plan)
        assert [str(dive) for dive in plan.unnumbered_dives] == [parsed["dives"][0]["uuid"]]

    @pytest.mark.asyncio
    async def test_an_unstorable_submerged_time_skips_the_dive_rather_than_the_logbook(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["submerged_time"] = self.HUGE
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["dives"] == (0, 0, 0, 1)
        # And everything else in the document still arrived.
        assert _counts(plan)["sites"] == (2, 0, 0, 0)

    @pytest.mark.asyncio
    async def test_an_unstorable_profile_reading_drops_the_channel(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["recordings"] = [
            {"profile": {"duration": 30, "depth": {"times": [0, 10, 20], "values": [100, self.HUGE, 300]}}}
        ]
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["dives"] == (1, 0, 0, 0)
        imported = (await async_db.execute(select(Dive).where(Dive.user_id == destination.id))).scalars().one()
        assert (
            not (await async_db.execute(select(DiveProfile.id).where(DiveProfile.dive_id == imported.id)))
            .scalars()
            .all()
        )

    @pytest.mark.asyncio
    async def test_an_unstorable_snapshot_count_drops_to_zero(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        _, document = seeded
        parsed = json.loads(document)
        parsed["gear_service_records"][0]["dive_count_at_service"] = self.HUGE
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["gear_service_records"] == (1, 0, 0, 0)
        record = (
            (await async_db.execute(select(GearServiceRecord).where(GearServiceRecord.user_id == destination.id)))
            .scalars()
            .one()
        )
        assert record.dive_count_at_service == 0


class TestNumbersThatOnlyOverflowOnceAddedUp:
    """The half a per-column bound cannot reach: a *derived* column that sums the values.

    Both of these write inside the apply transaction, from code that knows nothing about
    import - so the failure is not "a value was refused" but "the whole logbook was", over
    arithmetic in a tile nobody was looking at. Each is closed at its inputs.
    """

    MAX_SUBMERGED_TIME = 366 * 24 * 60 * 60
    MAX_COUNT = 1_000_000

    @pytest.mark.asyncio
    async def test_two_year_long_dives_sum_without_refusing_the_import(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """`user_dive_stats.total_submerged_time` is `SUM(dive.submerged_time)` over the whole account, so
        two dives each inside `dive.submerged_time`'s own bound overflowed a 32-bit column."""
        from src.app.models.user_dive_stats import UserDiveStats

        _, document = seeded
        parsed = json.loads(document)
        first = parsed["dives"][0]
        first["submerged_time"] = self.MAX_SUBMERGED_TIME
        second = dict(first)
        second["uuid"] = str(uuid7())
        second["started_at"] = "2027-06-01T09:00:00+00:00"
        parsed["dives"].append(second)
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["dives"] == (2, 0, 0, 0)
        stats = (
            (await async_db.execute(select(UserDiveStats).where(UserDiveStats.user_id == destination.id)))
            .scalars()
            .one()
        )
        assert stats.total_submerged_time == 2 * self.MAX_SUBMERGED_TIME

    @pytest.mark.asyncio
    async def test_a_dive_longer_than_a_year_is_skipped(self, seeded: Any, db: Session, async_db: AsyncSession) -> None:
        _, document = seeded
        parsed = json.loads(document)
        parsed["dives"][0]["submerged_time"] = self.MAX_SUBMERGED_TIME + 1
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["dives"] == (0, 0, 0, 1)

    @pytest.mark.asyncio
    async def test_a_schedule_at_the_count_ceiling_still_computes_its_next_due(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """`recalculate_service_schedule` writes `dive_count_at_start + interval_dives` into
        a column no wider than either of them."""
        _, document = seeded
        parsed = json.loads(document)
        schedule = parsed["gear_service_schedules"][0]
        schedule["dive_count_at_start"] = self.MAX_COUNT
        schedule["interval_dives"] = self.MAX_COUNT
        schedule.pop("interval_months", None)
        # The service record's own snapshot would otherwise become the baseline instead.
        parsed["gear_service_records"] = []
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert _counts(plan)["gear_service_schedules"] == (1, 0, 0, 0)
        stored = (
            (await async_db.execute(select(GearServiceSchedule).where(GearServiceSchedule.user_id == destination.id)))
            .scalars()
            .one()
        )
        assert stored.next_due_at_dive_count == 2 * self.MAX_COUNT


class TestTheIntegerColumnCensus:
    """The second guard, and the one a `CheckConstraint` sweep cannot be:  an `Integer`
    column's real bound is its *width*, which no rule is written on.

    So every `Integer` column an import writes is accounted for here by name - guarded in
    the planner, or excluded with the reason it needs no guard. A new one lands in neither
    bucket and this fails, which is the only thing that would notice.
    """

    # (table, column) -> why it cannot carry an unstorable number.
    ACCOUNTED: dict[tuple[str, str], str] = {
        ("dive", "dive_number"): "bounded in `DIVE_BOUNDS`",
        ("dive", "submerged_time"): "bounded in `DIVE_BOUNDS`",
        ("dive", "visibility"): "bounded in `DIVE_BOUNDS`",
        ("dive", "altitude"): "bounded in `DIVE_BOUNDS`, to the model's own -450..6500",
        ("dive", "rating"): "bounded in `DIVE_BOUNDS`, to the model's own 1..5",
        ("dive", "id"): "the sequence's, never the document's",
        ("dive", "user_id"): "the caller's",
        ("dive", "trip_id"): "resolved from a row this import wrote",
        ("dive", "course_id"): "resolved from a row this import wrote",
        ("dive", "contact_id"): "resolved from a row this import wrote",
        ("dive", "utc_offset_minutes"): "derived from a parsed UTC offset, which Python bounds at a day",
        ("dive_mixture", "id"): "the sequence's",
        ("dive_mixture", "dive_id"): "resolved from a row this import wrote",
        ("dive_mixture", "gas_number"): "bounded in `_MIXTURE_BOUNDS`",
        ("dive_mixture", "gear_item_id"): "resolved from a row this import wrote, or one the caller already had",
        ("dive_profile", "id"): "the sequence's",
        ("dive_profile", "recording_id"): "resolved from a row this import wrote",
        ("dive_profile", "dive_id"): "resolved from a row this import wrote",
        ("dive_profile", "extractor_version"): "this build's own constant",
        ("dive_profile", "duration"): "bounded in `_plan_profile`, against the samples and the declared span",
        ("dive_profile", "depth_sample_count"): "a length, capped by `MAX_POINTS_PER_CHANNEL`",
        ("dive_profile", "event_count"): "a count, capped by `MAX_EVENTS`",
        ("dive_profile", "max_depth_cm"): "an extreme of a channel `shape_series` bounds",
        ("dive_profile", "max_ceiling_cm"): "an extreme of a channel `shape_series` bounds",
        ("dive_profile", "min_temperature_c100"): "an extreme of a channel `shape_series` bounds",
        ("dive_profile", "max_temperature_c100"): "an extreme of a channel `shape_series` bounds",
        ("dive_profile", "min_pressure_bar10"): "an extreme of a channel `shape_series` bounds",
        ("dive_profile", "max_pressure_bar10"): "an extreme of a channel `shape_series` bounds",
        ("dive_profile", "min_ndl_s"): "an extreme of a channel `shape_series` bounds",
        ("dive_profile", "max_tts_s"): "an extreme of a channel `shape_series` bounds",
        ("dive_profile", "max_ppo2_bar100"): "an extreme of a channel `shape_series` bounds",
        ("dive_profile", "max_cns_pct10"): "an extreme of a channel `shape_series` bounds",
        ("dive_profile", "max_gradient_factor_pct"): "an extreme of a channel `shape_series` bounds",
        ("dive_profile", "max_surface_gradient_factor_pct"): "an extreme of a channel `shape_series` bounds",
        ("dive_profile", "max_heart_rate_bpm"): "an extreme of a channel `shape_series` bounds",
        ("dive_profile", "avg_heart_rate_bpm"): "a mean of a channel `shape_series` bounds",
        ("gear_service_schedule", "id"): "the sequence's",
        ("gear_service_schedule", "user_id"): "the caller's",
        ("gear_service_schedule", "gear_item_id"): "resolved from a row this import wrote",
        ("gear_service_schedule", "interval_months"): "bounded in `_SCHEDULE_BOUNDS`",
        ("gear_service_schedule", "interval_dives"): "bounded in `_SCHEDULE_BOUNDS`",
        ("gear_service_schedule", "interval_hours"): "bounded in `_SCHEDULE_BOUNDS`",
        ("gear_service_schedule", "dive_count_at_start"): "bounded by `_Planner._count`",
        ("gear_service_schedule", "next_due_at_dive_count"): "derived by `recalculate_service_schedule`",
        (
            "gear_service_schedule",
            "notified_for_due_at_dive_count",
        ): "digest-job notify state, never imported and cleared by `recalculate_service_schedule`",
        ("gear_service_record", "id"): "the sequence's",
        ("gear_service_record", "user_id"): "the caller's",
        ("gear_service_record", "gear_item_id"): "resolved from a row this import wrote",
        ("gear_service_record", "gear_service_schedule_id"): "resolved from a row this import wrote",
        ("gear_service_record", "contact_id"): "resolved from a row this import wrote",
        ("gear_service_record", "dive_count_at_service"): "bounded by `_Planner._count`",
        ("gear_item", "id"): "the sequence's",
        ("gear_item", "user_id"): "the caller's",
        ("gear_item", "dive_count"): "written as 0 and recomputed by `recalculate_gear_dive_counts`",
        ("trip", "id"): "the sequence's",
        ("trip", "user_id"): "the caller's",
        ("course", "id"): "the sequence's",
        ("course", "user_id"): "the caller's",
        ("course", "contact_id"): "resolved from a row this import wrote, or one the caller already had",
        ("contact", "id"): "the sequence's",
        ("contact", "user_id"): "the caller's",
        ("person", "id"): "the sequence's",
        ("person", "user_id"): "the caller's",
        ("person", "connected_user_id"): "an account this instance already has, found by the document's uuid",
        **{
            (table, column): reason
            for table, host in (("dive_person", "dive"), ("trip_person", "trip"), ("course_person", "course"))
            for column, reason in (
                ("id", "the sequence's"),
                (f"{host}_id", "resolved from a row this import wrote"),
                ("person_id", "resolved from a row this import wrote, or one the caller already had"),
                ("position", "the list index, not the document's"),
            )
        },
        ("dive_species", "id"): "the sequence's",
        ("dive_species", "dive_id"): "resolved from a row this import wrote",
        ("dive_species", "species_id"): "a catalog row, found by the species' worms entry",
        ("dive_species", "position"): "the list index, not the document's",
        ("dive_species", "count"): "bounded in `_SIGHTING_BOUNDS`, to 1..the column's own width",
        ("tag", "id"): "the sequence's",
        ("tag", "user_id"): "the caller's",
        ("dive_tag", "id"): "the sequence's",
        ("dive_tag", "dive_id"): "resolved from a row this import wrote",
        ("dive_tag", "tag_id"): "a tag this import wrote, or one the caller already had",
        ("dive_tag", "position"): "the list index, not the document's",
        ("dive_site", "id"): "the sequence's",
        ("dive_site", "user_id"): "the caller's",
        ("dive_site", "altitude"): "bounded in `_SITE_BOUNDS`, to the model's own -450..6500",
        ("dive_site_tag", "id"): "the sequence's",
        ("dive_site_tag", "dive_site_id"): "resolved from a row this import wrote",
        ("dive_site_tag", "tag_id"): "a tag this import wrote, or one the caller already had",
        ("dive_site_tag", "position"): "the list index, not the document's",
        ("gear_set", "id"): "the sequence's",
        ("gear_set", "user_id"): "the caller's",
        ("certification", "id"): "the sequence's",
        ("certification", "user_id"): "the caller's",
        ("certification", "course_id"): "resolved from a row this import wrote",
        ("certification", "contact_id"): "resolved from a row this import wrote, or one the caller already had",
        ("certification", "instructor_id"): "resolved from a row this import wrote, or one the caller already had",
        ("user_dive_stats", "id"): "the sequence's",
        ("user_dive_stats", "user_id"): "the caller's",
        ("user_dive_stats", "total_dives"): "a count of rows, derived by `recalculate_dive_stats`",
        ("user_dive_stats", "species_seen"): "a count of distinct rows, derived by `recalculate_dive_stats`",
        ("trip_part", "id"): "the sequence's",
        ("trip_part", "trip_id"): "resolved from a row this import wrote",
        ("trip_part", "position"): "the list index, not the document's",
        ("trip_part", "accommodation_contact_id"): "resolved from a row this import wrote",
        ("dive_file", "id"): "the sequence's",
        ("dive_file", "user_id"): "the caller's",
        ("dive_file", "recording_id"): "resolved from a row this import wrote",
        ("dive_file", "dive_id"): "resolved from a row this import wrote",
        ("dive_recording", "id"): "the sequence's",
        ("dive_recording", "user_id"): "the caller's",
        ("dive_recording", "dive_id"): "resolved from a row this import wrote",
        ("dive_recording", "ordinal"): "the list index, not the document's",
        ("dive_recording", "device_dive_number"): "bounded in `_plan_recordings`",
        ("dive_recording", "deco_gf_low"): "bounded in `DECO_MODEL_BOUNDS`, to 0..100",
        ("dive_recording", "deco_gf_high"): "bounded in `DECO_MODEL_BOUNDS`, to 0..100",
        ("dive_recording", "deco_conservatism"): "bounded in `DECO_MODEL_BOUNDS`, to the column's own width",
        ("dive_recording", "utc_offset_minutes"): "derived from a parsed UTC offset, which Python bounds at a day",
        ("dive_recording", "duration"): "the samples' own span, capped by `_plan_profile`",
        ("dive_recording", "clock_ahead"): "derived by `settle_clocks`, `corrected` keeping it within the column",
        ("dive_file", "byte_size"): "the restored bytes' own length, capped by `MAX_DIVE_FILE_SIZE`",
        ("dive_file", "stored_byte_size"): "what `blob_store.put` wrote for them, within zstd's bound over that cap",
        ("dive_file", "descriptor_model"): "bounded by `libdivecomputer.descriptor_from`",
        ("certification_file", "id"): "the sequence's",
        ("certification_file", "certification_id"): "resolved from a row this import wrote",
        ("certification_file", "byte_size"): "the restored bytes' own length, capped by `MAX_CARD_FILE_SIZE`",
    }

    def test_every_integer_column_an_import_writes_is_accounted_for(self) -> None:
        """The `written` tuple is every table `writer.py` issues a statement against.

        Derive it from that module rather than from memory: `_Writer.write()` names the
        collections it walks, and `_recalculate` names the three maintainers it runs, one of
        which writes `user_dive_stats`. An omission here is silent - the census passes over
        a table it never looks at.
        """
        from sqlalchemy import BigInteger, Integer

        from src.app.models.certification_file import CertificationFile
        from src.app.models.course_person import CoursePerson
        from src.app.models.dive_person import DivePerson
        from src.app.models.dive_tag import DiveTag
        from src.app.models.person import Person
        from src.app.models.tag import Tag
        from src.app.models.trip_part import TripPart
        from src.app.models.trip_person import TripPerson
        from src.app.models.user_dive_stats import UserDiveStats

        written: tuple[Any, ...] = (
            Dive,
            DiveMixture,
            DiveRecording,
            DiveProfile,
            Contact,
            Person,
            DivePerson,
            TripPerson,
            CoursePerson,
            DiveSpecies,
            Tag,
            DiveTag,
            Trip,
            TripPart,
            Course,
            DiveSite,
            DiveSiteTag,
            GearItem,
            GearSet,
            GearServiceSchedule,
            GearServiceRecord,
            Certification,
            DiveFile,
            CertificationFile,
            UserDiveStats,
        )
        found = {
            (model.__table__.name, column.name)
            for model in written
            for column in model.__table__.columns
            # `BigInteger` is excluded rather than overlooked: `user_dive_stats.total_submerged_time`
            # widened precisely because it sums a bounded column, and a 64-bit column is not
            # reachable by any number a document can carry.
            if isinstance(column.type, Integer) and not isinstance(column.type, BigInteger)
        }

        assert found == set(self.ACCOUNTED), (
            "an `Integer` column an import writes is unaccounted for, so a conforming document carrying a number "
            f"wider than 32 bits would abort the whole import: {sorted(found ^ set(self.ACCOUNTED))}"
        )


class TestTheAgencyVocabulary:
    def test_the_app_enum_is_the_formats_own(self) -> None:
        """A REQUIRED member of a vocabulary the format freezes at 1.0 (spec §§6.16, 7), so
        laundering real agencies through `other` would make a round trip lossy on a member
        the format guarantees."""
        schema = divejson.load_schema()
        published = schema["$defs"]["certification"]["properties"]["agency"]["enum"]

        assert [member.value for member in CertificationAgency] == published


class TestTheFormatLabelTable:
    """`FORMAT_LABELS`, `FORMAT_CONTENT_TYPES` and `FORMAT_KINDS` name every id
    `divejson.read_formats()` returns, and `ATTACHES_FIRST` names none it does not.

    The one guard in this repository that can see a **new reader** arrive. Everything else
    on both sides of the seam is written to tolerate an unknown format - the accepted set is
    computed per call and never listed, `formats_this_build_reads` falls back to the raw id,
    a stored file of an unnamed format is served as `application/octet-stream`, and the
    picker's extension list is the web app's - so a version bump that adds a reader changes
    what the API accepts, on the import and on the dive form alike, with nothing anywhere
    reporting it. That is not hypothetical: `suunto_xml` shipped in `divejson` 0.4.0, and the
    pin crossed it into a build whose "formats this build reads" sentence rendered the bare
    string `suunto_xml` while the web app's picker refused the extension. Nobody saw it for
    ten review rounds.
    """

    def test_every_read_format_has_a_label(self) -> None:
        unlabelled = [fmt for fmt in divejson.read_formats() if fmt not in dive_reader.FORMAT_LABELS]

        assert not unlabelled, (
            "`divejson` reads a format this build has no name for, so the API accepts it while every message "
            f"about it renders the raw id: {unlabelled}. Add it to `FORMAT_LABELS` in `services/dive_reader.py`, "
            "and to the prose in `README.md`, `api/v1/logbook_import.py` and `schemas/logbook_import.py` that "
            "lists the set."
        )

    def test_every_read_format_has_a_content_type(self) -> None:
        """What a stored file of that format is downloaded as - the dive form stores every file it reads."""
        untyped = [fmt for fmt in divejson.read_formats() if fmt not in dive_reader.FORMAT_CONTENT_TYPES]

        assert not untyped, (
            f"`divejson` reads a format this build serves as `application/octet-stream`: {untyped}. Add it to "
            "`FORMAT_CONTENT_TYPES` in `services/dive_reader.py`."
        )

    def test_every_read_format_is_a_logbook_s_or_a_computer_s(self) -> None:
        """Whether its files are a diver's logbook or one computer's recording, which decides
        where an import reads them and so whose dive a second computer's recording joins."""
        unsorted = [fmt for fmt in divejson.read_formats() if fmt not in dive_reader.FORMAT_KINDS]

        assert not unsorted, (
            f"`divejson` reads a format this build does not say is a logbook's or a computer's: {unsorted}. Add it "
            "to `FORMAT_KINDS` in `services/dive_reader.py`."
        )

    def test_no_label_outlives_its_format(self) -> None:
        """The mirror, and it is not symmetry for its own sake: a label for a format the
        library has dropped is a format this build advertises and refuses. A tagged original
        is the one row no `divejson` format answers for: `divejson-raw` reads it."""
        readers = (*divejson.read_formats(), LIBDIVECOMPUTER)
        stale = [
            fmt
            for table in (
                dive_reader.FORMAT_LABELS,
                dive_reader.FORMAT_CONTENT_TYPES,
                dive_reader.FORMAT_KINDS,
                dive_reader.ATTACHES_FIRST,
            )
            for fmt in table
            if fmt not in readers
        ]

        assert not stale, f"`services/dive_reader.py` names a format no reader of this build reads: {stale}"


class TestTheImportGates:
    """A dive whose uuid is new is still matched against the logbook, recording by recording.

    Uuid matching has nothing to work with here and that is the point: another instance's
    export carries identifiers that mean nothing on this one, so the device and the clock are
    all there is. Without these gates a diver who imports their second computer's file after
    logging the dive from their first gets a second dive.
    """

    START = datetime(2026, 9, 8, 12, 17, 38, tzinfo=UTC)

    @staticmethod
    def _document(recording: dict[str, Any], **dive: Any) -> bytes:
        body = {
            "format": "divejson",
            "version": "1.0",
            "exported_at": "2026-09-09T10:00:00+00:00",
            "dives": [
                {
                    "uuid": str(uuid7()),
                    "number": 1,
                    "started_at": "2026-09-08T15:17:38+03:00",
                    "submerged_time": 3051,
                    "max_depth": 19.04,
                    "recordings": [recording],
                    "created_at": "2026-09-09T10:00:00+00:00",
                    **dive,
                }
            ],
        }
        return json.dumps(body).encode()

    def _seed(self, db: Session, **device: Any) -> tuple[Any, Dive]:
        """A dive with one recording carrying a device, a start and the two gate figures -
        which is what an attach through the create form leaves behind."""
        user = create_user(db)
        dive = create_dive(db, user)
        dive.start_time = self.START
        dive.utc_offset_minutes = 180
        dive.submerged_time = 3051
        dive.max_depth = 19.04
        recording = create_dive_recording(db, user, dive)
        recording.start_time = self.START
        recording.utc_offset_minutes = 180
        recording.duration = 3051
        recording.max_depth = 19.04
        for column, value in device.items():
            setattr(recording, column, value)
        db.commit()
        return user, dive

    @pytest.mark.asyncio
    async def test_the_same_computers_second_export_fills_and_creates_no_dive(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """The FIT arriving after the JSON was logged through the form. Nothing is created:
        every recording of the incoming dive is already in the logbook."""
        user, dive = self._seed(db, device_brand="Suunto", device_serial="253810000400")
        document = self._document(
            {
                "device": {"brand": "suunto", "model": "Suunto Ocean"},
                "started_at": "2026-09-08T15:17:38+03:00",
                "profile": {"duration": 3_473_000, "depth": {"times": [0, 3_473_000], "values": [0, 1904]}},
                "cns_end": 9.0,
            },
        )

        plan = await _apply(async_db, user.id, document)

        assert ImportNoteCode.RECORDING_FILLED in _codes(plan)
        assert _counts(plan)["dives"] == (0, 0, 0, 1)
        assert len((await async_db.execute(select(Dive.id).where(Dive.user_id == user.id))).scalars().all()) == 1
        # The stored recording keeps its serial and gains the model the incoming one had.
        recording = (await async_db.execute(select(DiveRecording).where(DiveRecording.dive_id == dive.id))).scalar_one()
        assert (recording.device_serial, recording.device_model) == ("253810000400", "Suunto Ocean")
        # And its blank exposure reading fills from the document.
        assert recording.cns_end == 9.0

    @pytest.mark.asyncio
    async def test_a_dive_every_recording_of_which_fills_takes_a_worked_out_value_and_says_so(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """The average depth worked out from the profile is one the stored dive has none of, so it
        takes it, and the note says how it was worked out, as a dive the import creates says it."""
        recording = {
            "device": {"brand": "Shearwater Research, Inc", "model": "Perdix 3", "serial": "D9772626"},
            "started_at": "2026-09-08T15:17:38+03:00",
            "profile": {"duration": 3_051_000, "depth": {"times": [0, 1_500_000, 3_051_000], "values": [0, 1904, 0]}},
        }
        user, _ = self._seed(db, **self.PERDIX)

        matched = await _apply(async_db, user.id, self._document(recording))
        created = await _apply(async_db, create_user(db).id, self._document(recording))

        assert ImportNoteCode.RECORDING_FILLED in _codes(matched)
        assert ImportNoteCode.VALUE_DERIVED in _codes(matched)
        assert ImportNoteCode.VALUE_DERIVED in _codes(created)
        [dive] = (await async_db.execute(select(Dive).where(Dive.user_id == user.id))).scalars()
        assert dive.avg_depth is not None

    @pytest.mark.asyncio
    async def test_a_dive_numbered_zero_is_named_by_no_number(self, db: Session, async_db: AsyncSession) -> None:
        """`0` is what a dive imported before imports numbered their dives still holds."""
        user, dive = self._seed(db, device_brand="Suunto", device_serial="253810000400")
        dive.dive_number = 0
        db.commit()
        document = self._document(
            {
                "device": {"brand": "suunto", "model": "Suunto Ocean"},
                "started_at": "2026-09-08T15:17:38+03:00",
                "profile": {"duration": 3_473_000, "depth": {"times": [0, 3_473_000], "values": [0, 1904]}},
            },
        )

        plan = await _apply(async_db, user.id, document)

        [filled] = [note for note in plan.notes if note.code is ImportNoteCode.RECORDING_FILLED]
        assert "That dive kept everything it already recorded." in filled.message
        assert "dive 0" not in filled.message.lower()

    @pytest.mark.asyncio
    async def test_a_fill_puts_the_documents_mix_into_a_blank_cylinder(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """The other half of what a fill writes onto the dive itself.

        The stored cylinder came off the Suunto's JSON, which records pressures and no gas
        fraction anywhere; the document arriving is the same computer's FIT, whose one
        cylinder carries `oxygen` 33. The mix lands, the pressures stand - and so does
        `gas_number`, which is the label the dive's own pressure channels are attributed
        under and which the incoming document numbers its own way.
        """
        user, dive = self._seed(db, device_brand="Suunto", device_serial="253810000400")
        db.add(DiveMixture(dive_id=dive.id, gas_number=0, start_pressure=207.34, end_pressure=47.47))
        db.commit()
        document = self._document(
            {
                "device": {"brand": "suunto", "model": "Suunto Ocean"},
                "started_at": "2026-09-08T15:17:38+03:00",
                "profile": {"duration": 3_473_000, "depth": {"times": [0, 3_473_000], "values": [0, 1904]}},
            },
            cylinders=[{"gas_number": 1, "oxygen": 33.0, "helium": 0.0}],
        )

        plan = await _apply(async_db, user.id, document)

        assert ImportNoteCode.RECORDING_FILLED in _codes(plan)
        cylinder = (await async_db.execute(select(DiveMixture).where(DiveMixture.dive_id == dive.id))).scalar_one()
        assert (cylinder.oxygen, cylinder.helium) == (33.0, 0.0)
        assert (cylinder.start_pressure, cylinder.end_pressure) == (207.34, 47.47)
        assert cylinder.gas_number == 0

    @pytest.mark.asyncio
    async def test_a_fill_pairs_the_primarys_cylinders_whatever_else_the_dive_holds(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """A second computer appended a cylinder of its own, so the dive holds two rows and the
        document one: the pairing still finds the primary's row."""
        user, dive = self._seed(db, device_brand="Suunto", device_serial="253810000400")
        db.add_all(
            [
                DiveMixture(dive_id=dive.id, gas_number=0, start_pressure=207.34, end_pressure=47.47),
                DiveMixture(dive_id=dive.id, gas_number=1, oxygen=50.0, helium=0.0, start_pressure=200.0),
            ]
        )
        db.commit()
        document = self._document(
            {
                "device": {"brand": "suunto", "model": "Suunto Ocean"},
                "started_at": "2026-09-08T15:17:38+03:00",
                "profile": {"duration": 3_473_000, "depth": {"times": [0, 3_473_000], "values": [0, 1904]}},
            },
            cylinders=[{"gas_number": 1, "oxygen": 33.0, "helium": 0.0}],
        )

        await _apply(async_db, user.id, document)

        rows = (
            await async_db.execute(
                select(DiveMixture.oxygen, DiveMixture.start_pressure, DiveMixture.gas_number)
                .where(DiveMixture.dive_id == dive.id)
                .order_by(DiveMixture.id)
            )
        ).all()
        assert [tuple(row) for row in rows] == [(33.0, 207.34, 0), (50.0, 200.0, 1)]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("samples", [True, False], ids=["with samples", "without"])
    async def test_an_attached_documents_cylinders_fill_the_dives_blanks_and_append_the_rest(
        self, db: Session, async_db: AsyncSession, samples: bool
    ) -> None:
        """A second computer's record that brings no file pairs, fills and appends as a file's
        does, whether or not it carries a profile: its matching tank's pressures fill the
        dive's blank ones, and the deco bottle the dive lacked arrives with its own."""
        user, dive = self._seed(db, device_brand="Suunto", device_serial="253810000400")
        db.add(DiveMixture(dive_id=dive.id, gas_number=0, oxygen=32.0, helium=0.0))
        recording: dict[str, Any] = {
            "device": {"brand": "Shearwater Research, Inc", "model": "Perdix 3", "serial": "D9772626"},
            # Within the gate's one-minute floor, which is all a record with no span gets.
            "started_at": "2026-09-08T15:18:08+03:00",
        }
        if samples:
            recording["profile"] = {"duration": 2_940_000, "depth": {"times": [0, 2_940_000], "values": [0, 1900]}}
        else:
            # A record with no samples has no figures for the strict gate to compare, which
            # admits it only against one that carries none either.
            stored = (
                await async_db.execute(select(DiveRecording).where(DiveRecording.dive_id == dive.id))
            ).scalar_one()
            stored.duration = stored.max_depth = None
        await async_db.commit()
        db.commit()
        document = self._document(
            recording,
            cylinders=[
                {"gas_number": 1, "oxygen": 32.0, "helium": 0.0, "start_pressure": 200.0, "end_pressure": 60.0},
                {"gas_number": 2, "oxygen": 50.0, "helium": 0.0, "start_pressure": 190.0, "end_pressure": 100.0},
            ],
        )

        plan = await _apply(async_db, user.id, document)

        assert ImportNoteCode.RECORDING_ATTACHED in _codes(plan)
        rows = (
            await async_db.execute(
                select(DiveMixture.oxygen, DiveMixture.start_pressure, DiveMixture.end_pressure, DiveMixture.gas_number)
                .where(DiveMixture.dive_id == dive.id)
                .order_by(DiveMixture.id)
            )
        ).all()
        assert [tuple(row) for row in rows] == [(32.0, 200.0, 60.0, 0), (50.0, 190.0, 100.0, 1)]

    @pytest.mark.asyncio
    async def test_an_attached_documents_vessel_fills_a_blank_link_and_rides_an_appended_tank(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """The document's links name its own gear uuids; translated to the rows this import
        matched or wrote for them, a paired tank's blank link fills from one and an appended
        tank keeps the other."""
        user, dive = self._seed(db, device_brand="Suunto", device_serial="253810000400")
        db.add(DiveMixture(dive_id=dive.id, gas_number=0, oxygen=32.0, helium=0.0))
        db.commit()
        back, deco = str(uuid7()), str(uuid7())
        recording = {
            "device": {"brand": "Shearwater Research, Inc", "model": "Perdix 3", "serial": "D9772626"},
            "started_at": "2026-09-08T15:18:08+03:00",
            "profile": {"duration": 2_940_000, "depth": {"times": [0, 2_940_000], "values": [0, 1900]}},
        }
        body = json.loads(
            self._document(
                recording,
                cylinders=[
                    {"gas_number": 1, "oxygen": 32.0, "helium": 0.0, "start_pressure": 200.0, "gear_uuid": back},
                    {"gas_number": 2, "oxygen": 50.0, "helium": 0.0, "start_pressure": 190.0, "gear_uuid": deco},
                ],
            )
        )
        body["gear"] = [
            {"uuid": back, "name": "Back 12", "type": "cylinder", "created_at": "2026-09-01T00:00:00+00:00"},
            {"uuid": deco, "name": "Deco 7", "type": "cylinder", "created_at": "2026-09-01T00:00:00+00:00"},
        ]

        plan = await _apply(async_db, user.id, json.dumps(body).encode())

        assert ImportNoteCode.RECORDING_ATTACHED in _codes(plan)
        items = await async_db.execute(select(GearItem.id, GearItem.name).where(GearItem.user_id == user.id))
        names = {row.id: row.name for row in items}
        rows = (
            await async_db.execute(
                select(DiveMixture.oxygen, DiveMixture.gear_item_id)
                .where(DiveMixture.dive_id == dive.id)
                .order_by(DiveMixture.id)
            )
        ).all()
        assert [(oxygen, names.get(vessel)) for oxygen, vessel in rows] == [(32.0, "Back 12"), (50.0, "Deco 7")]

    @pytest.mark.asyncio
    async def test_a_fill_onto_a_secondary_recording_fills_the_dive_too(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """A technical diver wearing two computers logs the dive from the Shearwater and then
        imports the Suunto's export as a document: a second reading of the *secondary*
        recording, which fills that recording's blanks like any other. Its readouts are that
        machine's own, and what it says of the dive fills what the dive left empty as a reading
        of the primary would.
        """
        user, dive = self._seed(db, device_brand="Shearwater", device_serial="D9772626")
        secondary = create_dive_recording(db, user, dive, ordinal=1)
        secondary.start_time = self.START
        secondary.utc_offset_minutes = 180
        secondary.duration = 3051
        secondary.max_depth = 19.04
        secondary.device_brand = "Suunto"
        secondary.device_serial = "253810000400"
        db.add(DiveMixture(dive_id=dive.id, gas_number=0, start_pressure=207.34, end_pressure=47.47))
        db.commit()
        document = self._document(
            {
                "device": {"brand": "suunto", "model": "Suunto Ocean"},
                "started_at": "2026-09-08T15:17:38+03:00",
                "profile": {"duration": 3_473_000, "depth": {"times": [0, 3_473_000], "values": [0, 1904]}},
                "cns_end": 9.0,
            },
            cylinders=[{"gas_number": 1, "oxygen": 33.0, "helium": 0.0}],
        )

        plan = await _apply(async_db, user.id, document)

        assert ImportNoteCode.RECORDING_FILLED in _codes(plan)
        # The recording itself filled, which is the half that is still the fill's to write.
        filled = (await async_db.execute(select(DiveRecording).where(DiveRecording.id == secondary.id))).scalar_one()
        assert filled.device_model == "Suunto Ocean"
        # Its readouts are its own and filled too; the primary's are not touched.
        assert filled.cns_end == 9.0
        primary = (
            await async_db.execute(
                select(DiveRecording.cns_end).where(DiveRecording.dive_id == dive.id, DiveRecording.ordinal == 0)
            )
        ).scalar_one()
        assert primary is None
        cylinder = (await async_db.execute(select(DiveMixture).where(DiveMixture.dive_id == dive.id))).scalar_one()
        assert (cylinder.oxygen, cylinder.start_pressure) == (33.0, 207.34)

    @pytest.mark.asyncio
    async def test_a_second_computer_is_attached_rather_than_logged_again(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """The strict gate: a *different* device, well inside the window, agreeing on depth
        and duration. It joins the dive the caller already has."""
        user, dive = self._seed(db, device_brand="Suunto", device_serial="253810000400")
        document = self._document(
            {
                "device": {"brand": "Shearwater Research, Inc", "model": "Perdix 3", "serial": "D9772626"},
                "started_at": "2026-09-08T15:19:38+03:00",
                # The samples span 2940 s, which is what the gate compares. **Not the
                # declared `duration`**: a document may legitimately declare a span longer
                # than its own samples (a computer that stops sampling at the surface), and
                # what an imported recording's figures mean is "the samples' own".
                "profile": {"duration": 2_940_000, "depth": {"times": [0, 2_940_000], "values": [0, 1900]}},
            }
        )

        plan = await _apply(async_db, user.id, document)

        assert ImportNoteCode.RECORDING_ATTACHED in _codes(plan)
        assert len((await async_db.execute(select(Dive.id).where(Dive.user_id == user.id))).scalars().all()) == 1
        recordings = (
            (
                await async_db.execute(
                    select(DiveRecording).where(DiveRecording.dive_id == dive.id).order_by(DiveRecording.ordinal)
                )
            )
            .scalars()
            .all()
        )
        assert [row.ordinal for row in recordings] == [0, 1]
        assert recordings[1].device_serial == "D9772626"
        # **The samples' own span and deepest reading**, which is what an imported recording
        # has: a Recording carries no scalars of its own, so the document offers nowhere else
        # to read the two figures the strict gate compares from.
        assert (recordings[1].duration, recordings[1].max_depth) == (2940, 19.0)

    @pytest.mark.asyncio
    async def test_an_attached_recordings_cylinder_labels_are_mapped_onto_the_dives(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """`gas_number` is dive-scoped, so a second computer's own numbering has to move.

        This dive has EAN32 on cylinder 1 and a 50 % deco bottle on 2; the incoming computer
        numbers them the other way round. Without the mapping its pressure channel lands on
        the dive's back gas and the whole multi-tank figure is computed off the wrong tank -
        which nothing downstream can detect, because a `gas_number` that names *a* cylinder
        is indistinguishable from one that names the right one.
        """
        user, dive = self._seed(db, device_brand="Suunto", device_serial="253810000400")
        db.add_all(
            [
                DiveMixture(dive_id=dive.id, gas_number=1, oxygen=32.0, helium=0.0),
                DiveMixture(dive_id=dive.id, gas_number=2, oxygen=50.0, helium=0.0),
            ]
        )
        db.commit()
        document = self._document(
            {
                "device": {"brand": "Shearwater Research, Inc", "model": "Perdix 3", "serial": "D9772626"},
                "started_at": "2026-09-08T15:19:38+03:00",
                "profile": {
                    "duration": 2_940_000,
                    "depth": {"times": [0, 2_940_000], "values": [0, 1900]},
                    "pressures": [{"gas_number": 1, "times": [0], "values": [2000]}],
                    "events": [{"time": 0, "type": "gas_switch", "gas_number": 1}],
                },
            },
            # The incoming document's own cylinders, in its own labelling: its 1 is the deco
            # bottle the dive calls 2.
            cylinders=[
                {"gas_number": 1, "oxygen": 50.0, "helium": 0.0},
                {"gas_number": 2, "oxygen": 32.0, "helium": 0.0},
            ],
        )

        plan = await _apply(async_db, user.id, document)

        assert ImportNoteCode.RECORDING_ATTACHED in _codes(plan)
        attached = (
            (
                await async_db.execute(
                    select(DiveRecording.id).where(DiveRecording.dive_id == dive.id, DiveRecording.ordinal == 1)
                )
            )
            .scalars()
            .one()
        )
        # `DiveProfile.data` is `deferred`, so it has to be named in the select rather than
        # touched off an instance - a lazy load here is IO outside the greenlet.
        data = (
            await async_db.execute(select(DiveProfile.data).where(DiveProfile.recording_id == attached))
        ).scalar_one()
        assert [series["gas_number"] for series in data["pressure"]] == [2]
        assert [event["gas_number"] for event in data["events"]] == [2]

    @pytest.mark.asyncio
    async def test_a_fills_archived_bytes_are_stored_against_the_recording_it_filled(
        self, db: Session, async_db: AsyncSession, tmp_path: Any, monkeypatch: Any
    ) -> None:
        """A fill writes no dive row, but a file is not a value that can already be there.

        The archive is carrying this recording's other export, the planner has already
        counted it as restored and claimed its digest, and the only place it can go is the
        recording it matched. Dropping it reported `files.restored` for bytes that were never
        written and discarded them silently - the one failure mode an import has no way to
        report, because the count says the opposite.
        """
        from src.app.services import blob_store

        monkeypatch.setattr(blob_store, "storage_root", lambda: tmp_path)
        user, dive = self._seed(db, device_brand="Suunto", device_serial="253810000400")
        recording = (
            await async_db.execute(select(DiveRecording.id).where(DiveRecording.dive_id == dive.id))
        ).scalar_one()
        payload = b'{"DeviceLog": {"Header": {}}}'
        digest = hashlib.sha256(payload).hexdigest()
        document = self._document(
            {
                "device": {"brand": "suunto", "model": "Suunto Ocean"},
                "started_at": "2026-09-08T15:17:38+03:00",
                "profile": {"duration": 3_473_000, "depth": {"times": [0, 3_473_000], "values": [0, 1904]}},
                "source_files": [
                    {
                        "uuid": str(uuid7()),
                        "original_filename": "Suunto Ocean.json",
                        "content_type": "application/json",
                        "byte_size": len(payload),
                        "sha256": digest,
                        "archive_path": "files/0001-0-ocean.json",
                    }
                ],
            }
        )

        plan = await _apply(
            async_db,
            user.id,
            _zip_of(document, {"files/0001-0-ocean.json": payload}),
            filename="logbook.zip",
        )

        assert ImportNoteCode.RECORDING_FILLED in _codes(plan)
        assert plan.files_restored == 1
        stored = (await async_db.execute(select(DiveFile).where(DiveFile.recording_id == recording))).scalars().all()
        assert [row.sha256 for row in stored] == [digest], (
            "the report said one file was restored, so one file has to be on the recording it filled"
        )
        assert await blob_store.get(stored[0].storage_key) == payload

    @pytest.mark.asyncio
    async def test_an_unrelated_dive_is_still_a_dive(self, db: Session, async_db: AsyncSession) -> None:
        """The gate has to refuse as well as fire. A dive the next morning is nobody's second
        computer, and importing it must create a dive rather than fold it into yesterday's."""
        user, _ = self._seed(db, device_brand="Suunto", device_serial="253810000400")
        document = self._document(
            {
                # Everything but the clock agrees with the seeded dive, so the start window
                # is the clause doing the refusing here rather than a depth or a duration.
                "device": {"brand": "Garmin", "serial": "3542000001"},
                "started_at": "2026-09-09T09:00:00+03:00",
                "profile": {"duration": 2_940_000, "depth": {"times": [0, 2_940_000], "values": [0, 1904]}},
            },
            started_at="2026-09-09T09:00:00+03:00",
        )

        plan = await _apply(async_db, user.id, document)

        assert ImportNoteCode.RECORDING_ATTACHED not in _codes(plan)
        assert ImportNoteCode.RECORDING_FILLED not in _codes(plan)
        assert _counts(plan)["dives"] == (1, 0, 0, 0)

    @pytest.mark.asyncio
    async def test_an_empty_account_asks_no_gate_anything(self, db: Session, async_db: AsyncSession) -> None:
        """The guard that keeps the gates off the hot path: an account with no recordings has
        nothing to match against, and a whole-archive restore is exactly that. The dive is
        created and no note is raised."""
        user = create_user(db)
        document = self._document(
            {"device": {"brand": "Suunto"}, "profile": {"duration": 60_000, "depth": {"times": [0], "values": [0]}}}
        )

        plan = await _apply(async_db, user.id, document)

        assert _counts(plan)["dives"] == (1, 0, 0, 0)
        assert not {ImportNoteCode.RECORDING_ATTACHED, ImportNoteCode.RECORDING_FILLED} & _codes(plan)

    PERDIX = {"device_brand": "Shearwater Research, Inc", "device_model": "Perdix 3", "device_serial": "D9772626"}

    def _seed_profile(self, db: Session, dive: Dive, *, parser_key: str, span: int, tts: bool) -> None:
        """The seeded recording's samples: depth to `span` milliseconds over three readings, and
        a time-to-surface reading where `tts` - as a stored row, summary columns and all."""
        recording = db.query(DiveRecording).filter(DiveRecording.dive_id == dive.id).one()
        data: dict[str, Any] = {"depth": {"t": [0, span // 2, span], "v": [0, 1904, 0]}}
        if tts:
            data["tts"] = {"t": [span // 2], "v": [360]}
        db.add(
            DiveProfile(
                recording_id=recording.id,
                dive_id=dive.id,
                source_sha256="c" * 64,
                parser_key=parser_key,
                extractor_version=3,
                duration=span,
                depth_sample_count=3,
                max_depth_cm=1904,
                max_tts_s=360 if tts else None,
                data=data,
            )
        )
        db.commit()

    def _log(self, *, serial: str | None = "D9772626") -> bytes:
        """The Perdix's own log of the seeded dive: one start, a longer span - the device logs on
        at the surface - four depth readings and a time to surface."""
        device = {"brand": "Shearwater Research, Inc", "model": "Perdix 3"} | ({"serial": serial} if serial else {})
        return self._document(
            {
                "device": device,
                "started_at": "2026-09-08T15:17:38+03:00",
                "profile": {
                    "duration": 4_010_000,
                    "depth": {"times": [0, 1_000_000, 2_000_000, 4_010_000], "values": [0, 1904, 1500, 0]},
                    "tts": {"times": [1_000_000], "values": [360]},
                },
            }
        )

    @pytest.mark.asyncio
    async def test_a_shared_serial_fills_a_recording_another_export_trimmed(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """The UDDF stops at 3 730 s and the log runs to 4 010 s, far past the span clause - and
        one serial and one start make them one recording. The log is richer, so its samples
        replace the UDDF's and the recording's figures follow them."""
        user, dive = self._seed(db, **self.PERDIX)
        self._seed_profile(db, dive, parser_key="uddf", span=3_730_000, tts=False)

        plan = await _apply(async_db, user.id, self._log())

        assert _counts(plan)["dives"] == (0, 0, 0, 1)
        [match] = plan.recording_matches
        assert (match.kind, match.replaces_profile) == ("fill", True)
        [filled] = [note for note in plan.notes if note.code is ImportNoteCode.RECORDING_FILLED]
        assert "replaced" in filled.message
        recording = (await async_db.execute(select(DiveRecording).where(DiveRecording.dive_id == dive.id))).scalar_one()
        profile = (
            await async_db.execute(select(DiveProfile).where(DiveProfile.recording_id == recording.id))
        ).scalar_one()
        assert (profile.parser_key, profile.depth_sample_count, profile.max_tts_s) == (IMPORT_PARSER_KEY, 4, 360)
        assert recording.duration == 4010

    @pytest.mark.asyncio
    async def test_a_poorer_export_arriving_second_keeps_the_stored_profile(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """The other direction: the log stored first, the UDDF's poorer reading of the same dive
        fills the recording's blanks and takes nothing away."""
        user, dive = self._seed(db, **self.PERDIX)
        self._seed_profile(db, dive, parser_key=IMPORT_PARSER_KEY, span=4_010_000, tts=True)
        uddf = self._document(
            {
                "device": {"brand": "Shearwater Research, Inc", "model": "Perdix 3", "serial": "D9772626"},
                "started_at": "2026-09-08T15:17:38+03:00",
                "profile": {
                    "duration": 3_730_000,
                    "depth": {"times": [0, 1_000_000, 2_000_000, 3_730_000], "values": [0, 1904, 1500, 0]},
                },
            }
        )

        plan = await _apply(async_db, user.id, uddf)

        [match] = plan.recording_matches
        assert (match.kind, match.replaces_profile) == ("fill", False)
        [filled] = [note for note in plan.notes if note.code is ImportNoteCode.RECORDING_FILLED]
        assert "kept everything it already recorded" in filled.message
        profile = (await async_db.execute(select(DiveProfile).where(DiveProfile.dive_id == dive.id))).scalar_one()
        assert (profile.duration, profile.max_tts_s, profile.source_sha256) == (4_010_000, 360, "c" * 64)

    @pytest.mark.asyncio
    async def test_a_serial_missing_on_one_side_leaves_the_span_deciding(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        user, dive = self._seed(db, **self.PERDIX)
        self._seed_profile(db, dive, parser_key="uddf", span=3_730_000, tts=False)

        plan = await _apply(async_db, user.id, self._log(serial=None))

        assert ImportNoteCode.RECORDING_FILLED not in _codes(plan)

    @pytest.mark.asyncio
    async def test_a_merged_recording_is_held_to_the_span(self, db: Session, async_db: AsyncSession) -> None:
        """A merge spans two halves of an interrupted dive under the first half's start, so a
        serial and a start it shares with one half do not make that half its second file."""
        user, dive = self._seed(db, **self.PERDIX)
        self._seed_profile(db, dive, parser_key=MERGE_PARSER_KEY, span=3_730_000, tts=False)

        plan = await _apply(async_db, user.id, self._log())

        assert ImportNoteCode.RECORDING_FILLED not in _codes(plan)
        profile = (await async_db.execute(select(DiveProfile).where(DiveProfile.dive_id == dive.id))).scalar_one()
        assert profile.parser_key == MERGE_PARSER_KEY


class TestLinks:
    """A record's links through an export and back, and what the app's own bounds do to a
    document it did not write."""

    LINKS: ClassVar[list[dict[str, Any]]] = [
        {"url": "https://blueocean.example/booking", "label": "Booking"},
        {"url": "https://blueocean.example/", "label": None},
    ]

    def _seed(self, db: Session) -> tuple[Any, Contact]:
        source, contact = _seed_contact_logbook(db)
        person = create_person(db, source)
        rows: list[Any] = [
            contact,
            person,
            db.execute(select(Course).where(Course.user_id == source.id)).scalar_one(),
            db.execute(select(GearItem).where(GearItem.user_id == source.id)).scalar_one(),
            db.execute(select(Trip).where(Trip.user_id == source.id)).scalar_one(),
        ]
        for row in rows:
            row.links = self.LINKS
        db.commit()
        return source, contact

    @pytest.mark.asyncio
    async def test_every_record_s_list_arrives_in_order_with_its_labels(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        source, _ = self._seed(db)
        document = await _export(async_db, source.id)
        parsed = json.loads(document)
        divejson.validate_document(parsed)
        for collection in ("contacts", "people", "courses", "gear", "trips"):
            (record,) = parsed[collection]
            assert record["links"] == [
                {"url": link["url"], **({"label": link["label"]} if link["label"] else {})} for link in self.LINKS
            ]
        assert "website" not in parsed["contacts"][0]
        destination = create_user(db)

        await _apply(async_db, destination.id, document)

        models: tuple[Any, ...] = (Contact, Person, Course, GearItem, Trip)
        for model in models:
            (row,) = (await async_db.execute(select(model).where(model.user_id == destination.id))).scalars().all()
            assert row.links == self.LINKS, model.__name__

    @pytest.mark.asyncio
    async def test_an_entry_the_app_refuses_and_those_past_its_bound_are_dropped_with_a_note(
        self, seeded: Any, db: Session, async_db: AsyncSession
    ) -> None:
        """Duplicates are folded before the bound is counted, so a repeat never costs a distinct
        address its place."""
        _, document = seeded
        parsed = json.loads(document)
        contact_uuid = str(uuid7())
        distinct = [{"url": f"https://blueocean.example/{n}"} for n in range(22)]
        parsed["contacts"] = [
            {
                "uuid": contact_uuid,
                "name": f"Links {uuid7().hex[-8:]}",
                "links": [{"url": "mailto:info@blueocean.example"}, distinct[0], *distinct],
            }
        ]
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        messages = [note.message for note in plan.notes if note.collection == "contacts"]
        assert [message for message in messages if message.startswith("Link 1 ")]
        assert [message for message in messages if "past this app's 20" in message] == [
            "The link to https://blueocean.example/20 was past this app's 20, and was dropped",
            "The link to https://blueocean.example/21 was past this app's 20, and was dropped",
        ]
        contact = (await async_db.execute(select(Contact).where(Contact.user_id == destination.id))).scalar_one()
        assert contact.links == [{"url": link["url"], "label": None} for link in distinct[:20]]

    @pytest.mark.asyncio
    async def test_an_older_export_s_website_is_ignored(self, seeded: Any, db: Session, async_db: AsyncSession) -> None:
        _, document = seeded
        parsed = json.loads(document)
        parsed["contacts"] = [
            {"uuid": str(uuid7()), "name": f"Old {uuid7().hex[-8:]}", "website": "https://old.example"}
        ]
        destination = create_user(db)

        plan = await _apply(async_db, destination.id, json.dumps(parsed).encode())

        assert not [note for note in plan.notes if note.collection == "contacts"]
        contact = (await async_db.execute(select(Contact).where(Contact.user_id == destination.id))).scalar_one()
        assert contact.links == []

    @pytest.mark.asyncio
    async def test_uddf_carries_a_contact_s_and_a_buddy_s_addresses_without_their_labels(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        source, contact = self._seed(db)
        bundle = await load_export_bundle(async_db, user_id=source.id)
        uddf = b"".join([chunk async for chunk in write_uddf(async_db, bundle, exported_at=datetime.now(UTC))])
        destination = create_user(db)

        await _apply(async_db, destination.id, uddf, "logbook.uddf")

        unlabelled = [{"url": link["url"], "label": None} for link in self.LINKS]
        imported = (
            await async_db.execute(
                select(Contact).where(Contact.user_id == destination.id, Contact.name == contact.name)
            )
        ).scalar_one()
        assert imported.links == unlabelled
        (person,) = (await async_db.execute(select(Person).where(Person.user_id == destination.id))).scalars().all()
        assert person.links == unlabelled


class TestTheAgencyMembershipsUnderTheProducerKey:
    """Read from this app's own key alone, each row held to what a save takes: any JSON is
    well-formed there, so a bad row is dropped with a note, never raised on."""

    @pytest.mark.asyncio
    async def test_a_row_a_save_would_refuse_is_dropped_with_a_note(self, db: Session, async_db: AsyncSession) -> None:
        document = _diver_document(
            extensions={
                "opendiving": {
                    "agency_memberships": [
                        {"agency": "SSI", "number": "SSI-1"},
                        {"agency": " "},
                        {"agency": "GUE", "website": "not a url"},
                        "PADI",
                    ]
                }
            }
        )

        plan = await _review(async_db, create_user(db).id, document)

        assert _details(plan)["agency_memberships"].model_dump()["proposed"] == [
            {"agency": "SSI", "number": "SSI-1", "website": None}
        ]
        assert len(_dropped(plan)) == 3

    @pytest.mark.asyncio
    async def test_another_producer_s_key_and_a_malformed_entry_offer_nothing(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        for extensions in (
            {"other": {"agency_memberships": [{"agency": "SSI"}]}},
            {"opendiving": {"agency_memberships": "SSI"}},
        ):
            plan = await _review(async_db, create_user(db).id, _diver_document(extensions=extensions))

            assert "agency_memberships" not in _details(plan)
