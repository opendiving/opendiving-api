"""Tests for `scripts/build_listings.py`, the hand-run script behind `src/app/data/listings.json`.

Its rules fail silently - a member the contact's rule refuses would make every pick of that listing a
422, a dropped exclusion would put back a business someone asked out - so they are tested against
inputs the current snapshot does not happen to hold. `test_listings.py` holds the shipped file."""

import importlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"

# `scripts/` is not a package, and the builder reads its sibling as a script does.
sys.path.insert(0, str(_SCRIPTS))
build: Any = importlib.import_module("build_listings")
commons: Any = importlib.import_module("build_commons_bundle")

_RING = ((30.0, 25.0), (35.0, 25.0), (35.0, 30.0), (30.0, 30.0), (30.0, 25.0))
_EGYPT = commons.Boundary(
    code="EG", name="Egypt", min_lon=30.0, min_lat=25.0, max_lon=35.0, max_lat=30.0, rings=(_RING,)
)
_SINAI = commons.Boundary(
    code="EG", name="South Sinai", min_lon=30.0, min_lat=25.0, max_lon=35.0, max_lat=30.0, rings=(_RING,)
)


def _node(number: int, tags: dict[str, str], at: tuple[float, float] = (28.5, 34.5)) -> dict[str, Any]:
    return {"type": "node", "id": number, "lat": at[0], "lon": at[1], "tags": tags}


def _built(*elements: dict[str, Any], excluded: frozenset[str] = frozenset()) -> list[dict[str, Any]]:
    listings, _ = build.listings_of({"elements": list(elements)}, set(excluded), [_EGYPT], [_SINAI])
    return list(listings)


class TestTheMembers:
    def test_every_member_from_its_tags(self) -> None:
        (listing,) = _built(
            _node(
                1,
                {
                    "name": " Blue Ocean ",
                    "amenity": "dive_centre",
                    "shop": "scuba_diving",
                    "scuba_diving:courses": "yes",
                    "tourism": "hotel",
                    "phone": "+20 1; +20 2",
                    "contact:email": "info@blueocean.example",
                    "website": "blueocean.example",
                    "addr:street": "Mashraba",
                    "addr:housenumber": "12",
                    "addr:city": "Dahab",
                    "addr:postcode": "46617",
                },
            )
        )

        assert listing == {
            "element": "node/1",
            "name": "Blue Ocean",
            "roles": ["dive_center", "school", "shop", "accommodation"],
            "phone": "+20 1",
            "email": "info@blueocean.example",
            "links": [{"url": "https://blueocean.example"}],
            "address": {
                "street": "Mashraba 12",
                "city": "Dahab",
                "postcode": "46617",
                "region": "South Sinai",
                "country": "Egypt",
            },
            "latitude": 28.5,
            "longitude": 34.5,
        }

    def test_a_way_takes_the_centre_overpass_gives(self) -> None:
        way = {
            "type": "way",
            "id": 7,
            "center": {"lat": 28.1, "lon": 34.2},
            "tags": {"name": "Reef", "club": "scuba_diving"},
        }
        (listing,) = _built(way)
        assert (listing["element"], listing["latitude"], listing["longitude"], listing["roles"]) == (
            "way/7",
            28.1,
            34.2,
            ["club"],
        )

    def test_a_tagged_region_wins_over_the_resolved_one(self) -> None:
        (listing,) = _built(_node(1, {"name": "Reef", "addr:state": "Sinai"}))
        assert listing["address"] == {"region": "Sinai", "country": "Egypt"}

    def test_a_tagged_code_names_the_country_where_no_boundary_holds_the_point(self) -> None:
        (listing,) = _built(_node(1, {"name": "Reef", "addr:country": "eg"}, at=(-40.0, -100.0)))
        assert listing["address"] == {"country": "Egypt"}

    def test_no_country_is_no_address(self) -> None:
        (listing,) = _built(_node(1, {"name": "Reef", "addr:city": "Nowhere"}, at=(-40.0, -100.0)))
        assert "address" not in listing

    def test_an_unnamed_object_is_no_listing(self) -> None:
        assert _built(_node(1, {"amenity": "dive_centre"}), _node(2, {"name": "  "})) == []


class TestWhatTheContactRuleRefuses:
    def test_a_refused_member_is_dropped_and_the_listing_kept(self) -> None:
        (listing,) = _built(
            _node(
                1,
                {
                    "name": "Reef",
                    "phone": "0" * 40,
                    "email": "not an address",
                    "website": "ftp://reef.example",
                    "addr:postcode": "9" * 40,
                    "addr:city": "Dahab",
                },
            )
        )
        assert listing == {
            "element": "node/1",
            "name": "Reef",
            "roles": [],
            "address": {"city": "Dahab", "region": "South Sinai", "country": "Egypt"},
            "latitude": 28.5,
            "longitude": 34.5,
        }

    def test_a_name_too_long_is_no_listing(self) -> None:
        assert _built(_node(1, {"name": "x" * 256})) == []


class TestOneListingPerBusiness:
    def test_one_name_within_100_m_is_one_listing_the_fuller_one(self) -> None:
        kept = _built(
            _node(1, {"name": "Blue Ocean"}, at=(28.5, 34.5)),
            _node(2, {"name": "BLUE OCÉAN", "phone": "+20 1"}, at=(28.5005, 34.5)),
        )
        assert [listing["element"] for listing in kept] == ["node/2"]

    def test_a_tie_keeps_the_lower_element(self) -> None:
        kept = _built(_node(9, {"name": "Blue Ocean"}), _node(10, {"name": "Blue Ocean"}))
        assert [listing["element"] for listing in kept] == ["node/9"]

    def test_one_name_further_apart_is_two_businesses(self) -> None:
        kept = _built(
            _node(1, {"name": "Blue Ocean"}, at=(28.5, 34.5)), _node(2, {"name": "Blue Ocean"}, at=(28.6, 34.5))
        )
        assert len(kept) == 2


class TestTheExclusionList:
    def test_an_excluded_element_is_never_a_listing(self) -> None:
        listings, left_out = build.listings_of(
            {"elements": [_node(1, {"name": "Reef"}), _node(2, {"name": "Wall"})]}, {"node/1"}, [_EGYPT], [_SINAI]
        )
        assert ([listing["element"] for listing in listings], left_out) == (["node/2"], 1)

    def test_the_exclusion_runs_before_the_one_per_business_rule(self) -> None:
        # Excluding the fuller of two must not hand its place to nothing.
        kept = _built(
            _node(1, {"name": "Reef"}), _node(2, {"name": "Reef", "phone": "+20 1"}), excluded=frozenset({"node/2"})
        )
        assert [listing["element"] for listing in kept] == ["node/1"]

    def test_the_list_reads_elements_and_refuses_anything_else(self, tmp_path: Path) -> None:
        file = tmp_path / "excluded.txt"
        file.write_text("node/1\n\nway/22\n", encoding="utf-8")
        assert build.read_excluded(file) == {"node/1", "way/22"}

        file.write_text("node/1 Blue Ocean\n", encoding="utf-8")
        with pytest.raises(ValueError, match=":1:"):
            build.read_excluded(file)

    def test_the_shipped_list_reads(self) -> None:
        build.read_excluded(build.EXCLUDED)


class TestTheFile:
    def test_one_listing_per_line_after_the_notice(self) -> None:
        listings = _built(_node(2, {"name": "Wall"}), _node(1, {"name": "Reef"}))
        text = build.serialised(build.notice_block("2026-12-05T00:00:00Z", "2026-12-05", len(listings)), listings)

        lines = text.splitlines()
        assert lines[0].startswith('{"generated_by":"scripts/build_listings.py"')
        assert [json.loads(line.rstrip(","))["element"] for line in lines[1:-1]] == ["node/1", "node/2"]
        assert json.loads(text)["count"] == 2

    def test_a_partial_answer_is_refused(self) -> None:
        with pytest.raises(ValueError, match="in part"):
            build.overpass_answer(b'{"elements": [], "remark": "runtime error: timeout"}')
