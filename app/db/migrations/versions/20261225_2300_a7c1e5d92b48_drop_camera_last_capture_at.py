"""cameras: drop last_capture_at, which nothing writes or reads

A camera's latest capture comes from the captures table (CRUDCapture.get_latest_per_camera). Removed
by owner ruling, 2026-12-25.

A plain DROP COLUMN (SQLite 3.35+), not a batch rebuild: the column is not indexed or constrained.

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


def upgrade() -> None:
    op.drop_column("cameras", "last_capture_at")


def downgrade() -> None:
    op.add_column(
        "cameras",
        sa.Column("last_capture_at", sa.DateTime(timezone=True), nullable=True),
    )
