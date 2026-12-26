"""fetch_settings: a default for max_offset_seconds, which the app stops mapping

Expand step (`luxarch --playbook alembic`, "Expand-contract"). Nothing spaces the cameras by this
column, and no model maps it from this release on. The build that is running while a deploy migrates
still reads it, so it stays one release more, and a later migration drops it. Until then the
database fills it in for a row the app inserts without it.

SQLite changes a column's default by rebuilding the table. The write that matches no row opens the
transaction the whole rebuild runs in: another connection reads the table as it was or as it is, and
a run that stops in between leaves it as it was.

Revision ID: c2e8f4a6b013
Revises: d3f7a1b8c5e2
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c2e8f4a6b013"
down_revision: str | None = "d3f7a1b8c5e2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _set_default(value: sa.TextClause | None) -> None:
    # the driver opens its transaction at the first write, never at a CREATE TABLE
    op.execute("DELETE FROM fetch_settings WHERE 0")
    with op.batch_alter_table("fetch_settings") as batch_op:
        batch_op.alter_column(
            "max_offset_seconds",
            existing_type=sa.Integer(),
            existing_nullable=False,
            server_default=value,
        )


def upgrade() -> None:
    _set_default(sa.text("15"))


def downgrade() -> None:
    _set_default(None)
