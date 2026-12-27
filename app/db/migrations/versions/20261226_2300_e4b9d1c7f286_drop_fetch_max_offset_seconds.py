"""fetch_settings: drop max_offset_seconds, which no running build reads

Contract step (`luxarch --playbook alembic`, "Expand-contract"): c2e8f4a6b013's release stopped
mapping the column. Removed by owner ruling, 2026-12-26. A downgrade gives every row the default,
not the number it held, or its Min Offset where that is higher: 2026.12.8 and earlier refuse every
save of the settings while Min Offset is above Max Offset.

A plain DROP COLUMN (SQLite 3.35+), not a batch rebuild: the column is not indexed or constrained.

SQLite commits each ALTER on its own, before the revision is recorded: a run that stopped in between
is run again, so the column is changed only where it still has to be.

Revision ID: e4b9d1c7f286
Revises: c2e8f4a6b013
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e4b9d1c7f286"
down_revision: str | None = "c2e8f4a6b013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if "max_offset_seconds" in _columns("fetch_settings"):
        op.drop_column("fetch_settings", "max_offset_seconds")


def downgrade() -> None:
    if "max_offset_seconds" not in _columns("fetch_settings"):
        op.add_column(
            "fetch_settings",
            sa.Column(
                "max_offset_seconds",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("15"),
            ),
        )
    # outside the check: a run that stopped after the ALTER still owes it
    op.execute(
        "UPDATE fetch_settings SET max_offset_seconds = min_offset_seconds "
        "WHERE min_offset_seconds > max_offset_seconds"
    )
