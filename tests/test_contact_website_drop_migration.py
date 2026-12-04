"""Revision `e291876d95b4` run for real, against a database of its own
(`tests/helpers/migrations.py`): a contact's `website` that is not its first link's address goes to
the front of its list, and then the triggers, their function and the column go.

Automatically skipped if no database is reachable - see `test_dive_check_constraints.py`.
"""

import json
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import Engine, inspect, text
from sqlalchemy.orm import Session
from uuid6 import uuid7

from tests.conftest import db_available, unique_email, unique_username
from tests.helpers.migrations import migrate, scratch_database, template_database

pytestmark = [
    pytest.mark.skipif(not db_available(), reason="No database connection available"),
    pytest.mark.xdist_group(__name__),
]

_REVISION = "e291876d95b4"
_BELOW = "20252a2a2ce7"

SITE = {"url": "https://blueocean.example/", "label": "Site"}
BOOKING = {"url": "https://blueocean.example/booking", "label": "Booking"}
NEW = "https://new.example/"


@pytest.fixture(scope="module")
def below() -> Iterator[str]:
    with template_database(_BELOW) as template:
        yield template


@pytest.fixture
def scratch(below: str) -> Iterator[tuple[str, Engine]]:
    with scratch_database("contact_website_drop", below) as database:
        yield database


def _user(db: Session) -> int:
    user_id = db.execute(
        text(
            'INSERT INTO "user" (name, username, email, is_superuser, is_deleted, uuid, created_at) '
            "VALUES ('Seed', :username, :email, false, false, :uuid, now()) RETURNING id"
        ),
        {"username": unique_username(), "email": unique_email(), "uuid": uuid7()},
    ).scalar_one()
    return int(user_id)


def _contact(db: Session, user_id: int, links: list[dict[str, Any]], website: str | None) -> int:
    """A contact as the two builds of the overlap leave it: the insert carries the links, which
    the trigger copies the first address of, and then the build before `links` writes `website`
    alone, which no trigger reads."""
    contact_id = db.execute(
        text(
            "INSERT INTO contact (user_id, name, roles, links, notes, uuid, created_at) "
            "VALUES (:user_id, :name, '[]', CAST(:links AS json), '', :uuid, now()) RETURNING id"
        ),
        {"user_id": user_id, "name": f"Contact {uuid7().hex[-8:]}", "links": json.dumps(links), "uuid": uuid7()},
    ).scalar_one()
    db.execute(text("UPDATE contact SET website = :website WHERE id = :id"), {"website": website, "id": contact_id})
    return int(contact_id)


def _links(engine: Engine, contact_id: int) -> Any:
    with Session(engine) as db:
        return db.execute(text("SELECT links FROM contact WHERE id = :id"), {"id": contact_id}).scalar_one()


def _mirror(engine: Engine) -> tuple[list[str], list[str]]:
    with Session(engine) as db:
        triggers = db.execute(text("SELECT tgname FROM pg_trigger WHERE tgname LIKE 'contact_website_mirror%'"))
        functions = db.execute(text("SELECT proname FROM pg_proc WHERE proname = 'contact_website_mirror'"))
        return sorted(triggers.scalars()), list(functions.scalars())


def _columns(engine: Engine) -> set[str]:
    return {column["name"] for column in inspect(engine).get_columns("contact")}


class TestTheUpgrade:
    def test_a_website_that_is_not_the_first_address_goes_first(self, scratch: tuple[str, Engine]) -> None:
        name, engine = scratch
        many = [{"url": f"https://blueocean.example/{n}", "label": None} for n in range(20)]
        with Session(engine) as db:
            user_id = _user(db)
            alone = _contact(db, user_id, [], NEW)
            beside = _contact(db, user_id, [SITE, BOOKING], NEW)
            held = _contact(db, user_id, [SITE, BOOKING], BOOKING["url"])
            full = _contact(db, user_id, many, NEW)
            db.commit()

        migrate(name, "upgrade", _REVISION)

        assert _links(engine, alone) == [{"url": NEW, "label": None}]
        assert _links(engine, beside) == [{"url": NEW, "label": None}, SITE, BOOKING]
        assert _links(engine, held) == [BOOKING, SITE]
        assert _links(engine, full) == [{"url": NEW, "label": None}, *many]

    def test_a_website_that_is_the_first_address_or_null_leaves_the_list_alone(
        self, scratch: tuple[str, Engine]
    ) -> None:
        name, engine = scratch
        with Session(engine) as db:
            user_id = _user(db)
            equal = _contact(db, user_id, [SITE, BOOKING], SITE["url"])
            cleared = _contact(db, user_id, [SITE, BOOKING], None)
            empty = _contact(db, user_id, [], None)
            db.commit()

        migrate(name, "upgrade", _REVISION)

        assert _links(engine, equal) == [SITE, BOOKING]
        assert _links(engine, cleared) == [SITE, BOOKING]
        assert _links(engine, empty) == []

    def test_the_triggers_their_function_and_the_column_are_gone(self, scratch: tuple[str, Engine]) -> None:
        name, engine = scratch
        assert _mirror(engine) == (
            ["contact_website_mirror_insert", "contact_website_mirror_update"],
            ["contact_website_mirror"],
        )
        assert "website" in _columns(engine)

        migrate(name, "upgrade", _REVISION)

        assert _mirror(engine) == ([], [])
        assert "website" not in _columns(engine)


class TestTheDowngrade:
    def test_the_column_holds_the_first_address_and_the_triggers_keep_it(self, scratch: tuple[str, Engine]) -> None:
        name, engine = scratch
        with Session(engine) as db:
            user_id = _user(db)
            listed = _contact(db, user_id, [SITE, BOOKING], SITE["url"])
            unlisted = _contact(db, user_id, [], None)
            db.commit()
        migrate(name, "upgrade", _REVISION)

        migrate(name, "downgrade", _BELOW)

        with Session(engine) as db:
            websites = db.execute(text("SELECT id, website FROM contact ORDER BY id")).all()
            db.execute(
                text("UPDATE contact SET links = CAST(:links AS json) WHERE id = :id"),
                {"links": json.dumps([BOOKING]), "id": listed},
            )
            db.commit()
            mirrored = db.execute(text("SELECT website FROM contact WHERE id = :id"), {"id": listed}).scalar_one()
        assert [tuple(row) for row in websites] == [(listed, SITE["url"]), (unlisted, None)]
        assert mirrored == BOOKING["url"]
