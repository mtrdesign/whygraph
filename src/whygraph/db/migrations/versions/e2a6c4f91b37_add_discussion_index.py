"""add the discussion_doc table and its keyword index

Revision ID: e2a6c4f91b37
Revises: b7e2a94c1d58
Create Date: 2026-12-25 12:00:00.000000

Plan 84 (section 5.1): ``discussion_doc`` holds one row for each text part of
a pull request or an issue, and ``discussion_fts`` is an external-content FTS5
index over it with three triggers (the DDL and the rules are in
:mod:`whygraph.db.discussion_index`). The upgrade fills both from the stored
``pull_request`` and ``issue`` rows, so an existing project is searchable
without a new crawl.

It reads those rows with raw SQL and named columns, never through a model
class: a later release adds columns to the models, and a database that
upgrades across both releases runs this migration before those columns exist.

The upgrade can run again after it was interrupted: it drops what an earlier,
unfinished run left behind.

Rule: a later migration that copies ``discussion_doc`` (``batch_alter_table``
with a recreate) must drop ``discussion_fts`` and its triggers first and call
``rebuild_discussion_docs`` after, because a copy assigns new rowids and fires
no trigger.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from whygraph.db.discussion_index import (
    drop_discussion_index,
    rebuild_discussion_docs,
)


# revision identifiers, used by Alembic.
revision: str = "e2a6c4f91b37"
down_revision: Union[str, Sequence[str], None] = "b7e2a94c1d58"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _drop_all() -> None:
    drop_discussion_index(op.get_bind())
    op.execute("DROP INDEX IF EXISTS ix_discussion_doc_item")
    op.execute("DROP TABLE IF EXISTS discussion_doc")


def upgrade() -> None:
    """Upgrade schema."""
    _drop_all()
    op.create_table(
        "discussion_doc",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("part", sa.Text(), nullable=False),
        sa.Column("idx", sa.Integer(), nullable=False),
        sa.Column("author", sa.Text(), nullable=True),
        sa.Column("created_at", sa.Text(), nullable=True),
        sa.Column("path", sa.Text(), nullable=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_discussion_doc_item", "discussion_doc", ["kind", "number"], unique=False
    )
    rebuild_discussion_docs(op.get_bind())


def downgrade() -> None:
    """Downgrade schema."""
    _drop_all()
