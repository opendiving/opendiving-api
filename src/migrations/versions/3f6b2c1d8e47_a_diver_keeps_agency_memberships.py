"""a diver keeps agency memberships

Revision ID: 3f6b2c1d8e47
Revises: cb9f97637330
Create Date: 2026-12-06 12:00:00.000000

`checkin_agency_membership` is the third ordered list of the check-in details: an agency or
federation by name, the member number and the agency's website. A new table, so no row is
rewritten and `downgrade()` loses only what was saved into it.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3f6b2c1d8e47"
down_revision: str | None = "cb9f97637330"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "checkin_agency_membership",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("agency", sa.String(length=255), nullable=False),
        sa.Column("number", sa.String(length=64), nullable=True),
        sa.Column("website", sa.String(length=512), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_checkin_agency_membership_user_id_position",
        "checkin_agency_membership",
        ["user_id", "position"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_checkin_agency_membership_user_id_position", table_name="checkin_agency_membership")
    op.drop_table("checkin_agency_membership")
