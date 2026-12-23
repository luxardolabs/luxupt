"""users.devices_valid_after: the cut-off before which no device cookie of a user counts

``luxarch --playbook admin-bootstrap``, "The device cut-off column". Nullable with no default: no
value means no device cookie was revoked, so existing rows need no backfill.

A plain ADD COLUMN, not a batch rebuild: rebuilding ``users`` on SQLite would drop the expression
index ``ix_users_login_identity``, which reflection cannot carry across.

Revision ID: 3f6b9c2e8a17
Revises: b7d24f0e9c61
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "3f6b9c2e8a17"
down_revision: str | None = "b7d24f0e9c61"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("devices_valid_after", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("users", "devices_valid_after")
