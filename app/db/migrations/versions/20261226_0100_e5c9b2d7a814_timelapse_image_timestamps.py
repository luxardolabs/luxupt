"""timelapses: which images a video was made from, so that a new one replaces it only with all of them

NULL for the videos made before this revision: it is not known of them.

SQLite commits the ALTER on its own, before the revision is recorded: a run that stopped in between
is run again, so the column is changed only where it still has to be.

Revision ID: e5c9b2d7a814
Revises: a7c1e5d92b48
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e5c9b2d7a814"
down_revision: str | None = "a7c1e5d92b48"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _has_column() -> bool:
    columns = sa.inspect(op.get_bind()).get_columns("timelapses")
    return "image_timestamps" in {c["name"] for c in columns}


def upgrade() -> None:
    if not _has_column():
        op.add_column(
            "timelapses", sa.Column("image_timestamps", sa.LargeBinary(), nullable=True)
        )


def downgrade() -> None:
    if _has_column():
        op.drop_column("timelapses", "image_timestamps")
