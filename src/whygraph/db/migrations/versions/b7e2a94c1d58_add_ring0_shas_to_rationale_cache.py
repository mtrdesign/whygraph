"""add ring0_shas to rationale_cache

Revision ID: b7e2a94c1d58
Revises: d8b4f17a2c63
Create Date: 2026-12-14 09:00:00.000000

Plan 81 (section 4.4): ``rationale_cache`` gains ``ring0_shas``, the
space-joined sorted SHAs of the card's line-level (Ring 0) commits, the list
that ``evidence_fingerprint`` hashes. ``NOT NULL DEFAULT ''``, like
``context_shas``.

A plain ``add_column``: SQLite adds the column in place. Nothing is populated
here: every existing row keeps ``''`` and is served exactly as before.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "b7e2a94c1d58"
down_revision: Union[str, Sequence[str], None] = "d8b4f17a2c63"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema (a plain ``add_column``)."""
    op.add_column(
        "rationale_cache",
        sa.Column(
            "ring0_shas",
            sa.Text(),
            nullable=False,
            server_default=sa.text("''"),
        ),
    )


def downgrade() -> None:
    """Downgrade schema (drop the column)."""
    op.drop_column("rationale_cache", "ring0_shas")
