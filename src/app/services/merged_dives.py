"""Where a dive's uuid stands once dives have been merged.

A merge deletes every dive it absorbs and writes each one's uuid to `dive_merged_uuid` against the
dive that survived. To every read those dives are gone; to an import and to the dive-computer list a
merge is not a deletion, so a merged-away uuid resolves to the dive it joined.
"""

import uuid as uuid_pkg
from collections.abc import Collection
from dataclasses import dataclass

from sqlalchemy import select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.dive import Dive
from ..models.dive_merged_uuid import DiveMergedUuid


@dataclass(frozen=True, slots=True)
class MergeTarget:
    """The dive a uuid of the caller's resolves to."""

    id: int
    uuid: uuid_pkg.UUID


async def resolve_merges(
    db: AsyncSession, *, user_id: int, uuids: Collection[uuid_pkg.UUID]
) -> dict[uuid_pkg.UUID, MergeTarget]:
    """Where each of these uuids of the caller's stands now: the caller's dive of that uuid, or the
    one a dive of that uuid was merged into.

    One query however many uuids are asked, and no walk: a merge carries every uuid it moves to the
    surviving dive, so each is one lookup from its dive. A uuid that names none of the caller's dives
    has no entry, a deleted one among them.
    """
    if not uuids:
        return {}
    wanted = set(uuids)
    own = select(Dive.uuid.label("origin"), Dive.id, Dive.uuid).where(Dive.user_id == user_id, Dive.uuid.in_(wanted))
    merged = (
        select(DiveMergedUuid.uuid.label("origin"), Dive.id, Dive.uuid)
        .join(Dive, Dive.id == DiveMergedUuid.dive_id)
        .where(Dive.user_id == user_id, DiveMergedUuid.uuid.in_(wanted))
    )
    rows = await db.execute(union_all(own, merged))
    return {row.origin: MergeTarget(id=row.id, uuid=row.uuid) for row in rows}
