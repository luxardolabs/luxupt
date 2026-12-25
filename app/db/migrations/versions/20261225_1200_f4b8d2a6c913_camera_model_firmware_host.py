"""cameras: the model, firmware and address UniFi Protect gives a signed-in account

Null until Protect has been asked with a username and password.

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


def upgrade() -> None:
    op.add_column("cameras", sa.Column("market_name", sa.String(64), nullable=True))
    op.add_column(
        "cameras", sa.Column("firmware_version", sa.String(64), nullable=True)
    )
    op.add_column("cameras", sa.Column("host", sa.String(255), nullable=True))


def downgrade() -> None:
    op.drop_column("cameras", "host")
    op.drop_column("cameras", "firmware_version")
    op.drop_column("cameras", "market_name")
