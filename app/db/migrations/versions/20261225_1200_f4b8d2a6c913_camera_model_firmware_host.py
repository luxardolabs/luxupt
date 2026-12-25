"""cameras: the model, firmware and address UniFi Protect gives a signed-in account

Null until Protect has been asked with a username and password.

SQLite commits each ALTER on its own, before the revision is recorded: a run that stopped in between
is run again, so each column is changed only where it still has to be.

Revision ID: f4b8d2a6c913
Revises: c9e2f7a4b6d1
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f4b8d2a6c913"
down_revision: str | None = "c9e2f7a4b6d1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _added() -> dict[str, list[sa.Column[str]]]:
    return {
        "cameras": [
            sa.Column("market_name", sa.String(64), nullable=True),
            sa.Column("firmware_version", sa.String(64), nullable=True),
            sa.Column("host", sa.String(255), nullable=True),
        ]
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
