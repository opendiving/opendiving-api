"""a contact carries external_ids, and two contacts may share a name

Revision ID: cb9f97637330
Revises: c59c056ac733
Create Date: 2026-12-05 12:00:00.000000

`contact.external_ids` is a contact's entries in registries outside the logbook, as a dive
site's are. Every existing row takes the empty list, which is what each holds: no contact was
saved from a registry before. `ux_contact_user_id_name_lower` goes, so a diver may hold two
contacts of one name; `ix_contact_user_id_name`, which serves the list, stays. No row is
rewritten.

`downgrade()` recreates the unique index, which fails on an account that has made two contacts
of one name since: which of the two to rename is the diver's call, not a migration's.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "cb9f97637330"
down_revision: str | None = "c59c056ac733"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("contact", sa.Column("external_ids", sa.JSON(), server_default="[]", nullable=False))
    op.drop_index("ux_contact_user_id_name_lower", table_name="contact")


def downgrade() -> None:
    op.create_index(
        "ux_contact_user_id_name_lower", "contact", ["user_id", sa.literal_column("lower(name)")], unique=True
    )
    op.drop_column("contact", "external_ids")
