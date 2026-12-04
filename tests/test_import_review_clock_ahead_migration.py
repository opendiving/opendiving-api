"""Revision `c59c056ac733` run for real, against a database of its own
(`tests/helpers/migrations.py`): every recording a recording row holds starts at `clock_ahead` 0,
every recording in a review stored at shape 3 gains the `clock_ahead` a dive read now gives it,
and the row is recorded at shape 4.

Automatically skipped if no database is reachable - see `test_dive_check_constraints.py`.
"""

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session
from uuid6 import uuid7

from src.app.models.logbook_import import LogbookImport
from tests.conftest import db_available, unique_email, unique_username
from tests.helpers.migrations import migrate, scratch_database, template_database

pytestmark = [
    pytest.mark.skipif(not db_available(), reason="No database connection available"),
    pytest.mark.xdist_group(__name__),
]

_REVISION = "c59c056ac733"
_BELOW = "30b39cbf01cf"

_RECORDED = datetime(2026, 9, 8, 18, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def below() -> Iterator[str]:
    with template_database(_BELOW) as template:
        yield template


@pytest.fixture
def scratch(below: str) -> Iterator[tuple[str, Engine]]:
    with scratch_database("clock_ahead", below) as database:
        yield database


def _user(db: Session) -> int:
    """A user in this revision's schema; later model columns do not exist yet."""
    user_id = db.execute(
        text(
            'INSERT INTO "user" (name, username, email, is_superuser, is_deleted, uuid, created_at) '
            "VALUES ('Seed', :username, :email, false, false, :uuid, now()) RETURNING id"
        ),
        {"username": unique_username(), "email": unique_email(), "uuid": uuid7()},
    ).scalar_one()
    db.commit()
    return int(user_id)


def _recording(db: Session, user_id: int) -> int:
    """One recording of one dive, written by this revision's own columns."""
    dive_id = db.execute(
        text(
            "INSERT INTO dive (user_id, dive_number, start_time, submerged_time, notes, uuid, created_at) "
            "VALUES (:user_id, 1, :start, 1800, '', :uuid, :start) RETURNING id"
        ),
        {"user_id": user_id, "start": _RECORDED, "uuid": uuid7()},
    ).scalar_one()
    recording_id = db.execute(
        text(
            "INSERT INTO dive_recording (dive_id, user_id, ordinal, start_time, uuid, created_at) "
            "VALUES (:dive_id, :user_id, 0, :start, :uuid, :start) RETURNING id"
        ),
        {"dive_id": dive_id, "user_id": user_id, "start": _RECORDED, "uuid": uuid7()},
    ).scalar_one()
    db.commit()
    return int(recording_id)


def _review(*recordings: int) -> dict[str, Any]:
    return {
        "dives": [
            {
                "outcome": "modified",
                "dive": {"recordings": [{"uuid": str(uuid7()), "ordinal": index} for index in range(len(recordings))]},
            },
            {"outcome": "skipped", "dive": None},
        ]
    }


class TestTheUpgrade:
    def test_every_recording_row_and_every_stored_recording_reads_zero(self, scratch: tuple[str, Engine]) -> None:
        name, engine = scratch
        with Session(engine) as db:
            user_id = _user(db)
            recording_id = _recording(db, user_id)
            stored = LogbookImport(user_id=user_id, review_shape=3, status="pending", review=_review(1, 2))
            db.add(stored)
            db.commit()
            stored_id = stored.id

        migrate(name, "upgrade", _REVISION)

        with Session(engine) as db:
            ahead = db.execute(
                text("SELECT clock_ahead FROM dive_recording WHERE id = :id"), {"id": recording_id}
            ).scalar_one()
            assert ahead == 0
            row = db.scalars(select(LogbookImport).where(LogbookImport.id == stored_id)).one()
            assert row.review_shape == 4
            assert [recording["clock_ahead"] for recording in row.review["dives"][0]["dive"]["recordings"]] == [0, 0]
            assert row.review["dives"][1] == {"outcome": "skipped", "dive": None}

    def test_a_review_at_the_new_shape_is_untouched(self, scratch: tuple[str, Engine]) -> None:
        name, engine = scratch
        with Session(engine) as db:
            user_id = _user(db)
            review = _review(1)
            stored = LogbookImport(user_id=user_id, review_shape=4, status="applied", review=review)
            db.add(stored)
            db.commit()
            stored_id = stored.id

        migrate(name, "upgrade", _REVISION)

        with Session(engine) as db:
            assert db.scalars(select(LogbookImport.review).where(LogbookImport.id == stored_id)).one() == review

    def test_the_downgrade_takes_the_column_away(self, scratch: tuple[str, Engine]) -> None:
        name, engine = scratch
        migrate(name, "upgrade", _REVISION)

        migrate(name, "downgrade", _BELOW)

        with Session(engine) as db:
            columns = db.execute(
                text("SELECT column_name FROM information_schema.columns WHERE table_name = 'dive_recording'")
            ).scalars()
            assert "clock_ahead" not in set(columns)
