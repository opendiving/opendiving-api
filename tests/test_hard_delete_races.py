"""A record deleted while a request that resolved it is still writing to it or beneath it.

Each route that writes to a dive, a certification or a gear service record, or beneath one,
holds the row (`hold_row`) before its first write, so a delete that committed in between is
the route's own 404 with nothing written, and never a foreign-key 500. One case per shape of
write rather than per route: an update of the record's own row, a row inserted beneath a dive,
a stored object written before its row, a delete meeting another delete, and the two writes that
resolve several records, a merge and an import's apply.

The delete lands between the route's resolve and its write by wrapping the resolve: it returns
what it found, and a second connection then deletes the row and commits, as a request racing
this one would.

Automatically skipped if no database is reachable - see `test_dive_check_constraints.py`.
"""

import hashlib
import io
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException, UploadFile
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from src.app.api.v1 import certifications as certifications_module
from src.app.api.v1 import dives as dives_module
from src.app.api.v1 import logbook_import as import_routes
from src.app.core.exceptions.http_exceptions import NotFoundException
from src.app.core.security import create_dive_file_token
from src.app.models.certification import Certification
from src.app.models.dive import Dive
from src.app.models.dive_file import DiveFile
from src.app.models.dive_merged_uuid import DiveMergedUuid
from src.app.models.dive_recording import DiveRecording
from src.app.models.dive_tag import DiveTag
from src.app.models.logbook_import import LogbookImport
from src.app.models.user import User
from src.app.schemas.certification import CertificationUpdateRequest
from src.app.schemas.dive import DiveMergeRequest, DiveUpdateRequest
from src.app.services import blob_store
from src.app.services.logbook_import import batch as batch_module
from tests.conftest import db_available
from tests.helpers.dive_files import suunto_json
from tests.helpers.generators import create_certification, create_dive, create_user
from tests.helpers.held_imports import apply, upload, upload_and_apply
from tests.test_logbook_import_held import OCEAN_FIT, OCEAN_JSON

pytestmark = pytest.mark.skipif(not db_available(), reason="No database connection available")


@pytest.fixture(autouse=True)
def volume(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(blob_store.settings, "FILE_STORAGE_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture(autouse=True)
def no_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in (dives_module, certifications_module, import_routes):
        for name in (
            "invalidate_dive_caches",
            "invalidate_gear_caches",
            "invalidate_trip_caches",
            "invalidate_dive_site_caches",
            "invalidate_contact_caches",
            "invalidate_course_caches",
            "invalidate_certification_caches",
        ):
            if hasattr(module, name):
                monkeypatch.setattr(module, name, AsyncMock())
    monkeypatch.setattr(dives_module, "_enforce_dive_file_read_limit", AsyncMock())
    monkeypatch.setattr(import_routes, "enforce_rate_limit", AsyncMock())


@pytest.fixture
def diver(db: Session) -> User:
    return create_user(db)


def _caller(diver: User) -> dict[str, Any]:
    return {"id": diver.id, "uuid": diver.uuid, "is_superuser": False}


def _deleted_after_resolving(
    monkeypatch: pytest.MonkeyPatch, module: Any, resolver: str, db: Session, model: Any, row_id: int
) -> None:
    """The module's resolver answers as it would, and the row is then deleted and committed on
    another connection, before the route writes."""
    resolve: Callable[..., Any] = getattr(module, resolver)

    async def resolve_then_delete(*args: Any, **kwargs: Any) -> Any:
        found = await resolve(*args, **kwargs)
        db.execute(delete(model).where(model.id == row_id))
        db.commit()
        return found

    monkeypatch.setattr(module, resolver, resolve_then_delete)


def _stored(volume: Any) -> list[str]:
    return sorted(path.name for path in volume.rglob("*") if path.is_file())


class TestARecordDeletedMidRequest:
    @pytest.mark.asyncio
    async def test_an_update_of_its_own_row_is_its_404(
        self, monkeypatch: pytest.MonkeyPatch, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        certification = create_certification(db, diver)
        uuid, row_id = certification.uuid, certification.id
        _deleted_after_resolving(
            monkeypatch, certifications_module, "_get_owned_certification", db, Certification, row_id
        )

        with pytest.raises(NotFoundException, match="Certification not found"):
            await certifications_module.patch_certification(
                request=Mock(),
                uuid=uuid,
                values=CertificationUpdateRequest(name="Rescue Diver"),
                current_user=_caller(diver),
                db=async_db,
            )

        assert await async_db.scalar(select(func.count()).where(Certification.id == row_id)) == 0

    @pytest.mark.asyncio
    async def test_a_row_inserted_beneath_a_dive_is_its_404(
        self, monkeypatch: pytest.MonkeyPatch, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        dive = create_dive(db, diver)
        uuid, row_id = dive.uuid, dive.id
        _deleted_after_resolving(monkeypatch, dives_module, "_get_owned_dive", db, Dive, row_id)

        with pytest.raises(NotFoundException, match="Dive not found"):
            await dives_module.patch_dive(
                request=Mock(),
                uuid=uuid,
                values=DiveUpdateRequest(tags=["Night"]),
                current_user=_caller(diver),
                db=async_db,
            )

        assert await async_db.scalar(select(func.count()).where(DiveTag.dive_id == row_id)) == 0

    @pytest.mark.asyncio
    async def test_a_stored_object_written_before_its_row_is_unlinked_with_the_404(
        self, monkeypatch: pytest.MonkeyPatch, volume: Any, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        dive = create_dive(db, diver)
        uuid, row_id = dive.uuid, dive.id
        content = suunto_json(
            start="2026-06-01T12:00:00.000+03:00", serial="253810000400", duration=1800, max_depth=18.0, samples=()
        )
        token = create_dive_file_token(
            user_uuid=diver.uuid, sha256=hashlib.sha256(content).hexdigest(), parser_key="suunto_json"
        )
        _deleted_after_resolving(monkeypatch, dives_module, "_get_owned_dive", db, Dive, row_id)

        with pytest.raises(NotFoundException, match="Dive not found"):
            await dives_module.write_dive_recording(
                request=Mock(),
                uuid=uuid,
                current_user=_caller(diver),
                db=async_db,
                file=UploadFile(filename="dive.json", file=io.BytesIO(content)),
                file_token=token,
            )

        assert _stored(volume) == []
        assert await async_db.scalar(select(func.count()).where(DiveFile.dive_id == row_id)) == 0
        assert await async_db.scalar(select(func.count()).where(DiveRecording.dive_id == row_id)) == 0

    @pytest.mark.asyncio
    async def test_a_delete_after_another_delete_committed_is_its_404(
        self, monkeypatch: pytest.MonkeyPatch, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        dive = create_dive(db, diver)
        uuid, row_id = dive.uuid, dive.id
        _deleted_after_resolving(monkeypatch, dives_module, "_get_owned_dive", db, Dive, row_id)

        with pytest.raises(NotFoundException, match="Dive not found"):
            await dives_module.erase_dive(request=Mock(), uuid=uuid, current_user=_caller(diver), db=async_db)


class TestAWriteOfSeveralRecordsLosingTheRace:
    @pytest.mark.asyncio
    async def test_a_merge_writes_nothing_and_sent_again_is_the_404_of_a_dive_never_there(
        self, monkeypatch: pytest.MonkeyPatch, volume: Any, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        dives = [create_dive(db, diver) for _ in range(2)]
        for index, dive in enumerate(dives):
            content = suunto_json(
                start=f"2026-06-01T12:{10 * index:02d}:00.000+03:00",
                serial="253810000400",
                duration=300,
                max_depth=10.0,
                samples=((0, 1.0), (60, 10.0), (120, 1.0)),
            )
            await dives_module.store_recording_file(
                async_db,
                user_id=diver.id,
                user_uuid=diver.uuid,
                dive_id=dive.id,
                upload=UploadFile(filename=f"{index}.json", file=io.BytesIO(content)),
                file_token=create_dive_file_token(
                    user_uuid=diver.uuid, sha256=hashlib.sha256(content).hexdigest(), parser_key="suunto_json"
                ),
            )
        (first, first_id), (second, second_id) = [(dive.uuid, dive.id) for dive in dives]
        stored = _stored(volume)
        request = DiveMergeRequest(dive_uuids=[first, second])
        resolve = dives_module._get_owned_dive
        calls = 0

        async def second_deleted_once_both_resolve(*args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            found = await resolve(*args, **kwargs)
            calls += 1
            if calls == 2:
                db.execute(delete(Dive).where(Dive.id == second_id))
                db.commit()
            return found

        monkeypatch.setattr(dives_module, "_get_owned_dive", second_deleted_once_both_resolve)

        with pytest.raises(NotFoundException, match="Dive not found"):
            await dives_module.merge_dives(request=Mock(), values=request, current_user=_caller(diver), db=async_db)

        assert await async_db.scalar(select(func.count()).where(DiveRecording.dive_id == first_id)) == 1
        assert await async_db.scalar(select(func.count()).where(DiveMergedUuid.dive_id == first_id)) == 0
        monkeypatch.setattr(dives_module, "_get_owned_dive", resolve)
        with pytest.raises(NotFoundException, match="Dive not found"):
            await dives_module.merge_dives(request=Mock(), values=request, current_user=_caller(diver), db=async_db)
        assert set(stored) >= set(_stored(volume))

    @pytest.mark.asyncio
    async def test_an_import_s_apply_writes_nothing_and_sent_again_makes_the_dive_new(
        self, monkeypatch: pytest.MonkeyPatch, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        """The review read the stored dive the file belongs to; it is deleted after the apply has
        planned onto it and before it writes."""
        await upload_and_apply(async_db, diver, [("dive.fit", OCEAN_FIT)])
        review = await upload(async_db, diver, [("dive.json", OCEAN_JSON)])
        plan_import = batch_module.plan_import

        async def planned_then_deleted(*args: Any, **kwargs: Any) -> Any:
            plan = await plan_import(*args, **kwargs)
            for match in plan.recording_matches:
                db.execute(delete(Dive).where(Dive.id == match.dive_id))
            db.commit()
            return plan

        monkeypatch.setattr(batch_module, "plan_import", planned_then_deleted)

        with pytest.raises(HTTPException) as refused:
            await apply(async_db, diver, review["uuid"])

        assert refused.value.status_code == 409
        pending = await async_db.scalar(select(LogbookImport.status).where(LogbookImport.uuid == review["uuid"]))
        assert pending == "pending"
        assert await async_db.scalar(select(func.count()).where(Dive.user_id == diver.id)) == 0
        monkeypatch.setattr(batch_module, "plan_import", plan_import)

        applied = await apply(async_db, diver, review["uuid"])

        assert [row["outcome"] for row in applied["dives"]] == ["new"]
