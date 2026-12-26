"""fetch_settings: how many days a saved clip is kept

Null until an administrator saves it, and CLIP_RETENTION_DAYS applies until then.

Revision ID: e1b6d4f7a902
Revises: a4e7c2b91d35
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e1b6d4f7a902"
down_revision: str | None = "a4e7c2b91d35"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # A restored older backup has the column already, with the limit set at the time
    stored = {
        c["name"] for c in sa.inspect(op.get_bind()).get_columns("fetch_settings")
    }
    if "clip_retention_days" not in stored:
        op.add_column(
            "fetch_settings",
            sa.Column("clip_retention_days", sa.Integer(), nullable=True),
        )


def downgrade() -> None:
    op.drop_column("fetch_settings", "clip_retention_days")
