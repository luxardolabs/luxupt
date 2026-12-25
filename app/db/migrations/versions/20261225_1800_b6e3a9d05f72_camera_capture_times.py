"""cameras: the times of day each one is captured; fetch_settings: the site's location

Every existing camera stays captured all day.

Revision ID: b6e3a9d05f72
Revises: f4b8d2a6c913
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b6e3a9d05f72"
down_revision: str | None = "f4b8d2a6c913"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "cameras",
        sa.Column(
            "capture_times", sa.String(32), nullable=False, server_default="all_day"
        ),
    )
    op.add_column("cameras", sa.Column("capture_start", sa.Time(), nullable=True))
    op.add_column("cameras", sa.Column("capture_end", sa.Time(), nullable=True))
    op.add_column(
        "cameras",
        sa.Column(
            "minutes_before_sunrise", sa.Integer(), nullable=False, server_default="30"
        ),
    )
    op.add_column(
        "cameras",
        sa.Column(
            "minutes_after_sunset", sa.Integer(), nullable=False, server_default="30"
        ),
    )
    op.add_column("fetch_settings", sa.Column("latitude", sa.Float(), nullable=True))
    op.add_column("fetch_settings", sa.Column("longitude", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("fetch_settings", "longitude")
    op.drop_column("fetch_settings", "latitude")
    op.drop_column("cameras", "minutes_after_sunset")
    op.drop_column("cameras", "minutes_before_sunrise")
    op.drop_column("cameras", "capture_end")
    op.drop_column("cameras", "capture_start")
    op.drop_column("cameras", "capture_times")
