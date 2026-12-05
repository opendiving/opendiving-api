"""Unit tests for the `search=` surface behind the dive form's pickers
(`api/v1/dive_sites.py`, `api/v1/trips.py`, `api/v1/courses.py`, `api/v1/contacts.py`,
`api/v1/people.py`, `api/v1/gear_items.py`, `core/utils/search.py`,
`core/utils/owned_resource_cache.py`).

Like the other suites here these cover the pure-logic pieces - the `LIKE` escaping, the
shape of the search `WHERE` clause and of what it selects, and the cache keys - rather than
the endpoints on top of a live Postgres/Redis, which are exercised by hand (see
DECISIONS.md).
"""

import ast
import importlib
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastcrud import PaginatedListResponse
from sqlalchemy import Column, ColumnElement, String, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from src.app.api.v1.contacts import _contact_cache
from src.app.api.v1.courses import _course_cache
from src.app.api.v1.dive_sites import DIVE_SITE_SEARCH_COLUMNS, _dive_site_cache
from src.app.api.v1.gear_items import GEAR_ITEM_SEARCH_COLUMNS
from src.app.api.v1.trips import _trip_cache
from src.app.core.utils.owned_resource_cache import OwnedResourceCache
from src.app.core.utils.pagination import DEFAULT_MAX_ITEMS_PER_PAGE, clamp_pagination
from src.app.core.utils.search import escape_like, search_clause, search_multi
from src.app.crud.crud_contacts import CONTACT_SEARCH_COLUMNS
from src.app.crud.crud_courses import COURSE_SEARCH_COLUMNS
from src.app.crud.crud_gear_items import crud_gear_items
from src.app.crud.crud_people import person_search_condition
from src.app.models.contact import Contact
from src.app.models.course import Course
from src.app.models.dive_site import DiveSite
from src.app.models.gear_item import GearItem
from src.app.models.person import Person
from src.app.models.tag import Tag
from src.app.models.trip import Trip


def _as_sql(*conditions: ColumnElement[bool], model: Any) -> str:
    """The given `WHERE` clauses as literal Postgres SQL, for asserting on their shape."""
    statement = select(model.id).where(*conditions)
    return str(
        statement.compile(
            # `named` keeps literal `%` out of the printf-style escaping the default
            # `pyformat` paramstyle applies, which would double every one of them.
            dialect=postgresql.dialect(paramstyle="named"),
            compile_kwargs={"literal_binds": True},
        )
    )


class TestEscapeLike:
    def test_leaves_an_ordinary_term_alone(self) -> None:
        assert escape_like("blue hole") == "blue hole"

    @pytest.mark.parametrize(
        ("term", "expected"),
        [
            ("50%", "50\\%"),
            ("blue_hole", "blue\\_hole"),
            ("%", "\\%"),
        ],
    )
    def test_escapes_wildcards_so_they_match_literally(self, term: str, expected: str) -> None:
        assert escape_like(term) == expected

    def test_escapes_the_escape_character_itself_first(self) -> None:
        # Escaping "%" before "\" would turn "\" + "%" into "\\%" - a literal backslash
        # followed by a *live* wildcard.
        assert escape_like("\\%") == "\\\\\\%"


class TestSearchClause:
    @pytest.mark.parametrize(
        ("model", "columns", "table"),
        [
            (DiveSite, DIVE_SITE_SEARCH_COLUMNS, "dive_site"),
            (GearItem, GEAR_ITEM_SEARCH_COLUMNS, "gear_item"),
            (Contact, CONTACT_SEARCH_COLUMNS, "contact"),
        ],
    )
    def test_matches_the_term_against_any_of_its_columns(
        self, model: Any, columns: tuple[str, ...], table: str
    ) -> None:
        sql = _as_sql(search_clause(model, columns, "dahab"), model=model)

        # OR'd, not AND'd: a site called "Dahab Canyon" and one merely *located* in Dahab
        # both have to match, and neither has the term in both columns. Trips are not here
        # any more - they search one column and an EXISTS over `trip_part`, which is
        # `crud_trips.search_conditions` rather than `search_clause`.
        #
        # Courses are absent for a third reason again: they *do* go through `search_clause`,
        # but over one column, so there is no OR for this to find. Only the multi-column
        # resources belong here; every searchable model is checked for the columns actually
        # existing by the module-level test at the bottom of this file.
        assert " OR " in sql
        for column in columns:
            assert f"{table}.{column} ILIKE '%dahab%'" in sql

    def test_declares_the_escape_character_alongside_the_pattern(self) -> None:
        sql = _as_sql(search_clause(DiveSite, ("name",), "50%"), model=DiveSite)

        # Without the ESCAPE clause the backslash `escape_like` added would be matched
        # literally instead of neutralizing the "%".
        assert "ILIKE '%50\\%%' ESCAPE '\\'" in sql


class TestThePeopleSearch:
    def test_it_matches_the_name_or_the_connected_username(self) -> None:
        """A picker finds a friend by the handle they go by as well as by the name the
        diver wrote, so the connected account's username is the second column - across a join
        the other pickers do not need."""
        sql = _as_sql(person_search_condition("alex"), model=Person)

        assert "person.name ILIKE '%alex%' ESCAPE '\\'" in sql
        assert "\"user\".username ILIKE '%alex%' ESCAPE '\\'" in sql
        assert " OR " in sql


class TestOwnedResourceSearchConditions:
    def test_the_column_matches_are_grouped_inside_the_ownership_scoping(self) -> None:
        sql = _as_sql(*_dive_site_cache.search_conditions(user_id=42, term="dahab"), model=DiveSite)

        # The OR has to stay parenthesized, or it would leak past the ownership check and
        # match every user's sites.
        assert (
            "dive_site.user_id = 42 "
            "AND (dive_site.name ILIKE '%dahab%' ESCAPE '\\' "
            "OR dive_site.location_name ILIKE '%dahab%' ESCAPE '\\')" in sql
        )

    def test_trips_are_scoped_the_same_way(self) -> None:
        sql = _as_sql(*_trip_cache.search_conditions(user_id=7, term="dahab"), model=Trip)

        assert "trip.user_id = 7" in sql
        # The ownership scope is the only one left - both models are hard-deleted, so
        # there is no liveness clause for the OR to leak past.
        assert "is_deleted" not in sql


class _Unregistered(DeclarativeBase):
    """Its own metadata, so the model below never joins what the migrations are checked against."""


class _PlaceWithAnUnmappedColumn(_Unregistered):
    __tablename__ = "place_with_an_unmapped_column"
    __mapper_args__ = {"exclude_properties": ["retired"]}
    __table_args__ = (Column("retired", String),)

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String)


class TestTheSearchedListSelectsTheMappersColumns:
    """`search_multi` builds its own `select()`, so what it names is what the table has to
    hold on the day it runs. A column kept on the table after it leaves the mapper is one the
    next deploy drops, and a statement over the table's columns would then fail every
    uncached search until that deploy's build was serving."""

    @staticmethod
    async def _statement(model: Any) -> Any:
        """The `select()` `search_multi` hands to the session, captured rather than run."""
        result = MagicMock()
        result.mappings.return_value.all.return_value = []
        db = MagicMock()
        db.scalar = AsyncMock(return_value=0)
        db.execute = AsyncMock(return_value=result)
        await search_multi(db=db, model=model, conditions=(), sort_column="name", sort_order="asc", offset=0, limit=10)
        return db.execute.await_args.args[0]

    @pytest.mark.asyncio
    async def test_a_column_the_mapper_excludes_is_not_selected(self) -> None:
        statement = await self._statement(_PlaceWithAnUnmappedColumn)
        sql = str(statement.compile(dialect=postgresql.dialect()))

        assert "retired" in _PlaceWithAnUnmappedColumn.__table__.c
        assert "retired" not in sql
        assert {column.key for column in statement.selected_columns} == {"id", "name"}

    @pytest.mark.asyncio
    async def test_a_table_the_mapper_covers_is_selected_whole(self) -> None:
        """A model that maps every column has the table's set for the mapper's, so nothing it
        returns moves."""
        statement = await self._statement(GearItem)

        assert {column.key for column in statement.selected_columns} == {
            column.key for column in GearItem.__table__.columns
        }


class TestListCacheKeys:
    @pytest.mark.parametrize("resource", [_dive_site_cache, _trip_cache, _course_cache, _contact_cache])
    def test_the_search_term_is_part_of_the_key(self, resource: OwnedResourceCache) -> None:
        # Two different searches on the same page must not serve each other's results.
        assert ":search:{search}" in resource.list_cache_key_prefix

    @pytest.mark.parametrize("resource", [_dive_site_cache, _trip_cache, _course_cache, _contact_cache])
    def test_page_and_page_size_are_still_part_of_the_key(self, resource: OwnedResourceCache) -> None:
        prefix = resource.list_cache_key_prefix

        assert "page_{page}" in prefix
        assert "items_per_page:{items_per_page}" in prefix

    @pytest.mark.parametrize(
        ("resource", "expected_prefix"),
        [
            (_dive_site_cache, "user_{user_id}_dive_sites:"),
            (_trip_cache, "user_{user_id}_trips:"),
            (_course_cache, "user_{user_id}_courses:"),
            (_contact_cache, "user_{user_id}_contacts:"),
        ],
    )
    def test_the_key_stays_under_the_users_invalidation_wildcard(
        self, resource: OwnedResourceCache, expected_prefix: str
    ) -> None:
        # Invalidation purges `user_{id}_{resource}:*`, so the search segment has to
        # sit after that prefix - otherwise a rename would leave stale results cached.
        assert resource.list_cache_key_prefix.startswith(expected_prefix)

    def test_a_resource_without_search_keeps_the_original_key_shape(self) -> None:
        # `read_list` is called without a `search` kwarg for those, and `@cache` would
        # `KeyError` on a placeholder it can't fill.
        unsearchable: OwnedResourceCache = OwnedResourceCache(
            resource_name="gear_sets",
            crud=crud_gear_items,
            to_public=lambda item, user_uuid: item,
            sort_columns="name",
        )

        assert ":search:" not in unsearchable.list_cache_key_prefix

    def test_a_resource_without_search_refuses_a_lookup(self) -> None:
        # With no `:search:` segment in the key, every search would be served the first one's page.
        unsearchable: OwnedResourceCache = OwnedResourceCache(resource_name="gear_sets", crud=crud_gear_items)

        with pytest.raises(ValueError, match="search_columns"):
            unsearchable.lookup(AsyncMock())


V1_ROUTES_DIR = Path(__file__).resolve().parents[1] / "src" / "app" / "api" / "v1"

# Every paginated list route in `api/v1`, by the file it lives in. A tuple per file rather
# than one name, because `gear_service.py` has two and a `filename -> function` mapping
# structurally cannot say so - it named the schedules route, and the records route beside
# it was covered by nothing at all.
PAGINATED_LIST_ROUTES: dict[str, tuple[str, ...]] = {
    "admin.py": ("read_admin_species", "read_invite_requests"),
    "certifications.py": ("read_certifications",),
    "contacts.py": ("lookup_contacts", "read_contacts"),
    "courses.py": ("lookup_courses", "read_courses"),
    "dive_drafts.py": ("read_dive_drafts",),
    "dive_form_presets.py": ("read_dive_form_presets",),
    "dive_site_proposals.py": (
        "read_dive_site_history_for_review",
        "read_dive_site_proposal_queue",
        "read_dive_site_proposals",
    ),
    "dive_sites.py": ("lookup_dive_sites", "read_dive_site_history", "read_dive_sites"),
    "dives.py": ("read_dives",),
    "gear_items.py": ("lookup_gear_items", "read_gear_items"),
    "gear_service.py": ("read_gear_service_records", "read_gear_service_schedules"),
    "gear_sets.py": ("read_gear_sets",),
    "logbook_import.py": ("read_logbook_imports",),
    "people.py": ("lookup_people", "read_added_you", "read_people"),
    "species_photo_proposals.py": ("read_species_photo_proposals",),
    "tags.py": ("read_tags",),
    "trips.py": ("lookup_trips", "read_trip_dives", "read_trip_species", "read_trips"),
    "users.py": ("read_species_life_list",),
}

CLAMP_CALL = "page, items_per_page = clamp_pagination(page, items_per_page)"


def _declares_a_paginated_response(function: ast.AsyncFunctionDef | ast.FunctionDef, module: Any) -> bool:
    """Whether one of `function`'s decorators sets `response_model=PaginatedListResponse[...]`, or
    a model of `module`'s that extends it - a page carrying a member of its own beside the rows."""
    for decorator in function.decorator_list:
        if not isinstance(decorator, ast.Call):
            continue
        for keyword in decorator.keywords:
            if keyword.arg != "response_model":
                continue
            # `PaginatedListResponse[DiveRead]` parses as a subscript of the bare name.
            model = keyword.value.value if isinstance(keyword.value, ast.Subscript) else keyword.value
            if not isinstance(model, ast.Name):
                continue
            declared = getattr(module, model.id, None)
            if model.id == "PaginatedListResponse" or (
                isinstance(declared, type) and issubclass(declared, PaginatedListResponse)
            ):
                return True
    return False


def _discover_paginated_list_routes() -> dict[str, dict[str, ast.AsyncFunctionDef | ast.FunctionDef]]:
    """Every paginated list route under `api/v1`, as `{filename: {function name: its node}}`.

    Off the source rather than the imported routers because what the tests below assert -
    that the handler calls `clamp_pagination` - is a fact about the body, not about the
    route object, so one parse answers both halves.
    """
    discovered: dict[str, dict[str, ast.AsyncFunctionDef | ast.FunctionDef]] = {}

    for path in sorted(V1_ROUTES_DIR.glob("*.py")):
        # Module level only: a route is always a top-level `def`, and descending would let
        # a nested helper stand in for one.
        module = importlib.import_module(f"src.app.api.v1.{path.stem}")
        routes = {
            node.name: node
            for node in ast.parse(path.read_text()).body
            if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef) and _declares_a_paginated_response(node, module)
        }
        if routes:
            discovered[path.name] = routes

    return discovered


def _clamps_pagination(function: ast.AsyncFunctionDef | ast.FunctionDef) -> bool:
    """Whether `function` itself clamps, rather than merely sharing a file with one that does."""
    return any(isinstance(node, ast.Assign) and ast.unparse(node) == CLAMP_CALL for node in ast.walk(function))


class TestPageSizeCaps:
    def test_the_cap_is_low_enough_to_matter(self) -> None:
        # Low enough that no single request can pull a whole table, which is exactly what
        # the pickers used to do in a loop.
        assert DEFAULT_MAX_ITEMS_PER_PAGE == 100

    @pytest.mark.parametrize("requested", [101, 1_000, 999_999_999])
    def test_an_oversized_page_is_capped(self, requested: int) -> None:
        _, items_per_page = clamp_pagination(1, requested)
        assert items_per_page == DEFAULT_MAX_ITEMS_PER_PAGE

    @pytest.mark.parametrize(("page", "items_per_page"), [(0, 0), (-1, -50)])
    def test_non_positive_values_are_floored_to_one(self, page: int, items_per_page: int) -> None:
        # A negative `items_per_page` would otherwise reach the database as a negative
        # LIMIT, and a negative `page` as a negative OFFSET.
        assert clamp_pagination(page, items_per_page) == (1, 1)

    def test_a_reasonable_request_is_left_alone(self) -> None:
        assert clamp_pagination(3, 25) == (3, 25)

    def test_the_inventory_names_every_paginated_route(self) -> None:
        """A list route `PAGINATED_LIST_ROUTES` doesn't name is a route nothing below
        checks, and until this assertion existed that was silent rather than a failure.

        It is how `read_gear_service_records` went uncovered from the day it was written:
        the inventory mapped a filename to *one* function name, so `gear_service.py`
        could only ever name one of its two list routes.
        """
        discovered = {filename: tuple(sorted(routes)) for filename, routes in _discover_paginated_list_routes().items()}
        declared = {filename: tuple(sorted(names)) for filename, names in PAGINATED_LIST_ROUTES.items()}

        assert discovered == declared

    def test_every_list_endpoint_clamps(self) -> None:
        """The bug this replaces: three of eight list endpoints clamped and five didn't.
        (Eight then; the inventory has grown since, and the historical count stays as it
        was.)

        Asserting on the source keeps that from silently regressing when a new list
        endpoint is added by copying one of the five that used to be unbounded. Per
        *function*, not per file: a file-wide substring search passes every route sharing
        a module with one that clamps.
        """
        discovered = _discover_paginated_list_routes()
        unclamped = []

        for filename, function_names in PAGINATED_LIST_ROUTES.items():
            for function_name in function_names:
                function = discovered.get(filename, {}).get(function_name)
                assert function is not None, f"{filename} no longer defines a list route {function_name}"
                if not _clamps_pagination(function):
                    unclamped.append(f"{filename}::{function_name}")

        assert unclamped == [], f"list endpoint(s) not clamping pagination: {unclamped}"


@pytest.mark.parametrize(
    ("model", "columns"),
    [
        (DiveSite, DIVE_SITE_SEARCH_COLUMNS),
        (Trip, ("name",)),
        (Course, COURSE_SEARCH_COLUMNS),
        (Contact, CONTACT_SEARCH_COLUMNS),
        (GearItem, GEAR_ITEM_SEARCH_COLUMNS),
        (Tag, ("name",)),
    ],
)
def test_the_model_columns_the_search_reads_actually_exist(model: Any, columns: tuple[str, ...]) -> None:
    for column in columns:
        assert hasattr(model, column)
