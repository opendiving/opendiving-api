"""The listings: OpenStreetMap's dive centres, dive shops and dive clubs, offered where a contact is named.

`data/listings.json` is written by `scripts/build_listings.py` and read here once per process.
Nothing asks OpenStreetMap at request time: the text typed into a contact's name field never leaves
the instance. A listing is no caller's record; picking one copies it into a contact of the diver's
own, its OpenStreetMap element with it as the contact's `openstreetmap` entry. That entry is the one
thing about a listing that follows the caller: a listing one of their contacts carries is not
offered again.

The file is an ODbL Derivative Database and its notice block is what credits each listing, so a file
whose block names no credit is not served at all.
"""

import json
import logging
import math
import unicodedata
from collections.abc import Mapping, Set
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from ..schemas.dive_site import OPENSTREETMAP

logger = logging.getLogger(__name__)

_DATA_PATH = Path(__file__).resolve().parent.parent / "data" / "listings.json"

# The fewest characters a search holds before listings are offered: one letter matches thousands.
MIN_SEARCH_LENGTH = 2

# At most this many per answer, unpaged: more typing narrows it.
MAX_LISTINGS = 10

# Where a position is sent, listings this near it come first.
NEAR_KM = 100.0

_EARTH_RADIUS_KM = 6371.0088


def folded(text: str) -> str:
    """Trimmed, case-folded and stripped of accents, so "Plongée" is found by "plongee"."""
    decomposed = unicodedata.normalize("NFKD", text.strip())
    return "".join(character for character in decomposed if not unicodedata.combining(character)).casefold()


@dataclass(frozen=True, slots=True)
class Listing:
    """One listing as the file holds it, with what matching reads precomputed."""

    element: str
    members: Mapping[str, Any]
    folded_name: str
    folded_city: str
    latitude: float
    longitude: float
    order: tuple[str, int]


@dataclass(frozen=True, slots=True)
class Listings:
    attribution: str
    listings: tuple[Listing, ...]


def _listing(entry: Mapping[str, Any]) -> Listing:
    kind, number = entry["element"].split("/")
    members = {member: value for member, value in entry.items() if member != "element"}
    members["external_ids"] = [{"registry": OPENSTREETMAP, "identifier": entry["element"]}]
    return Listing(
        element=entry["element"],
        members=members,
        folded_name=folded(entry["name"]),
        folded_city=folded((entry.get("address") or {}).get("city") or ""),
        latitude=float(entry["latitude"]),
        longitude=float(entry["longitude"]),
        order=(kind, int(number)),
    )


@cache
def load_listings() -> Listings:
    """The file, read on first use. A file that cannot be read offers nothing, and says so once:
    the lookup goes on answering the caller's own contacts."""
    try:
        document = json.loads(_DATA_PATH.read_text(encoding="utf-8"))
        attribution = document["attribution"]
        if not isinstance(attribution, str) or not attribution:
            raise ValueError("the notice block names no credit")
        return Listings(attribution=attribution, listings=tuple(_listing(entry) for entry in document["listings"]))
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        logger.warning("Could not read %s (%s); the contacts lookup offers no listings.", _DATA_PATH.name, exc)
        return Listings(attribution="", listings=())


def _km_between(latitude_a: float, longitude_a: float, latitude_b: float, longitude_b: float) -> float:
    phi_a, phi_b = math.radians(latitude_a), math.radians(latitude_b)
    d_phi = phi_b - phi_a
    d_lambda = math.radians(longitude_b - longitude_a)
    h = math.sin(d_phi / 2) ** 2 + math.cos(phi_a) * math.cos(phi_b) * math.sin(d_lambda / 2) ** 2
    return 2 * _EARTH_RADIUS_KM * math.asin(math.sqrt(min(1.0, h)))


def _tier(listing: Listing, text: str) -> int | None:
    if listing.folded_name == text:
        return 0
    if listing.folded_name.startswith(text):
        return 1
    if text in listing.folded_name:
        return 2
    if text in listing.folded_city:
        return 3
    return None


def offers_listings(search: str | None) -> bool:
    """Whether a search holds enough to be offered listings at all."""
    return len(folded(search or "")) >= MIN_SEARCH_LENGTH


def matching(
    search: str | None, position: tuple[float, float] | None, listings: Listings, saved: Set[str] = frozenset()
) -> list[dict[str, Any]]:
    """The listings a search finds, best first, each as the wire carries it, less those whose
    element is in `saved`.

    Found in the folded name or the folded city. Ordered: within `NEAR_KM` of the position before
    the rest, where one is sent; then a name equal to the text, starting with it, containing it,
    and a match on the city alone; then nearer first; then the name and the element - a total
    order, so one request always answers the same listings.
    """
    if not offers_listings(search):
        return []
    text = folded(search or "")
    ranked: list[tuple[tuple[Any, ...], Listing]] = []
    for listing in listings.listings:
        if listing.element in saved:
            continue
        tier = _tier(listing, text)
        if tier is None:
            continue
        if position is None:
            key: tuple[Any, ...] = (tier, listing.folded_name, listing.order)
        else:
            km = _km_between(position[0], position[1], listing.latitude, listing.longitude)
            key = (km > NEAR_KM, tier, km, listing.folded_name, listing.order)
        ranked.append((key, listing))
    ranked.sort(key=lambda pair: pair[0])
    return [{**listing.members, "attribution": listings.attribution} for _, listing in ranked[:MAX_LISTINGS]]
