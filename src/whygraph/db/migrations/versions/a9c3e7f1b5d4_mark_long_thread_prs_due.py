"""make the pull requests with more than 20 review threads due again

Revision ID: a9c3e7f1b5d4
Revises: f6b2d9e4a1c8
Create Date: 2026-12-25 22:00:00.000000

Plan 85 (section 5.8): the thread pass now reads up to 100 threads of a pull
request, not 20. A longer one that counts as synced holds only the first 20, so
it is marked due; the next crawls read it again, under the rate-limit floor.
Its stored threads stay until then. Running this twice changes nothing more.
"""

from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "a9c3e7f1b5d4"
down_revision: Union[str, Sequence[str], None] = "f6b2d9e4a1c8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.execute(
        "UPDATE pull_request SET review_threads_synced = 0 "
        "WHERE review_threads_total > 20"
    )


def downgrade() -> None:
    """Downgrade schema: nothing to undo, a due pull request is read again."""
