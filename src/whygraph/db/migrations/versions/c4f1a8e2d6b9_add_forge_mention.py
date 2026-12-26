"""add the forge_mention table

Revision ID: c4f1a8e2d6b9
Revises: a7d3f1c9b5e2
Create Date: 2026-12-25 19:00:00.000000

Plan 85 (section 5.2): ``forge_mention`` holds one row for each pull request
or issue number that the text of a pull request, an issue or a commit names.
The upgrade fills it from the stored rows, so an existing project needs no new
crawl or scan.

It reads those rows with raw SQL and named columns
(:mod:`whygraph.db.forge_links`), never through a model class: a later release
adds columns to the models, and a database that upgrades across both releases
runs this migration before those columns exist.

The upgrade can run again after it was interrupted: it drops what an earlier,
unfinished run left behind.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from whygraph.db.forge_links import rebuild_mentions


# revision identifiers, used by Alembic.
revision: str = "c4f1a8e2d6b9"
down_revision: Union[str, Sequence[str], None] = "a7d3f1c9b5e2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _drop_all() -> None:
    op.execute("DROP INDEX IF EXISTS ix_forge_mention_dst")
    op.execute("DROP TABLE IF EXISTS forge_mention")


def upgrade() -> None:
    """Upgrade schema."""
    _drop_all()
    op.create_table(
        "forge_mention",
        sa.Column("src_kind", sa.Text(), nullable=False),
        sa.Column("src_ref", sa.Text(), nullable=False),
        sa.Column("dst_number", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("src_kind", "src_ref", "dst_number"),
    )
    op.create_index(
        "ix_forge_mention_dst", "forge_mention", ["dst_number"], unique=False
    )
    rebuild_mentions(op.get_bind())


def downgrade() -> None:
    """Downgrade schema."""
    _drop_all()
