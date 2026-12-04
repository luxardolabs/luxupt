"""cameras: drop total_captures and failed_captures, superseded by the captures table

Nothing ever wrote these counters (their only writer, increment_captures, had no caller), and every
page and metric counts captures from the captures table (CRUDCapture.get_stats). Removed by owner
ruling, 2026-12-04.

A plain DROP COLUMN (SQLite 3.35+), not a batch rebuild: neither column is indexed or constrained.

Revision ID: b7d24f0e9c61
Revises: e8a3c5f17b20
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7d24f0e9c61"
down_revision: str | None = "e8a3c5f17b20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_column("cameras", "failed_captures")
    op.drop_column("cameras", "total_captures")


def downgrade() -> None:
    op.add_column(
        "cameras",
        sa.Column("total_captures", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "cameras",
        sa.Column("failed_captures", sa.Integer(), nullable=False, server_default="0"),
    )
