"""a dive records when it was kept separate

Revision ID: 20252a2a2ce7
Revises: 5a4decf4d211
Create Date: 2026-12-03 12:00:00.000000

`dive.kept_separate_at`, nullable with no default and no index: every existing dive reads as one
nobody has kept separate, which is what each of them is, and nothing selects on the column.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20252a2a2ce7"
down_revision: str | None = "5a4decf4d211"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("dive", sa.Column("kept_separate_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("dive", "kept_separate_at")
