"""scheduler_settings: settled_until, the last nightly run that is dealt with

A run due after it is made up. Existing installs start from their last run; one that has never run
starts when the scheduler first reads the row.

Revision ID: a4e7c2b91d35
Revises: d8f3a1c67e24
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a4e7c2b91d35"
down_revision: str | None = "d8f3a1c67e24"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "scheduler_settings",
        sa.Column("settled_until", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute("UPDATE scheduler_settings SET settled_until = last_run_at")


def downgrade() -> None:
    op.drop_column("scheduler_settings", "settled_until")
