"""usage embed task

Revision ID: 6e1c4b9a2d57
Revises: 5d9e2a7c3f18
Create Date: 2026-12-12 12:00:00

The search embeddings (plan 75) are metered like every provider call: a
``usage_events`` row with ``task = 'embed'``. The task CHECK widens from
``('analyze', 'rationale', 'chat')`` to ``('analyze', 'rationale', 'chat',
'embed')``. No other table carries a task name.

``downgrade()`` refuses while an ``embed`` row exists: the previous
constraint cannot represent it.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "6e1c4b9a2d57"
down_revision: Union[str, Sequence[str], None] = "5d9e2a7c3f18"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_OLD_TASK = "task IN ('analyze', 'rationale', 'chat')"
_NEW_TASK = "task IN ('analyze', 'rationale', 'chat', 'embed')"


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_constraint("ck_usage_events_task", "usage_events", type_="check")
    op.create_check_constraint("ck_usage_events_task", "usage_events", _NEW_TASK)


def downgrade() -> None:
    """Downgrade schema (refused while embed usage rows exist)."""
    count = (
        op.get_bind()
        .execute(sa.text("SELECT count(*) FROM usage_events WHERE task = 'embed'"))
        .scalar()
    )
    if count:
        raise RuntimeError(
            f"cannot downgrade below the usage embed task revision: the "
            f"database holds {count} embed usage rows, which the previous "
            f"schema cannot represent"
        )
    op.drop_constraint("ck_usage_events_task", "usage_events", type_="check")
    op.create_check_constraint("ck_usage_events_task", "usage_events", _OLD_TASK)
