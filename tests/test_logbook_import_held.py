"""An import the server holds: `/imports` and `/import/{uuid}`, against real Postgres and a real
volume. What the files make of each other is `test_logbook_import_batch.py`; this is what is held,
for how long, and what an apply does with it.
"""

import asyncio
import hashlib
import io
import json
import re
import uuid as uuid_pkg
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import Delete, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

from src.app.api.v1 import logbook_import as import_routes
from src.app.core.config import Settings, settings
from src.app.core.exceptions.http_exceptions import RateLimitException
from src.app.core.worker import functions as worker_functions
from src.app.core.worker.functions import purge_expired_logbook_imports
from src.app.crud.crud_dive_mixtures import replace_mixtures_for_dive
from src.app.crud.crud_dive_sites import replace_site_with_record
from src.app.crud.crud_dives import crud_dives
from src.app.models.dive import Dive
from src.app.models.dive_dive_site import DiveDiveSite
from src.app.models.dive_file import DiveFile
from src.app.models.dive_mixture import DiveMixture
from src.app.models.dive_recording import DiveRecording
from src.app.models.dive_site import DiveSite
from src.app.models.idempotency_hold import IdempotencyHold
from src.app.models.logbook_import import LogbookImport, LogbookImportFile
from src.app.models.user import User
from src.app.schemas.dive import DiveReadInternal
from src.app.schemas.dive_mixture import DiveMixtureCreate
from src.app.schemas.logbook_import import (
    REVIEW_SHAPE,
    ImportDiveOutcome,
    ImportNoteCode,
    LogbookImportNotes,
    LogbookImportRead,
    LogbookImportStatus,
)
from src.app.services import blob_store
from src.app.services import dive_files as dive_files_module
from src.app.services.dive_merge import merge_dives
from src.app.services.dive_recordings import DEVICE_COLUMNS
from src.app.services.export.archive import DIVEJSON_NAME
from src.app.services.logbook_import import import_batch, imports, load_import
from src.app.services.logbook_import.reconcile import hold_reviewed_values
from tests.conftest import db_available
from tests.helpers.generators import (
    create_commons_site,
    create_dive,
    create_dive_recording,
    create_dive_site,
    create_logbook_import,
    create_user,
)
from tests.helpers.held_imports import apply, apply_at_once, body_of, caller, discard, upload, upload_and_apply
from tests.helpers.images import phone_jpeg
from tests.helpers.import_parts import import_request, parts_of
from tests.test_logbook_import_batch import _logbook as _what_is_stored

pytestmark = pytest.mark.skipif(not db_available(), reason="No database connection available")

# The digest `_shape_digest` answers at `REVIEW_SHAPE`. It moves with the number, on purpose.
EMBEDDED_SHAPE = "7ee3100d23cf46ab5a3fd1604120ea6606267a819318146412d8323366ba9cea"

FIXTURES = Path(__file__).parent / "fixtures" / "dive_files"
OCEAN_FIT = (FIXTURES / "suunto-ocean-2026.fit").read_bytes()
OCEAN_JSON = (FIXTURES / "suunto-ocean-2026.json").read_bytes()
UNREADABLE = b"date,depth\n2026-04-17,28.4\n"


def _export(start: str, *, device: str = "Ocean") -> bytes:
    """A Suunto app export of the fixture's dive at another moment: a dive no other test holds."""
    document = json.loads(OCEAN_JSON)
    document["DeviceLog"]["Header"]["DateTime"] = start
    document["DeviceLog"]["Device"]["Name"] = device
    return json.dumps(document).encode()


def _logbook(*dives: dict[str, Any], uuid: Any = None) -> bytes:
    """A DiveJSON document of `dives`, each with a fresh uuid unless it says otherwise."""
    records = [
        {
            "uuid": str(uuid or uuid_pkg.uuid4()),
            "started_at": "2026-05-01T10:00:00+02:00",
            "submerged_time": 1800,
            **dive,
        }
        for dive in dives
    ]
    return json.dumps(
        {"format": "divejson", "version": "1.0", "exported_at": "2026-05-02T10:00:00+02:00", "dives": records}
    ).encode()


def _recording(serial: str, start: str) -> dict[str, Any]:
    """One computer's record of half an hour, in a logbook's terms."""
    return {
        "device": {"model": "Perdix 3", "serial": serial},
        "started_at": start,
        "profile": {"depth": {"times": [0, 60_000, 1_740_000], "values": [0, 1800, 0]}},
    }


def _settings_with(name: str, value: Any) -> Settings:
    overrides: dict[str, Any] = {name: value}
    return Settings(**overrides)


def _zip_of(*files: tuple[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files:
            archive.writestr(name, data)
    return buffer.getvalue()


def _archive(**document: Any) -> bytes:
    """A full-export archive of one dive of its own."""
    logbook = json.loads(_logbook({"started_at": "2026-05-05T10:00:00+02:00"}))
    return _zip_of((DIVEJSON_NAME, json.dumps({**logbook, **document}).encode()))


def _archive_with_a_portrait() -> bytes:
    picture = phone_jpeg(size=(320, 240), orientation=None)
    stored = {
        "uuid": str(uuid_pkg.uuid4()),
        "original_filename": "portrait.jpg",
        "content_type": "image/jpeg",
        "byte_size": len(picture),
        "sha256": hashlib.sha256(picture).hexdigest(),
        "archive_path": "files/portrait.jpg",
    }
    document = json.dumps({"format": "divejson", "version": "1.0", "diver": {"portrait_file": stored}}).encode()
    return _zip_of((DIVEJSON_NAME, document), ("files/portrait.jpg", picture))


async def _internal(db: AsyncSession, dive_id: int) -> DiveReadInternal:
    row = await crud_dives.get(db=db, id=dive_id, schema_to_select=DiveReadInternal)
    return DiveReadInternal.model_validate(row)


def _without_docs(node: Any) -> Any:
    """A schema with the words the published docs carry taken out, whatever a property is called."""
    if isinstance(node, dict):
        return {
            key: value if key == "properties" and not isinstance(value, dict) else _without_doc_members(key, value)
            for key, value in node.items()
            if key not in {"title", "description", "examples"}
        }
    if isinstance(node, list):
        return [_without_docs(value) for value in node]
    return node


def _without_doc_members(key: str, value: Any) -> Any:
    if key == "properties":
        return {name: _without_docs(member) for name, member in value.items()}
    return _without_docs(value)


def _shape_digest() -> str:
    """Every model `review` and `notes` embed, by what they hold and not how they are described."""
    shapes = [_without_docs(model.model_json_schema()) for model in (LogbookImportRead, LogbookImportNotes)]
    return hashlib.sha256(json.dumps(shapes, sort_keys=True).encode()).hexdigest()


async def _rows(db: AsyncSession, user: User) -> list[LogbookImport]:
    found = await db.execute(
        select(LogbookImport)
        .where(LogbookImport.user_id == user.id)
        .order_by(LogbookImport.id)
        .execution_options(populate_existing=True)
    )
    return list(found.scalars())


async def _files(db: AsyncSession, user: User) -> list[LogbookImportFile]:
    found = await db.execute(
        select(LogbookImportFile)
        .join(LogbookImport, LogbookImport.id == LogbookImportFile.logbook_import_id)
        .where(LogbookImport.user_id == user.id)
        .order_by(LogbookImportFile.id)
    )
    return list(found.scalars())


async def _age(db: AsyncSession, user: User, *, by: timedelta = timedelta(days=1)) -> None:
    """Move the account's imports' expiries `by` into the past."""
    await db.execute(
        update(LogbookImport)
        .where(LogbookImport.user_id == user.id)
        .values(expires_at=datetime.now(UTC) - by, created_at=datetime.now(UTC) - by)
    )
    await db.commit()


async def _pending(db: AsyncSession, user: User) -> dict[str, Any]:
    return body_of(await import_routes.read_pending_logbook_import(current_user=caller(user), db=db))


async def _history(db: AsyncSession, user: User) -> dict[str, Any]:
    return await import_routes.read_logbook_imports(current_user=caller(user), db=db)


async def _notes(db: AsyncSession, user: User, uuid: Any) -> dict[str, Any]:
    return body_of(await import_routes.read_logbook_import_notes(uuid=uuid, current_user=caller(user), db=db))


async def _refusal(call: Any) -> HTTPException:
    with pytest.raises(HTTPException) as refused:
        await call
    return refused.value


def _rows_by_outcome(body: dict[str, Any], outcome: ImportDiveOutcome) -> list[dict[str, Any]]:
    return [row for row in body["dives"] if row["outcome"] == outcome.value]


@pytest.fixture(autouse=True)
def volume(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(blob_store.settings, "FILE_STORAGE_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture(autouse=True)
def worker_sessions(async_sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker_functions, "local_session", async_sessions)


@pytest.fixture(autouse=True)
def no_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_limit(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(import_routes, "enforce_rate_limit", no_limit)
    for name in (
        "invalidate_dive_caches",
        "invalidate_certification_caches",
        "invalidate_contact_caches",
        "invalidate_course_caches",
        "invalidate_gear_caches",
        "invalidate_dive_site_caches",
        "invalidate_trip_caches",
    ):
        monkeypatch.setattr(import_routes, name, AsyncMock())


class TestTheUpload:
    @pytest.mark.asyncio
    async def test_it_answers_the_review_and_holds_the_readable_files_alone(
        self, async_db: AsyncSession, db: Session
    ) -> None:
        diver = create_user(db)

        body = await upload(async_db, diver, [("dive.fit", OCEAN_FIT), ("notes.csv", UNREADABLE)])

        assert body["status"] == "pending" and body["applied_at"] is None
        assert [row["outcome"] for row in body["dives"]] == ["new"]
        refused = next(member for member in body["members"] if member["name"] == "notes.csv")
        assert refused["refusal"] and refused["byte_size"] == len(UNREADABLE)
        assert refused["sha256"] == hashlib.sha256(UNREADABLE).hexdigest()
        [file] = await _files(async_db, diver)
        assert (file.role, file.filename, file.sha256) == ("part", "dive.fit", hashlib.sha256(OCEAN_FIT).hexdigest())
        assert await blob_store.get(file.storage_key) == OCEAN_FIT
        assert await async_db.scalar(select(func.count()).select_from(Dive).where(Dive.user_id == diver.id)) == 0
        LogbookImportRead.model_validate(body)

    @pytest.mark.asyncio
    async def test_a_plain_zip_holds_its_readable_members_and_not_itself(
        self, async_db: AsyncSession, db: Session
    ) -> None:
        diver = create_user(db)
        fit, unreadable = "export/dive.fit", "export/readme.csv"

        body = await upload(async_db, diver, [("export.zip", _zip_of((fit, OCEAN_FIT), (unreadable, UNREADABLE)))])

        [file] = await _files(async_db, diver)
        assert (file.filename, file.sha256) == (fit, hashlib.sha256(OCEAN_FIT).hexdigest())
        assert await blob_store.get(file.storage_key) == OCEAN_FIT
        names = {member["name"]: member for member in body["members"]}
        assert names["export.zip"]["format"] == "zip" and names[unreadable]["refusal"]

        applied = await apply(async_db, diver, body["uuid"])

        assert [row["uuid"] for row in applied["dives"]] == [row["uuid"] for row in body["dives"]]
        assert [row["outcome"] for row in applied["dives"]] == ["new"]
        kept = await async_db.scalar(select(func.count()).select_from(DiveFile).where(DiveFile.user_id == diver.id))
        assert kept == 1

    @pytest.mark.asyncio
    async def test_a_second_upload_is_refused_naming_the_pending_one(self, async_db: AsyncSession, db: Session) -> None:
        diver = create_user(db)
        first = await upload(async_db, diver, [("dive.fit", OCEAN_FIT)])

        refused = await _refusal(upload(async_db, diver, [("dive.json", OCEAN_JSON)]))

        assert refused.status_code == 409 and first["uuid"] in str(refused.detail)
        assert len(await _rows(async_db, diver)) == 1

    @pytest.mark.asyncio
    async def test_the_loser_of_a_race_for_the_slot_is_refused_after_the_conversion(
        self, async_db: AsyncSession, db: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Both passed the check before the body, which is the race: the index settles it."""
        diver = create_user(db)
        first = await upload(async_db, diver, [("dive.fit", OCEAN_FIT)])
        monkeypatch.setattr(import_routes, "refuse_while_pending", AsyncMock())

        refused = await _refusal(upload(async_db, diver, [("dive.json", OCEAN_JSON)]))

        assert refused.status_code == 409 and first["uuid"] in str(refused.detail)
        assert len(await _rows(async_db, diver)) == 1
        [held] = await _files(async_db, diver)
        assert list(blob_store.iter_keys()) == [held.storage_key], "the loser takes back what it wrote"

    @pytest.mark.asyncio
    async def test_a_winner_finished_during_the_loser_s_cleanup_leaves_a_409_naming_nothing(
        self,
        async_db: AsyncSession,
        async_sessions: async_sessionmaker[AsyncSession],
        db: Session,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        diver = create_user(db)
        winner = await upload(async_db, diver, [("dive.fit", OCEAN_FIT)])
        monkeypatch.setattr(import_routes, "refuse_while_pending", AsyncMock())
        take_back = blob_store.delete
        finished = False

        async def finishing_first(key: str) -> None:
            nonlocal finished
            if not finished:
                finished = True
                async with async_sessions() as device:
                    await discard(device, diver, winner["uuid"], LogbookImportStatus.PENDING)
            await take_back(key)

        monkeypatch.setattr(blob_store, "delete", finishing_first)

        refused = await _refusal(upload(async_db, diver, [("dive.json", OCEAN_JSON)]))

        assert finished
        assert refused.status_code == 409 and winner["uuid"] not in str(refused.detail)
        assert await _rows(async_db, diver) == []
        assert list(blob_store.iter_keys()) == [], "the loser takes back what it wrote"

    @pytest.mark.asyncio
    async def test_any_session_of_the_account_reads_the_same_review(
        self, async_db: AsyncSession, async_sessions: async_sessionmaker[AsyncSession], db: Session
    ) -> None:
        diver = create_user(db)
        body = await upload(async_db, diver, [("dive.fit", OCEAN_FIT)])

        async with async_sessions() as another:
            assert await _pending(another, diver) == body
            log = await _notes(another, diver, body["uuid"])

        LogbookImportNotes.model_validate(log)
        assert [row["uuid"] for row in log["dives"]] == [row["uuid"] for row in body["dives"]]

    @pytest.mark.asyncio
    async def test_someone_else_s_import_is_absent(self, async_db: AsyncSession, db: Session) -> None:
        diver, stranger = create_user(db), create_user(db)
        body = await upload(async_db, diver, [("dive.fit", OCEAN_FIT)])

        refused = await _refusal(
            import_routes.read_logbook_import(uuid=body["uuid"], current_user=caller(stranger), db=async_db)
        )

        assert refused.status_code == 404
        assert (await _refusal(_pending(async_db, stranger))).status_code == 404

    @pytest.mark.asyncio
    async def test_a_stored_review_is_served_as_it_was_stored(self, async_db: AsyncSession, db: Session) -> None:
        """An earlier build's row answers: nothing validates it against today's schemas."""
        diver = create_user(db)
        body = await upload(async_db, diver, [("dive.fit", OCEAN_FIT)])
        [row] = await _rows(async_db, diver)
        row.review = {**row.review, "dives": [{"from_an_earlier_build": True}]}
        await async_db.commit()

        assert (await _pending(async_db, diver))["dives"] == [{"from_an_earlier_build": True}]
        assert body["dives"] != [{"from_an_earlier_build": True}]

    @pytest.mark.asyncio
    async def test_the_numbering_is_the_logbook_s_before_the_import(self, async_db: AsyncSession, db: Session) -> None:
        diver = create_user(db)

        body = await upload(async_db, diver, [("dive.fit", OCEAN_FIT)])

        assert body["numbering"]["total_dives"] == 0


class TestTheLog:
    @staticmethod
    def _with_a_dive_it_cannot_write(document: bytes) -> bytes:
        logbook = json.loads(document)
        logbook["dives"].append({"uuid": str(uuid_pkg.uuid4()), "max_depth": 12.5})
        return json.dumps(logbook).encode()

    @pytest.mark.asyncio
    async def test_a_pending_import_s_rows_say_what_the_review_says(self, async_db: AsyncSession, db: Session) -> None:
        diver = create_user(db)
        document = self._with_a_dive_it_cannot_write(_logbook({}))

        review = await upload(async_db, diver, [("log.divejson", document)])
        log = await _notes(async_db, diver, review["uuid"])

        LogbookImportNotes.model_validate(log)
        rows = [(row["uuid"], row["outcome"], row["reason"]) for row in log["dives"]]
        assert rows == [(row["uuid"], row["outcome"], row["reason"]) for row in review["dives"]]
        assert sorted(row["outcome"] for row in log["dives"]) == ["new", "skipped"]
        [skipped] = [row for row in log["dives"] if row["outcome"] == "skipped"]
        assert "start time" in skipped["reason"]

    @pytest.mark.asyncio
    async def test_an_applied_import_s_rows_say_what_the_apply_settled(
        self, async_db: AsyncSession, db: Session
    ) -> None:
        diver = create_user(db)
        await upload_and_apply(async_db, diver, [("dive.fit", OCEAN_FIT)])
        review = await upload(async_db, diver, [("dive.json", OCEAN_JSON)])
        [pending] = (await _notes(async_db, diver, review["uuid"]))["dives"]
        assert (pending["outcome"], pending["reason"]) == ("modified", None)
        await _delete_dives(async_db, Dive.user_id == diver.id)

        await apply(async_db, diver, review["uuid"])
        log = await _notes(async_db, diver, review["uuid"])

        LogbookImportNotes.model_validate(log)
        [row] = log["dives"]
        assert (row["outcome"], row["reason"]) == ("new", None)
        assert row["uuid"] != pending["uuid"]
        assert ImportNoteCode.REVIEW_UNSHOWN.value in {note["code"] for note in row["notes"]}


class TestTheLifetimes:
    @pytest.mark.asyncio
    async def test_a_pending_import_past_its_lifetime_is_gone_and_blocks_nothing(
        self, async_db: AsyncSession, db: Session
    ) -> None:
        diver = create_user(db)
        old = await upload(async_db, diver, [("dive.fit", OCEAN_FIT)])
        [held] = [file.storage_key for file in await _files(async_db, diver)]
        await _age(async_db, diver)

        assert (await _refusal(_pending(async_db, diver))).status_code == 404
        assert (await _refusal(apply(async_db, diver, old["uuid"]))).status_code == 404

        fresh = await upload(async_db, diver, [("dive.json", OCEAN_JSON)])

        assert fresh["uuid"] != old["uuid"]
        assert not await blob_store.has(held)
        assert [row.uuid for row in await _rows(async_db, diver)] == [uuid_pkg.UUID(fresh["uuid"])]

    @pytest.mark.asyncio
    async def test_an_upload_leaves_an_import_applied_as_it_clears_it(
        self,
        async_db: AsyncSession,
        async_sessions: async_sessionmaker[AsyncSession],
        db: Session,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The upload read the row pending and expired; the apply that took it in its last moments
        commits before the upload's `DELETE` reaches it."""
        diver = create_user(db)
        old = await upload(async_db, diver, [("dive.fit", OCEAN_FIT)])
        [held] = [file.storage_key for file in await _files(async_db, diver)]
        await _age(async_db, diver)
        read_keys = imports._file_keys

        async def applied_after(session: AsyncSession, import_id: int) -> list[str]:
            keys = await read_keys(session, import_id)
            async with async_sessions() as device:
                await device.execute(
                    update(LogbookImport)
                    .where(LogbookImport.id == import_id)
                    .values(status=LogbookImportStatus.APPLIED.value, expires_at=datetime.now(UTC) + timedelta(days=1))
                )
                await device.commit()
            return keys

        monkeypatch.setattr(imports, "_file_keys", applied_after)

        fresh = await upload(async_db, diver, [("dive.json", OCEAN_JSON)])

        assert [str(row.uuid) for row in await _rows(async_db, diver)] == [old["uuid"], fresh["uuid"]]
        assert await blob_store.has(held), "what the apply left is the apply's to delete"

    @pytest.mark.asyncio
    async def test_the_purge_takes_the_files_of_exactly_the_imports_it_takes(
        self,
        async_db: AsyncSession,
        async_sessions: async_sessionmaker[AsyncSession],
        db: Session,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An apply lands between the purge's choice of rows and its `DELETE`, which would otherwise
        make a different choice of its own: the row past the batch, whose keys nobody read."""
        await purge_expired_logbook_imports({})
        now = datetime.now(UTC)
        held = {}
        for diver in (create_user(db), create_user(db), create_user(db)):
            key = blob_store.new_key(imports.KEY_KIND, sha256="e" * 64)
            await blob_store.put(key, b"held")
            held[create_logbook_import(db, diver, storage_key=key).id] = key
        await async_db.execute(
            update(LogbookImport).where(LogbookImport.id.in_(held)).values(expires_at=now - timedelta(days=1))
        )
        await async_db.commit()
        execute = async_db.execute

        async def applied_before_a_delete(statement: Any, *args: Any, **kwargs: Any) -> Any:
            if isinstance(statement, Delete):
                async with async_sessions() as device:
                    first = select(LogbookImport.id).where(LogbookImport.expires_at < now).limit(1).scalar_subquery()
                    await device.execute(
                        update(LogbookImport)
                        .where(LogbookImport.id == first)
                        .values(status=LogbookImportStatus.APPLIED.value, expires_at=now + timedelta(days=1))
                    )
                    await device.commit()
            return await execute(statement, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(async_db, "execute", applied_before_a_delete)
            went = await imports.purge_expired(async_db, now=now, limit=2)

        standing = set((await async_db.execute(select(LogbookImport.id).where(LogbookImport.id.in_(held)))).scalars())
        assert went == 1 and len(standing) == 2
        assert {id_: await blob_store.has(key) for id_, key in held.items()} == {id_: id_ in standing for id_ in held}

    @pytest.mark.asyncio
    async def test_the_cron_deletes_what_has_expired_with_its_files(self, async_db: AsyncSession, db: Session) -> None:
        diver, other = create_user(db), create_user(db)
        await upload(async_db, diver, [("dive.fit", OCEAN_FIT)])
        await upload(async_db, other, [("dive.fit", OCEAN_FIT)])
        [held], [kept] = await _files(async_db, diver), await _files(async_db, other)
        await _age(async_db, diver)

        await purge_expired_logbook_imports({})

        assert await _rows(async_db, diver) == [] and await _files(async_db, diver) == []
        assert not await blob_store.has(held.storage_key)
        assert await blob_store.has(kept.storage_key)

    @pytest.mark.asyncio
    async def test_a_blank_lifetime_keeps_a_pending_import(
        self, async_db: AsyncSession, db: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "IMPORT_PENDING_LIFETIME_HOURS", None)
        diver = create_user(db)

        body = await upload(async_db, diver, [("dive.fit", OCEAN_FIT)])
        await async_db.execute(
            update(LogbookImport)
            .where(LogbookImport.user_id == diver.id)
            .values(created_at=datetime.now(UTC) - timedelta(days=2))
        )
        await async_db.commit()
        await purge_expired_logbook_imports({})

        assert body["expires_at"] is None
        assert (await _pending(async_db, diver))["uuid"] == body["uuid"]

    @pytest.mark.asyncio
    async def test_the_lifetime_sets_the_expiry(
        self, async_db: AsyncSession, db: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "IMPORT_PENDING_LIFETIME_HOURS", 3)
        monkeypatch.setattr(settings, "IMPORT_HISTORY_RETENTION_DAYS", 2)
        diver = create_user(db)

        pending = await upload(async_db, diver, [("dive.fit", OCEAN_FIT)])
        applied = await apply(async_db, diver, pending["uuid"])

        def moment(value: str) -> datetime:
            return datetime.fromisoformat(value)

        assert moment(pending["expires_at"]) - moment(pending["created_at"]) == timedelta(hours=3)
        assert moment(applied["expires_at"]) - moment(applied["applied_at"]) == timedelta(days=2)

    @pytest.mark.parametrize("name", ["IMPORT_PENDING_LIFETIME_HOURS", "IMPORT_HISTORY_RETENTION_DAYS"])
    def test_a_lifetime_of_zero_refuses_startup_naming_the_setting(self, name: str) -> None:
        with pytest.raises(ValidationError, match=name):
            _settings_with(name, 0)

    @pytest.mark.parametrize("name", ["IMPORT_PENDING_LIFETIME_HOURS", "IMPORT_HISTORY_RETENTION_DAYS"])
    def test_a_blank_lifetime_reads_as_no_limit(self, name: str) -> None:
        assert getattr(_settings_with(name, ""), name) is None


class TestTheApply:
    @pytest.mark.asyncio
    async def test_it_writes_what_the_review_showed_and_lets_the_upload_go(
        self, async_db: AsyncSession, db: Session
    ) -> None:
        diver = create_user(db)
        review = await upload(async_db, diver, [("dive.fit", OCEAN_FIT), ("dive.json", OCEAN_JSON)])
        held = [file.storage_key for file in await _files(async_db, diver)]

        applied = await apply(async_db, diver, review["uuid"])

        assert applied["status"] == "applied" and applied["applied_at"]
        [row] = applied["dives"]
        assert (row["outcome"], row["uuid"]) == ("new", review["dives"][0]["uuid"])
        assert row["dive"] == review["dives"][0]["dive"]
        stored = await async_db.scalar(select(Dive).where(Dive.user_id == diver.id))
        assert stored is not None and str(stored.uuid) == row["uuid"]
        assert await _files(async_db, diver) == []
        assert not any([await blob_store.has(key) for key in held])
        kept = await async_db.scalars(select(DiveFile.storage_key).where(DiveFile.user_id == diver.id))
        assert all([await blob_store.has(key) for key in kept.all()])
        assert (
            await async_db.scalar(select(func.count()).select_from(DiveFile).where(DiveFile.user_id == diver.id))
        ) == 2
        LogbookImportRead.model_validate(applied)

    @pytest.mark.asyncio
    async def test_no_transaction_is_open_across_the_held_files(
        self, async_db: AsyncSession, db: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """They may be the whole request bound, and a connection idle in a transaction for that
        long is the pool exhaustion `release_read_transaction` exists to prevent."""
        diver = create_user(db)
        review = await upload(async_db, diver, [("dive.fit", OCEAN_FIT)])
        await async_db.rollback()
        read = import_routes.held_parts
        open_while_reading: list[bool] = []

        async def reading(files: Any) -> Any:
            open_while_reading.append(async_db.in_transaction())
            return await read(files)

        monkeypatch.setattr(import_routes, "held_parts", reading)

        await apply(async_db, diver, review["uuid"])

        assert open_while_reading == [False]

    @pytest.mark.asyncio
    async def test_an_apply_that_loses_its_files_to_another_device_says_what_became_of_them(
        self, async_db: AsyncSession, async_sessions: async_sessionmaker[AsyncSession], db: Session, monkeypatch: Any
    ) -> None:
        diver = create_user(db)
        review = await upload(async_db, diver, [("dive.fit", OCEAN_FIT)])
        read = import_routes.held_parts

        async def another_device_first(files: Any) -> Any:
            async with async_sessions() as another:
                monkeypatch.setattr(import_routes, "held_parts", read)
                await apply(another, diver, review["uuid"])
            return await read(files)

        monkeypatch.setattr(import_routes, "held_parts", another_device_first)

        assert (await _refusal(apply(async_db, diver, review["uuid"]))).status_code == 409

    @pytest.mark.asyncio
    async def test_an_apply_over_its_budget_reads_nothing(
        self, async_db: AsyncSession, db: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A refused apply stays pending, so a retry would otherwise repeat the whole pass freely."""
        diver = create_user(db)
        review = await upload(async_db, diver, [("dive.fit", OCEAN_FIT)])
        monkeypatch.setattr(import_routes, "enforce_rate_limit", AsyncMock(side_effect=RateLimitException("Too many")))
        read = AsyncMock()
        monkeypatch.setattr(import_routes, "held_parts", read)

        assert (await _refusal(apply(async_db, diver, review["uuid"]))).status_code == 429
        read.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_applying_twice_is_a_conflict(self, async_db: AsyncSession, db: Session) -> None:
        diver = create_user(db)
        review = await upload(async_db, diver, [("dive.fit", OCEAN_FIT)])
        await apply(async_db, diver, review["uuid"])

        assert (await _refusal(apply(async_db, diver, review["uuid"]))).status_code == 409

    @pytest.mark.asyncio
    async def test_the_caches_are_dropped_after_the_commit(self, async_db: AsyncSession, db: Session) -> None:
        diver = create_user(db)

        await upload_and_apply(async_db, diver, [("dive.fit", OCEAN_FIT)])

        import_routes.invalidate_dive_caches.assert_awaited_once_with(diver.id)  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    async def test_the_upload_leaves_the_slot_free_once_applied(self, async_db: AsyncSession, db: Session) -> None:
        diver = create_user(db)
        await upload_and_apply(async_db, diver, [("dive.fit", OCEAN_FIT)])

        again = await upload(async_db, diver, [("dive.json", OCEAN_JSON)])

        assert again["status"] == "pending"
        assert (await _pending(async_db, diver))["uuid"] == again["uuid"]


class TestDiscardingAndTheHistory:
    @pytest.mark.asyncio
    async def test_a_discard_takes_the_import_and_its_files(self, async_db: AsyncSession, db: Session) -> None:
        diver = create_user(db)
        review = await upload(async_db, diver, [("dive.fit", OCEAN_FIT)])
        [held] = await _files(async_db, diver)

        await discard(async_db, diver, review["uuid"], LogbookImportStatus.PENDING)

        assert await _rows(async_db, diver) == []
        assert not await blob_store.has(held.storage_key)

    @pytest.mark.asyncio
    async def test_a_discard_sent_from_a_review_another_device_applied_deletes_nothing(
        self, async_db: AsyncSession, db: Session
    ) -> None:
        diver = create_user(db)
        applied = await upload_and_apply(async_db, diver, [("dive.fit", OCEAN_FIT)])

        refused = await _refusal(discard(async_db, diver, applied["uuid"], LogbookImportStatus.PENDING))

        assert refused.status_code == 409
        assert [row.status for row in await _rows(async_db, diver)] == ["applied"]

    @pytest.mark.asyncio
    async def test_the_history_lists_applied_imports_newest_first(self, async_db: AsyncSession, db: Session) -> None:
        diver = create_user(db)
        first = await upload_and_apply(async_db, diver, [("one.json", _logbook({}))])
        second = await upload_and_apply(
            async_db,
            diver,
            [
                (
                    "two.json",
                    _logbook({"started_at": "2026-05-01T14:00:00+02:00"}, {"started_at": "2026-05-02T10:00:00+02:00"}),
                )
            ],
        )
        await upload(async_db, diver, [("three.json", _logbook({"started_at": "2026-05-03T10:00:00+02:00"}))])

        history = await _history(async_db, diver)

        assert [str(row["uuid"]) for row in history["data"]] == [second["uuid"], first["uuid"]]
        assert history["total_count"] == 2
        assert history["data"][0]["counts"] == {"new": 2}

    @pytest.mark.asyncio
    async def test_an_expired_applied_import_is_neither_listed_nor_read(
        self, async_db: AsyncSession, db: Session
    ) -> None:
        diver = create_user(db)
        applied = await upload_and_apply(async_db, diver, [("one.json", _logbook({}))])
        await _age(async_db, diver)

        assert (await _history(async_db, diver))["data"] == []
        refused = await _refusal(
            import_routes.read_logbook_import(uuid=applied["uuid"], current_user=caller(diver), db=async_db)
        )
        assert refused.status_code == 404

    @pytest.mark.asyncio
    async def test_deleting_an_applied_import_leaves_its_dives(self, async_db: AsyncSession, db: Session) -> None:
        diver = create_user(db)
        applied = await upload_and_apply(async_db, diver, [("one.json", _logbook({}))])

        await discard(async_db, diver, applied["uuid"], LogbookImportStatus.APPLIED)

        assert (await _history(async_db, diver))["data"] == []
        assert await async_db.scalar(select(func.count()).select_from(Dive).where(Dive.user_id == diver.id)) == 1

    @pytest.mark.asyncio
    async def test_a_blank_retention_keeps_an_applied_import(
        self, async_db: AsyncSession, db: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "IMPORT_HISTORY_RETENTION_DAYS", None)
        diver = create_user(db)

        applied = await upload_and_apply(async_db, diver, [("one.json", _logbook({}))])
        await purge_expired_logbook_imports({})

        assert applied["expires_at"] is None
        assert len((await _history(async_db, diver))["data"]) == 1


class TestAppliedAsReviewed:
    """Decision of the review: what the diver approved persists, even where the rows moved."""

    @pytest.mark.asyncio
    async def test_an_edit_made_since_the_review_gives_way_to_the_reviewed_value(
        self, async_db: AsyncSession, db: Session
    ) -> None:
        diver = create_user(db)
        await upload_and_apply(async_db, diver, [("dive.fit", OCEAN_FIT)])
        review = await upload(async_db, diver, [("dive.json", OCEAN_JSON)])
        [row] = review["dives"]
        assert row["outcome"] == "modified"
        values = [
            change
            for change in row["changes"]
            if change["member"].startswith("mixtures/") and change["member"].endswith("_pressure")
        ]
        assert values, "the fixture's JSON should fill the pressures the FIT left blank"
        dive_id = await async_db.scalar(select(Dive.id).where(Dive.user_id == diver.id))
        assert dive_id is not None
        # An edit through the form replaces the list row by row, and here gives each listed member
        # a value of its own: a fill writes blanks, so only the reconciliation can bring `after` back.
        mixtures = (
            await async_db.scalars(select(DiveMixture).where(DiveMixture.dive_id == dive_id).order_by(DiveMixture.id))
        ).all()
        edited: list[dict[str, Any]] = [
            {name: getattr(mixture, name) for name in ("oxygen", "helium", "volume", "gas_number")}
            for mixture in mixtures
        ]
        for change in values:
            _, index, member = change["member"].split("/")
            edited[int(index)][member] = change["after"] - 10
        await replace_mixtures_for_dive(
            db=async_db, dive_id=dive_id, mixtures=[DiveMixtureCreate(**cylinder) for cylinder in edited]
        )
        await async_db.execute(update(Dive).where(Dive.id == dive_id).values(max_depth=11.5))
        await async_db.commit()

        applied = await apply(async_db, diver, review["uuid"])

        assert [one["outcome"] for one in applied["dives"]] == ["modified"]
        stored = (
            await async_db.scalars(
                select(DiveMixture)
                .where(DiveMixture.dive_id == dive_id)
                .order_by(DiveMixture.id)
                .execution_options(populate_existing=True)
            )
        ).all()
        for change in values:
            _, index, member = change["member"].split("/")
            assert getattr(stored[int(index)], member) == change["after"]
        depth = await async_db.scalar(select(Dive.max_depth).where(Dive.id == dive_id))
        assert depth == 11.5, "the review did not list it, so the edit stands"

    @pytest.mark.asyncio
    async def test_a_cylinder_list_reshaped_since_is_a_note_rather_than_a_write_onto_another_cylinder(
        self, async_db: AsyncSession, db: Session
    ) -> None:
        diver = create_user(db)
        await upload_and_apply(async_db, diver, [("dive.fit", OCEAN_FIT)])
        review = await upload(async_db, diver, [("dive.json", OCEAN_JSON)])
        dive_id = await async_db.scalar(select(Dive.id).where(Dive.user_id == diver.id))
        assert dive_id is not None
        reshaped = len(review["dives"][0]["dive"]["mixtures"]) + 1
        await replace_mixtures_for_dive(
            db=async_db, dive_id=dive_id, mixtures=[DiveMixtureCreate(oxygen=0.5) for _ in range(reshaped)]
        )
        await async_db.commit()

        applied = await apply(async_db, diver, review["uuid"])

        stored = (await async_db.scalars(select(DiveMixture.oxygen).where(DiveMixture.dive_id == dive_id))).all()
        assert stored == [0.5] * reshaped
        assert applied["dives"][0]["outcome"] == "modified"
        [row] = (await _notes(async_db, diver, review["uuid"]))["dives"]
        assert ImportNoteCode.REVIEW_NOT_HELD.value in {note["code"] for note in row["notes"]}

    @pytest.mark.asyncio
    async def test_a_pair_of_members_lands_together_past_what_the_diver_edited(self, db: Session) -> None:
        """200/50 over 300/250 written one member at a time would break the order `CHECK`
        between the two statements."""
        reviewed = {"mixtures": [{"gas_number": 0}], "recordings": []}
        stored = {
            "mixtures": [
                {
                    "id": 7,
                    "gas_number": 0,
                    "start_pressure": 300.0,
                    "end_pressure": 250.0,
                    "oxygen": None,
                    "helium": None,
                    "volume": None,
                }
            ],
            "recordings": [],
        }
        session = AsyncMock()
        changes = [
            {"member": "mixtures/0/start_pressure", "before": None, "after": 200.0},
            {"member": "mixtures/0/end_pressure", "before": None, "after": 50.0},
        ]

        held = await hold_reviewed_values(session, reviewed=reviewed, changes=changes, stored=stored)

        session.execute.assert_awaited_once()
        assert session.execute.await_args is not None
        written = session.execute.await_args.args[0].compile().params
        assert (written["start_pressure"], written["end_pressure"]) == (200.0, 50.0)
        assert (held.wrote, held.moved) == (True, [])

    @pytest.mark.asyncio
    async def test_a_value_the_row_can_no_longer_hold_is_a_note_and_not_a_refused_apply(self, db: Session) -> None:
        """Oxygen 32 beside helium the diver set to 80 is a row the table refuses, and a refusal
        here would fail the apply on every retry."""
        reviewed = {"mixtures": [{"gas_number": 0}], "recordings": []}
        stored = {
            "mixtures": [
                {
                    "id": 7,
                    "gas_number": 0,
                    "start_pressure": None,
                    "end_pressure": None,
                    "oxygen": None,
                    "helium": 80.0,
                    "volume": None,
                }
            ],
            "recordings": [],
        }
        session = AsyncMock()
        changes = [{"member": "mixtures/0/oxygen", "before": None, "after": 32.0}]

        held = await hold_reviewed_values(session, reviewed=reviewed, changes=changes, stored=stored)

        session.execute.assert_not_awaited()
        assert held.wrote is False and len(held.moved) == 1

    @pytest.mark.asyncio
    async def test_gradient_factors_past_each_other_are_a_note(self, db: Session) -> None:
        recording = {"uuid": str(uuid_pkg.uuid4()), "deco_model": {"gf_low": None, "gf_high": 30}}
        session = AsyncMock()
        changes = [{"member": "recordings/0/deco_model/gf_low", "before": None, "after": 40}]

        held = await hold_reviewed_values(
            session,
            reviewed={"mixtures": [], "recordings": [recording]},
            changes=changes,
            stored={"mixtures": [], "recordings": [recording]},
        )

        session.execute.assert_not_awaited()
        assert held.wrote is False and len(held.moved) == 1

    @pytest.mark.parametrize(
        "first_start",
        [
            pytest.param("2026-08-01T12:00:00+00:00", id="the gone dive sorts ahead"),
            pytest.param("2026-08-01T08:00:00+00:00", id="the gone dive sorts behind"),
        ],
    )
    @pytest.mark.asyncio
    async def test_a_dive_partly_on_a_gone_dive_is_one_new_dive_holding_all_of_it(
        self, async_db: AsyncSession, db: Session, first_start: str
    ) -> None:
        """One document dive, one recording on a stored dive and one of its own: once the stored
        dive goes, the whole of it is one new dive, and the two rows the review showed are its
        one row."""
        diver = create_user(db)
        stored = _recording("A1", first_start)
        await upload_and_apply(
            async_db, diver, [("stored.divejson", _logbook({"started_at": first_start, "recordings": [stored]}))]
        )
        start = "2026-08-01T10:00:00+00:00"
        # Its own recording's line is not the stored one's, which would make it the same dive.
        own = _recording("B2", start) | {
            "profile": {"depth": {"times": [0, 1_200_000, 1_740_000], "values": [0, 1800, 0]}}
        }
        partly = _logbook({"started_at": start, "recordings": [own, stored]})
        review = await upload(async_db, diver, [("partly.divejson", partly)])
        assert "new" in {row["outcome"] for row in review["dives"]} and len(review["dives"]) == 2
        await _delete_dives(async_db, Dive.user_id == diver.id)

        applied = await apply(async_db, diver, review["uuid"])

        assert [(row["outcome"], row["reason"]) for row in applied["dives"]] == [("new", None)]
        assert (await _rows(async_db, diver))[-1].counts == {"new": 1}
        [live] = (await async_db.execute(select(Dive.id).where(Dive.user_id == diver.id))).scalars()
        recordings = select(func.count()).select_from(DiveRecording).where(DiveRecording.dive_id == live)
        assert await async_db.scalar(recordings) == 2
        [log] = (await _notes(async_db, diver, review["uuid"]))["dives"]
        said = [note["code"] for note in log["notes"]]
        assert said.count(ImportNoteCode.REVIEW_UNSHOWN.value) == 1
        assert ImportNoteCode.REVIEW_OVERTAKEN.value not in said

    @pytest.mark.asyncio
    async def test_a_gone_dive_two_files_reached_is_one_new_row(self, async_db: AsyncSession, db: Session) -> None:
        """The dive was deleted, its file with it: the held copy of that file is stored on the
        new dive, and the second file joins it."""
        diver = create_user(db)
        await upload_and_apply(async_db, diver, [("dive.fit", OCEAN_FIT)])
        review = await upload(async_db, diver, [("dive.fit", OCEAN_FIT), ("dive.json", OCEAN_JSON)])
        assert [row["outcome"] for row in review["dives"]] == ["modified"]
        await _delete_dives(async_db, Dive.user_id == diver.id)

        applied = await apply(async_db, diver, review["uuid"])

        assert [row["outcome"] for row in applied["dives"]] == ["new"]
        assert (await _rows(async_db, diver))[-1].counts == {"new": 1}
        assert len((await _notes(async_db, diver, review["uuid"]))["dives"]) == 1
        [live] = (await async_db.execute(select(Dive.id).where(Dive.user_id == diver.id))).scalars()
        held = select(func.count()).select_from(DiveFile).where(DiveFile.user_id == diver.id)
        assert await async_db.scalar(held) == 2
        assert await async_db.scalar(held.where(DiveFile.dive_id == live)) == 2

    @pytest.mark.asyncio
    async def test_a_recording_value_is_held_by_the_recording_s_uuid(self, async_db: AsyncSession, db: Session) -> None:
        diver = create_user(db)
        await upload_and_apply(async_db, diver, [("dive.fit", OCEAN_FIT)])
        review = await upload(async_db, diver, [("dive.json", OCEAN_JSON)])
        [row] = review["dives"]
        filled = [change for change in row["changes"] if change["member"].startswith("recordings/0/device/")]
        assert filled, "the fixture's JSON should fill a device member the FIT left blank"
        change = filled[0]
        column = DEVICE_COLUMNS[change["member"].rsplit("/", 1)[1]]
        await async_db.execute(
            update(DiveRecording).values({column: "Edited since"}).where(DiveRecording.user_id == diver.id)
        )
        await async_db.commit()

        await apply(async_db, diver, review["uuid"])

        recording = await async_db.scalar(
            select(DiveRecording).where(DiveRecording.user_id == diver.id).execution_options(populate_existing=True)
        )
        assert recording is not None and getattr(recording, column) == change["after"]

    @pytest.mark.parametrize("second", ["dive.json", "dive.fit"], ids=["modified", "unchanged"])
    @pytest.mark.asyncio
    async def test_a_reviewed_dive_deleted_since_is_a_new_dive(
        self, async_db: AsyncSession, db: Session, second: str
    ) -> None:
        """Deleted through the api between the review and the Import: the file's dive is what any
        import makes of it, a new dive, and its row reads that dive and says the review did not
        show it."""
        # A FIT gives its dive no id, so the importer derives one from the file's digest and
        # every account importing this fixture derives the same one. Held by another account,
        # it is remapped on every import, so the new dive cannot come back at the reviewed
        # uuid. Seeded here rather than left to whichever test imported it earlier in the worker.
        await upload_and_apply(async_db, create_user(db), [("dive.fit", OCEAN_FIT)])
        diver = create_user(db)
        await upload_and_apply(async_db, diver, [("dive.fit", OCEAN_FIT)])
        review = await upload(async_db, diver, [(second, OCEAN_JSON if second == "dive.json" else OCEAN_FIT)])
        [reviewed] = review["dives"]
        gone = await async_db.scalar(select(Dive.id).where(Dive.user_id == diver.id))
        assert gone is not None
        await dive_files_module.delete_dive(async_db, dive_id=gone)
        await async_db.commit()

        applied = await apply(async_db, diver, review["uuid"])

        [row] = applied["dives"]
        assert (row["outcome"], row["reason"], row["changes"]) == ("new", None, [])
        assert row["uuid"] != reviewed["uuid"]
        [live] = (await async_db.execute(select(Dive.uuid).where(Dive.user_id == diver.id))).scalars()
        assert row["uuid"] == str(live) == row["dive"]["uuid"]
        kept = await async_db.scalar(select(func.count()).select_from(DiveFile).where(DiveFile.user_id == diver.id))
        assert kept == 1, "the file is the new dive's"
        [log] = (await _notes(async_db, diver, review["uuid"]))["dives"]
        assert ImportNoteCode.REVIEW_UNSHOWN.value in {note["code"] for note in log["notes"]}

    async def _merged_away_since(
        self, async_db: AsyncSession, db: Session, diver: User, *, with_the_survivor: bool
    ) -> tuple[dict[str, Any], Dive, int]:
        """A reviewed dive, modified by the review's file, merged since into an earlier dive -
        whose own row the review holds too where `with_the_survivor` says so."""
        await upload_and_apply(async_db, diver, [("dive.fit", OCEAN_FIT)])
        reviewed_dive = await async_db.scalar(select(Dive).where(Dive.user_id == diver.id))
        assert reviewed_dive is not None
        reviewed_id, reviewed_uuid = reviewed_dive.id, str(reviewed_dive.uuid)
        survivor = create_dive(db, diver)
        create_dive_recording(db, diver, survivor)
        earlier = {"start_time": reviewed_dive.start_time - timedelta(minutes=5), "utc_offset_minutes": 120}
        db.execute(update(Dive).where(Dive.id == survivor.id).values(**earlier))
        db.execute(update(DiveRecording).where(DiveRecording.dive_id == survivor.id).values(**earlier))
        db.commit()
        files = [("dive.json", OCEAN_JSON)]
        if with_the_survivor:
            files.append(("survivor.divejson", _logbook({}, uuid=survivor.uuid)))
        review = await upload(async_db, diver, files)
        reviewed = {row["uuid"]: row["outcome"] for row in review["dives"]}
        assert reviewed[reviewed_uuid] == "modified"
        assert (str(survivor.uuid) in reviewed) is with_the_survivor
        first = await _internal(async_db, survivor.id)
        second = await _internal(async_db, reviewed_id)
        await merge_dives(async_db, [first, second])
        await async_db.commit()
        return review, survivor, reviewed_id

    @pytest.mark.parametrize("with_the_survivor", [False, True], ids=["alone", "beside the survivor's row"])
    @pytest.mark.asyncio
    async def test_a_reviewed_dive_merged_away_since_goes_to_the_merged_dive(
        self, async_db: AsyncSession, db: Session, with_the_survivor: bool
    ) -> None:
        """Its file goes where any import takes it, to the dive it was merged into, and the dive
        has one row: the survivor's, holding the files of both rows the review showed."""
        diver = create_user(db)
        review, survivor, _ = await self._merged_away_since(async_db, db, diver, with_the_survivor=with_the_survivor)

        applied = await apply(async_db, diver, review["uuid"])

        [row] = applied["dives"]
        assert row["uuid"] == str(survivor.uuid)
        assert row["outcome"] in {"modified", "unchanged"}
        assert sorted(row["members"]) == list(range(len(review["members"])))
        assert (await _rows(async_db, diver))[-1].counts == {row["outcome"]: 1}
        [log] = (await _notes(async_db, diver, review["uuid"]))["dives"]
        assert [note["code"] for note in log["notes"]].count(ImportNoteCode.REVIEW_UNSHOWN.value) == 1
        live = select(func.count()).select_from(Dive).where(Dive.user_id == diver.id)
        assert await async_db.scalar(live) == 1
        json_digest = hashlib.sha256(OCEAN_JSON).hexdigest()
        on = await async_db.scalar(
            select(DiveFile.dive_id).where(DiveFile.user_id == diver.id, DiveFile.sha256 == json_digest)
        )
        assert on == survivor.id

    @pytest.mark.asyncio
    async def test_a_reviewed_value_is_never_written_to_a_dive_the_review_did_not_show(
        self, async_db: AsyncSession, db: Session
    ) -> None:
        """The review held the merged-away dive's values; the survivor is not held to them."""
        diver = create_user(db)
        review, survivor, _ = await self._merged_away_since(async_db, db, diver, with_the_survivor=False)
        [reviewed] = review["dives"]
        await async_db.execute(update(Dive).where(Dive.id == survivor.id).values(notes="the survivor's own"))
        await async_db.commit()
        held: list[Any] = []
        real = imports.hold_reviewed_values

        async def spy(*args: Any, **kwargs: Any) -> Any:
            held.append(kwargs)
            return await real(*args, **kwargs)

        imports.hold_reviewed_values = spy  # type: ignore[assignment]
        try:
            await apply(async_db, diver, review["uuid"])
        finally:
            imports.hold_reviewed_values = real  # type: ignore[assignment]

        assert held == [], "no row was held to the review"
        notes = await async_db.scalar(
            select(Dive.notes).where(Dive.id == survivor.id).execution_options(populate_existing=True)
        )
        assert notes == "the survivor's own"
        assert reviewed["changes"], "the review had values to hold"

    @pytest.mark.asyncio
    async def test_a_gone_dive_s_row_whose_file_can_no_longer_be_read_is_skipped_saying_so(
        self, async_db: AsyncSession, db: Session
    ) -> None:
        diver = create_user(db)
        await upload_and_apply(async_db, diver, [("dive.fit", OCEAN_FIT)])
        review = await upload(async_db, diver, [("dive.json", OCEAN_JSON), ("other.divejson", _logbook({}))])
        reviewed = next(row["uuid"] for row in review["dives"] if row["outcome"] == "modified")
        await _delete_dives(async_db, Dive.user_id == diver.id)
        [held] = [file for file in await _files(async_db, diver) if file.filename == "dive.json"]
        await blob_store.put(held.storage_key, UNREADABLE)

        applied = await apply(async_db, diver, review["uuid"])

        row = next(row for row in applied["dives"] if row["uuid"] == reviewed)
        assert (row["outcome"], row["reason"]) == ("skipped", imports._UNREAD_SINCE)

    @pytest.mark.asyncio
    async def test_a_record_another_account_holds_is_written_at_the_uuid_the_review_showed(
        self, async_db: AsyncSession, db: Session
    ) -> None:
        taken = uuid_pkg.uuid4()
        document = _logbook({}, uuid=taken)
        await upload_and_apply(async_db, create_user(db), [("one.divejson", document)])
        diver = create_user(db)

        review = await upload(async_db, diver, [("one.divejson", document)])
        [reviewed] = review["dives"]
        applied = await apply(async_db, diver, review["uuid"])

        assert reviewed["outcome"] == "new" and reviewed["uuid"] != str(taken)
        assert [row["uuid"] for row in applied["dives"]] == [reviewed["uuid"]]
        stored = await async_db.scalar(select(Dive.uuid).where(Dive.user_id == diver.id))
        assert str(stored) == reviewed["uuid"]

    @pytest.mark.asyncio
    async def test_a_new_dive_that_reached_the_logbook_since_takes_the_outcome_of_the_dive_that_holds_it(
        self, async_db: AsyncSession, db: Session
    ) -> None:
        diver = create_user(db)
        document = _logbook({})
        review = await upload(async_db, diver, [("one.divejson", document)])
        with await load_import(parts_of(("copy.divejson", document))) as batch:
            await import_batch(async_db, user_id=diver.id, batch=batch, apply=True)
            await async_db.commit()

        applied = await apply(async_db, diver, review["uuid"])

        [row] = applied["dives"]
        assert (row["outcome"], row["uuid"]) == ("unchanged", review["dives"][0]["uuid"])
        [log] = (await _notes(async_db, diver, review["uuid"]))["dives"]
        assert ImportNoteCode.REVIEW_OVERTAKEN.value in {note["code"] for note in log["notes"]}
        assert await async_db.scalar(select(func.count()).select_from(Dive).where(Dive.user_id == diver.id)) == 1

    @pytest.mark.parametrize(
        "refused",
        [
            pytest.param(("b.fit", OCEAN_FIT[:40]), id="a FIT that does not convert"),
            pytest.param(("b.zip", "second archive"), id="a second full-export archive"),
        ],
    )
    @pytest.mark.asyncio
    async def test_a_refused_file_sorting_among_the_readable_ones_moves_no_row(
        self, async_db: AsyncSession, db: Session, refused: tuple[str, Any]
    ) -> None:
        """A refused file holds a row in the batch the upload reads and none in the batch the
        apply reads from what is stored, so a key by position would shift every row after it."""
        diver, stranger = create_user(db), create_user(db)
        foreign = _logbook({"started_at": "2026-05-03T10:00:00+02:00"})
        await upload_and_apply(async_db, stranger, [("c.divejson", foreign)])
        doomed = _logbook({"started_at": "2026-05-04T10:00:00+02:00"})
        await upload_and_apply(async_db, diver, [("d.divejson", doomed)])
        name, data = refused
        files = [("a.divejson", _logbook({})), ("c.divejson", foreign), ("d.divejson", doomed)]
        if data == "second archive":
            files = [("a.zip", _archive()), *files[1:], (name, _archive())]
        else:
            files.append((name, data))
        review = await upload(async_db, diver, files)
        assert any(member["refusal"] for member in review["members"])
        await _delete_dives(
            async_db, Dive.user_id == diver.id, Dive.uuid == uuid_pkg.UUID(json.loads(doomed)["dives"][0]["uuid"])
        )

        applied = await apply(async_db, diver, review["uuid"])

        by_uuid = {row["uuid"]: row for row in applied["dives"]}
        assert [row["uuid"] for row in applied["dives"]] == [row["uuid"] for row in review["dives"]]
        doomed_row = by_uuid[json.loads(doomed)["dives"][0]["uuid"]]
        assert doomed_row["outcome"] == "new", "a dive deleted since is a new dive under its uuid"
        written = await async_db.scalars(select(Dive.uuid).where(Dive.user_id == diver.id))
        assert {str(uuid) for uuid in written.all()} == {
            row["uuid"] for row in applied["dives"] if row["outcome"] == "new"
        }

    @pytest.mark.asyncio
    async def test_a_dive_the_review_has_no_row_for_names_its_file_in_the_review_s_members(
        self, async_db: AsyncSession, db: Session
    ) -> None:
        """The stored dive lost its recording and was moved off the file's time since, so the file
        makes a dive of its own, and the refused file ahead of it holds a place in the review's
        `members` and none in the apply's batch."""
        diver = create_user(db)
        await upload_and_apply(async_db, diver, [("dive.fit", OCEAN_FIT)])
        review = await upload(async_db, diver, [("a.divejson", b"{not json"), ("dive.json", OCEAN_JSON)])
        await async_db.execute(delete(DiveFile).where(DiveFile.user_id == diver.id))
        await async_db.execute(delete(DiveRecording).where(DiveRecording.user_id == diver.id))
        await async_db.execute(
            update(Dive).where(Dive.user_id == diver.id).values(start_time=Dive.start_time + timedelta(days=30))
        )
        await async_db.commit()

        applied = await apply(async_db, diver, review["uuid"])

        reviewed, extra = applied["dives"]
        assert reviewed["uuid"] == review["dives"][0]["uuid"]
        assert extra["outcome"] == "new" and extra["dive"]["uuid"] == extra["uuid"]
        assert [applied["members"][index]["name"] for index in extra["members"]] == ["dive.json"]
        written = await async_db.scalar(select(Dive.uuid).where(Dive.uuid == uuid_pkg.UUID(extra["uuid"])))
        assert str(written) == extra["uuid"], "the file is not lost"
        _, shown = (await _notes(async_db, diver, review["uuid"]))["dives"]
        assert (shown["uuid"], shown["outcome"]) == (extra["uuid"], "new")
        assert ImportNoteCode.REVIEW_UNSHOWN.value in {note["code"] for note in shown["notes"]}


class TestThePortrait:
    @pytest.mark.asyncio
    async def test_the_offer_is_a_file_of_the_import_and_goes_with_the_apply(
        self, async_db: AsyncSession, db: Session
    ) -> None:
        diver = create_user(db)

        review = await upload(async_db, diver, [("logbook.zip", _archive_with_a_portrait())])

        assert review["portrait"]["proposed"].startswith("data:image/webp;base64,")
        stored = (await _rows(async_db, diver))[0].review["portrait"]
        assert "proposed" not in stored, "the picture is in the store, not the column"
        roles = sorted(file.role for file in await _files(async_db, diver))
        assert roles == ["part", "portrait"]
        assert await _pending(async_db, diver) == review

        applied = await apply(async_db, diver, review["uuid"])

        assert applied["portrait"] is None and applied["check_in_details"] == []
        assert await _files(async_db, diver) == []


class TestTheShapeOfWhatIsStored:
    def test_the_stored_shape_is_pinned_beside_its_number(self) -> None:
        """A review is served as it was stored, so a change to a schema it embeds reaches rows no
        deploy rewrites. If this fails, bump `REVIEW_SHAPE`, make the call on the stored rows -
        migrate them or retire them - and only then write the new digest and number here."""
        assert (REVIEW_SHAPE, _shape_digest()) == (5, EMBEDDED_SHAPE)

    def test_a_change_of_wording_moves_nothing(self) -> None:
        first = _without_docs({"title": "A", "description": "x", "examples": [1], "properties": {"title": {}}})
        second = _without_docs({"title": "B", "description": "y", "examples": [2], "properties": {"title": {}}})

        assert first == second == {"properties": {"title": {}}}


class TestASiteReplacedWhileTheImportWaits:
    @pytest.mark.asyncio
    async def test_the_apply_links_the_record_and_brings_no_site_back_under_the_uuid(
        self, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        site = create_dive_site(db, diver)
        site_id, uuid = site.id, site.uuid
        record = create_commons_site(db)
        document = json.loads(_logbook({"site_uuids": [str(uuid)]}))
        document["sites"] = [{"uuid": str(uuid), "name": "As it was exported"}]
        review = await upload(async_db, diver, [("logbook.divejson", json.dumps(document).encode())])

        await replace_site_with_record(async_db, user_id=diver.id, site_id=site_id, record_id=record.id)
        await async_db.commit()
        await apply(async_db, diver, review["uuid"])

        assert (await async_db.scalars(select(DiveSite.id).where(DiveSite.user_id == diver.id))).all() == []
        named = await async_db.scalars(
            select(DiveDiveSite.dive_site_id)
            .join(Dive, Dive.id == DiveDiveSite.dive_id)
            .where(Dive.user_id == diver.id)
        )
        assert named.all() == [record.id]


_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_MINTED_MEMBERS = {"id", "created_at", "updated_at", "applied_at", "expires_at"}


def _bar_minted(node: Any) -> Any:
    """An answer with what each run mints left out: its identifiers, its row ids and its moments."""
    if isinstance(node, dict):
        return {key: _bar_minted(value) for key, value in node.items() if key not in _MINTED_MEMBERS}
    if isinstance(node, list):
        return [_bar_minted(value) for value in node]
    if isinstance(node, str):
        return _UUID.sub("<uuid>", node)
    return node


async def _delete_dives(db: AsyncSession, *where: Any) -> None:
    """What `DELETE /dive/{uuid}` does to each matching dive, its Redis aside. Commits."""
    for dive_id in (await db.scalars(select(Dive.id).where(*where))).all():
        await dive_files_module.delete_dive(db, dive_id=dive_id)
    await db.commit()


async def _dive_count(db: AsyncSession, user: User) -> int:
    return int(await db.scalar(select(func.count()).select_from(Dive).where(Dive.user_id == user.id)) or 0)


async def _holds(db: AsyncSession, user: User) -> int:
    return int(
        await db.scalar(select(func.count()).select_from(IdempotencyHold).where(IdempotencyHold.user_id == user.id))
        or 0
    )


def _together(monkeypatch: pytest.MonkeyPatch, *hooks: str) -> None:
    """Hold the next two requests at `hooks` of the routes until both have reached one, after the
    body is read and before any pass, so the passes start side by side. Later ones go through."""
    barrier = asyncio.Barrier(2)
    reached = 0
    for name in hooks:
        original = getattr(import_routes, name)

        async def waiting(*args: Any, _original: Any = original, **kwargs: Any) -> Any:
            nonlocal reached
            reached += 1
            if reached <= 2:
                await asyncio.wait_for(barrier.wait(), timeout=30)
            return await _original(*args, **kwargs)

        monkeypatch.setattr(import_routes, name, waiting)


class TestAppliedAtOnce:
    @pytest.mark.parametrize(
        ("before", "files"),
        [
            ([], [("dive.fit", OCEAN_FIT), ("dive.json", OCEAN_JSON), ("notes.csv", UNREADABLE)]),
            ([("dive.fit", OCEAN_FIT)], [("dive.json", OCEAN_JSON)]),
            ([("dive.fit", OCEAN_FIT)], [("dive.fit", OCEAN_FIT)]),
        ],
        ids=["new", "modified", "unchanged"],
    )
    @pytest.mark.asyncio
    async def test_it_is_the_upload_and_the_apply_in_one(
        self, async_db: AsyncSession, db: Session, before: list[tuple[str, bytes]], files: list[tuple[str, bytes]]
    ) -> None:
        paired, at_once = create_user(db), create_user(db)
        for diver in (paired, at_once):
            if before:
                await upload_and_apply(async_db, diver, before)

        pair = await upload_and_apply(async_db, paired, files)
        once = await apply_at_once(async_db, at_once, files)

        assert once["status"] == "applied"
        assert _bar_minted(once) == _bar_minted(pair)
        assert _bar_minted(await _notes(async_db, at_once, once["uuid"])) == _bar_minted(
            await _notes(async_db, paired, pair["uuid"])
        )
        assert await _what_is_stored(async_db, at_once) == await _what_is_stored(async_db, paired)

    @pytest.mark.asyncio
    async def test_a_new_row_carries_the_dive_it_wrote(self, async_db: AsyncSession, db: Session) -> None:
        diver = create_user(db)

        body = await apply_at_once(async_db, diver, [("dive.fit", OCEAN_FIT)])

        [row] = body["dives"]
        stored = await async_db.scalar(select(Dive).where(Dive.user_id == diver.id))
        assert stored is not None and row["outcome"] == "new" and row["uuid"] == str(stored.uuid)
        assert row["dive"]["uuid"] == row["uuid"]
        assert (body["check_in_details"], body["portrait"]) == ([], None)
        LogbookImportRead.model_validate(body)

    @pytest.mark.asyncio
    async def test_nothing_is_held_and_the_import_is_history(self, async_db: AsyncSession, db: Session) -> None:
        diver = create_user(db)

        body = await apply_at_once(async_db, diver, [("dive.fit", OCEAN_FIT), ("notes.csv", UNREADABLE)])

        [row] = await _rows(async_db, diver)
        assert (row.status, row.sources, row.remaps) == ("applied", [], {})
        assert row.expires_at is not None and row.expires_at > datetime.now(UTC) + timedelta(days=1)
        assert await _files(async_db, diver) == []
        kept = (await async_db.scalars(select(DiveFile.storage_key).where(DiveFile.user_id == diver.id))).all()
        assert sorted(blob_store.iter_keys()) == sorted(kept)
        assert (await _refusal(_pending(async_db, diver))).status_code == 404
        [listed] = (await _history(async_db, diver))["data"]
        assert str(listed["uuid"]) == body["uuid"]
        read = await import_routes.read_logbook_import(uuid=body["uuid"], current_user=caller(diver), db=async_db)
        assert body_of(read) == body

        again = await upload(async_db, diver, [("dive.json", OCEAN_JSON)])

        assert again["status"] == "pending"

    @pytest.mark.asyncio
    async def test_a_pending_import_neither_refuses_it_nor_is_touched(
        self, async_db: AsyncSession, db: Session
    ) -> None:
        diver = create_user(db)
        review = await upload(async_db, diver, [("dive.fit", OCEAN_FIT)])
        held = [file.storage_key for file in await _files(async_db, diver)]

        once = await apply_at_once(async_db, diver, [("dive.json", OCEAN_JSON)])

        assert [row["outcome"] for row in once["dives"]] == ["new"]
        assert await _pending(async_db, diver) == review
        assert [file.storage_key for file in await _files(async_db, diver)] == held

        applied = await apply(async_db, diver, review["uuid"])

        assert [row["outcome"] for row in applied["dives"]] == ["modified"]
        assert await _dive_count(async_db, diver) == 1

    @pytest.mark.asyncio
    async def test_the_caches_are_dropped_after_the_commit(self, async_db: AsyncSession, db: Session) -> None:
        diver = create_user(db)

        await apply_at_once(async_db, diver, [("dive.fit", OCEAN_FIT)])

        import_routes.invalidate_dive_caches.assert_awaited_once_with(diver.id)  # type: ignore[attr-defined]
        import_routes.invalidate_trip_caches.assert_awaited_once_with(diver.id)  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    async def test_it_spends_its_own_budget_and_no_other(
        self, async_db: AsyncSession, db: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        diver = create_user(db)
        spent: list[tuple[Any, ...]] = []

        async def limit(*args: Any) -> None:
            spent.append(args)

        monkeypatch.setattr(import_routes, "enforce_rate_limit", limit)

        await apply_at_once(async_db, diver, [("dive.fit", OCEAN_FIT)])

        assert spent == [
            (
                f"import-at-once:user:{diver.id}",
                settings.IMPORT_AT_ONCE_RATE_LIMIT_PER_USER,
                settings.IMPORT_RATE_LIMIT_WINDOW_SECONDS,
            )
        ]

    @pytest.mark.parametrize("spent", ["import", "import-apply"])
    @pytest.mark.asyncio
    async def test_the_other_budgets_spent_leave_it_through(
        self, async_db: AsyncSession, db: Session, monkeypatch: pytest.MonkeyPatch, spent: str
    ) -> None:
        diver = create_user(db)

        async def limit(key: str, *args: Any) -> None:
            if key.startswith(f"{spent}:user:"):
                raise RateLimitException("Too many")

        monkeypatch.setattr(import_routes, "enforce_rate_limit", limit)

        applied = await apply_at_once(async_db, diver, [("dive.fit", OCEAN_FIT)])

        assert [row["outcome"] for row in applied["dives"]] == ["new"]

    @pytest.mark.asyncio
    async def test_its_budget_spent_is_a_429_before_the_body_and_refuses_nothing_else(
        self, async_db: AsyncSession, db: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        diver = create_user(db)

        async def limit(key: str, *args: Any) -> None:
            if key.startswith("import-at-once:user:"):
                raise RateLimitException("Too many")

        monkeypatch.setattr(import_routes, "enforce_rate_limit", limit)
        read = AsyncMock(side_effect=import_routes.read_import_request)
        monkeypatch.setattr(import_routes, "read_import_request", read)

        assert (await _refusal(apply_at_once(async_db, diver, [("dive.fit", OCEAN_FIT)]))).status_code == 429
        read.assert_not_awaited()
        assert await _rows(async_db, diver) == []

        review = await upload(async_db, diver, [("dive.fit", OCEAN_FIT)])
        applied = await apply(async_db, diver, review["uuid"])

        assert [row["outcome"] for row in applied["dives"]] == ["new"]

    @pytest.mark.asyncio
    async def test_a_repeat_under_its_key_spends_nothing(
        self, async_db: AsyncSession, db: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        diver = create_user(db)
        await apply_at_once(async_db, diver, [("dive.fit", OCEAN_FIT)], key="walk-1")
        limit = AsyncMock()
        monkeypatch.setattr(import_routes, "enforce_rate_limit", limit)

        await apply_at_once(async_db, diver, [("dive.fit", OCEAN_FIT)], key="walk-1")

        limit.assert_not_awaited()


class TestAppliedAtOnceUnderAKey:
    @pytest.mark.asyncio
    async def test_a_repeat_reads_no_body_and_answers_the_first_import(
        self, async_db: AsyncSession, db: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        diver = create_user(db)
        first = await apply_at_once(async_db, diver, [("dive.fit", OCEAN_FIT)], key="walk-1")
        read = AsyncMock()
        monkeypatch.setattr(import_routes, "read_import_request", read)

        repeat = await import_routes.create_logbook_import(
            request=import_request([("another.json", OCEAN_JSON)]),
            current_user=caller(diver),
            db=async_db,
            apply=True,
            idempotency_key="walk-1",
        )

        assert repeat.status_code == 201 and body_of(repeat) == first
        read.assert_not_awaited()
        assert len(await _rows(async_db, diver)) == 1
        assert await _dive_count(async_db, diver) == 1

    @pytest.mark.asyncio
    async def test_the_key_is_the_account_s_and_the_route_s(self, async_db: AsyncSession, db: Session) -> None:
        diver, stranger = create_user(db), create_user(db)
        await apply_at_once(async_db, diver, [("dive.fit", OCEAN_FIT)], key="walk-1")

        theirs = await apply_at_once(async_db, stranger, [("dive.fit", OCEAN_FIT)], key="walk-1")

        assert [row["outcome"] for row in theirs["dives"]] == ["new"]

    @pytest.mark.asyncio
    async def test_a_repeat_after_the_import_is_gone_is_a_410(self, async_db: AsyncSession, db: Session) -> None:
        diver = create_user(db)
        first = await apply_at_once(async_db, diver, [("dive.fit", OCEAN_FIT)], key="walk-1")
        await apply_at_once(async_db, diver, [("dive.json", OCEAN_JSON)], key="walk-2")
        await discard(async_db, diver, first["uuid"], LogbookImportStatus.APPLIED)
        await _age(async_db, diver)

        for key in ("walk-1", "walk-2"):
            refused = await _refusal(apply_at_once(async_db, diver, [("dive.fit", OCEAN_FIT)], key=key))
            assert refused.status_code == 410

    @pytest.mark.asyncio
    async def test_a_refused_first_leaves_the_key_unused(self, async_db: AsyncSession, db: Session) -> None:
        diver = create_user(db)

        refused = await _refusal(apply_at_once(async_db, diver, [("notes.csv", UNREADABLE)], key="walk-1"))

        assert refused.status_code == 415
        assert await _holds(async_db, diver) == 0
        made = await apply_at_once(async_db, diver, [("dive.fit", OCEAN_FIT)], key="walk-1")
        assert [row["outcome"] for row in made["dives"]] == ["new"]
        assert await _holds(async_db, diver) == 1

    @pytest.mark.asyncio
    async def test_a_first_that_fails_after_its_pass_leaves_the_key_unused(
        self, async_db: AsyncSession, db: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        diver = create_user(db)
        written = import_routes.apply_upload

        async def failing(*args: Any, **kwargs: Any) -> Any:
            await written(*args, **kwargs)
            raise RuntimeError("the connection went")

        monkeypatch.setattr(import_routes, "apply_upload", failing)

        with pytest.raises(RuntimeError):
            await apply_at_once(async_db, diver, [("dive.fit", OCEAN_FIT)], key="walk-1")
        await async_db.rollback()
        monkeypatch.setattr(import_routes, "apply_upload", written)

        assert await _holds(async_db, diver) == 0 and await _dive_count(async_db, diver) == 0
        made = await apply_at_once(async_db, diver, [("dive.fit", OCEAN_FIT)], key="walk-1")
        assert [row["outcome"] for row in made["dives"]] == ["new"]

    @pytest.mark.asyncio
    async def test_a_repeat_sent_while_the_first_runs_is_a_409_and_writes_nothing(
        self,
        async_sessions: async_sessionmaker[AsyncSession],
        async_db: AsyncSession,
        db: Session,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        diver = create_user(db)
        _together(monkeypatch, "resolve_catalog_gaps")

        async with async_sessions() as one, async_sessions() as two:
            answers = await asyncio.gather(
                apply_at_once(one, diver, [("dive.fit", OCEAN_FIT)], key="walk-1"),
                apply_at_once(two, diver, [("dive.json", OCEAN_JSON)], key="walk-1"),
                return_exceptions=True,
            )

        [made] = [answer for answer in answers if isinstance(answer, dict)]
        [refused] = [answer for answer in answers if isinstance(answer, HTTPException)]
        assert refused.status_code == 409
        assert len(await _rows(async_db, diver)) == 1 and await _holds(async_db, diver) == 1
        assert await _dive_count(async_db, diver) == 1
        assert (await apply_at_once(async_db, diver, [("dive.fit", OCEAN_FIT)], key="walk-1")) == made


class TestPassesOfOneAccountTakeTurns:
    """Two passes carrying a dive the account does not have, started side by side."""

    @pytest.mark.asyncio
    async def test_two_imports_applied_at_once_make_one_dive(
        self,
        async_sessions: async_sessionmaker[AsyncSession],
        async_db: AsyncSession,
        db: Session,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        diver = create_user(db)
        _together(monkeypatch, "resolve_catalog_gaps")

        async with async_sessions() as one, async_sessions() as two:
            answers = await asyncio.gather(
                apply_at_once(one, diver, [("dive.fit", OCEAN_FIT)]),
                apply_at_once(two, diver, [("dive.fit", OCEAN_FIT)]),
            )

        assert sorted(row["outcome"] for answer in answers for row in answer["dives"]) == ["new", "unchanged"]
        assert await _dive_count(async_db, diver) == 1

    @pytest.mark.asyncio
    async def test_an_apply_and_an_import_applied_at_once_make_one_dive(
        self,
        async_sessions: async_sessionmaker[AsyncSession],
        async_db: AsyncSession,
        db: Session,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        diver = create_user(db)
        review = await upload(async_db, diver, [("dive.fit", OCEAN_FIT)])
        _together(monkeypatch, "resolve_catalog_gaps", "lock_import")

        async with async_sessions() as one, async_sessions() as two:
            answers = await asyncio.gather(
                apply(one, diver, review["uuid"]), apply_at_once(two, diver, [("dive.fit", OCEAN_FIT)])
            )

        assert sorted(row["outcome"] for answer in answers for row in answer["dives"]) == ["new", "unchanged"]
        assert await _dive_count(async_db, diver) == 1

    @pytest.mark.asyncio
    async def test_an_upload_s_review_beside_an_import_applied_at_once_writes_one_dive(
        self,
        async_sessions: async_sessionmaker[AsyncSession],
        async_db: AsyncSession,
        db: Session,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        diver = create_user(db)
        _together(monkeypatch, "resolve_catalog_gaps")

        async with async_sessions() as one, async_sessions() as two:
            review, once = await asyncio.gather(
                upload(one, diver, [("dive.fit", OCEAN_FIT)]), apply_at_once(two, diver, [("dive.fit", OCEAN_FIT)])
            )

        assert [row["outcome"] for row in once["dives"]] == ["new"]
        assert [row["outcome"] for row in review["dives"]] in (["new"], ["unchanged"])
        assert review["status"] == "pending" and await _dive_count(async_db, diver) == 1
