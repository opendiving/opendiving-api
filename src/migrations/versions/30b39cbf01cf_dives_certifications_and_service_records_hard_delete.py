"""dives, certifications and gear service records hard-delete

Revision ID: 30b39cbf01cf
Revises: e291876d95b4
Create Date: 2026-12-04 18:00:00.000000

Deleting one of these records removes its row, so the rows a delete flagged are removed and the
flag leaves the three tables.

First, each flagged dive whose `merged_into_id` leads, through flagged dives of the same account
only, to a dive that is not flagged writes its uuid to `dive_merged_uuid` against that dive: a merge
is not a deletion, and its uuid goes on naming the dive it joined. A chain that ends on a flagged
dive with no pointer writes nothing. Then every flagged row of the three tables is deleted, the
cascades taking what hangs off each; a stored object that only a dive or certification deleted from
the admin panel still named is left to `src/scripts/sweep_orphaned_files.py`, since a revision has
no blob store. The folded-dive backfill read the flagged dives deleted here and goes with them, so an
instance repairs its old merges with it before upgrading past the last release that carries it.

Then `is_deleted`, `deleted_at` and `merged_into_id` go. The five indexes partial on the flag come
back plain under their names, and the four plain indexes that would then only repeat one of those
compound indexes' leading column go.

`downgrade()` puts back the columns, the pointer, the predicates and the plain indexes, and brings
back no row: a deleted record is gone, and the merged uuids are dropped with their table.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "30b39cbf01cf"
down_revision: str | None = "e291876d95b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("dive", "certification", "gear_service_record")

# Each index partial on the flag: its table, and its columns as `CREATE INDEX` spells them.
_PARTIAL = {
    "ix_dive_user_id_start_time": ("dive", "(user_id, start_time DESC)"),
    "ix_dive_user_id_stats": ("dive", "(user_id) INCLUDE (max_depth, submerged_time)"),
    "ix_certification_user_id_certified_on": ("certification", "(user_id, certified_on DESC NULLS LAST)"),
    "ix_gear_service_record_gear_item_id_serviced_on": ("gear_service_record", "(gear_item_id, serviced_on DESC)"),
    "ix_gear_service_record_schedule_id_serviced_on": (
        "gear_service_record",
        "(gear_service_schedule_id, serviced_on DESC)",
    ),
}

# The plain indexes that only repeat a leading column of one of those, once it is plain.
_REPEATED = {
    "ix_dive_user_id": ("dive", "user_id"),
    "ix_certification_user_id": ("certification", "user_id"),
    "ix_gear_service_record_gear_item_id": ("gear_service_record", "gear_item_id"),
    "ix_gear_service_record_schedule_id": ("gear_service_record", "gear_service_schedule_id"),
}

# Further than any diver merges one dive into the next; it only bounds the walk.
_MERGE_DEPTH = 64


def upgrade() -> None:
    op.create_table(
        "dive_merged_uuid",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("uuid", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("dive_id", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["dive_id"], ["dive.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_dive_merged_uuid_dive_id"), "dive_merged_uuid", ["dive_id"], unique=False)
    op.create_index(op.f("ix_dive_merged_uuid_uuid"), "dive_merged_uuid", ["uuid"], unique=True)

    op.execute(
        f"""
        WITH RECURSIVE chain (origin_uuid, user_id, next_id, depth) AS (
            SELECT uuid, user_id, merged_into_id, 0
            FROM dive
            WHERE is_deleted AND merged_into_id IS NOT NULL
            UNION ALL
            SELECT chain.origin_uuid, chain.user_id, next.merged_into_id, chain.depth + 1
            FROM chain
            JOIN dive AS next ON next.id = chain.next_id AND next.user_id = chain.user_id
            WHERE next.is_deleted AND next.merged_into_id IS NOT NULL AND chain.depth < {_MERGE_DEPTH}
        )
        INSERT INTO dive_merged_uuid (uuid, dive_id)
        SELECT chain.origin_uuid, target.id
        FROM chain
        JOIN dive AS target ON target.id = chain.next_id AND target.user_id = chain.user_id
        WHERE NOT target.is_deleted
        """
    )

    for table in _TABLES:
        op.execute(f"DELETE FROM {table} WHERE is_deleted")

    for name, (table, _) in _PARTIAL.items():
        op.drop_index(name, table_name=table)
    for name, (table, _) in _REPEATED.items():
        op.drop_index(name, table_name=table)
    op.drop_index("ix_dive_merged_into_id", table_name="dive")
    op.drop_constraint("dive_merged_into_id_fkey", "dive", type_="foreignkey")
    op.drop_column("dive", "merged_into_id")
    for table in _TABLES:
        op.drop_column(table, "is_deleted")
        op.drop_column(table, "deleted_at")
    for name, (table, columns) in _PARTIAL.items():
        op.execute(f"CREATE INDEX {name} ON {table} {columns}")


def downgrade() -> None:
    for table in _TABLES:
        op.add_column(table, sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
        op.add_column(table, sa.Column("is_deleted", sa.Boolean(), server_default=sa.false(), nullable=False))
        op.alter_column(table, "is_deleted", server_default=None)
    op.add_column("dive", sa.Column("merged_into_id", sa.Integer(), nullable=True))
    op.create_foreign_key("dive_merged_into_id_fkey", "dive", "dive", ["merged_into_id"], ["id"], ondelete="SET NULL")
    op.create_index("ix_dive_merged_into_id", "dive", ["merged_into_id"], unique=False)
    for name, (table, columns) in _PARTIAL.items():
        op.drop_index(name, table_name=table)
        op.execute(f"CREATE INDEX {name} ON {table} {columns} WHERE is_deleted IS false")
    for name, (table, column) in _REPEATED.items():
        op.create_index(name, table, [column], unique=False)

    op.drop_index(op.f("ix_dive_merged_uuid_uuid"), table_name="dive_merged_uuid")
    op.drop_index(op.f("ix_dive_merged_uuid_dive_id"), table_name="dive_merged_uuid")
    op.drop_table("dive_merged_uuid")
