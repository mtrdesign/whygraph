"""add the commit_fts keyword index

Revision ID: a7d3c91e5b24
Revises: c5f2a8e4d716
Create Date: 2026-12-12 12:00:00.000000

Creates ``commit_fts``, an external-content FTS5 index over
``commit.subject``, ``commit.body`` and ``commit.llm_description``, with three
triggers that keep it in step, and fills it (plan 75, section 5.1; the DDL is
in :mod:`whygraph.db.search_index`).

Rule: a later migration that copies ``commit`` (``batch_alter_table`` with a
recreate) must drop ``commit_fts`` and its triggers first, then recreate them
and rebuild, because a copy assigns new rowids and fires no trigger.

The upgrade can run again after it was interrupted: it drops a ``commit_fts``
and triggers that an earlier, unfinished run left behind.
"""

from typing import Sequence, Union

from alembic import op

from whygraph.db.search_index import create_commit_fts, drop_commit_fts


# revision identifiers, used by Alembic.
revision: str = "a7d3c91e5b24"
down_revision: Union[str, Sequence[str], None] = "c5f2a8e4d716"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    create_commit_fts(op)


def downgrade() -> None:
    """Downgrade schema."""
    drop_commit_fts(op)
