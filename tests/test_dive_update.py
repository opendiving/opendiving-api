"""Unit tests for `PATCH /dive/{uuid}` (`api/v1/dives.py::patch_dive`,
`schemas/dive.py::DiveUpdate`).

Two behaviours live here that nothing else pinned, both about the difference between a
field being *omitted* and being sent as an explicit `null`:

* `trip_uuid` is nullable, so an explicit null is the only way to detach a dive from its
  trip. The web client relies on this - it is how "remove from trip" is implemented - and
  the whole thing rests on one `model_fields_set` branch that had no test. `course_uuid`
  is the same field with the same branch, added later, and gets the same coverage rather
  than being trusted to the symmetry.
* `dive_number`/`start_time`/`submerged_time`/`notes` are `NOT NULL`, so an explicit null is
  simply invalid, and used to surface as a 422 reading "Invalid reference: a related
  record does not exist." - a foreign-key message for a not-null problem.

No database: `patch_dive`'s collaborators are stubbed and the assertions are on the
`update_data` it hands to `crud_dives.update`, which is where both behaviours are decided.

`TestMixtureFieldsAreClosed` is here for a related reason - it is about a body the schema
must refuse rather than one it must interpret, and this is the only module that validates
the dive request schemas directly.
"""

import uuid as uuid_pkg
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import BaseModel, ValidationError
from uuid6 import uuid7

from src.app.api.v1 import dives as dives_module
from src.app.core.exceptions.http_exceptions import UnprocessableEntityException
from src.app.crud.crud_dive_species import StoredSighting
from src.app.schemas.dive import (
    DiveCreateRequest,
    DiveRead,
    DiveReadInternal,
    DiveUpdate,
    DiveUpdateRequest,
    WaterType,
)
from src.app.schemas.dive_mixture import GasRole, TankUsage

TRIP_UUID = uuid7()
COURSE_UUID = uuid7()
# The one species uuid the stubbed resolver refuses, so the "not found" branch is reachable
# without a database.
UNKNOWN_SPECIES_UUID = uuid7()
START_TIME = datetime(2026, 4, 4, 10, 4, 47, tzinfo=timezone(timedelta(hours=2)))


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Stubs out everything `patch_dive` touches and records the `update_data` it builds.

    `resolve_trip_id_for_user` is stubbed to a fixed id so the attach case can assert the
    route translated the public uuid rather than storing it.
    """
    seen: dict[str, Any] = {}

    async def _fake_resolve_species(*, db: Any, species_uuids: list[uuid_pkg.UUID]) -> dict | None:
        """Every uuid resolves, unless a test asked for the unknown-species branch by
        passing `UNKNOWN_SPECIES_UUID`."""
        if UNKNOWN_SPECIES_UUID in species_uuids:
            return None
        return {value: index + 100 for index, value in enumerate(species_uuids)}

    async def _record_sightings(*, db: Any, dive_id: int, sightings: list[StoredSighting], commit: bool) -> None:
        seen["sightings"] = sightings

    db_dive = MagicMock()
    db_dive.id = 11
    db_dive.user_id = 1
    # Real values, not the `MagicMock` attribute access every other field here gets:
    # `patch_dive` compares the stored depths against the incoming ones, and a mock would
    # raise on the comparison rather than exercising it.
    db_dive.avg_depth = None
    db_dive.max_depth = None

    async def fake_update(*, db: Any, object: dict, uuid: uuid_pkg.UUID, commit: bool) -> None:
        seen["update_data"] = object

    monkeypatch.setattr(dives_module, "_get_owned_dive", AsyncMock(return_value=db_dive))
    monkeypatch.setattr(dives_module, "_hold_dive", AsyncMock())
    monkeypatch.setattr(dives_module.crud_dives, "update", fake_update)
    monkeypatch.setattr(dives_module, "resolve_trip_id_for_user", AsyncMock(return_value=77))
    monkeypatch.setattr(dives_module, "resolve_course_id_for_user", AsyncMock(return_value=88))
    monkeypatch.setattr(dives_module, "resolve_species_ids", AsyncMock(side_effect=_fake_resolve_species))
    monkeypatch.setattr(dives_module, "replace_species_for_dive", AsyncMock(side_effect=_record_sightings))
    monkeypatch.setattr(dives_module, "recalculate_dive_stats", AsyncMock())
    monkeypatch.setattr(dives_module, "recalculate_gear_dive_counts", AsyncMock())
    monkeypatch.setattr(dives_module, "invalidate_dive_caches", AsyncMock())
    monkeypatch.setattr(dives_module, "invalidate_gear_caches", AsyncMock())
    monkeypatch.setattr(dives_module, "invalidate_trip_caches", AsyncMock())
    monkeypatch.setattr(dives_module, "invalidate_dive_site_caches", AsyncMock())
    monkeypatch.setattr(dives_module, "invalidate_contact_caches", AsyncMock())
    monkeypatch.setattr(dives_module, "invalidate_course_caches", AsyncMock())

    return seen


async def _patch(values: DiveUpdateRequest) -> None:
    await dives_module.patch_dive(
        request=MagicMock(),
        uuid=uuid7(),
        values=values,
        current_user={"id": 1, "uuid": uuid7()},
        db=MagicMock(flush=AsyncMock(), commit=AsyncMock()),
    )


class TestTripDetach:
    """An explicit `trip_uuid: null` detaches a dive from its trip; omitting the key
    leaves the trip alone.

    This is the fix the web client's "remove from trip" depends on, and it rests entirely
    on `if "trip_uuid" in values.model_fields_set`. Delete that branch and the first test
    here fails - `trip_id` never reaches `update_data`, so the dive keeps its trip and the
    diver's edit silently does nothing.
    """

    @pytest.mark.asyncio
    async def test_explicit_null_detaches_the_dive(self, captured: dict[str, Any]) -> None:
        await _patch(DiveUpdateRequest.model_validate({"trip_uuid": None}))

        assert captured["update_data"]["trip_id"] is None

    @pytest.mark.asyncio
    async def test_an_omitted_key_leaves_the_trip_alone(self, captured: dict[str, Any]) -> None:
        # `notes` is here only so there is *something* to update - `patch_dive` skips the
        # write entirely when `update_data` is empty, which would pass this test for the
        # wrong reason.
        await _patch(DiveUpdateRequest.model_validate({"notes": "Viz was better than forecast"}))

        assert "trip_id" not in captured["update_data"]

    @pytest.mark.asyncio
    async def test_a_uuid_is_translated_to_the_internal_id(self, captured: dict[str, Any]) -> None:
        await _patch(DiveUpdateRequest.model_validate({"trip_uuid": str(TRIP_UUID)}))

        # The public uuid must never reach the column; `resolve_trip_id_for_user` is what
        # scopes the lookup to trips this user actually owns.
        assert captured["update_data"]["trip_id"] == 77
        assert "trip_uuid" not in captured["update_data"]

    @pytest.mark.asyncio
    async def test_an_unknown_trip_is_rejected_before_the_write(
        self, captured: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Via `monkeypatch` rather than a bare assignment, which would leak the stub into
        # every later test in the session.
        monkeypatch.setattr(dives_module, "resolve_trip_id_for_user", AsyncMock(return_value=None))

        with pytest.raises(UnprocessableEntityException, match="Trip not found"):
            await _patch(DiveUpdateRequest.model_validate({"trip_uuid": str(TRIP_UUID)}))

        assert "update_data" not in captured


class TestCourseDetach:
    """The `course_uuid` twin of `TestTripDetach`, on the branch that arrived with courses.

    Written out rather than parametrized with the trip cases: the two resolve through
    different helpers and answer with different messages, and a shared parametrize would
    pass with either branch deleted as long as the other survived.
    """

    @pytest.mark.asyncio
    async def test_explicit_null_detaches_the_dive(self, captured: dict[str, Any]) -> None:
        await _patch(DiveUpdateRequest.model_validate({"course_uuid": None}))

        assert captured["update_data"]["course_id"] is None

    @pytest.mark.asyncio
    async def test_an_omitted_key_leaves_the_course_alone(self, captured: dict[str, Any]) -> None:
        await _patch(DiveUpdateRequest.model_validate({"notes": "Viz was better than forecast"}))

        assert "course_id" not in captured["update_data"]

    @pytest.mark.asyncio
    async def test_a_uuid_is_translated_to_the_internal_id(self, captured: dict[str, Any]) -> None:
        await _patch(DiveUpdateRequest.model_validate({"course_uuid": str(COURSE_UUID)}))

        assert captured["update_data"]["course_id"] == 88
        assert "course_uuid" not in captured["update_data"]

    @pytest.mark.asyncio
    async def test_an_unknown_course_is_rejected_before_the_write(
        self, captured: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(dives_module, "resolve_course_id_for_user", AsyncMock(return_value=None))

        with pytest.raises(UnprocessableEntityException, match="Course not found"):
            await _patch(DiveUpdateRequest.model_validate({"course_uuid": str(COURSE_UUID)}))

        assert "update_data" not in captured

    @pytest.mark.asyncio
    async def test_detaching_from_both_at_once_works(self, captured: dict[str, Any]) -> None:
        """The two branches are independent, and a diver clearing both in one edit is the
        ordinary way a mis-tagged training dive gets fixed."""
        await _patch(DiveUpdateRequest.model_validate({"trip_uuid": None, "course_uuid": None}))

        assert captured["update_data"]["trip_id"] is None
        assert captured["update_data"]["course_id"] is None


class TestSpeciesReplacement:
    """`sightings` follows the rule the other list-valued fields already follow - omitted
    leaves them alone, `[]` clears them, a list replaces them wholesale.

    Worth its own class rather than trusting the symmetry, because species arrived last and
    the branch that gates cache invalidation had to grow a fourth clause. A `sightings` edit
    that skipped it would leave a dive's cached read showing the old sightings for the full
    hour that key lives.
    """

    @pytest.mark.asyncio
    async def test_a_list_is_written_in_the_order_given(self, captured: dict[str, Any]) -> None:
        first, second = uuid7(), uuid7()

        await _patch(
            DiveUpdateRequest.model_validate(
                {
                    "sightings": [
                        {"species_uuid": str(first), "count": 3, "notes": "Hunting over the sand"},
                        {"species_uuid": str(second), "abundance": "many"},
                    ]
                }
            )
        )

        # Resolved to internal ids, in order, each keeping its count or band and its note: the
        # public uuid must never reach the column.
        assert captured["sightings"] == [
            StoredSighting(species_id=100, count=3, notes="Hunting over the sand"),
            StoredSighting(species_id=101, abundance="many"),
        ]

    @pytest.mark.asyncio
    async def test_an_empty_list_clears_them(self, captured: dict[str, Any]) -> None:
        """Distinct from omitting the key, and the only way a diver removes their last
        sighting."""
        await _patch(DiveUpdateRequest.model_validate({"sightings": []}))

        assert captured["sightings"] == []

    @pytest.mark.asyncio
    async def test_an_omitted_key_leaves_them_untouched(self, captured: dict[str, Any]) -> None:
        await _patch(DiveUpdateRequest.model_validate({"notes": "Turtle on the safety stop"}))

        assert "sightings" not in captured

    @pytest.mark.asyncio
    async def test_an_unknown_species_is_rejected_before_the_write(self, captured: dict[str, Any]) -> None:
        """A 422 naming which, like an unknown trip or gear item - not a 403. There is no
        ownership to fail here (the catalog is global), only existence."""
        with pytest.raises(UnprocessableEntityException, match="Species not found."):
            await _patch(DiveUpdateRequest.model_validate({"sightings": [{"species_uuid": str(UNKNOWN_SPECIES_UUID)}]}))

        assert "sightings" not in captured

    @pytest.mark.asyncio
    async def test_a_species_only_edit_still_invalidates_the_caches(
        self, captured: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The fourth clause on the invalidation gate. A PATCH carrying nothing but
        `sightings` leaves `update_data` empty, so without it the whole block is skipped and
        `user_{id}_dive:{uuid}` keeps serving the old sightings for an hour."""
        invalidate = AsyncMock()
        monkeypatch.setattr(dives_module, "invalidate_dive_caches", invalidate)

        await _patch(DiveUpdateRequest.model_validate({"sightings": [{"species_uuid": str(uuid7())}]}))

        invalidate.assert_awaited_once()


class TestTheSightingRules:
    """A sighting's two rules the format states and the write schemas hold: one per species
    on a dive, and a count that is a positive number the column can store or no count."""

    @pytest.mark.parametrize("schema", [DiveCreateRequest, DiveUpdateRequest])
    def test_a_species_named_twice_is_refused_naming_it(self, schema: type[BaseModel]) -> None:
        """Not collapsed to the first: the two may carry different counts, and nothing says
        which the diver meant."""
        repeated = uuid7()
        body: dict[str, Any] = {
            "sightings": [
                {"species_uuid": str(repeated), "count": 2},
                {"species_uuid": str(uuid7())},
                {"species_uuid": str(repeated), "count": 5},
            ]
        }
        if schema is DiveCreateRequest:
            body |= {"dive_number": 1, "start_time": START_TIME.isoformat(), "submerged_time": 1800}

        with pytest.raises(ValidationError) as caught:
            schema.model_validate(body)

        [error] = caught.value.errors()
        assert error["loc"] == ("sightings",)
        assert str(repeated) in error["msg"]

    @pytest.mark.parametrize("count", [0, -1, 2**31])
    def test_a_count_outside_one_to_the_columns_width_is_refused(self, count: int) -> None:
        """Zero is not a sighting - "looked for and not seen" is a survey fact - and the top is
        where a Postgres `integer` ends."""
        with pytest.raises(ValidationError):
            DiveUpdateRequest.model_validate({"sightings": [{"species_uuid": str(uuid7()), "count": count}]})

    def test_a_count_and_a_band_together_are_refused(self) -> None:
        """Two answers to one question; the format forbids the pair, and the message names it."""
        with pytest.raises(ValidationError) as caught:
            DiveUpdateRequest.model_validate(
                {"sightings": [{"species_uuid": str(uuid7()), "count": 3, "abundance": "few"}]}
            )

        [error] = caught.value.errors()
        assert error["loc"] == ("sightings", 0)
        assert "a count or an abundance band, not both" in error["msg"]

    def test_a_band_outside_the_vocabulary_is_refused(self) -> None:
        with pytest.raises(ValidationError) as caught:
            DiveUpdateRequest.model_validate({"sightings": [{"species_uuid": str(uuid7()), "abundance": "lots"}]})

        [error] = caught.value.errors()
        assert error["loc"] == ("sightings", 0, "abundance")

    def test_an_absent_count_and_note_read_as_seen_and_nothing_written(self) -> None:
        """Seen, not counted - never `1` - and the empty note every notes column spells
        absence with."""
        body = DiveUpdateRequest.model_validate({"sightings": [{"species_uuid": str(uuid7())}]})

        assert body.sightings is not None
        [sighting] = body.sightings
        assert (sighting.count, sighting.abundance, sighting.notes) == (None, None, "")

    def test_a_sighting_takes_no_member_it_does_not_define(self) -> None:
        with pytest.raises(ValidationError):
            DiveUpdateRequest.model_validate({"sightings": [{"species_uuid": str(uuid7()), "size": "large"}]})

    def test_the_retired_member_is_refused(self) -> None:
        """No spelling of the old list is accepted for the deploy window."""
        with pytest.raises(ValidationError):
            DiveUpdateRequest.model_validate({"species_uuids": [str(uuid7())]})


class TestNonNullableFields:
    """`dive_number`, `start_time`, `submerged_time` and `notes` map to `NOT NULL` columns, so
    an explicit null is refused by the schema with a message naming the field - rather
    than surviving into the UPDATE and coming back as a foreign-key error.

    Only the dive-specific half is here. The rule itself now lives on
    `RejectsExplicitNulls` and is exercised against every update schema (`DiveUpdate`
    included) in `test_update_explicit_nulls.py`; what that generic sweep *can't* reach
    is below - `trip_uuid`, which is a field with no column of its own, and the
    `start_time`/`utc_offset_minutes` pairing the guard exists to protect.
    """

    def test_still_accepts_a_null_for_trip_uuid(self) -> None:
        # The one nullable field on this schema that isn't a column, so the generic
        # nullable-column sweep can't see it - and the one whose explicit null is load
        # bearing: it is how the web client detaches a dive from its trip.
        values = DiveUpdate.model_validate({"trip_uuid": None})

        assert "trip_uuid" in values.model_fields_set
        assert values.trip_uuid is None

    @pytest.mark.asyncio
    async def test_a_real_start_time_still_splits_into_instant_and_offset(self, captured: dict[str, Any]) -> None:
        await _patch(DiveUpdateRequest.model_validate({"start_time": START_TIME.isoformat()}))

        # The pair must move together: storing one without the other is what left
        # `utc_offset_minutes` describing the previous start time.
        assert captured["update_data"]["start_time"] == datetime(2026, 4, 4, 8, 4, 47, tzinfo=UTC)
        assert captured["update_data"]["utc_offset_minutes"] == 120

    @pytest.mark.asyncio
    async def test_an_untouched_start_time_leaves_the_offset_alone(self, captured: dict[str, Any]) -> None:
        await _patch(DiveUpdateRequest.model_validate({"submerged_time": 2048}))

        assert "start_time" not in captured["update_data"]
        assert "utc_offset_minutes" not in captured["update_data"]


class TestABlankBoatName:
    """Refused on the way in, and read back if a row holds one anyway - a read that refused it
    would 500 every list page the dive is on."""

    def test_a_write_refuses_it(self) -> None:
        with pytest.raises(ValidationError):
            DiveUpdate.model_validate({"boat_name": "   "})

    @pytest.mark.parametrize("shape", [DiveRead, DiveReadInternal])
    def test_a_read_carries_it(self, shape: type[BaseModel]) -> None:
        row = {
            "id": 5,
            "uuid": uuid7(),
            "user_id": 7,
            "user_uuid": uuid7(),
            "dive_number": 1,
            "start_time": datetime(2026, 6, 1, 9, 0, tzinfo=UTC),
            "utc_offset_minutes": 120,
            "submerged_time": 1800,
            "notes": "",
            "created_at": datetime(2026, 1, 1, tzinfo=UTC),
            "boat_name": "  ",
        }

        assert shape.model_validate(row).boat_name == "  "  # type: ignore[attr-defined]


class TestMixtureFieldsAreClosed:
    """`DiveMixtureCreate` is `extra="forbid"`, so a field the API doesn't have is a 422
    naming it rather than a value quietly dropped on the floor.

    Pinned because the removal of `DiveMixture.name` (see DECISIONS.md) *relies* on this:
    a client that keeps sending the old label has to be told, since a silent drop would
    let a form go on collecting something that no longer lands anywhere. Loosening the
    config would turn that into data loss with no failure to notice.
    """

    @pytest.mark.parametrize("request_schema", [DiveCreateRequest, DiveUpdateRequest])
    def test_a_removed_mixture_field_is_refused_by_name(self, request_schema: type[BaseModel]) -> None:
        body: dict[str, Any] = {
            "mixtures": [{"volume": 12.0, "oxygen": 21.0, "helium": 0.0, "name": "Back Gas"}],
        }
        if request_schema is DiveCreateRequest:
            body |= {
                "dive_number": 1,
                "start_time": START_TIME.isoformat(),
                "submerged_time": 2048,
            }

        with pytest.raises(ValidationError) as exc_info:
            request_schema.model_validate(body)

        message = str(exc_info.value)
        assert "name" in message
        assert "extra_forbidden" in message

    @pytest.mark.parametrize("request_schema", [DiveCreateRequest, DiveUpdateRequest])
    def test_a_dive_carrying_duration_is_refused_by_name(self, request_schema: type[BaseModel]) -> None:
        """A dive's time in the water is `submerged_time`, and nothing reads `duration` as it: a
        client still sending the old name is told, rather than saving a dive without its figure."""
        body: dict[str, Any] = {"duration": 2048}
        if request_schema is DiveCreateRequest:
            body |= {"dive_number": 1, "start_time": START_TIME.isoformat(), "submerged_time": 2048}

        with pytest.raises(ValidationError) as exc_info:
            request_schema.model_validate(body)

        assert [(error["type"], error["loc"]) for error in exc_info.value.errors()] == [
            ("extra_forbidden", ("duration",))
        ]

    def test_the_surviving_mixture_fields_still_validate(self) -> None:
        values = DiveUpdateRequest.model_validate(
            {
                "mixtures": [
                    {
                        "volume": 12.0,
                        "oxygen": 32.0,
                        "helium": 0.0,
                        "po2_limit": 1.4,
                        "role": "deco",
                        "usage": "staged",
                    }
                ]
            }
        )

        assert values.mixtures is not None
        assert values.mixtures[0].role is GasRole.DECO
        assert values.mixtures[0].usage is TankUsage.STAGED

    def test_a_mixture_with_no_usage_reads_back_as_not_recorded(self) -> None:
        """Null is the answer for every cylinder until a diver gives another one - no
        dive-computer format carries the distinction, so no import can set it.
        """
        values = DiveUpdateRequest.model_validate({"mixtures": [{"volume": 12.0, "oxygen": 21.0, "helium": 0.0}]})

        assert values.mixtures is not None
        assert values.mixtures[0].usage is None

    @pytest.mark.parametrize("bad", ["manifolded", "Parallel", "sidemount", ""])
    def test_a_usage_outside_the_vocabulary_is_refused(self, bad: str) -> None:
        """The closed vocabulary is enforced in Pydantic and nowhere else - there is no DB
        `CHECK`, the same call as `GasRole` and `GearType`. So this is the whole guard, and
        `"manifolded"` is here because it is the value that was considered and rejected.
        """
        with pytest.raises(ValidationError) as exc_info:
            DiveUpdateRequest.model_validate(
                {"mixtures": [{"volume": 12.0, "oxygen": 21.0, "helium": 0.0, "usage": bad}]}
            )

        assert "usage" in str(exc_info.value)


class TestWaterTypeAndAltitude:
    """The two environment fields are ordinary `DiveBase` scalars on every write path,
    which is the whole point of them not being `DiveTechScalars` - a diver types them, an
    import only ever seeds them.

    The clearing half matters most: both columns are nullable, so `DiveUpdate`'s
    "absent = untouched, null = cleared" contract applies with no entry in
    `NON_NULLABLE_FIELDS` and no special case anywhere - and the route has to carry the
    null through to `update_data` rather than dropping it with the unset keys.
    """

    def test_create_accepts_both(self) -> None:
        values = DiveCreateRequest.model_validate(
            {
                "dive_number": 1,
                "start_time": START_TIME.isoformat(),
                "submerged_time": 2048,
                "water_type": "brackish",
                "altitude": 372,
            }
        )

        assert values.water_type is WaterType.BRACKISH
        assert values.altitude == 372

    def test_create_leaves_both_unset_by_default(self) -> None:
        values = DiveCreateRequest.model_validate(
            {
                "dive_number": 1,
                "start_time": START_TIME.isoformat(),
                "submerged_time": 2048,
            }
        )

        assert values.water_type is None
        assert values.altitude is None

    @pytest.mark.parametrize("request_schema", [DiveCreateRequest, DiveUpdateRequest])
    def test_a_water_type_outside_the_vocabulary_is_a_422_naming_the_field(
        self, request_schema: type[BaseModel]
    ) -> None:
        """The enum is the only guard this column has - there is no DB `CHECK` behind it
        (see DECISIONS.md), so a free-text value has to die in Pydantic or not at all."""
        body: dict[str, Any] = {"water_type": "soda"}
        if request_schema is DiveCreateRequest:
            body |= {
                "dive_number": 1,
                "start_time": START_TIME.isoformat(),
                "submerged_time": 2048,
            }

        with pytest.raises(ValidationError) as exc_info:
            request_schema.model_validate(body)

        assert "water_type" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_a_patch_sets_both(self, captured: dict[str, Any]) -> None:
        await _patch(DiveUpdateRequest.model_validate({"water_type": "fresh", "altitude": 1500}))

        assert captured["update_data"]["water_type"] is WaterType.FRESH
        assert captured["update_data"]["altitude"] == 1500

    @pytest.mark.asyncio
    async def test_an_explicit_null_clears_both(self, captured: dict[str, Any]) -> None:
        await _patch(DiveUpdateRequest.model_validate({"water_type": None, "altitude": None}))

        assert captured["update_data"]["water_type"] is None
        assert captured["update_data"]["altitude"] is None

    @pytest.mark.asyncio
    async def test_omitting_them_leaves_them_alone(self, captured: dict[str, Any]) -> None:
        await _patch(DiveUpdateRequest.model_validate({"visibility": 15}))

        assert "water_type" not in captured["update_data"]
        assert "altitude" not in captured["update_data"]
