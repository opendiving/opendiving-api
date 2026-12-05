"""Contacts: the record (`models/contact.py`), its routes (`api/v1/contacts.py`) and the five
references to it.

House style per `test_courses.py`: the routes with their collaborators stubbed and the
assertions on what they hand them, plus a Postgres-guarded tail for what only the database
settles - two contacts of one name, the address constraint, the registry entries round trip,
and the `ON DELETE SET NULL` on every reference.
"""

import uuid as uuid_pkg
from datetime import UTC, date, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from uuid6 import uuid7

from src.app.api.v1 import certifications as certifications_module
from src.app.api.v1 import contacts as contacts_module
from src.app.api.v1 import courses as courses_module
from src.app.api.v1 import dives as dives_module
from src.app.api.v1 import gear_service as gear_service_module
from src.app.api.v1 import trips as trips_module
from src.app.core.exceptions.http_exceptions import UnprocessableEntityException
from src.app.crud.crud_contacts import (
    crud_contacts,
    get_contact_uuids_by_ids,
    identifiers_on_contacts,
    resolve_contact_id_for_user,
    resolve_contact_ids_for_user,
)
from src.app.crud.crud_trip_parts import get_parts_for_trip, replace_parts_for_trip
from src.app.models.certification import Certification
from src.app.models.contact import Contact
from src.app.models.course import Course
from src.app.models.dive import Dive
from src.app.models.gear_service_record import GearServiceRecord
from src.app.models.trip_part import TripPart
from src.app.models.user import User
from src.app.schemas.certification import CertificationCreate, CertificationUpdateRequest
from src.app.schemas.contact import (
    ContactCreate,
    ContactCreateInternal,
    ContactReadInternal,
    ContactRole,
    ContactUpdate,
    ContactUpdateRequest,
    address_columns,
)
from src.app.schemas.course import CourseCreate, CourseReadInternal, CourseStatus, CourseUpdateRequest
from src.app.schemas.dive import DiveListSort, DiveUpdateRequest
from src.app.schemas.gear_service import GearServiceRecordUpdateRequest
from src.app.schemas.location import COORDINATE_PAIR_MESSAGE
from src.app.schemas.trip import TripCreate, TripPartInput
from src.app.services import contact_links
from tests.conftest import db_available
from tests.helpers.generators import (
    create_certification,
    create_contact,
    create_course,
    create_dive,
    create_gear_item,
    create_gear_service_record,
    create_trip,
)

USER_ID = 1
USER_UUID = uuid7()


def _current_user() -> dict[str, Any]:
    return {"id": USER_ID, "uuid": USER_UUID, "username": "ada", "is_superuser": False}


def _internal_contact(**overrides: Any) -> ContactReadInternal:
    values: dict[str, Any] = {
        "id": 5,
        "user_id": USER_ID,
        "uuid": uuid7(),
        "name": "Blue Ocean",
        "roles": ["dive_center"],
        "notes": "",
        "created_at": datetime(2026, 1, 1, tzinfo=UTC),
    }
    values.update(overrides)
    return ContactReadInternal(**values)


class TestTheWriteSchema:
    def test_roles_are_a_set_in_vocabulary_order(self) -> None:
        contact = ContactCreate.model_validate(
            {"name": "Blue Ocean", "roles": ["accommodation", "dive_center", "accommodation"]}
        )

        assert contact.roles == [ContactRole.DIVE_CENTER, ContactRole.ACCOMMODATION]

    def test_no_role_at_all_is_a_contact_too(self) -> None:
        assert ContactCreate.model_validate({"name": "Grandma's house"}).roles == []

    def test_a_role_outside_the_vocabulary_is_a_422(self) -> None:
        with pytest.raises(ValidationError):
            ContactCreate.model_validate({"name": "Blue Ocean", "roles": ["resort"]})

    def test_an_email_has_to_be_one(self) -> None:
        with pytest.raises(ValidationError):
            ContactCreate.model_validate({"name": "Blue Ocean", "email": "not an address"})

    def test_an_address_needs_its_country(self) -> None:
        with pytest.raises(ValidationError):
            ContactCreate.model_validate({"name": "Blue Ocean", "address": {"city": "Dahab"}})

    def test_an_address_spreads_across_every_column(self) -> None:
        """All five named, `None` where empty, so a replacement clears the old street."""
        contact = ContactCreate.model_validate({"name": "Blue Ocean", "address": {"country": "Egypt"}})

        assert address_columns(contact.address) == {
            "address_street": None,
            "address_city": None,
            "address_postcode": None,
            "address_region": None,
            "address_country": "Egypt",
        }
        assert set(address_columns(None).values()) == {None}

    def test_the_create_body_refuses_what_it_does_not_know(self) -> None:
        with pytest.raises(ValidationError):
            ContactCreate.model_validate({"name": "Blue Ocean", "address_country": "Egypt"})

    @pytest.mark.parametrize("field", ["name", "roles", "external_ids", "notes"])
    def test_a_patch_may_not_null_a_not_null_column(self, field: str) -> None:
        with pytest.raises(ValidationError, match="cannot be null"):
            ContactUpdateRequest.model_validate({field: None})

    @pytest.mark.parametrize("field", ["phone", "email", "address"])
    def test_a_patch_clears_the_nullable_members(self, field: str) -> None:
        values = ContactUpdateRequest.model_validate({field: None})

        assert field in values.model_fields_set

    def test_a_position_is_a_pair_on_the_create(self) -> None:
        contact = ContactCreate.model_validate({"name": "Blue Ocean", "latitude": 27.8506, "longitude": 34.3136})

        assert (contact.latitude, contact.longitude) == (27.8506, 34.3136)

    @pytest.mark.parametrize(
        ("schema", "body"),
        [
            (ContactCreate, {"name": "Blue Ocean", "latitude": 27.8506}),
            (ContactCreate, {"name": "Blue Ocean", "latitude": None, "longitude": 34.3136}),
            (ContactCreateInternal, {"name": "Blue Ocean", "user_id": USER_ID, "longitude": 34.3136}),
            (ContactUpdateRequest, {"latitude": 27.8506}),
            (ContactUpdateRequest, {"latitude": 27.8506, "longitude": None}),
            (ContactUpdate, {"longitude": 34.3136}),
        ],
    )
    def test_half_a_position_is_refused_on_every_write(self, schema: type[BaseModel], body: dict[str, Any]) -> None:
        """The admin panel's shapes too: they write the columns flat, and no `CHECK` stands
        behind them."""
        with pytest.raises(ValidationError, match=COORDINATE_PAIR_MESSAGE):
            schema.model_validate(body)

    @pytest.mark.parametrize("body", [{"latitude": 90.5, "longitude": 0}, {"latitude": 0, "longitude": -180.5}])
    def test_a_position_outside_the_world_is_refused(self, body: dict[str, Any]) -> None:
        with pytest.raises(ValidationError):
            ContactCreate.model_validate({"name": "Blue Ocean", **body})

    def test_a_patch_clears_the_position_with_both_halves(self) -> None:
        values = ContactUpdateRequest.model_validate({"latitude": None, "longitude": None})

        assert values.model_dump(exclude_unset=True) == {"latitude": None, "longitude": None}

    @pytest.mark.parametrize("schema", [ContactCreate, ContactUpdateRequest])
    def test_registry_entries_are_held_to_their_form_and_kept_once(self, schema: type[BaseModel]) -> None:
        entry = {"registry": "openstreetmap", "identifier": "node/33755515"}
        body: dict[str, Any] = {
            "name": "Blue Ocean",
            "external_ids": [entry, entry, {"registry": "x", "identifier": "1"}],
        }

        written = schema.model_validate(body).model_dump()["external_ids"]

        assert written == [entry, {"registry": "x", "identifier": "1"}]
        with pytest.raises(ValidationError, match="openstreetmap identifier"):
            schema.model_validate(
                {"name": "Blue Ocean", "external_ids": [{"registry": "openstreetmap", "identifier": "33755515"}]}
            )

    def test_the_position_is_flat_on_the_way_in(self) -> None:
        """As a dive site's pin is: a nested object is a member this body does not have."""
        with pytest.raises(ValidationError):
            ContactCreate.model_validate({"name": "Blue Ocean", "position": {"latitude": 27.8, "longitude": 34.3}})


class TestTheReadShape:
    def test_the_address_is_nested_and_absent_without_a_country(self) -> None:
        with_address = contacts_module._to_public_contact(
            _internal_contact(address_city="Dahab", address_country="Egypt"), user_uuid=USER_UUID
        )
        without = contacts_module._to_public_contact(_internal_contact(), user_uuid=USER_UUID)

        assert with_address.address is not None
        assert (with_address.address.city, with_address.address.country) == ("Dahab", "Egypt")
        assert without.address is None

    def test_a_stored_role_outside_the_vocabulary_reads_back_as_itself(self) -> None:
        """The column has no `CHECK`, so a read that typed the enum would 500 on a row a
        direct write left - *"A stored vocabulary is read back as a string"*."""
        read = contacts_module._to_public_contact(_internal_contact(roles=["resort"]), user_uuid=USER_UUID)

        assert read.roles == ["resort"]

    def test_the_position_is_flat_and_absent_as_nulls(self) -> None:
        placed = contacts_module._to_public_contact(
            _internal_contact(latitude=27.8506, longitude=34.3136), user_uuid=USER_UUID
        )
        unplaced = contacts_module._to_public_contact(_internal_contact(), user_uuid=USER_UUID)

        assert (placed.latitude, placed.longitude) == (27.8506, 34.3136)
        assert (unplaced.latitude, unplaced.longitude) == (None, None)


@pytest.fixture
def route_collaborators(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    stubs: dict[str, Any] = {
        "owned": AsyncMock(return_value=_internal_contact()),
        "create": AsyncMock(return_value=_internal_contact()),
        "update": AsyncMock(),
        "delete": AsyncMock(),
    }
    monkeypatch.setattr(contacts_module, "_get_owned_contact", stubs["owned"])
    monkeypatch.setattr(contacts_module.crud_contacts, "create", stubs["create"])
    monkeypatch.setattr(contacts_module.crud_contacts, "update", stubs["update"])
    monkeypatch.setattr(contacts_module.crud_contacts, "delete", stubs["delete"])
    for name in (
        "invalidate_contact_caches",
        "invalidate_dive_caches",
        "invalidate_course_caches",
        "invalidate_certification_caches",
        "invalidate_gear_caches",
        "invalidate_trip_caches",
    ):
        stubs[name] = AsyncMock()
        monkeypatch.setattr(contacts_module, name, stubs[name])
    return stubs


class TestTheRoutes:
    @pytest.mark.asyncio
    async def test_a_create_stores_the_registry_entries(self, route_collaborators: dict[str, Any]) -> None:
        entry = {"registry": "openstreetmap", "identifier": "node/33755515"}
        await contacts_module.write_contact(
            request=MagicMock(),
            contact=ContactCreate.model_validate({"name": "Blue Ocean", "external_ids": [entry]}),
            current_user=_current_user(),
            db=AsyncMock(),
        )

        stored = route_collaborators["create"].await_args.kwargs["object"]
        assert stored.model_dump()["external_ids"] == [entry]

    @pytest.mark.asyncio
    async def test_naming_the_registry_entries_replaces_them_whole(self, route_collaborators: dict[str, Any]) -> None:
        await contacts_module.patch_contact(
            request=MagicMock(),
            uuid=uuid7(),
            values=ContactUpdateRequest.model_validate({"external_ids": []}),
            current_user=_current_user(),
            db=AsyncMock(),
        )

        assert route_collaborators["update"].await_args.kwargs["object"] == {"external_ids": []}
        route_collaborators["invalidate_contact_caches"].assert_awaited_once_with(USER_ID)

    @pytest.mark.asyncio
    async def test_a_create_stores_the_address_flat(self, route_collaborators: dict[str, Any]) -> None:
        await contacts_module.write_contact(
            request=MagicMock(),
            contact=ContactCreate.model_validate(
                {"name": "Blue Ocean", "roles": ["school"], "address": {"city": "Dahab", "country": "Egypt"}}
            ),
            current_user=_current_user(),
            db=AsyncMock(),
        )

        stored = route_collaborators["create"].await_args.kwargs["object"]
        assert (stored.address_city, stored.address_country, stored.user_id) == ("Dahab", "Egypt", USER_ID)
        assert stored.roles == [ContactRole.SCHOOL]
        route_collaborators["invalidate_contact_caches"].assert_awaited_once_with(USER_ID)

    @pytest.mark.asyncio
    async def test_a_create_stores_the_position(self, route_collaborators: dict[str, Any]) -> None:
        await contacts_module.write_contact(
            request=MagicMock(),
            contact=ContactCreate.model_validate({"name": "Blue Ocean", "latitude": 27.8506, "longitude": 34.3136}),
            current_user=_current_user(),
            db=AsyncMock(),
        )

        stored = route_collaborators["create"].await_args.kwargs["object"]
        assert (stored.latitude, stored.longitude) == (27.8506, 34.3136)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("pair", [(27.8506, 34.3136), (None, None)])
    async def test_a_patch_writes_the_pair_whole(
        self, route_collaborators: dict[str, Any], pair: tuple[float | None, float | None]
    ) -> None:
        await contacts_module.patch_contact(
            request=MagicMock(),
            uuid=uuid7(),
            values=ContactUpdateRequest.model_validate({"latitude": pair[0], "longitude": pair[1]}),
            current_user=_current_user(),
            db=AsyncMock(),
        )

        written = route_collaborators["update"].await_args.kwargs["object"]
        assert written == {"latitude": pair[0], "longitude": pair[1]}

    @pytest.mark.asyncio
    async def test_naming_the_address_replaces_it_whole(self, route_collaborators: dict[str, Any]) -> None:
        await contacts_module.patch_contact(
            request=MagicMock(),
            uuid=uuid7(),
            values=ContactUpdateRequest.model_validate({"address": {"country": "Egypt"}}),
            current_user=_current_user(),
            db=AsyncMock(),
        )

        written = route_collaborators["update"].await_args.kwargs["object"]
        assert written == {
            "address_street": None,
            "address_city": None,
            "address_postcode": None,
            "address_region": None,
            "address_country": "Egypt",
        }

    @pytest.mark.asyncio
    async def test_a_rename_drops_only_the_contact_family(self, route_collaborators: dict[str, Any]) -> None:
        """Every host reads its contact by uuid, so no other family carries the name."""
        await contacts_module.patch_contact(
            request=MagicMock(),
            uuid=uuid7(),
            values=ContactUpdateRequest.model_validate({"name": "Blue Ocean Dahab"}),
            current_user=_current_user(),
            db=AsyncMock(),
        )

        route_collaborators["invalidate_contact_caches"].assert_awaited_once_with(USER_ID)
        for name in (
            "invalidate_dive_caches",
            "invalidate_course_caches",
            "invalidate_certification_caches",
            "invalidate_gear_caches",
            "invalidate_trip_caches",
        ):
            route_collaborators[name].assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_empty_patch_writes_and_drops_nothing(self, route_collaborators: dict[str, Any]) -> None:
        await contacts_module.patch_contact(
            request=MagicMock(),
            uuid=uuid7(),
            values=ContactUpdateRequest.model_validate({}),
            current_user=_current_user(),
            db=AsyncMock(),
        )

        route_collaborators["update"].assert_not_awaited()
        route_collaborators["invalidate_contact_caches"].assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_delete_drops_every_family_whose_reads_it_changes(
        self, route_collaborators: dict[str, Any]
    ) -> None:
        """Five hosts read back a null now. The trip family's sweep reaches the single trips
        as well as the list, so the trips a part stayed at need no naming."""
        await contacts_module.erase_contact(
            request=MagicMock(), uuid=uuid7(), current_user=_current_user(), db=MagicMock()
        )

        route_collaborators["delete"].assert_awaited_once()
        for name in (
            "invalidate_contact_caches",
            "invalidate_dive_caches",
            "invalidate_course_caches",
            "invalidate_certification_caches",
            "invalidate_gear_caches",
            "invalidate_trip_caches",
        ):
            route_collaborators[name].assert_awaited_once_with(USER_ID)


# ------------------------------------------------------------------ the references


class TestTheCourseWrite:
    @pytest.fixture
    def stubs(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
        course = CourseReadInternal(
            id=11,
            user_id=USER_ID,
            uuid=uuid7(),
            name="Advanced Nitrox",
            status=CourseStatus.COMPLETED,
            notes="",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        values: dict[str, Any] = {
            "owned": AsyncMock(return_value=course),
            "create": AsyncMock(return_value=course),
            "update": AsyncMock(),
            "resolve": AsyncMock(return_value=42),
            "invalidate_courses": AsyncMock(),
        }
        monkeypatch.setattr(courses_module, "_get_owned_course", values["owned"])
        monkeypatch.setattr(courses_module.crud_courses, "create", values["create"])
        monkeypatch.setattr(courses_module.crud_courses, "update", values["update"])
        monkeypatch.setattr(contact_links, "resolve_contact_id_for_user", values["resolve"])
        monkeypatch.setattr(courses_module, "invalidate_course_caches", values["invalidate_courses"])
        return values

    async def _create(self, body: dict[str, Any]) -> None:
        await courses_module.write_course(
            request=MagicMock(),
            course=CourseCreate.model_validate({"name": "Advanced Nitrox", **body}),
            current_user=_current_user(),
            db=AsyncMock(),
        )

    async def _patch(self, body: dict[str, Any]) -> None:
        await courses_module.patch_course(
            request=MagicMock(),
            uuid=uuid7(),
            values=CourseUpdateRequest.model_validate(body),
            current_user=_current_user(),
            db=AsyncMock(),
        )

    @pytest.mark.asyncio
    async def test_a_contact_uuid_is_resolved_against_the_caller(self, stubs: dict[str, Any]) -> None:
        await self._create({"contact_uuid": str(uuid7())})

        assert stubs["resolve"].await_args.kwargs["user_id"] == USER_ID
        assert stubs["create"].await_args.kwargs["object"].contact_id == 42

    @pytest.mark.asyncio
    async def test_someone_elses_contact_is_a_422(self, stubs: dict[str, Any]) -> None:
        stubs["resolve"].return_value = None

        with pytest.raises(UnprocessableEntityException, match="Contact not found"):
            await self._create({"contact_uuid": str(uuid7())})

        stubs["create"].assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_omitted_contact_uuid_leaves_the_link_alone(self, stubs: dict[str, Any]) -> None:
        await self._patch({"name": "Advanced Nitrox"})

        assert "contact_id" not in stubs["update"].await_args.kwargs["object"]
        stubs["resolve"].assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_null_contact_uuid_unlinks(self, stubs: dict[str, Any]) -> None:
        await self._patch({"contact_uuid": None})

        assert stubs["update"].await_args.kwargs["object"] == {"contact_id": None}

    def test_the_read_carries_the_uuid_alone(self) -> None:
        contact_uuid = uuid7()
        course = CourseReadInternal(
            id=11,
            user_id=USER_ID,
            uuid=uuid7(),
            name="Advanced Nitrox",
            status=CourseStatus.COMPLETED,
            contact_id=3,
            notes="",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

        read = courses_module._to_public_course(course, user_uuid=USER_UUID, contact_uuid=contact_uuid)
        unlinked = courses_module._to_public_course(course, user_uuid=USER_UUID)

        assert (read.contact_uuid, unlinked.contact_uuid) == (contact_uuid, None)
        assert {"contact_id", "training_center"}.isdisjoint(read.model_dump())


class TestTheCertificationWrite:
    def test_both_write_shapes_take_the_reference(self) -> None:
        contact_uuid = uuid7()
        created = CertificationCreate.model_validate(
            {"agency": "padi", "name": "Open Water", "contact_uuid": str(contact_uuid)}
        )
        patched = CertificationUpdateRequest.model_validate({"contact_uuid": None})

        assert created.contact_uuid == contact_uuid
        assert "contact_uuid" in patched.model_fields_set

    def test_the_read_carries_the_uuid_alone(self) -> None:
        contact_uuid = uuid7()
        internal = certifications_module.CertificationReadInternal(
            id=1,
            user_id=USER_ID,
            uuid=uuid7(),
            agency="padi",
            name="Open Water",
            contact_id=3,
            notes="",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

        read = certifications_module._to_public_certification(internal, user_uuid=USER_UUID, contact_uuid=contact_uuid)

        assert read.contact_uuid == contact_uuid
        assert "training_center" not in read.model_dump()

    def test_a_vanished_contact_is_named_in_the_integrity_message(self) -> None:
        assert (
            certifications_module._FK_CONSTRAINT_MESSAGES["certification_contact_id_fkey"]
            == contact_links.CONTACT_NOT_FOUND
        )


class TestTheOtherHosts:
    @pytest.mark.asyncio
    async def test_a_dive_patch_resolves_and_clears_the_contact(self, monkeypatch: pytest.MonkeyPatch) -> None:
        resolve = AsyncMock(return_value=7)
        monkeypatch.setattr(dives_module, "resolve_contact_reference", resolve)

        linked = await dives_module._link_updates(
            MagicMock(), DiveUpdateRequest.model_validate({"contact_uuid": str(uuid7())}), USER_ID
        )
        cleared = await dives_module._link_updates(
            MagicMock(), DiveUpdateRequest.model_validate({"contact_uuid": None}), USER_ID
        )
        untouched = await dives_module._link_updates(MagicMock(), DiveUpdateRequest.model_validate({}), USER_ID)

        assert (linked, cleared, untouched) == ({"contact_id": 7}, {"contact_id": None}, {})

    def test_a_vanished_contact_is_named_in_the_dives_integrity_message(self) -> None:
        error = IntegrityError("insert", {}, Exception('violates foreign key constraint "dive_contact_id_fkey"'))

        assert dives_module._fk_error_detail(error) == "Contact not found."

    def test_a_service_record_patch_takes_the_reference(self) -> None:
        values = GearServiceRecordUpdateRequest.model_validate({"contact_uuid": None, "performed_by": "Ahmed"})

        assert values.model_dump(exclude_unset=True, exclude={"contact_uuid"}) == {"performed_by": "Ahmed"}
        assert "contact_uuid" in values.model_fields_set

    @pytest.mark.asyncio
    async def test_a_part_staying_at_someone_elses_contact_is_refused_before_the_trip_exists(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Resolved before the trip row is written, so a refused part leaves no trip behind
        without its parts."""
        create = AsyncMock()
        monkeypatch.setattr(trips_module, "trip_name_exists", AsyncMock(return_value=False))
        monkeypatch.setattr(trips_module, "resolve_contact_ids_for_user", AsyncMock(return_value=None))
        monkeypatch.setattr(trips_module.crud_trips, "create", create)

        with pytest.raises(UnprocessableEntityException, match="Contact not found"):
            await trips_module.write_trip(
                request=MagicMock(),
                trip=TripCreate.model_validate({"name": "Dahab", "parts": [{"accommodation_uuid": str(uuid7())}]}),
                current_user=_current_user(),
                db=MagicMock(),
            )

        create.assert_not_awaited()


# ------------------------------------------------------------------ against Postgres


@pytest.mark.skipif(not db_available(), reason="No database connection available")
class TestTheDatabase:
    @pytest.mark.asyncio
    async def test_two_contacts_may_share_a_name(
        self, monkeypatch: pytest.MonkeyPatch, async_db: AsyncSession, diver: User
    ) -> None:
        """Through the routes: two creates of one name both succeed, and so does a rename onto a
        name another contact holds."""
        monkeypatch.setattr(contacts_module, "invalidate_contact_caches", AsyncMock())
        current_user = {"id": diver.id, "uuid": diver.uuid, "username": diver.username, "is_superuser": False}
        name = f"Boss Frog's {uuid7().hex[-8:]}"

        async def create(name: str) -> Any:
            return await contacts_module.write_contact(
                request=MagicMock(),
                contact=ContactCreate.model_validate({"name": name}),
                current_user=current_user,
                db=async_db,
            )

        first, second = await create(name), await create(name.upper())
        other = await create("Somewhere else")
        await contacts_module.patch_contact(
            request=MagicMock(),
            uuid=other.uuid,
            values=ContactUpdateRequest.model_validate({"name": name}),
            current_user=current_user,
            db=async_db,
        )

        rows = (await async_db.execute(select(Contact.uuid).where(Contact.user_id == diver.id))).scalars().all()
        assert {first.uuid, second.uuid, other.uuid} <= set(rows)
        named = await async_db.execute(
            select(Contact.uuid).where(Contact.user_id == diver.id, func.lower(Contact.name) == name.lower())
        )
        assert len(named.scalars().all()) == 3

    @pytest.mark.asyncio
    async def test_the_list_orders_two_of_one_name_by_the_row(
        self, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        """The name alone is no total order once two contacts share one, so a page boundary
        between them would show one twice and the other never."""
        name = f"Aaa Twin {uuid7().hex[-8:]}"
        rows = [Contact(user_id=diver.id, name=name) for _ in range(3)]
        db.add_all(rows)
        db.commit()
        ids = sorted(row.id for row in rows)

        pages = [
            await contacts_module._contact_cache._read_list_uncached(
                request=MagicMock(),
                user_id=diver.id,
                user_uuid=diver.uuid,
                db=async_db,
                page=page,
                items_per_page=1,
                search=search,
            )
            for search in (None, name.lower())
            for page in (1, 2, 3)
        ]

        by_id = {row.uuid: row.id for row in rows}
        seen = [by_id[uuid_pkg.UUID(str(page["data"][0]["uuid"]))] for page in pages]
        assert seen == ids + ids

    @pytest.mark.asyncio
    async def test_registry_entries_are_stored_and_read_back(
        self, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        contact = create_contact(db, diver)
        entry = {"registry": "openstreetmap", "identifier": "node/33755515"}

        await crud_contacts.update(db=async_db, object={"external_ids": [entry]}, uuid=contact.uuid)
        row = await crud_contacts.get(
            db=async_db, uuid=contact.uuid, schema_to_select=ContactReadInternal, return_as_model=True
        )

        assert isinstance(row, ContactReadInternal)
        assert [entry.model_dump() for entry in row.external_ids] == [entry]
        assert await identifiers_on_contacts(async_db, diver.id, "openstreetmap") == {"node/33755515"}
        assert await identifiers_on_contacts(async_db, diver.id, "wikidata") == set()

    def test_a_street_without_a_country_is_refused(self, db: Session, diver: User) -> None:
        """The admin form writes the columns flat, past the request shape's rule."""
        db.add(Contact(user_id=diver.id, name=f"Nowhere {uuid7().hex[-8:]}", address_street="Mashraba"))
        with pytest.raises(IntegrityError, match="ck_contact_address_has_country"):
            db.commit()
        db.rollback()

    @pytest.mark.asyncio
    async def test_a_position_is_stored_read_back_and_cleared(
        self, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        """Through the select the single read and the create's response make, so the read
        shape is proven to name both columns."""
        contact = create_contact(db, diver)

        async def read() -> tuple[float | None, float | None]:
            row = await crud_contacts.get(
                db=async_db, uuid=contact.uuid, schema_to_select=ContactReadInternal, return_as_model=True
            )
            assert isinstance(row, ContactReadInternal)
            return row.latitude, row.longitude

        assert await read() == (None, None)
        await crud_contacts.update(db=async_db, object={"latitude": 27.8506, "longitude": 34.3136}, uuid=contact.uuid)
        assert await read() == (27.8506, 34.3136)
        await crud_contacts.update(db=async_db, object={"latitude": None, "longitude": None}, uuid=contact.uuid)
        assert await read() == (None, None)

    @pytest.mark.asyncio
    async def test_someone_elses_contact_never_resolves(
        self, db: Session, async_db: AsyncSession, diver: User, other_diver: User
    ) -> None:
        theirs = create_contact(db, other_diver)
        mine = create_contact(db, diver)

        assert await resolve_contact_id_for_user(async_db, contact_uuid=theirs.uuid, user_id=diver.id) is None
        assert (
            await resolve_contact_ids_for_user(async_db, contact_uuids=[mine.uuid, theirs.uuid], user_id=diver.id)
            is None
        )
        assert await resolve_contact_ids_for_user(async_db, contact_uuids=[mine.uuid], user_id=diver.id) == {
            mine.uuid: mine.id
        }
        assert await get_contact_uuids_by_ids(async_db, contact_ids=[theirs.id, None], user_id=diver.id) == {}

    @pytest.mark.asyncio
    async def test_a_part_reads_its_accommodation_back_by_uuid(
        self, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        trip = create_trip(db, diver)
        contact = create_contact(db, diver, roles=["accommodation"])
        trip_id, contact_uuid, contact_id = trip.id, contact.uuid, contact.id

        await replace_parts_for_trip(
            db=async_db,
            trip_id=trip_id,
            parts=[TripPartInput(start_date=date(2026, 6, 1), accommodation_uuid=contact_uuid), TripPartInput()],
            accommodation_ids={contact_uuid: contact_id},
        )

        first, second = await get_parts_for_trip(async_db, trip_id)
        assert (first.accommodation_uuid, second.accommodation_uuid) == (contact_uuid, None)

    @pytest.mark.asyncio
    async def test_deleting_a_contact_unlinks_all_five_references(
        self, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        """`ON DELETE SET NULL` on every one: the rows survive and keep everything else."""
        contact = create_contact(db, diver)
        contact_id, contact_uuid = contact.id, contact.uuid
        dive = create_dive(db, diver)
        course = create_course(db, diver)
        card = create_certification(db, diver)
        record = create_gear_service_record(db, diver, create_gear_item(db, diver))
        trip = create_trip(db, diver)
        for row in (dive, course, card, record):
            row.contact_id = contact_id
        db.commit()
        db.query(TripPart).filter(TripPart.trip_id == trip.id).update({"accommodation_contact_id": contact_id})
        db.commit()
        ids: list[tuple[type[Dive | Course | Certification | GearServiceRecord], int]] = [
            (Dive, dive.id),
            (Course, course.id),
            (Certification, card.id),
            (GearServiceRecord, record.id),
        ]
        trip_id = trip.id

        await crud_contacts.delete(db=async_db, uuid=contact_uuid)

        db.expunge_all()
        assert db.get(Contact, contact_id) is None
        for model, row_id in ids:
            stored: Any = db.get(model, row_id)
            assert stored is not None and stored.contact_id is None, model.__name__
        (part,) = db.query(TripPart).filter(TripPart.trip_id == trip_id).all()
        assert part.accommodation_contact_id is None


@pytest.mark.skipif(not db_available(), reason="No database connection available")
class TestTheReadsCarryTheReference:
    """Through the real read bodies and a real session: the list path is separate from the
    single read on every host, and a client resolves the name from the uuid."""

    @pytest.mark.asyncio
    async def test_the_dive_list_and_the_single_dive(self, db: Session, async_db: AsyncSession, diver: User) -> None:
        contact = create_contact(db, diver)
        dive = create_dive(db, diver)
        dive.contact_id = contact.id
        db.commit()
        dive_uuid, contact_uuid, user_id, user_uuid = dive.uuid, contact.uuid, diver.id, diver.uuid

        page = await dives_module._cached_read_dives.__wrapped__(  # type: ignore[attr-defined]
            request=None,
            user_id=user_id,
            user_uuid=user_uuid,
            db=async_db,
            page=1,
            items_per_page=10,
            trip_id=None,
            course_id=None,
            dive_site_id=None,
            gear_item_id=None,
            species_id=None,
            person_id=None,
            tag_id=None,
            dive_type=None,
            sort=DiveListSort.DATE,
        )
        single = await dives_module._cached_read_dive.__wrapped__(  # type: ignore[attr-defined]
            request=None, user_id=user_id, uuid=dive_uuid, owner_uuid=user_uuid, db=async_db
        )

        assert [row["contact_uuid"] for row in page["data"]] == [contact_uuid]
        assert single.contact_uuid == contact_uuid

    @pytest.mark.asyncio
    async def test_a_course_and_a_card_on_both_paths(self, db: Session, async_db: AsyncSession, diver: User) -> None:
        contact = create_contact(db, diver)
        course = create_course(db, diver)
        card = create_certification(db, diver)
        course.contact_id = card.contact_id = contact.id
        db.commit()
        contact_uuid = contact.uuid
        course_uuid, card_uuid, user_id, user_uuid = course.uuid, card.uuid, diver.id, diver.uuid

        courses = await courses_module._cached_read_courses.__wrapped__(  # type: ignore[attr-defined]
            request=None,
            user_id=user_id,
            user_uuid=user_uuid,
            db=async_db,
            page=1,
            items_per_page=10,
            search=None,
            date_from=None,
            date_to=None,
            agency=None,
            status=None,
        )
        one_course = await courses_module._cached_read_course.__wrapped__(  # type: ignore[attr-defined]
            request=None, user_id=user_id, uuid=course_uuid, owner_uuid=user_uuid, db=async_db
        )
        cards = await certifications_module._cached_read_certifications.__wrapped__(  # type: ignore[attr-defined]
            request=None, user_id=user_id, user_uuid=user_uuid, db=async_db, page=1, items_per_page=10, course_id=None
        )
        one_card = await certifications_module._cached_read_certification.__wrapped__(  # type: ignore[attr-defined]
            request=None, user_id=user_id, uuid=card_uuid, owner_uuid=user_uuid, db=async_db
        )

        assert [row["contact_uuid"] for row in courses["data"]] == [contact_uuid]
        assert one_course.contact_uuid == contact_uuid
        assert [row["contact_uuid"] for row in cards["data"]] == [contact_uuid]
        assert one_card.contact_uuid == contact_uuid

    @pytest.mark.asyncio
    async def test_a_service_record_names_its_shop_on_both_paths(
        self, db: Session, async_db: AsyncSession, diver: User
    ) -> None:
        contact = create_contact(db, diver, roles=["shop"])
        item = create_gear_item(db, diver)
        record = create_gear_service_record(db, diver, item)
        record.contact_id = contact.id
        db.commit()
        contact_uuid, record_uuid, item_uuid, user_id, user_uuid = (
            contact.uuid,
            record.uuid,
            item.uuid,
            diver.id,
            diver.uuid,
        )

        page = await gear_service_module._cached_read_records.__wrapped__(  # type: ignore[attr-defined]
            request=None,
            user_id=user_id,
            user_uuid=user_uuid,
            db=async_db,
            page=1,
            items_per_page=10,
            gear_item_id=None,
            gear_service_schedule_id=None,
        )
        single = await gear_service_module._cached_read_record.__wrapped__(  # type: ignore[attr-defined]
            request=None,
            user_id=user_id,
            uuid=record_uuid,
            owner_uuid=user_uuid,
            gear_item_uuid=item_uuid,
            gear_service_schedule_uuid=None,
            db=async_db,
        )

        assert [row["contact_uuid"] for row in page["data"]] == [contact_uuid]
        assert single.contact_uuid == contact_uuid


def test_every_role_is_the_format_s() -> None:
    """Value for value and in order, DiveJSON §6.18's vocabulary - the web mirrors it by hand
    and the export writes it through."""
    import divejson.converter

    assert [role.value for role in ContactRole] == list(divejson.converter.contact_roles())
