"""add the pr_commit table

Revision ID: a7d3f1c9b5e2
Revises: e2a6c4f91b37
Create Date: 2026-12-25 18:00:00.000000

Plan 85 (section 5.1): ``pr_commit`` holds one row for each commit SHA of a
pull request and its role (``commit``, ``merge`` or ``head``). The upgrade
fills it from the stored ``pull_request`` rows, so an existing project needs
no new crawl.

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

from whygraph.db.forge_links import rebuild_pr_commits


# revision identifiers, used by Alembic.
revision: str = "a7d3f1c9b5e2"
down_revision: Union[str, Sequence[str], None] = "e2a6c4f91b37"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _drop_all() -> None:
    op.execute("DROP INDEX IF EXISTS ix_pr_commit_sha")
    op.execute("DROP TABLE IF EXISTS pr_commit")


def upgrade() -> None:
    """Upgrade schema."""
    _drop_all()
    op.create_table(
        "pr_commit",
        sa.Column("pr_number", sa.Integer(), nullable=False),
        sa.Column("sha", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("pr_number", "sha", "role"),
    )
    op.create_index("ix_pr_commit_sha", "pr_commit", ["sha"], unique=False)
    rebuild_pr_commits(op.get_bind())


def downgrade() -> None:
    """Downgrade schema."""
    _drop_all()
