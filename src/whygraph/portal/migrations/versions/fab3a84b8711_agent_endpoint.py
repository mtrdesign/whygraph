"""agent endpoint

Revision ID: fab3a84b8711
Revises: 6e1c4b9a2d57
Create Date: 2026-12-13 12:00:00

Plan 77: the project agent endpoint.

* ``projects.agent_endpoint`` and ``projects.agent_endpoint_files``: two
  ``Boolean NOT NULL`` switches, ``false`` for every existing row.
* ``agent_tokens``: a project admin's credential for the endpoint. ``uid``
  (a UUID4), ``org_id`` / ``project_id`` / ``created_by`` / ``revoked_by``
  (``ON DELETE SET NULL``), ``token_hash`` (SHA-256 hex, unique), ``name``,
  ``created_at``, ``last_used_at``, ``revoked_at`` and ``revoked_reason``
  (``ck_agent_tokens_revoked_reason``). A partial index on ``project_id
  WHERE revoked_at IS NULL`` (the live tokens of a project).

``downgrade()`` refuses while ``agent_tokens`` holds a row; otherwise it
drops the index, the table and both columns.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "fab3a84b8711"
down_revision: Union[str, Sequence[str], None] = "6e1c4b9a2d57"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_REVOKED_REASONS = (
    "revoked_reason IN ('revoked', 'project_deleted', 'org_deleted', 'idle')"
)


def upgrade() -> None:
    """Upgrade schema."""
    for column in ("agent_endpoint", "agent_endpoint_files"):
        op.add_column(
            "projects",
            sa.Column(column, sa.Boolean(), nullable=False, server_default=sa.false()),
        )
        op.alter_column("projects", column, server_default=None)

    op.create_table(
        "agent_tokens",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("uid", sa.Text(), nullable=False),
        sa.Column("org_id", sa.Integer(), nullable=True),
        sa.Column("project_id", sa.Integer(), nullable=True),
        sa.Column("token_hash", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("last_used_at", sa.Text(), nullable=True),
        sa.Column("revoked_at", sa.Text(), nullable=True),
        sa.Column("revoked_reason", sa.Text(), nullable=True),
        sa.Column("revoked_by", sa.Integer(), nullable=True),
        sa.CheckConstraint(_REVOKED_REASONS, name="ck_agent_tokens_revoked_reason"),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name="fk_agent_tokens_org",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name="fk_agent_tokens_project",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name="fk_agent_tokens_created_by",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["revoked_by"],
            ["users.id"],
            name="fk_agent_tokens_revoked_by",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_agent_tokens"),
        sa.UniqueConstraint("uid", name="uq_agent_tokens_uid"),
        sa.UniqueConstraint("token_hash", name="uq_agent_tokens_token_hash"),
    )
    op.create_index(
        "ix_agent_tokens_live_project_id",
        "agent_tokens",
        ["project_id"],
        unique=False,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )


def downgrade() -> None:
    """Downgrade schema (refused while agent tokens exist)."""
    count = op.get_bind().execute(sa.text("SELECT count(*) FROM agent_tokens")).scalar()
    if count:
        raise RuntimeError(
            f"cannot downgrade below the agent endpoint revision: the database "
            f"holds {count} agent tokens, which the previous schema cannot "
            f"represent"
        )
    op.drop_index("ix_agent_tokens_live_project_id", table_name="agent_tokens")
    op.drop_table("agent_tokens")
    op.drop_column("projects", "agent_endpoint_files")
    op.drop_column("projects", "agent_endpoint")
