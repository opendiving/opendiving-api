"""Revision `30b39cbf01cf` run for real, against a database of its own
(`tests/helpers/migrations.py`): a merged-away dive's uuid is written against the dive its chain
ends on, every flagged dive, certification and service record goes with what hangs off it, and the
flag, the pointer and the predicates leave the three tables.

Automatically skipped if no database is reachable - see `test_dive_check_constraints.py`.
"""

from collections.abc import Iterator
from datetime import date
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

_REVISION = "30b39cbf01cf"
_BELOW = "e291876d95b4"

_TABLES = ("dive", "certification", "gear_service_record")

_PLAIN = {
    "ix_dive_user_id_start_time": "(user_id, start_time DESC)",
    "ix_dive_user_id_stats": "(user_id) INCLUDE (max_depth, submerged_time)",
    "ix_certification_user_id_certified_on": "(user_id, certified_on DESC NULLS LAST)",
    "ix_gear_service_record_gear_item_id_serviced_on": "(gear_item_id, serviced_on DESC)",
    "ix_gear_service_record_schedule_id_serviced_on": "(gear_service_schedule_id, serviced_on DESC)",
}
_REPEATED = (
    "ix_dive_user_id",
    "ix_certification_user_id",
    "ix_gear_service_record_gear_item_id",
    "ix_gear_service_record_schedule_id",
)


@pytest.fixture(scope="module")
def below() -> Iterator[str]:
    with template_database(_BELOW) as template:
        yield template


@pytest.fixture
def scratch(below: str) -> Iterator[tuple[str, Engine]]:
    with scratch_database("hard_delete", below) as database:
        yield database


def _insert(db: Session, sql: str, **values: Any) -> int:
    return int(db.execute(text(sql + " RETURNING id"), values).scalar_one())


def _user(db: Session) -> int:
    return _insert(
        db,
        'INSERT INTO "user" (name, username, email, is_superuser, is_deleted, uuid, created_at) '
        "VALUES ('Seed', :username, :email, false, false, :uuid, now())",
        username=unique_username(),
        email=unique_email(),
        uuid=uuid7(),
    )


def _dive(db: Session, user_id: int, *, deleted: bool = False, into: int | None = None) -> int:
    return _insert(
        db,
        "INSERT INTO dive (user_id, dive_number, start_time, submerged_time, notes, uuid, created_at, is_deleted, "
        "deleted_at, merged_into_id) VALUES (:user_id, 1, now(), 1800, '', :uuid, now(), :deleted, "
        "CASE WHEN :deleted THEN now() END, :into)",
        user_id=user_id,
        uuid=uuid7(),
        deleted=deleted,
        into=into,
    )


def _certification(db: Session, user_id: int, *, deleted: bool) -> int:
    return _insert(
        db,
        "INSERT INTO certification (user_id, agency, name, notes, uuid, created_at, is_deleted) "
        "VALUES (:user_id, 'padi', 'Open Water', '', :uuid, now(), :deleted)",
        user_id=user_id,
        uuid=uuid7(),
        deleted=deleted,
    )


def _service_record(db: Session, user_id: int, gear_item_id: int, *, deleted: bool) -> int:
    return _insert(
        db,
        "INSERT INTO gear_service_record (user_id, gear_item_id, kind, serviced_on, dive_count_at_service, notes, "
        "uuid, created_at, is_deleted) VALUES (:user_id, :gear_item_id, 'service', :on, 0, '', :uuid, now(), "
        ":deleted)",
        user_id=user_id,
        gear_item_id=gear_item_id,
        on=date(2026, 3, 14),
        uuid=uuid7(),
        deleted=deleted,
    )


def _uuid(db: Session, dive_id: int) -> Any:
    return db.execute(text("SELECT uuid FROM dive WHERE id = :id"), {"id": dive_id}).scalar_one()


def _ids(engine: Engine, table: str) -> set[int]:
    with Session(engine) as db:
        return set(db.execute(text(f"SELECT id FROM {table}")).scalars())


def _merged(engine: Engine) -> dict[Any, int]:
    with Session(engine) as db:
        return {row.uuid: row.dive_id for row in db.execute(text("SELECT uuid, dive_id FROM dive_merged_uuid"))}


def _indexes(engine: Engine, table: str) -> dict[str, str]:
    with Session(engine) as db:
        rows = db.execute(text("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = :t"), {"t": table})
        return {row.indexname: row.indexdef for row in rows}


def _columns(engine: Engine, table: str) -> set[str]:
    return {column["name"] for column in inspect(engine).get_columns(table)}


class TestTheUpgrade:
    def test_merged_away_uuids_are_written_against_the_dive_their_chain_ends_on(
        self, scratch: tuple[str, Engine]
    ) -> None:
        """S1: a chain through flagged dives ending on a live one writes each of its uuids
        against that dive, and a chain ending on a flagged dive with no pointer writes none."""
        name, engine = scratch
        with Session(engine) as db:
            user_id = _user(db)
            survivor = _dive(db, user_id)
            later = _dive(db, user_id, deleted=True, into=survivor)
            earlier = _dive(db, user_id, deleted=True, into=later)
            end = _dive(db, user_id, deleted=True)
            lost = _dive(db, user_id, deleted=True, into=end)
            uuids = {dive_id: _uuid(db, dive_id) for dive_id in (later, earlier, end, lost)}
            db.commit()

        migrate(name, "upgrade", _REVISION)

        assert _merged(engine) == {uuids[later]: survivor, uuids[earlier]: survivor}

    def test_another_accounts_dive_ends_no_chain(self, scratch: tuple[str, Engine]) -> None:
        name, engine = scratch
        with Session(engine) as db:
            theirs = _dive(db, _user(db))
            _dive(db, _user(db), deleted=True, into=theirs)
            db.commit()

        migrate(name, "upgrade", _REVISION)

        assert _merged(engine) == {}

    def test_every_flagged_row_goes_with_what_hangs_off_it_and_the_live_ones_stay(
        self, scratch: tuple[str, Engine]
    ) -> None:
        """S2."""
        name, engine = scratch
        with Session(engine) as db:
            user_id = _user(db)
            live = _dive(db, user_id)
            flagged = _dive(db, user_id, deleted=True)
            tag = _insert(
                db,
                "INSERT INTO tag (user_id, name, uuid, created_at) VALUES (:user_id, 'night', :uuid, now())",
                user_id=user_id,
                uuid=uuid7(),
            )
            for dive_id in (live, flagged):
                _insert(db, "INSERT INTO dive_tag (dive_id, tag_id, position) VALUES (:d, :t, 0)", d=dive_id, t=tag)
                _insert(db, "INSERT INTO dive_mixture (dive_id) VALUES (:d)", d=dive_id)
            card = _certification(db, user_id, deleted=False)
            _certification(db, user_id, deleted=True)
            item = _insert(
                db,
                "INSERT INTO gear_item (user_id, name, notes, uuid, created_at) "
                "VALUES (:user_id, 'Regulator', '', :uuid, now())",
                user_id=user_id,
                uuid=uuid7(),
            )
            record = _service_record(db, user_id, item, deleted=False)
            _service_record(db, user_id, item, deleted=True)
            db.commit()

        migrate(name, "upgrade", _REVISION)

        assert _ids(engine, "dive") == {live}
        assert _ids(engine, "certification") == {card}
        assert _ids(engine, "gear_service_record") == {record}
        with Session(engine) as db:
            assert set(db.execute(text("SELECT dive_id FROM dive_tag")).scalars()) == {live}
            assert set(db.execute(text("SELECT dive_id FROM dive_mixture")).scalars()) == {live}

    def test_the_flag_and_the_pointer_go_and_the_indexes_are_plain(self, scratch: tuple[str, Engine]) -> None:
        """S3 and S4. The user's own flag stays."""
        name, engine = scratch

        migrate(name, "upgrade", _REVISION)

        for table in _TABLES:
            assert not {"is_deleted", "deleted_at"} & _columns(engine, table), table
        assert "merged_into_id" not in _columns(engine, "dive")
        assert {"is_deleted", "deleted_at"} <= _columns(engine, "user")
        indexes = {name: definition for table in _TABLES for name, definition in _indexes(engine, table).items()}
        for index, columns in _PLAIN.items():
            assert indexes[index].endswith(columns), index
            assert "WHERE" not in indexes[index], index
        assert not set(_REPEATED) & set(indexes)
        assert "ix_dive_merged_into_id" not in indexes


class TestTheDowngrade:
    def test_the_columns_pointer_predicates_and_plain_indexes_come_back_and_no_row_does(
        self, scratch: tuple[str, Engine]
    ) -> None:
        """S6."""
        name, engine = scratch
        with Session(engine) as db:
            user_id = _user(db)
            live = _dive(db, user_id)
            _dive(db, user_id, deleted=True, into=live)
            db.commit()
        migrate(name, "upgrade", _REVISION)

        migrate(name, "downgrade", _BELOW)

        assert _ids(engine, "dive") == {live}
        for table in _TABLES:
            assert {"is_deleted", "deleted_at"} <= _columns(engine, table), table
        assert "merged_into_id" in _columns(engine, "dive")
        indexes = {name: definition for table in _TABLES for name, definition in _indexes(engine, table).items()}
        for index in _PLAIN:
            assert indexes[index].endswith("WHERE (is_deleted IS FALSE)"), index
        assert set(_REPEATED) | {"ix_dive_merged_into_id"} <= set(indexes)
        assert "dive_merged_uuid" not in inspect(engine).get_table_names()
        with Session(engine) as db:
            assert db.execute(text("SELECT is_deleted FROM dive WHERE id = :id"), {"id": live}).scalar_one() is False
