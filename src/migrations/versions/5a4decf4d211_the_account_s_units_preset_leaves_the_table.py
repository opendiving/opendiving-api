"""the account's units preset leaves the table

Revision ID: 5a4decf4d211
Revises: 0773a20d01b1
Create Date: 2026-12-03 08:45:44.088712

`user.units` is dropped, a deploy after it left the mapper. First, any `unit_preferences` still
lacking a family takes it from the row's `units`, as `0773a20d01b1` did: the build before that
revision kept serving through its deploy and replaced the whole record on a save, a quick choice
as `{}` beside its `units`, after the revision had completed every record. A complete record is
left as stored.

`downgrade()` re-adds the column at `metric`, which `0773a20d01b1`'s downgrade reads as a metric
preset with the imperial families as its overrides, so each account reads as it does here.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5a4decf4d211"
down_revision: str | None = "0773a20d01b1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_FAMILIES = ("depth", "pressure", "volume", "weight", "temperature")


def upgrade() -> None:
    from_units = ", ".join(f"'{family}', units" for family in _FAMILIES)
    every_family = ", ".join(f"'{family}'" for family in _FAMILIES)
    op.execute(
        f"""
        UPDATE "user"
        SET unit_preferences = (jsonb_build_object({from_units}) || unit_preferences::jsonb)::json
        WHERE NOT unit_preferences::jsonb ?& ARRAY[{every_family}]
        """
    )
    op.drop_column("user", "units")


def downgrade() -> None:
    op.add_column("user", sa.Column("units", sa.String(length=16), server_default="metric", nullable=False))
