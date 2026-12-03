"""Revision `5a4decf4d211` run for real, against a database of its own
(`tests/helpers/migrations.py`): a `unit_preferences` record still lacking a family takes it from
the row's `units`, and then the column goes.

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

_REVISION = "5a4decf4d211"
_BELOW = "0773a20d01b1"
_BEFORE_THE_FAMILIES = "28d1ff486573"
_FAMILIES = ("depth", "pressure", "volume", "weight", "temperature")


@pytest.fixture(scope="module")
def below() -> Iterator[str]:
    with template_database(_BELOW) as template:
        yield template


@pytest.fixture
def scratch(below: str) -> Iterator[tuple[str, Engine]]:
    with scratch_database("units_preset_drop", below) as database:
        yield database


def _user(db: Session, units: str, preferences: dict[str, str]) -> int:
    """A user row in the schema below this revision, written in SQL: the model maps no `units`."""
    user_id = db.execute(
        text(
            'INSERT INTO "user" (name, username, email, is_superuser, is_deleted, uuid, created_at, units,'
            " unit_preferences) VALUES ('Seed', :username, :email, false, false, :uuid, now(), :units,"
            " :preferences) RETURNING id"
        ),
        {
            "username": unique_username(),
            "email": unique_email(),
            "uuid": uuid7(),
            "units": units,
            "preferences": json.dumps(preferences),
        },
    ).scalar_one()
    db.commit()
    return int(user_id)


def _preferences(engine: Engine, user_id: int) -> Any:
    with Session(engine) as db:
        return db.execute(text('SELECT unit_preferences FROM "user" WHERE id = :id'), {"id": user_id}).scalar_one()


def _columns(engine: Engine) -> set[str]:
    return {column["name"] for column in inspect(engine).get_columns("user")}


class TestTheUpgrade:
    def test_a_record_lacking_families_takes_them_from_units(self, scratch: tuple[str, Engine]) -> None:
        name, engine = scratch
        complete = dict.fromkeys(_FAMILIES, "imperial") | {"pressure": "metric"}
        with Session(engine) as db:
            empty = _user(db, "imperial", {})
            partial = _user(db, "imperial", {"temperature": "metric"})
            untouched = _user(db, "metric", complete)

        migrate(name, "upgrade", _REVISION)

        assert _preferences(engine, empty) == dict.fromkeys(_FAMILIES, "imperial")
        assert _preferences(engine, partial) == dict.fromkeys(_FAMILIES, "imperial") | {"temperature": "metric"}
        assert _preferences(engine, untouched) == complete

    def test_the_column_is_gone(self, scratch: tuple[str, Engine]) -> None:
        name, engine = scratch
        assert "units" in _columns(engine)

        migrate(name, "upgrade", _REVISION)

        assert "units" not in _columns(engine)


class TestTheDowngrade:
    def test_each_account_reads_as_it_did_under_the_preset(self, scratch: tuple[str, Engine]) -> None:
        name, engine = scratch
        with Session(engine) as db:
            mixed = _user(db, "imperial", dict.fromkeys(_FAMILIES, "imperial") | {"pressure": "metric"})
            metric = _user(db, "imperial", dict.fromkeys(_FAMILIES, "metric"))
        migrate(name, "upgrade", _REVISION)

        migrate(name, "downgrade", _BEFORE_THE_FAMILIES)

        with Session(engine) as db:
            assert db.execute(text('SELECT DISTINCT units FROM "user"')).scalars().all() == ["metric"]
        assert _preferences(engine, mixed) == dict.fromkeys(set(_FAMILIES) - {"pressure"}, "imperial")
        assert _preferences(engine, metric) == {}
