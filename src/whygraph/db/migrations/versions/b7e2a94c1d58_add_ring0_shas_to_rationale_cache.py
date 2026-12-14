"""add ring0_shas and built_head to rationale_cache

Revision ID: b7e2a94c1d58
Revises: d8b4f17a2c63
Create Date: 2026-12-14 09:00:00.000000

Plan 81 (section 4.4): ``rationale_cache`` gains ``ring0_shas``, the
space-joined sorted SHAs of the card's line-level (Ring 0) commits, the list
that ``evidence_fingerprint`` hashes, and ``built_head``, the ``HEAD``
commit the card's evidence was taken at (section 4.5, condition 6 of the
subset rule). Both ``NOT NULL DEFAULT ''``, like ``context_shas``.

Two plain ``add_column`` calls: SQLite adds the columns in place. Nothing is
populated here: every existing row keeps ``''`` and is served exactly as
before.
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
    """Upgrade schema (two plain ``add_column`` calls)."""
    for name in ("ring0_shas", "built_head"):
        op.add_column(
            "rationale_cache",
            sa.Column(
                name,
                sa.Text(),
                nullable=False,
                server_default=sa.text("''"),
            ),
        )


def downgrade() -> None:
    """Downgrade schema (drop both columns)."""
    op.drop_column("rationale_cache", "built_head")
    op.drop_column("rationale_cache", "ring0_shas")
