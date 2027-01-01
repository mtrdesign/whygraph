"""add chat_draft and chat_preference

Revision ID: b4d8f2a6c1e9
Revises: a9c3e7f1b5d4
Create Date: 2026-12-31 12:00:00.000000

Plan 87 (section 5.1): two private tables of Chat. ``chat_draft`` holds what
Chat suggested and its owner has not necessarily saved; ``chat_preference``
holds a user's saved preferences. ``note_id`` and ``preference_id`` are plain
integers with no foreign key, because the target may be deleted. There is no
data migration.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "b4d8f2a6c1e9"
down_revision: Union[str, Sequence[str], None] = "a9c3e7f1b5d4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "chat_draft",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("uid", sa.Text(), nullable=False),
        sa.Column("session_id", sa.Integer(), nullable=False),
        sa.Column("owner_uid", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("payload", sa.Text(), server_default=sa.text("'{}'"), nullable=False),
        sa.Column(
            "status", sa.Text(), server_default=sa.text("'open'"), nullable=False
        ),
        sa.Column("note_id", sa.Integer(), nullable=True),
        sa.Column("preference_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.CheckConstraint("kind IN ('note', 'preference')", name="ck_chat_draft_kind"),
        sa.CheckConstraint(
            "status IN ('open', 'saved', 'dismissed')", name="ck_chat_draft_status"
        ),
        sa.ForeignKeyConstraint(["session_id"], ["chat_session.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("uid", name="uq_chat_draft_uid"),
    )
    op.create_index("ix_chat_draft_session_id", "chat_draft", ["session_id"])
    op.create_index("ix_chat_draft_owner_uid", "chat_draft", ["owner_uid"])
    op.create_table(
        "chat_preference",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("owner_uid", sa.Text(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("1"), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("owner_uid", "body", name="uq_chat_preference_owner_body"),
    )
    op.create_index("ix_chat_preference_owner_uid", "chat_preference", ["owner_uid"])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_chat_preference_owner_uid", table_name="chat_preference")
    op.drop_table("chat_preference")
    op.drop_index("ix_chat_draft_owner_uid", table_name="chat_draft")
    op.drop_index("ix_chat_draft_session_id", table_name="chat_draft")
    op.drop_table("chat_draft")
