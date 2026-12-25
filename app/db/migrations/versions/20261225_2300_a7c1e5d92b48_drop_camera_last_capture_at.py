"""cameras: drop last_capture_at, which nothing writes or reads

A camera's latest capture comes from the captures table (CRUDCapture.get_latest_per_camera). Removed
by owner ruling, 2026-12-25.

A plain DROP COLUMN (SQLite 3.35+), not a batch rebuild: the column is not indexed or constrained.

SQLite commits each ALTER on its own, before the revision is recorded: a run that stopped in between
is run again, so each column is changed only where it still has to be.

Revision ID: a7c1e5d92b48
Revises: b6e3a9d05f72
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a7c1e5d92b48"
down_revision: str | None = "b6e3a9d05f72"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if "last_capture_at" in _columns("cameras"):
        op.drop_column("cameras", "last_capture_at")


def downgrade() -> None:
    if "last_capture_at" not in _columns("cameras"):
        op.add_column(
            "cameras",
            sa.Column("last_capture_at", sa.DateTime(timezone=True), nullable=True),
        )
