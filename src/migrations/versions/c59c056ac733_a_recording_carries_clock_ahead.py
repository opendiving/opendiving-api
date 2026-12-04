"""a recording carries clock_ahead, and a stored import review's recordings say it

Revision ID: c59c056ac733
Revises: 30b39cbf01cf
Create Date: 2026-12-04 20:00:00.000000

`dive_recording.clock_ahead` is how many seconds a computer's clock read ahead of its dive's time,
worked out from the depth lines whenever a dive's recordings change. Every row takes 0, which is
where each is drawn today, and keeps it until its dive's recordings next change.

A dive read's recordings gained a required `clock_ahead`, and an import's `review` stores dive reads
and is served as stored. This writes 0 into every recording of every review stored at shape 3 - the
value each recording it names held at the pass that made the review - and records shape 4.

`downgrade()` drops the column and leaves the reviews: one carrying one more member is still what
the earlier build serves.
"""

from collections.abc import Iterator, Sequence
from typing import Any

import sqlalchemy as sa
from alembic import context, op

# revision identifiers, used by Alembic.
revision: str = "c59c056ac733"
down_revision: str | None = "30b39cbf01cf"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _recordings(review: dict[str, Any]) -> Iterator[dict[str, Any]]:
    for row in review.get("dives") or []:
        dive = row.get("dive") if isinstance(row, dict) else None
        if isinstance(dive, dict):
            yield from (one for one in dive.get("recordings") or [] if isinstance(one, dict))


def stamped(review: dict[str, Any]) -> dict[str, Any]:
    """`review` with each recording's `clock_ahead` set to 0. In place."""
    for recording in _recordings(review):
        recording["clock_ahead"] = 0
    return review


def upgrade() -> None:
    op.add_column("dive_recording", sa.Column("clock_ahead", sa.Integer(), server_default="0", nullable=False))
    if context.is_offline_mode():
        return
    connection = op.get_bind()
    rows = connection.execute(
        sa.text("SELECT id, review FROM logbook_import WHERE review_shape = 3 ORDER BY id").columns(
            id=sa.Integer, review=sa.JSON
        )
    ).all()
    update = sa.text("UPDATE logbook_import SET review = :review, review_shape = 4 WHERE id = :id").bindparams(
        sa.bindparam("review", type_=sa.JSON)
    )
    for row in rows:
        connection.execute(update, {"id": row.id, "review": stamped(row.review)})


def downgrade() -> None:
    op.drop_column("dive_recording", "clock_ahead")
