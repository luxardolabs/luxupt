"""captures: totals kept by triggers, and only the indexes a query uses

Pages counted `captures` with whole-table scans, which take many seconds on a large database on
slow disks. `capture_totals` holds the counts per camera, day, interval and status, and triggers
change it in the same transaction as every insert, update and delete on `captures`.

`captures` and `activities` lose the indexes that another index starts with, or that only the
counts read. The captures of one camera in time order get one index that includes the status.

Plain CREATE and DROP INDEX, not a batch rebuild: a rebuild would drop the triggers and copy the
whole table.

Revision ID: d8f3a1c67e24
Revises: c5a1e7d93b48
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d8f3a1c67e24"
down_revision: str | None = "c5a1e7d93b48"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KEY = "camera_id, camera_safe_name, capture_date, interval, status"

_DROPPED: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("ix_captures_camera_id", "captures", ("camera_id",)),
    ("ix_captures_camera_safe_name", "captures", ("camera_safe_name",)),
    ("ix_captures_capture_date", "captures", ("capture_date",)),
    ("ix_captures_interval", "captures", ("interval",)),
    ("ix_captures_status", "captures", ("status",)),
    ("ix_captures_camera_id_interval", "captures", ("camera_id", "interval")),
    ("ix_captures_camera_id_timestamp", "captures", ("camera_id", "timestamp")),
    ("ix_captures_camera_date", "captures", ("camera_safe_name", "capture_date")),
    ("ix_captures_camera_interval", "captures", ("camera_safe_name", "interval")),
    ("ix_activities_activity_type", "activities", ("activity_type",)),
    ("ix_activities_camera_id", "activities", ("camera_id",)),
)

_NEW = "ix_captures_camera_id_status_timestamp"

# Every index the queries use. A database made before the migrations may lack some of them.
_USED: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (_NEW, "captures", ("camera_id", "status", "timestamp")),
    ("ix_captures_camera_db_id", "captures", ("camera_db_id",)),
    ("ix_captures_camera_id_date", "captures", ("camera_id", "capture_date")),
    ("ix_captures_camera_timestamp", "captures", ("camera_safe_name", "timestamp")),
    ("ix_captures_date_interval", "captures", ("capture_date", "interval")),
    ("ix_captures_status_timestamp_id", "captures", ("status", "timestamp", "id")),
    ("ix_captures_timestamp", "captures", ("timestamp",)),
    ("ix_activities_camera_timestamp", "activities", ("camera_id", "timestamp")),
    ("ix_activities_timestamp", "activities", ("timestamp",)),
    ("ix_activities_type_timestamp", "activities", ("activity_type", "timestamp")),
)


def _add(row: str) -> str:
    """Count one capture (`NEW`) in its total."""
    return f"""
        INSERT INTO capture_totals ({_KEY}, captures, file_size, timestamp_sum)
        VALUES ({row}.camera_id, {row}.camera_safe_name, {row}.capture_date, {row}.interval,
                {row}.status, 1, COALESCE({row}.file_size, 0), {row}.timestamp)
        ON CONFLICT ({_KEY}) DO UPDATE SET
            captures = captures + 1,
            file_size = file_size + excluded.file_size,
            timestamp_sum = timestamp_sum + excluded.timestamp_sum;
    """


def _remove(row: str) -> str:
    """Take one capture (`OLD`) out of its total, and drop a total that reaches none."""
    match = f"""
        camera_id = {row}.camera_id AND camera_safe_name = {row}.camera_safe_name
        AND capture_date = {row}.capture_date AND interval = {row}.interval
        AND status = {row}.status
    """
    return f"""
        UPDATE capture_totals SET
            captures = captures - 1,
            file_size = file_size - COALESCE({row}.file_size, 0),
            timestamp_sum = timestamp_sum - {row}.timestamp
        WHERE {match};
        DELETE FROM capture_totals WHERE {match} AND captures <= 0;
    """


def _drop_totals() -> None:
    for event in ("update", "delete", "insert"):
        op.execute(f"DROP TRIGGER IF EXISTS tr_captures_total_{event}")
    op.drop_table("capture_totals", if_exists=True)


def upgrade() -> None:
    # SQLite keeps each step as it finishes, so an upgrade that was stopped, or that met a locked
    # database, leaves some of this behind. Starting again from nothing lets it be run again.
    _drop_totals()
    op.create_table(
        "capture_totals",
        sa.Column("camera_id", sa.String(length=64), nullable=False),
        sa.Column("camera_safe_name", sa.String(length=255), nullable=False),
        sa.Column("capture_date", sa.Date(), nullable=False),
        sa.Column("interval", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("captures", sa.Integer(), nullable=False),
        sa.Column("file_size", sa.BigInteger(), nullable=False),
        sa.Column("timestamp_sum", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint(
            "camera_id",
            "camera_safe_name",
            "capture_date",
            "interval",
            "status",
            name=op.f("pk_capture_totals"),
        ),
    )
    op.execute(
        f"""
        INSERT INTO capture_totals ({_KEY}, captures, file_size, timestamp_sum)
        SELECT {_KEY}, COUNT(*), COALESCE(SUM(file_size), 0), SUM(timestamp)
        FROM captures GROUP BY {_KEY}
        """
    )
    op.execute(
        f"CREATE TRIGGER tr_captures_total_insert AFTER INSERT ON captures BEGIN {_add('NEW')} END"
    )
    op.execute(
        f"CREATE TRIGGER tr_captures_total_delete AFTER DELETE ON captures BEGIN {_remove('OLD')} END"
    )
    op.execute(
        f"CREATE TRIGGER tr_captures_total_update AFTER UPDATE OF {_KEY}, file_size, timestamp "
        f"ON captures BEGIN {_remove('OLD')} {_add('NEW')} END"
    )
    for name, table, columns in _USED:
        op.create_index(name, table, list(columns), if_not_exists=True)
    for name, table, _columns in _DROPPED:
        op.drop_index(name, table_name=table, if_exists=True)


def downgrade() -> None:
    for name, table, columns in _DROPPED:
        op.create_index(name, table, list(columns), if_not_exists=True)
    op.drop_index(_NEW, table_name="captures", if_exists=True)
    _drop_totals()
