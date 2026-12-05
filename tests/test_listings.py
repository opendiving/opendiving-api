"""The listings: the file the image ships, the service that reads it, and the contacts lookup that
offers them. Matching, order and the page rule run on a small fixture list, so they do not move
with a refresh; the file's own invariants run on the file."""

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.api.v1 import contacts as contacts_module
from src.app.core.exceptions.http_exceptions import UnprocessableEntityException
from src.app.core.utils import cache as cache_module
from src.app.models.user import User
from src.app.schemas.contact import ContactCreate, ContactListing, ContactLookupPage
from src.app.services import listings as listings_module
from src.app.services.geocoding_service import _DEFAULT_ATTRIBUTION
from src.app.services.listings import Listings, _listing, load_listings, matching
from tests.conftest import db_available
from tests.helpers.fake_redis import FakeRedis

_EXCLUDED = Path(__file__).resolve().parent.parent / "scripts" / "listings_excluded.txt"

# A floor, not a pin: every refresh moves the exact number, and a list that shrinks this far is a
# broken reader rather than the world closing its dive centres.
LISTINGS_FLOOR = 3000

_DAHAB = (28.4939, 34.5136)
_BALI = (-8.2747, 115.5947)


def _entry(element: str, name: str, at: tuple[float, float] = _DAHAB, city: str | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {"element": element, "name": name, "roles": ["dive_center"]}
    if city is not None:
        entry["address"] = {"city": city, "country": "Somewhere"}
    return {**entry, "latitude": at[0], "longitude": at[1]}


def _fixture(*entries: dict[str, Any]) -> Listings:
    return Listings(attribution=_DEFAULT_ATTRIBUTION, listings=tuple(_listing(entry) for entry in entries))


def _names(found: list[dict[str, Any]]) -> list[str]:
    return [listing["name"] for listing in found]


@pytest.fixture
def document() -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(listings_module._DATA_PATH.read_text(encoding="utf-8"))
    return loaded


class TestTheFile:
    def test_it_holds_at_least_the_floor(self, document: dict[str, Any]) -> None:
        assert len(document["listings"]) >= LISTINGS_FLOOR
        assert document["count"] == len(document["listings"])
        assert len(load_listings().listings) == len(document["listings"])

    def test_it_opens_with_the_notice_the_odbl_asks_for(self, document: dict[str, Any]) -> None:
        assert document["licence"] == "ODbL 1.0"
        assert document["licence_url"] == "https://opendatacommons.org/licenses/odbl/1-0/"
        assert "Derivative Database of OpenStreetMap" in document["notice"]
        assert "© OpenStreetMap contributors" in document["notice"]
        assert "Natural Earth" in document["notice"]
        assert document["endpoint"].startswith("https://")
        assert "dive_centre" in document["query"]
        assert document["snapshot"]

    def test_its_credit_is_the_one_the_other_openstreetmap_results_carry(self, document: dict[str, Any]) -> None:
        # A list holding a place result and a listing shows the credit once only if the two are one string.
        assert document["attribution"] == _DEFAULT_ATTRIBUTION

    def test_every_listing_makes_a_contact(self, document: dict[str, Any]) -> None:
        """The create a pick sends: every member the wire carries but the credit, its registry entry
        among them."""
        refused = []
        for entry in document["listings"]:
            body = dict(_listing(entry).members)
            assert body["external_ids"] == [{"registry": "openstreetmap", "identifier": entry["element"]}]
            try:
                ContactCreate.model_validate(body)
            except ValueError as exc:
                refused.append((entry["element"], str(exc)))
        assert refused == []

    def test_every_address_has_a_country(self, document: dict[str, Any]) -> None:
        assert all(entry["address"]["country"] for entry in document["listings"] if "address" in entry)

    def test_it_is_in_element_order_one_listing_each(self, document: dict[str, Any]) -> None:
        orders = [_listing(entry).order for entry in document["listings"]]
        assert orders == sorted(orders)
        assert len(set(orders)) == len(orders)

    def test_no_excluded_element_is_listed(self, document: dict[str, Any]) -> None:
        excluded = {line.strip() for line in _EXCLUDED.read_text(encoding="utf-8").splitlines() if line.strip()}
        assert excluded.isdisjoint(entry["element"] for entry in document["listings"])

    def test_a_listing_on_the_wire_carries_its_element_as_a_registry_entry(self) -> None:
        first = load_listings().listings[0]
        found = matching(first.members["name"], None, load_listings())
        assert found and "element" not in found[0]
        assert {"registry": "openstreetmap", "identifier": first.element} in [
            entry for listing in found for entry in listing["external_ids"]
        ]
        assert found[0]["attribution"] == _DEFAULT_ATTRIBUTION


class TestTheLoader:
    @pytest.fixture(autouse=True)
    def _fresh(self) -> Any:
        load_listings.cache_clear()
        yield
        load_listings.cache_clear()

    def test_a_missing_file_offers_nothing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(listings_module, "_DATA_PATH", tmp_path / "absent.json")

        assert load_listings().listings == ()
        assert "offers no listings" in caplog.text

    def test_a_file_naming_no_credit_offers_nothing(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        file = tmp_path / "listings.json"
        file.write_text(json.dumps({"listings": [_entry("node/1", "Blue Ocean")]}), encoding="utf-8")
        monkeypatch.setattr(listings_module, "_DATA_PATH", file)

        assert load_listings().listings == ()

    def test_it_reads_the_file_once(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        file = tmp_path / "listings.json"
        file.write_text(
            json.dumps({"attribution": _DEFAULT_ATTRIBUTION, "listings": [_entry("node/1", "Blue Ocean")]}),
            encoding="utf-8",
        )
        monkeypatch.setattr(listings_module, "_DATA_PATH", file)

        first = load_listings()
        file.unlink()

        assert load_listings() is first


class TestMatching:
    def test_one_character_finds_nothing(self) -> None:
        assert matching("b", None, _fixture(_entry("node/1", "Blue Ocean"))) == []
        assert matching("  b  ", None, _fixture(_entry("node/1", "Blue Ocean"))) == []

    def test_case_and_accents_are_ignored(self) -> None:
        listings = _fixture(_entry("node/1", "Plongée Évasion"))
        assert _names(matching("PLONGEE ev", None, listings)) == ["Plongée Évasion"]

    def test_a_city_finds_its_listings(self) -> None:
        listings = _fixture(_entry("node/1", "Blue Ocean", city="Dahab"), _entry("node/2", "Reef", city="Hurghada"))
        assert _names(matching("dahab", None, listings)) == ["Blue Ocean"]

    def test_exact_before_prefix_before_substring_before_city(self) -> None:
        listings = _fixture(
            _entry("node/1", "Dahab Divers Club", city="Dahab"),
            _entry("node/2", "Sea Dahab"),
            _entry("node/3", "Dahab"),
            _entry("node/4", "Blue Ocean", city="Dahab"),
        )
        assert _names(matching("dahab", None, listings)) == ["Dahab", "Dahab Divers Club", "Sea Dahab", "Blue Ocean"]

    def test_without_a_position_the_name_then_the_element_order_a_tier(self) -> None:
        listings = _fixture(
            _entry("way/9", "Scuba Center", _BALI),
            _entry("node/9", "Scuba Center", _DAHAB),
            _entry("node/10", "Scuba Academy"),
        )
        found = matching("scuba", None, listings)
        assert _names(found) == ["Scuba Academy", "Scuba Center", "Scuba Center"]
        assert (found[1]["latitude"], found[2]["latitude"]) == (_DAHAB[0], _BALI[0])

    def test_near_comes_first_whatever_the_tier(self) -> None:
        listings = _fixture(_entry("node/1", "Blue Ocean", _BALI), _entry("node/2", "The Blue Ocean", _DAHAB))
        assert _names(matching("blue ocean", _DAHAB, listings)) == ["The Blue Ocean", "Blue Ocean"]
        assert _names(matching("blue ocean", None, listings)) == ["Blue Ocean", "The Blue Ocean"]

    def test_inside_a_tier_nearer_comes_first(self) -> None:
        near, nearer = (28.0, 34.5), (28.45, 34.5)
        listings = _fixture(_entry("node/1", "Blue Ocean", near), _entry("node/2", "Blue Ocean", nearer))
        found = matching("blue ocean", _DAHAB, listings)
        assert [listing["latitude"] for listing in found] == [nearer[0], near[0]]

    def test_at_most_ten(self) -> None:
        listings = _fixture(*(_entry(f"node/{number}", f"Blue Ocean {number}") for number in range(1, 15)))
        assert len(matching("blue", None, listings)) == 10

    def test_a_saved_listing_is_left_out_before_the_ten_are_counted(self) -> None:
        listings = _fixture(*(_entry(f"node/{number}", f"Blue Ocean {number}") for number in range(1, 15)))
        found = matching("blue", None, listings, saved={"node/1", "node/10"})
        assert len(found) == 10
        assert "Blue Ocean 1" not in _names(found) and "Blue Ocean 10" not in _names(found)


@pytest.fixture
def one_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(contacts_module, "load_listings", lambda: _fixture(_entry("node/1", "Blue Ocean")))


@pytest.fixture
def saved(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """The caller's contacts' `openstreetmap` entries, none unless a test says so."""
    entries = AsyncMock(return_value=set())
    monkeypatch.setattr(contacts_module, "identifiers_on_contacts", entries)
    return entries


def _page(rows: int, total: int) -> AsyncMock:
    """A reader answering `rows` contacts of `total`, fresh on every call: the route rewrites the rows in place."""

    def answer(*args: Any, **kwargs: Any) -> dict[str, Any]:
        address = {f"address_{field}": None for field in ("street", "city", "postcode", "region", "country")}
        data = [{"uuid": f"00000000-0000-7000-8000-00000000000{n}", "name": "Blue", **address} for n in range(rows)]
        return {"data": data, "total_count": total}

    return AsyncMock(side_effect=answer)


async def _fetch(**query: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "user_id": 1,
        "db": AsyncMock(),
        "page": 1,
        "items_per_page": 2,
        "search": "blue",
        "until": None,
        "uuids": None,
    }
    page: dict[str, Any] = await contacts_module._lookup_contacts(**(arguments | query))
    return ContactLookupPage.model_validate(page).model_dump()


@pytest.mark.usefixtures("one_listing", "saved")
class TestThePage:
    @pytest.mark.asyncio
    async def test_the_listings_follow_the_last_page(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(contacts_module, "get_lookup_page", _page(1, 1))

        page = await _fetch()

        assert page["has_more"] is False
        assert _names(page["listings"]) == ["Blue Ocean"]

    @pytest.mark.asyncio
    async def test_a_page_with_more_after_it_offers_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(contacts_module, "get_lookup_page", _page(2, 3))

        page = await _fetch()

        assert page["has_more"] is True
        assert page["listings"] == []

    @pytest.mark.asyncio
    async def test_no_search_offers_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(contacts_module, "get_lookup_page", _page(0, 0))

        assert (await _fetch(search=None))["listings"] == []

    @pytest.mark.asyncio
    async def test_listings_only_reads_no_contact(self, monkeypatch: pytest.MonkeyPatch) -> None:
        reader = _page(1, 1)
        monkeypatch.setattr(contacts_module, "get_lookup_page", reader)

        page = await _fetch(listings_only=True)

        reader.assert_not_awaited()
        assert (page["data"], page["total_count"], page["has_more"]) == ([], 0, False)
        assert _names(page["listings"]) == ["Blue Ocean"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("listings_only", [False, True])
    async def test_a_listing_a_contact_carries_is_not_offered(
        self, monkeypatch: pytest.MonkeyPatch, saved: AsyncMock, listings_only: bool
    ) -> None:
        monkeypatch.setattr(contacts_module, "get_lookup_page", _page(0, 0))
        saved.return_value = {"node/1"}

        page = await _fetch(listings_only=listings_only)

        assert page["listings"] == []
        saved.assert_awaited_once()
        assert saved.await_args is not None and saved.await_args.args[1:] == (1, "openstreetmap")

    @pytest.mark.asyncio
    async def test_a_listing_named_as_a_contact_is_offered_and_names_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Only a registry entry ties a listing to the caller's contacts: one of the same name is
        offered beside the contact, carrying nothing of it."""
        monkeypatch.setattr(contacts_module, "get_lookup_page", _page(1, 1))

        page = await _fetch(search="blue ocean")

        assert [row["name"] for row in page["data"]] == ["Blue"]
        (listing,) = page["listings"]
        assert listing["name"] == "Blue Ocean"
        assert set(listing) == set(ContactListing.model_fields)
        assert listing["external_ids"] == [{"registry": "openstreetmap", "identifier": "node/1"}]

    @pytest.mark.asyncio
    async def test_a_search_too_short_for_listings_reads_no_contact_entries(
        self, monkeypatch: pytest.MonkeyPatch, saved: AsyncMock
    ) -> None:
        monkeypatch.setattr(contacts_module, "get_lookup_page", _page(0, 0))

        await _fetch(search="b")

        saved.assert_not_awaited()


class TestTheRoute:
    async def _call(self, **params: Any) -> dict[str, Any]:
        result: dict[str, Any] = await contacts_module.lookup_contacts(
            request=MagicMock(), current_user={"id": 1, "uuid": "u"}, db=AsyncMock(), **params
        )
        return result

    @pytest.mark.asyncio
    @pytest.mark.parametrize("search", [None, "   "])
    async def test_listings_only_without_a_search_is_a_422(self, search: str | None) -> None:
        with pytest.raises(UnprocessableEntityException):
            await self._call(search=search, listings_only=True)

    @pytest.mark.asyncio
    async def test_half_a_position_is_a_422(self) -> None:
        with pytest.raises(UnprocessableEntityException):
            await self._call(search="blue", latitude=28.0)

    @pytest.mark.asyncio
    async def test_the_position_reaches_the_page_only_with_a_search(self, monkeypatch: pytest.MonkeyPatch) -> None:
        lookup = AsyncMock(return_value={})
        monkeypatch.setattr(contacts_module, "_lookup", lookup)

        await self._call(search="blue", latitude=28.0, longitude=34.0)
        await self._call(search=None, latitude=28.0, longitude=34.0)

        sent = [(call.kwargs["latitude"], call.kwargs["longitude"]) for call in lookup.await_args_list]
        assert sent == [(28.0, 34.0), (None, None)]

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("saved")
    async def test_listings_only_and_the_position_are_part_of_the_cached_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(cache_module, "client", FakeRedis())
        monkeypatch.setattr(contacts_module, "load_listings", lambda: _fixture(_entry("node/1", "Blue Ocean")))
        monkeypatch.setattr(contacts_module, "get_lookup_page", _page(1, 1))

        everything = await self._call(search="blue", page=1, items_per_page=10)
        alone = await self._call(search="blue", page=1, items_per_page=10, listings_only=True)
        placed = await self._call(search="blue", page=1, items_per_page=10, latitude=28.0, longitude=34.0)

        assert len(everything["data"]) == 1
        assert alone["data"] == []
        assert len(placed["data"]) == 1 and placed["listings"]


@pytest.mark.skipif(not db_available(), reason="No database connection available")
class TestASavedListing:
    @pytest.mark.asyncio
    async def test_saving_it_takes_it_off_the_next_answer_and_deleting_it_puts_it_back(
        self, monkeypatch: pytest.MonkeyPatch, async_db: AsyncSession, diver: User
    ) -> None:
        """Through the cached route: a contact write drops the answer that offered the listing."""
        monkeypatch.setattr(cache_module, "client", FakeRedis())
        monkeypatch.setattr(contacts_module, "load_listings", lambda: _fixture(_entry("node/1", "Blue Ocean")))
        current_user = {"id": diver.id, "uuid": diver.uuid, "username": diver.username, "is_superuser": False}

        async def offered() -> list[str]:
            page = await contacts_module.lookup_contacts(
                request=MagicMock(), current_user=current_user, db=async_db, search="blue ocean", listings_only=True
            )
            return _names(page["listings"])

        assert await offered() == ["Blue Ocean"]
        (listing,) = matching("blue ocean", None, contacts_module.load_listings())
        body = {member: value for member, value in listing.items() if member != "attribution"}
        contact = await contacts_module.write_contact(
            request=MagicMock(), contact=ContactCreate.model_validate(body), current_user=current_user, db=async_db
        )
        assert [entry.model_dump() for entry in contact.external_ids] == listing["external_ids"]

        assert await offered() == []
        await contacts_module.erase_contact(
            request=MagicMock(), uuid=contact.uuid, current_user=current_user, db=async_db
        )
        assert await offered() == ["Blue Ocean"]
