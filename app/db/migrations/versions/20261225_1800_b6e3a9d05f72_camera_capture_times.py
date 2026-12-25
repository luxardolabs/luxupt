"""cameras: the times of day each one is captured; fetch_settings: the site's location

Every existing camera stays captured all day.

SQLite commits each ALTER on its own, before the revision is recorded: a run that stopped in between
is run again, so each column is changed only where it still has to be.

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


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _added() -> dict[str, list[sa.Column[object]]]:
    return {
        "cameras": [
            sa.Column(
                "capture_times", sa.String(32), nullable=False, server_default="all_day"
            ),
            sa.Column("capture_start", sa.Time(), nullable=True),
            sa.Column("capture_end", sa.Time(), nullable=True),
            sa.Column(
                "minutes_before_sunrise",
                sa.Integer(),
                nullable=False,
                server_default="30",
            ),
            sa.Column(
                "minutes_after_sunset",
                sa.Integer(),
                nullable=False,
                server_default="30",
            ),
        ],
        "fetch_settings": [
            sa.Column("latitude", sa.Float(), nullable=True),
            sa.Column("longitude", sa.Float(), nullable=True),
        ],
    }


def upgrade() -> None:
    for table, columns in _added().items():
        stored = _columns(table)
        for column in columns:
            if column.name not in stored:
                op.add_column(table, column)


def downgrade() -> None:
    for table, columns in _added().items():
        stored = _columns(table)
        for column in reversed(columns):
            if column.name in stored:
                op.drop_column(table, column.name)
