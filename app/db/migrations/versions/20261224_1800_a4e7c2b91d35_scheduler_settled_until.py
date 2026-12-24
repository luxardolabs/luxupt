"""scheduler_settings: what the nightly run needs to know to make up missed nights

A run due after `settled_until` is made up. `reported_until` is the latest missed run written to the
activity log, and `turned_off_at` when the scheduler was last turned off. Existing installs start from their last run; one that has never run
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


_COLUMNS = ("settled_until", "reported_until", "turned_off_at")


def upgrade() -> None:
    for name in _COLUMNS:
        op.add_column(
            "scheduler_settings",
            sa.Column(name, sa.DateTime(timezone=True), nullable=True),
        )
    op.execute("UPDATE scheduler_settings SET settled_until = last_run_at")


def downgrade() -> None:
    for name in reversed(_COLUMNS):
        op.drop_column("scheduler_settings", name)
