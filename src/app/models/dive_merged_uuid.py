import uuid as uuid_pkg

from sqlalchemy import ForeignKey
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from ..core.db.database import Base


class DiveMergedUuid(Base):
    """A uuid a merge removed, and the dive that holds it now.

    A merge deletes every dive it absorbs, and to an import and to the dive-computer list the
    uuid of each still names the dive it joined: a document or a watch naming it is naming that
    dive. Merging a dive that absorbed others carries its rows to the new survivor, so a uuid is
    always one lookup from its dive and never a chain; deleting the dive takes them.

    `uuid` is unique here and never a dive's: a merge writes it in the transaction that deletes
    the dive holding it, and an import does not create a dive under a uuid this table holds.
    No route names a row, and the admin panel does not register the table.
    """

    __tablename__ = "dive_merged_uuid"

    id: Mapped[int] = mapped_column("id", autoincrement=True, nullable=False, primary_key=True, init=False)
    uuid: Mapped[uuid_pkg.UUID] = mapped_column(UUID(as_uuid=True), unique=True, index=True)
    dive_id: Mapped[int] = mapped_column(ForeignKey("dive.id", ondelete="CASCADE"), index=True)
