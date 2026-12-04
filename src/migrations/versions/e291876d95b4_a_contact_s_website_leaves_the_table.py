"""a contact's website leaves the table

Revision ID: e291876d95b4
Revises: 20252a2a2ce7
Create Date: 2026-12-04 12:37:12.137415

`contact.website` is dropped, a deploy after it left the mapper. First, a `website` that is not
the contact's first link's address goes to the front of its list: the build before `28d1ff486573`
kept serving through that revision's deploy and wrote the column alone, which the triggers leave
as written. An entry already holding the address moves to the front with its label; otherwise a
new entry with no label goes first, past the bound of 20 if it must, since a read never refuses a
stored list. A null column beside a non-empty list is left alone.

The triggers and `contact_website_mirror()` go before the column, since a trigger naming a
dropped column fails every contact write.

`downgrade()` re-adds the column holding each contact's first link's address, and the triggers
that keep it so.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e291876d95b4"
down_revision: str | None = "20252a2a2ce7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE contact SET links = (
            SELECT json_agg(folded.entry ORDER BY folded.front DESC, folded.position)
            FROM (
                SELECT json_build_object('url', contact.website, 'label', NULL) AS entry, true AS front, 0 AS position
                WHERE NOT EXISTS (
                    SELECT 1 FROM json_array_elements(contact.links) AS held(entry)
                    WHERE held.entry ->> 'url' = contact.website
                )
                UNION ALL
                SELECT listed.entry, (listed.entry ->> 'url') IS NOT DISTINCT FROM contact.website, listed.position
                FROM json_array_elements(contact.links) WITH ORDINALITY AS listed(entry, position)
            ) AS folded
        )
        WHERE website IS NOT NULL AND website IS DISTINCT FROM links -> 0 ->> 'url'
        """
    )
    op.execute("DROP TRIGGER contact_website_mirror_update ON contact")
    op.execute("DROP TRIGGER contact_website_mirror_insert ON contact")
    op.execute("DROP FUNCTION contact_website_mirror()")
    op.drop_column("contact", "website")


def downgrade() -> None:
    op.add_column("contact", sa.Column("website", sa.String(length=512), nullable=True))
    op.execute("UPDATE contact SET website = links -> 0 ->> 'url'")
    op.execute(
        """
        CREATE FUNCTION contact_website_mirror() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            NEW.website := NEW.links -> 0 ->> 'url';
            RETURN NEW;
        END
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER contact_website_mirror_insert BEFORE INSERT ON contact FOR EACH ROW "
        "WHEN (json_array_length(NEW.links) > 0) EXECUTE FUNCTION contact_website_mirror()"
    )
    op.execute(
        "CREATE TRIGGER contact_website_mirror_update BEFORE UPDATE OF links ON contact FOR EACH ROW "
        "EXECUTE FUNCTION contact_website_mirror()"
    )
