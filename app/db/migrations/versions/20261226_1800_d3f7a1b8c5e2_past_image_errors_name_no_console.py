"""take Protect's own words out of the past image errors already stored

A failed fetch of a past image stored the connection's error, or the first part of Protect's
answer. Either can name the console, and every signed-in user reads the text on the Cameras page.
New failures store words of the app's own. This puts the same words in the rows already stored:
their first word, the kind of error, cannot be told from the rest with certainty, so it goes too.

The downgrade changes nothing: the removed text cannot be restored and no release needs it.

Revision ID: d3f7a1b8c5e2
Revises: e5c9b2d7a814
"""

from collections.abc import Sequence

from alembic import op

revision: str = "d3f7a1b8c5e2"
down_revision: str | None = "e5c9b2d7a814"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "UPDATE captures SET error_message = CASE "
        "WHEN error_message LIKE '%Recording not found%' THEN 'Recording not found' "
        "ELSE 'Protect did not give the image' END "
        "WHERE capture_method = 'protect_historical' AND error_message IS NOT NULL"
    )


def downgrade() -> None:
    pass
