"""add commit embeddings

Revision ID: d8b4f17a2c63
Revises: a7d3c91e5b24
Create Date: 2026-12-12 18:00:00.000000

Adds ``commit_embedding``: one vector for each commit and vector space, for
the semantic search mode (plan 75, section 5.6). The primary key is
``(sha, model)``, where ``model`` holds the space key, so the rows of an old
space stay until a sync of the new space ends. There is no data migration
and no CHECK constraint; values are validated in code.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "d8b4f17a2c63"
down_revision: Union[str, Sequence[str], None] = "a7d3c91e5b24"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "commit_embedding",
        sa.Column("sha", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("dims", sa.Integer(), nullable=False),
        sa.Column("text_hash", sa.Text(), nullable=False),
        sa.Column("vector", sa.LargeBinary(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("embedded_at", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(["sha"], ["commit.sha"]),
        sa.PrimaryKeyConstraint("sha", "model"),
    )
    op.create_index(
        op.f("ix_commit_embedding_model"), "commit_embedding", ["model"], unique=False
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f("ix_commit_embedding_model"), table_name="commit_embedding")
    op.drop_table("commit_embedding")
