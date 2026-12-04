from collections.abc import AsyncGenerator
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.asyncio.session import AsyncSession
from sqlalchemy.orm import DeclarativeBase, MappedAsDataclass

from ..config import settings


class Base(DeclarativeBase, MappedAsDataclass):
    pass


# A plain `str` because that is what `create_async_engine` and alembic's `env.py` take; the
# engine keeps it as a `URL`, whose `repr` masks the password.
DATABASE_URL = settings.POSTGRES_ASYNC_PREFIX + settings.POSTGRES_URI.get_secret_value()


async_engine = create_async_engine(DATABASE_URL, echo=False, future=True)

local_session = async_sessionmaker(bind=async_engine, class_=AsyncSession, expire_on_commit=False)


async def async_get_db() -> AsyncGenerator[AsyncSession]:
    async with local_session() as db:
        yield db


async def release_read_transaction(db: AsyncSession) -> None:
    """End the read-only transaction the caller's lookups opened, before something slow.

    `AsyncSession` autobegins on the first `execute()`, so a connection that ran a
    sub-millisecond `SELECT` stays **idle-in-transaction** for however long the caller
    spends outside the database next. The pool is `create_async_engine`'s default - five
    connections plus ten overflow - so on the order of fifteen concurrent requests park
    every connection doing nothing, and unrelated endpoints then wait out `pool_timeout`
    and fail. What makes it worth a named helper is how invisible it is: the event loop is
    free the entire time, nothing looks slow, nothing logs, and the symptom is 500s
    somewhere else entirely.

    Three call sites, reached by three different slow things - an outbound HTTP call to a
    species register, a `run_in_threadpool` parse of an uploaded export, and a threadpool
    write-plus-`fsync` of an uploaded card. Each of the three carried its own copy of this
    until the third one arrived; see *"The read transaction is released before either
    endpoint goes outbound"* in `DECISIONS.md`, which called that in advance.

    `rollback` rather than `commit` because it states what is true at every call site:
    nothing is being persisted. If a write ever grows above one of these calls, it wants
    its own commit rather than to be swept up by this.

    **The precondition is the caller's to check, and it is not "nothing has been written".**
    `rollback` expires live ORM objects regardless of `expire_on_commit=False`, which
    applies to commit only - so releasing while the caller still holds an entity turns its
    next attribute access into a silent reload. Every call site releases only where the
    preceding lookup handed back something detached: a `Row` of scalars, a frozen dataclass,
    a Pydantic model, or `None`. `services/species_service.py` has the one path that returns
    *before* releasing for exactly this reason.
    """
    await db.rollback()


async def hold_row(db: AsyncSession, model: Any, row_id: int, *, for_delete: bool = False) -> bool:
    """Lock a row for the rest of the transaction against a concurrent delete of it, and say whether
    it is still there.

    A write to a row or beneath it holds the row `FOR KEY SHARE`, which a delete of it waits on and
    nothing else does; the delete holds it `FOR UPDATE` before it reads the keys of the stored objects
    it unlinks. Whichever comes second meets the first's commit: a write coming second finds the row
    gone and writes nothing, and a delete coming second reads the keys the write left. The hold is
    taken before the write, since a row inserted beneath a vanished one fails its foreign key, a 500,
    and a stored object written for it would be named by no row.
    """
    statement = select(model.id).where(model.id == row_id)
    statement = statement.with_for_update() if for_delete else statement.with_for_update(read=True, key_share=True)
    return await db.scalar(statement) is not None
