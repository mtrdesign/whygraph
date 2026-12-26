"""add the forge fields of version 4 and the release table

Revision ID: f6b2d9e4a1c8
Revises: c4f1a8e2d6b9
Create Date: 2026-12-25 21:00:00.000000

Plan 85 (sections 5.4, 5.5): ``pull_request`` gets ``mergeable`` and
``ci_state``, ``issue`` gets ``author_trusted``, ``forge_crawl_state`` gets
``refused`` (the optional fields GitHub refused to the token), and
``release`` holds the published GitHub releases. The crawl fills them:
``FORGE_FIELDS_VERSION`` 4 makes it read every pull request and issue once.

The upgrade can run again after it was interrupted: SQLite commits each
statement on its own, so it adds only the columns that are missing.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "f6b2d9e4a1c8"
down_revision: Union[str, Sequence[str], None] = "c4f1a8e2d6b9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COLUMNS = (
    ("pull_request", "mergeable", sa.Text),
    ("pull_request", "ci_state", sa.Text),
    ("issue", "author_trusted", sa.Integer),
    ("forge_crawl_state", "refused", sa.Text),
)


def upgrade() -> None:
    """Upgrade schema."""
    inspector = sa.inspect(op.get_bind())
    for table, name, kind in _COLUMNS:
        if name not in {c["name"] for c in inspector.get_columns(table)}:
            op.add_column(table, sa.Column(name, kind(), nullable=True))
    op.execute("DROP TABLE IF EXISTS release")
    op.create_table(
        "release",
        sa.Column("tag_name", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=True),
        sa.Column("body", sa.Text(), nullable=True),
        sa.Column("published_at", sa.Text(), nullable=True),
        sa.Column("prerelease", sa.Integer(), nullable=False),
        sa.Column("author", sa.Text(), nullable=True),
        sa.Column("html_url", sa.Text(), nullable=False),
        sa.Column("fetched_at", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("tag_name"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("release")
    for table, name, _ in reversed(_COLUMNS):
        op.drop_column(table, name)
