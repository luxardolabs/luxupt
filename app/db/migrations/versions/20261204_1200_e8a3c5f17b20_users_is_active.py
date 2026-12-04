"""users.is_active: whether an account may sign in

``luxarch --doc FLEET-ADMIN-BOOTSTRAP-STANDARD``. The fleet's sign-in (the admin-bootstrap core's
``sign_in``) issues a session only to a user whose ``is_active`` is true, read on the row it locks.
Every existing account was able to sign in, so every existing row is active.

A plain ADD COLUMN, not a batch rebuild: rebuilding ``users`` on SQLite would drop the
expression index ``ix_users_login_identity`` (unique on the trimmed login), which reflection
cannot carry across.

Revision ID: e8a3c5f17b20
Revises: d2f6a8c41e57
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e8a3c5f17b20"
down_revision: str | None = "d2f6a8c41e57"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
    )


def downgrade() -> None:
    op.drop_column("users", "is_active")
