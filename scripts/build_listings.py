"""Build `src/app/data/listings.json` from OpenStreetMap's dive centres, dive shops and dive clubs.

Run by hand, not by anything automated, before every release:

    ENVIRONMENT=local SECRET_KEY=... uv run python scripts/build_listings.py

The two settings are there because the Commons builder is imported for its place resolution, and
importing it reads them. Overpass is asked once, and can take a couple of minutes; Natural Earth's
two boundary files (~54 MB together) follow. Nothing is cached between runs.

A listing is one named object tagged `amenity=dive_centre`, `shop=scuba_diving` or
`club=scuba_diving`, reduced to the members a contact has. **A member the contact's write rule
refuses is dropped, never the listing**, so that what a client copies from a listing into a create
is accepted. An object whose name the rule refuses is not a listing.

**The country, and the region where no tag names one, come from where the point lies**, through the
same Natural Earth resolution the Commons bundle names a site's locality with, so the two name one
country for one place. A tagged `addr:country` is a two-letter code; it is translated through the
same boundaries' ISO column, and used only where the point lies in no boundary. A listing with no
country carries no address, since a contact's address needs one.

**OpenStreetMap sometimes holds one business twice**, as a node and as its building. Listings whose
names fold to the same text and whose points lie within 100 m are one listing: the one carrying more
members, the lower element on a tie.

**An element on `listings_excluded.txt` is never a listing**, whatever OpenStreetMap says: that list
is how a request to take a business out is answered. It holds elements and nothing else.

**The output is an ODbL Derivative Database, and its notice block is a licence compliance
artifact.** ODbL 4.2 asks for the notice within the data; the Trivial Transformations Guideline asks
that a reader be told where the equivalent OpenStreetMap data comes from, which the query and the
endpoint in the block say. The file is ordered by element, one listing per line with each member in
one fixed place, so a refresh reads as a diff of the listings it moved.
"""

import json
import math
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from datetime import date
from pathlib import Path
from typing import Any

from build_commons_bundle import (
    ADMIN_0_URL,
    ADMIN_1_URL,
    Boundary,
    Place,
    admin_0_boundaries,
    admin_1_boundaries,
    resolve_places,
)
from pydantic import ValidationError

from src.app.schemas.contact import ContactCreate, ContactRole, canonical_roles

_OUTPUT = Path(__file__).resolve().parent.parent / "src" / "app" / "data" / "listings.json"
EXCLUDED = Path(__file__).resolve().parent / "listings_excluded.txt"

OVERPASS_URL = "https://overpass-api.de/api/interpreter"
_QUERY_TIMEOUT_SECONDS = 300
QUERY = (
    f"[out:json][timeout:{_QUERY_TIMEOUT_SECONDS}];"
    '(nwr["amenity"="dive_centre"];nwr["shop"="scuba_diving"];nwr["club"="scuba_diving"];);'
    "out tags center;"
)

# Overpass and GitHub ask for a descriptive agent. It names the project and nobody in it.
_USER_AGENT = "OpenDiving-listings/1.0 (https://github.com/opendiving/opendiving-api)"

# Overpass answers 502, 503, 504 or 429 when it is busy. Retried one at a time, waiting longer each
# time, as its usage policy asks of a script.
_BUSY = frozenset({429, 502, 503, 504})
_RETRY_WAITS_SECONDS = (30, 90, 180)

_ODBL_URL = "https://opendatacommons.org/licenses/odbl/1-0/"

# Byte-identical to the geocoder's and the Commons bundle's OpenStreetMap credit: a client shows a
# list holding a place result and a listing under one credit line that folds repeats by string.
ATTRIBUTION = "[Data © OpenStreetMap contributors, ODbL 1.0.](https://osm.org/copyright)"

SAME_BUSINESS_METRES = 100.0
_EARTH_RADIUS_METRES = 6_371_008.8

_ROLE_TAGS = (
    ("amenity", "dive_centre", ContactRole.DIVE_CENTER),
    ("shop", "scuba_diving", ContactRole.SHOP),
    ("club", "scuba_diving", ContactRole.CLUB),
    ("scuba_diving:courses", "yes", ContactRole.SCHOOL),
    ("tourism", "hotel", ContactRole.ACCOMMODATION),
)

_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")

# Where each member sits on a line.
_MEMBER_ORDER = ("element", "name", "roles", "phone", "email", "links", "address", "latitude", "longitude")


def folded(text: str) -> str:
    """Trimmed, case-folded and stripped of accents: what two spellings of one name share."""
    decomposed = unicodedata.normalize("NFKD", text.strip())
    return "".join(character for character in decomposed if not unicodedata.combining(character)).casefold()


def entry_of(element: Mapping[str, Any]) -> str:
    """The element in DiveJSON §6.10's `openstreetmap` form."""
    return f"{element['type']}/{element['id']}"


def element_order(entry: str) -> tuple[str, int]:
    kind, number = entry.split("/")
    return kind, int(number)


def read_excluded(path: Path) -> set[str]:
    """The elements never to list. A blank line is skipped; anything else not in §6.10's form is
    refused, since a line the builder misread would leave a business in that someone asked out."""
    excluded: set[str] = set()
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        entry = line.strip()
        if not entry:
            continue
        if not re.fullmatch(r"(node|way|relation)/[1-9][0-9]*", entry):
            raise ValueError(f"{path.name}:{number}: {entry!r} is not an element such as node/123")
        excluded.add(entry)
    return excluded


def _first(tags: Mapping[str, str], *keys: str) -> str | None:
    """The first value of the first key present, a `;` list read as its first entry."""
    for key in keys:
        if value := tags.get(key, "").split(";")[0].strip():
            return value
    return None


def _link(tags: Mapping[str, str]) -> str | None:
    value = _first(tags, "website", "contact:website")
    if value is None:
        return None
    return value if _SCHEME.match(value) else f"https://{value}"


def _street(tags: Mapping[str, str]) -> str | None:
    street = tags.get("addr:street", "").strip()
    if not street:
        return None
    number = tags.get("addr:housenumber", "").strip()
    return f"{street} {number}" if number else street


def roles_of(tags: Mapping[str, str]) -> list[str]:
    return [role.value for role in canonical_roles(role for key, value, role in _ROLE_TAGS if tags.get(key) == value)]


def accepted(listing: dict[str, Any]) -> dict[str, Any] | None:
    """The listing with every member the contact's create rule refuses dropped, or `None` where it
    refuses the name.

    Asks `ContactCreate` itself, so the rule is the one a client's create meets. An address losing
    its country loses everything, as a contact's address has none without one.
    """
    body = {member: value for member, value in listing.items() if member != "element"}
    while True:
        try:
            ContactCreate.model_validate(body)
            return {"element": listing["element"], **body}
        except ValidationError as exc:
            for error in exc.errors():
                location = error["loc"]
                # The one rule over the whole body is the position's, named whole or not at all.
                member = str(location[0]) if location else "latitude"
                if member == "name":
                    return None
                if member == "address" and len(location) > 1 and location[1] != "country":
                    body["address"].pop(str(location[1]), None)
                elif member in ("latitude", "longitude"):
                    body.pop("latitude", None)
                    body.pop("longitude", None)
                else:
                    body.pop(member, None)


def listing_of(element: Mapping[str, Any], place: Place, countries: Mapping[str, str]) -> dict[str, Any] | None:
    """One element as a listing, or `None` where it is no listing. `place` holds what Natural
    Earth made of its point."""
    tags = element["tags"]
    name = tags.get("name", "").strip()
    if not name:
        return None
    listing: dict[str, Any] = {"element": entry_of(element), "name": name, "roles": roles_of(tags)}
    if phone := _first(tags, "phone", "contact:phone"):
        listing["phone"] = phone
    if email := _first(tags, "email", "contact:email"):
        listing["email"] = email
    if link := _link(tags):
        listing["links"] = [{"url": link}]

    tagged_code = tags.get("addr:country", "").strip().upper()
    country = place.country or countries.get(tagged_code)
    if country is not None:
        address = {
            "street": _street(tags),
            "city": tags.get("addr:city", "").strip() or None,
            "postcode": tags.get("addr:postcode", "").strip() or None,
            "region": _first(tags, "addr:state", "addr:province") or place.region,
            "country": country,
        }
        listing["address"] = {member: value for member, value in address.items() if value is not None}

    position = element.get("center", element)
    listing["latitude"] = round(position["lat"], 7)
    listing["longitude"] = round(position["lon"], 7)
    return accepted(listing)


def metres_between(latitude_a: float, longitude_a: float, latitude_b: float, longitude_b: float) -> float:
    """Great-circle distance."""
    phi_a, phi_b = math.radians(latitude_a), math.radians(latitude_b)
    d_phi = phi_b - phi_a
    d_lambda = math.radians(longitude_b - longitude_a)
    h = math.sin(d_phi / 2) ** 2 + math.cos(phi_a) * math.cos(phi_b) * math.sin(d_lambda / 2) ** 2
    return 2 * _EARTH_RADIUS_METRES * math.asin(math.sqrt(h))


def _weight(listing: Mapping[str, Any]) -> int:
    """How many members it carries, an address's counted one by one."""
    return len(listing) + len(listing.get("address", {}))


def one_per_business(listings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One listing per group of one folded name within 100 m, judged in element order: an object
    joins the first group holding a point that near its own, or starts one."""
    groups: dict[str, list[list[dict[str, Any]]]] = {}
    for listing in sorted(listings, key=lambda listing: element_order(listing["element"])):
        under_name = groups.setdefault(folded(listing["name"]), [])
        group = next(
            (
                group
                for group in under_name
                if any(
                    metres_between(listing["latitude"], listing["longitude"], other["latitude"], other["longitude"])
                    <= SAME_BUSINESS_METRES
                    for other in group
                )
            ),
            None,
        )
        if group is None:
            under_name.append([listing])
        else:
            group.append(listing)
    kept = [
        min(group, key=lambda listing: (-_weight(listing), element_order(listing["element"])))
        for under_name in groups.values()
        for group in under_name
    ]
    return sorted(kept, key=lambda listing: element_order(listing["element"]))


def listings_of(
    response: Mapping[str, Any], excluded: set[str], admin_0: list[Boundary], admin_1: list[Boundary]
) -> tuple[list[dict[str, Any]], int]:
    """The listings an Overpass answer makes, and how many of its elements the exclusion list left
    out. The list is applied before any other rule."""
    elements = [element for element in response["elements"] if entry_of(element) not in excluded]
    left_out = len(response["elements"]) - len(elements)
    named = [element for element in elements if element.get("tags", {}).get("name", "").strip()]
    places = [Place(element.get("center", element)["lat"], element.get("center", element)["lon"]) for element in named]
    resolve_places(places, admin_0, admin_1)
    countries = {boundary.code: boundary.name for boundary in admin_0 if boundary.code is not None}
    listings = [
        listing
        for element, place in zip(named, places, strict=True)
        if (listing := listing_of(element, place, countries)) is not None
    ]
    return one_per_business(listings), left_out


def notice_block(snapshot: str, today: str, count: int) -> dict[str, Any]:
    return {
        "generated_by": "scripts/build_listings.py",
        "generated": today,
        "snapshot": snapshot,
        "endpoint": OVERPASS_URL,
        "query": QUERY,
        # The file as a whole, whatever the repository around it is licensed as: a deliberate
        # carve-out from the AGPL in `LICENSE`, a software copyleft that says nothing of a database.
        "licence": "ODbL 1.0",
        "licence_url": _ODBL_URL,
        "attribution": ATTRIBUTION,
        "notice": (
            "These listings are a Derivative Database of OpenStreetMap under the Open Database License "
            "(ODbL) 1.0. © OpenStreetMap contributors, https://osm.org/copyright. They are OpenStreetMap's "
            "named objects tagged amenity=dive_centre, shop=scuba_diving or club=scuba_diving, as the query "
            "named here answered at the snapshot named here; the equivalent data is OpenStreetMap's, "
            "https://www.openstreetmap.org, through that query and endpoint. Country and region names are "
            f"from Natural Earth, public domain: {ADMIN_0_URL} and {ADMIN_1_URL}."
        ),
        "count": count,
    }


def _in_member_order(listing: Mapping[str, Any]) -> dict[str, Any]:
    return {member: listing[member] for member in _MEMBER_ORDER if member in listing}


def serialised(notice: dict[str, Any], listings: list[dict[str, Any]]) -> str:
    """The notice first, where a reader meets it, then one listing per line."""
    compact: dict[str, Any] = {"ensure_ascii": False, "separators": (",", ":")}
    head = json.dumps(notice, **compact)
    lines = ",\n".join(json.dumps(_in_member_order(listing), **compact) for listing in listings)
    return f'{head[:-1]},"listings":[\n{lines}\n]}}\n'


def overpass_answer(body: bytes) -> dict[str, Any]:
    """The parsed response, refusing a partial one: a query that times out answers 200 with what
    it had and a `remark` saying so, which would read as fewer businesses."""
    response: dict[str, Any] = json.loads(body)
    if remark := response.get("remark"):
        raise ValueError(f"Overpass answered in part: {remark}")
    return response


def _get(request: urllib.request.Request, timeout: float) -> bytes:
    for wait in (*_RETRY_WAITS_SECONDS, None):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body: bytes = response.read()
                return body
        except urllib.error.HTTPError as exc:
            if exc.code not in _BUSY or wait is None:
                raise
            print(f"{request.full_url} answered {exc.code}; asking again in {wait} s ...", file=sys.stderr)
            time.sleep(wait)
    raise AssertionError("unreachable")


def _fetch_overpass() -> dict[str, Any]:
    request = urllib.request.Request(
        OVERPASS_URL,
        data=urllib.parse.urlencode({"data": QUERY}).encode(),
        headers={"User-Agent": _USER_AGENT, "Accept": "application/json"},
    )
    return overpass_answer(_get(request, _QUERY_TIMEOUT_SECONDS + 60))


def _fetch_json(url: str) -> Any:
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT, "Accept": "application/json"})
    return json.loads(_get(request, 300))


def main() -> int:
    try:
        excluded = read_excluded(EXCLUDED)
        print(f"Asking {OVERPASS_URL} ...", file=sys.stderr)
        response = _fetch_overpass()
        print(f"Fetching {ADMIN_0_URL} ...", file=sys.stderr)
        admin_0 = admin_0_boundaries(_fetch_json(ADMIN_0_URL))
        print(f"Fetching {ADMIN_1_URL} ...", file=sys.stderr)
        admin_1 = admin_1_boundaries(_fetch_json(ADMIN_1_URL))
    except (urllib.error.URLError, OSError, ValueError, KeyError) as exc:
        print(f"could not build the listings: {exc}", file=sys.stderr)
        return 1

    print("Resolving places ...", file=sys.stderr)
    listings, left_out = listings_of(response, excluded, admin_0, admin_1)
    if not listings:
        print("no listings; refusing to write an empty file", file=sys.stderr)
        return 1

    snapshot = response["osm3s"]["timestamp_osm_base"]
    # Staged and moved into place: `docker-compose.yml` bind-mounts `./src/app` into the running
    # container, and a plain in-place write lets a process read a half-written file.
    staged = _OUTPUT.with_suffix(".json.tmp")
    staged.write_text(serialised(notice_block(snapshot, date.today().isoformat(), len(listings)), listings), "utf-8")
    os.replace(staged, _OUTPUT)

    addressed = sum(1 for listing in listings if "address" in listing)
    print(f"{len(response['elements'])} objects at {snapshot}, {left_out} left out by {EXCLUDED.name}")
    print(f"{_OUTPUT}: {len(listings)} listings, {addressed} with an address")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
