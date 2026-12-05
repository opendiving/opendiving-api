import uuid as uuid_pkg
from datetime import datetime
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, Query, Request
from fastcrud import PaginatedListResponse, compute_offset, paginated_response
from sqlalchemy.ext.asyncio import AsyncSession

from ...api.dependencies import fetch_owned_or_raise, get_current_user
from ...core.db.database import async_get_db
from ...core.exceptions.http_exceptions import NotFoundException, UnprocessableEntityException
from ...core.utils.cache import cache
from ...core.utils.owned_resource_cache import OwnedResourceCache
from ...core.utils.pagination import ItemsPerPageQuery, PageQuery, clamp_pagination
from ...crud.crud_contacts import CONTACT_SEARCH_COLUMNS, crud_contacts, identifiers_on_contacts
from ...crud.crud_lookups import get_lookup_page
from ...models.contact import Contact
from ...models.dive import Dive
from ...schemas.contact import (
    ADDRESS_FIELDS,
    CONTACT_ADDRESS_PREFIX,
    ContactCreate,
    ContactCreateInternal,
    ContactLookupItem,
    ContactLookupPage,
    ContactRead,
    ContactReadInternal,
    ContactUpdateRequest,
    address_columns,
    address_from_row,
)
from ...schemas.dive_site import OPENSTREETMAP
from ...schemas.lookup import LookupUntil
from ...services.cache_invalidation import (
    invalidate_certification_caches,
    invalidate_contact_caches,
    invalidate_course_caches,
    invalidate_dive_caches,
    invalidate_gear_caches,
    invalidate_trip_caches,
)
from ...services.listings import load_listings, offers_listings
from ...services.listings import matching as matching_listings
from ..idempotency import IdempotentCreate

router = APIRouter(tags=["contacts"])

_ADDRESS_COLUMNS = frozenset(f"{CONTACT_ADDRESS_PREFIX}{field}" for field in ADDRESS_FIELDS)


def _to_public_contact(db_contact: ContactReadInternal | dict[str, Any], *, user_uuid: uuid_pkg.UUID) -> ContactRead:
    """Convert an internal contact representation (integer FKs, flat address) into its
    public shape (owning user referenced by `uuid`, address nested)."""
    data = db_contact if isinstance(db_contact, dict) else db_contact.model_dump()
    return ContactRead(
        **{k: v for k, v in data.items() if k not in {"id", "user_id"} | _ADDRESS_COLUMNS},
        address=address_from_row(data),
        user_uuid=user_uuid,
    )


# Serves the list through `read_list` and the picker through `lookup`. The single read is
# hand-written below, as every single read is: every contact key sits under `user_{id}_contact`
# so one pattern drops both, as courses do.
_contact_cache: OwnedResourceCache[ContactReadInternal, ContactRead] = OwnedResourceCache(
    resource_name="contacts",
    crud=crud_contacts,
    to_public=lambda db_contact, user_uuid: _to_public_contact(db_contact, user_uuid=user_uuid),
    # The row after the name, so two contacts of one name keep their places across pages.
    sort_columns=["name", "id"],
    sort_orders=["asc", "asc"],
    search_columns=CONTACT_SEARCH_COLUMNS,
)


async def _get_owned_contact(db: AsyncSession, uuid: uuid_pkg.UUID, current_user: dict) -> ContactReadInternal:
    """Fetch a contact by public uuid and assert the caller owns it.

    Thin wrapper over `fetch_owned_or_raise` - see there for why someone else's row reads
    as a 404 and, in particular, why this must run before any `@cache`-wrapped read helper.
    """
    return await fetch_owned_or_raise(
        db=db,
        crud=crud_contacts,
        uuid=uuid,
        current_user=current_user,
        schema=ContactReadInternal,
        not_found_message="Contact not found",
    )


@router.post(
    "/contact",
    response_model=ContactRead,
    status_code=201,
    dependencies=[Depends(IdempotentCreate(Contact, read="/contact/{uuid}"))],
)
async def write_contact(
    request: Request,
    contact: ContactCreate,
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> ContactRead:
    """Create a contact - a dive center, a school, a shop, a place stayed at - for the
    authenticated user.

    A name the caller already has on another contact is taken: two contacts may share a
    name. `roles` is a set in any order and comes back in vocabulary order with duplicates
    folded; it may be empty. `links` keep their order, at most 20, an address named twice
    kept once; each is an absolute http or https address with no whitespace. `address` is
    optional, and when present needs its `country`. `latitude` and `longitude` are optional
    and come together, or the create is a 422. `external_ids` are the contact's entries in
    registries outside the logbook, such as the `openstreetmap` entry of a listing from
    `GET /contacts/lookup`; an entry named twice is kept once, and an identifier not of its
    registry's form is a 422. Two contacts may carry the same entry.
    """
    contact_internal = ContactCreateInternal(
        **contact.model_dump(exclude={"address"}),
        **address_columns(contact.address),
        user_id=current_user["id"],
    )
    created = await crud_contacts.create(
        db=db, object=contact_internal, schema_to_select=ContactReadInternal, return_as_model=True
    )
    await invalidate_contact_caches(current_user["id"])

    return _to_public_contact(cast(ContactReadInternal, created), user_uuid=current_user["uuid"])


@router.get("/contacts", response_model=PaginatedListResponse[ContactRead])
async def read_contacts(
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
    page: PageQuery = 1,
    items_per_page: ItemsPerPageQuery = 10,
    search: Annotated[
        str | None,
        Query(max_length=255, description="Case-insensitive substring match on the name or the address's city"),
    ] = None,
) -> dict:
    """List the caller's contacts by name, two of one name in the order they were added.

    `search` matches a case-insensitive substring of the name or the city. Out-of-range
    pagination is clamped, not rejected.
    """
    page, items_per_page = clamp_pagination(page, items_per_page)

    return await _contact_cache.read_list(
        request,
        user_id=current_user["id"],
        user_uuid=current_user["uuid"],
        db=db,
        page=page,
        items_per_page=items_per_page,
        # Normalized here rather than in the cache layer so " Blue " and "blue" share one
        # cache entry.
        search=(search or "").strip().lower() or None,
    )


_LOOKUP_COLUMNS = (
    Contact.uuid,
    Contact.name,
    *(getattr(Contact, f"{CONTACT_ADDRESS_PREFIX}{field}") for field in ADDRESS_FIELDS),
)


async def _offered_listings(
    db: AsyncSession, user_id: int, search: str | None, position: tuple[float, float] | None
) -> list[dict[str, Any]]:
    """The listings a search finds, less those already among the caller's contacts by their
    `openstreetmap` entry. Nothing else about a contact is matched against a listing."""
    if not offers_listings(search):
        return []
    saved = await identifiers_on_contacts(db, user_id, OPENSTREETMAP)
    return matching_listings(search, position, load_listings(), saved)


async def _lookup_contacts(
    *,
    user_id: int,
    db: AsyncSession,
    page: int,
    items_per_page: int,
    search: str | None,
    until: datetime | None,
    uuids: list[uuid_pkg.UUID] | None,
    latitude: float | None = None,
    longitude: float | None = None,
    listings_only: bool = False,
) -> dict:
    """A page of `GET /contacts/lookup`. Reached only after the route has authorized the caller.

    The listings follow the caller's last page, so they are read only where `has_more` is false,
    and alone where `listings_only` skips the contacts."""
    position = None if latitude is None or longitude is None else (latitude, longitude)
    if listings_only:
        alone = paginated_response(crud_data={"data": [], "total_count": 0}, page=page, items_per_page=items_per_page)
        return {**alone, "listings": await _offered_listings(db, user_id, search, position)}
    conditions: tuple[Any, ...] = (
        _contact_cache.search_conditions(user_id=user_id, term=search) if search else (Contact.user_id == user_id,)
    )
    if uuids:
        conditions += (Contact.uuid.in_(uuids),)
    data = await get_lookup_page(
        db,
        model=Contact,
        columns=_LOOKUP_COLUMNS,
        conditions=conditions,
        used_by=Dive.contact_id,
        user_id=user_id,
        bound=until,
        offset=compute_offset(page, items_per_page),
        limit=items_per_page,
    )
    data["data"] = [
        ContactLookupItem(uuid=row["uuid"], name=row["name"], address=address_from_row(row)).model_dump()
        for row in data["data"]
    ]
    response: dict[str, Any] = paginated_response(crud_data=data, page=page, items_per_page=items_per_page)
    response["listings"] = [] if response["has_more"] else await _offered_listings(db, user_id, search, position)
    return response


# The listings' order depends on the position and the rows on `listings_only`, so both are part of the
# key. Which listings are offered depends on the caller's contacts, which every contact write drops
# this key over.
_lookup = _contact_cache.lookup(_lookup_contacts, also_keyed_on=("latitude", "longitude", "listings_only"))


@router.get("/contacts/lookup", response_model=ContactLookupPage)
async def lookup_contacts(
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
    until: LookupUntil = None,
    page: PageQuery = 1,
    items_per_page: ItemsPerPageQuery = 10,
    search: Annotated[
        str | None,
        Query(
            max_length=255,
            description="Case-insensitive substring match on the name or the address's city, of the caller's "
            "contacts and of the listings that follow them",
        ),
    ] = None,
    latitude: Annotated[
        float | None,
        Query(ge=-90, le=90, description="With `search`, the listings near this position come first"),
    ] = None,
    longitude: Annotated[float | None, Query(ge=-180, le=180, description="Longitude of that position")] = None,
    listings_only: Annotated[
        bool, Query(description="With `search`, answer the listings alone, with no contacts of the caller's")
    ] = False,
) -> dict:
    """The caller's contacts as a picker lists them: uuid, name and address, the contact that
    ran a dive at or before `until` most recently first, then contacts no such dive names,
    newest created first. `search` matches what `GET /contacts` matches. Out-of-range
    pagination is clamped.

    `listings` holds the listings the search finds: dive centres, dive shops and dive clubs as
    OpenStreetMap publishes them, offered to make a contact from. A listing is nobody's record and
    has no uuid, and carries the members a contact's create takes, its `openstreetmap` entry in
    `external_ids` among them, so copying every member but `attribution` into `POST /contact`
    makes a contact of it. A listing whose entry one of the caller's contacts carries is not
    offered, and the next answer after a contact is saved, changed or deleted reflects it; no
    other member of a contact is matched against a listing. It is empty unless `search`, trimmed,
    holds at least two characters and this page is where the caller's contacts end (`has_more`
    is false); it holds at most 10 listings and is not paged.
    A listing matches when the search, ignoring case and accents, is found in its name or its
    city. Where `latitude` and `longitude` are sent, listings within 100 km come first; then a
    name equal to the search, starting with it, containing it, and a match on the city alone;
    then nearer first; then by name. The position is sent whole: one coordinate alone is a 422.

    `listings_only=true` answers the listings alone, with `data` empty. Without a `search` it is
    a 422.

    The listings are a Derivative Database of OpenStreetMap under the Open Database License 1.0,
    © OpenStreetMap contributors; each carries the credit to show beside it in `attribution`.
    Answers may be up to a minute old.
    """
    if (latitude is None) != (longitude is None):
        raise UnprocessableEntityException("latitude and longitude must be sent together")
    # Only a search orders by the position, so any other request keeps one key whatever it sent.
    searched = bool((search or "").strip())
    if listings_only and not searched:
        raise UnprocessableEntityException("listings_only needs a search")
    page, items_per_page = clamp_pagination(page, items_per_page)
    return await _lookup(
        request,
        user_id=current_user["id"],
        db=db,
        page=page,
        items_per_page=items_per_page,
        search=search,
        until=until,
        uuids=None,
        latitude=latitude if searched else None,
        longitude=longitude if searched else None,
        listings_only=listings_only,
    )


@cache(key_prefix="user_{user_id}_contact", resource_id_name="uuid", resource_id_type=uuid_pkg.UUID)
async def _cached_read_contact(
    request: Request, user_id: int, uuid: uuid_pkg.UUID, owner_uuid: uuid_pkg.UUID, db: AsyncSession
) -> ContactRead:
    """Fetches (and caches) a single contact by uuid. Authorization is checked by the route
    before this is ever reached."""
    db_contact = await crud_contacts.get(db=db, uuid=uuid, schema_to_select=ContactReadInternal, return_as_model=True)
    if db_contact is None:
        raise NotFoundException("Contact not found")

    return _to_public_contact(cast(ContactReadInternal, db_contact), user_uuid=owner_uuid)


@router.get("/contact/{uuid}", response_model=ContactRead)
async def read_contact(
    request: Request,
    uuid: uuid_pkg.UUID,
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> ContactRead:
    """Return a single contact by its public uuid.

    404 when no such contact exists - and the same 404 when it belongs to another user, so
    someone else's uuid stays unprobeable.
    """
    # Authorize before the cached read: `@cache` replays a hit without re-checking.
    await _get_owned_contact(db, uuid, current_user)

    return await _cached_read_contact(
        request, user_id=current_user["id"], uuid=uuid, owner_uuid=current_user["uuid"], db=db
    )


@router.patch("/contact/{uuid}")
async def patch_contact(
    request: Request,
    uuid: uuid_pkg.UUID,
    values: ContactUpdateRequest,
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> dict[str, str]:
    """Partially update a contact; omitted fields are left untouched.

    404 unless the caller owns it. A name another of the caller's contacts holds is taken.
    An explicit `null` clears the phone, the email or the address; naming `address` replaces
    the stored one whole. `roles` replaces the set, `links` the list and `external_ids` the
    registry entries, which cannot be `null`. `latitude` and `longitude` are named together or
    not at all - one alone is a 422 - and both `null` clears the position.
    """
    db_contact = await _get_owned_contact(db, uuid, current_user)

    update_data = values.model_dump(exclude_unset=True, exclude={"address"})
    if "address" in values.model_fields_set:
        update_data |= address_columns(values.address)

    if update_data:
        await crud_contacts.update(db=db, object=update_data, uuid=uuid)
        await invalidate_contact_caches(db_contact.user_id)

    return {"message": "Contact updated"}


@router.delete("/contact/{uuid}")
async def erase_contact(
    request: Request,
    uuid: uuid_pkg.UUID,
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> dict[str, str]:
    """Delete a contact. Everything that named it survives, unlinked.

    404 unless the caller owns it, and a second `DELETE` on the same uuid is a 404 too.
    The dives, courses, certifications, service records and trip parts that referenced it
    keep every other field and read the contact as `null`; there is no way back after.
    """
    # All five references are `ON DELETE SET NULL`, so the database does the unlinking.
    db_contact = await _get_owned_contact(db, uuid, current_user)
    owner_id = db_contact.user_id

    await crud_contacts.delete(db=db, uuid=uuid)

    await invalidate_contact_caches(owner_id)
    # Five families, not one: every read that carried this contact's uuid now reads null.
    # See *"Deleting a contact invalidates five cache families"* in DECISIONS.md.
    await invalidate_dive_caches(owner_id)
    await invalidate_course_caches(owner_id)
    await invalidate_certification_caches(owner_id)
    await invalidate_gear_caches(owner_id)
    await invalidate_trip_caches(owner_id)

    return {"message": "Contact deleted"}
