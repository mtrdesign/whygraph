"""add note suggestions

Revision ID: c5f2a8e4d716
Revises: 9a4c6e1f3b57
Create Date: 2026-12-12 17:00:00.000000

Adds ``note_suggest_run`` (one row per run of Suggest notes), and
``note_suggestion`` (the quote and the source fingerprints of a suggested
note). ``pull_request`` gets ``author_trusted``: 1 when the description's
writer is trusted, 0 when not, ``NULL`` on rows stored before forge fields
version 3. There is no data migration and no CHECK constraint; values are
validated in code.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "c5f2a8e4d716"
down_revision: Union[str, Sequence[str], None] = "9a4c6e1f3b57"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "note_suggest_run",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("requested_by", sa.Text(), nullable=False),
        sa.Column("started_at", sa.Text(), nullable=False),
        sa.Column("finished_at", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("input_bytes", sa.Integer(), nullable=True),
        sa.Column("prompt_version", sa.Integer(), nullable=True),
        sa.Column("read_sources", sa.Text(), nullable=True),
        sa.Column("instructions_cut", sa.Integer(), server_default="0", nullable=False),
        sa.Column("sources", sa.Text(), nullable=True),
        sa.Column("provider", sa.Text(), nullable=True),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("tokens_in", sa.Integer(), nullable=True),
        sa.Column("tokens_out", sa.Integer(), nullable=True),
        sa.Column("proposed", sa.Integer(), server_default="0", nullable=False),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "note_suggestion",
        sa.Column("note_id", sa.Integer(), nullable=False),
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.Column("quote", sa.Text(), nullable=False),
        sa.Column("ref", sa.Text(), nullable=True),
        sa.Column("path", sa.Text(), nullable=True),
        sa.Column("score", sa.Float(), nullable=False),
        sa.Column("fingerprints", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("note_id"),
    )
    op.create_index(
        op.f("ix_note_suggestion_run_id"), "note_suggestion", ["run_id"], unique=False
    )
    op.add_column(
        "pull_request", sa.Column("author_trusted", sa.Integer(), nullable=True)
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("pull_request", "author_trusted")
    op.drop_index(op.f("ix_note_suggestion_run_id"), table_name="note_suggestion")
    op.drop_table("note_suggestion")
    op.drop_table("note_suggest_run")
