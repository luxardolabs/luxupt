"""api_keys, clip_events and clips: footage saved around a trigger

Revision ID: c5a1e7d93b48
Revises: b7d24f0e9c61
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import sqlite

revision: str = "c5a1e7d93b48"
down_revision: str | None = "b7d24f0e9c61"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "api_keys",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("key_prefix", sa.String(16), nullable=False),
        sa.Column("key_hash", sa.String(64), nullable=False),
        sa.Column(
            "all_cameras", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column("camera_ids", sqlite.JSON(), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index("ix_api_keys_key_prefix", "api_keys", ["key_prefix"], unique=True)

    op.create_table(
        "clip_events",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("event_id", sa.String(36), nullable=False),
        sa.Column("identifier", sa.String(64), nullable=False),
        sa.Column(
            "api_key_id", sa.Integer(), sa.ForeignKey("api_keys.id"), nullable=True
        ),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("start_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("wanted_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("trigger_count", sa.Integer(), nullable=False),
        sa.Column(
            "all_cameras", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column("camera_ids", sqlite.JSON(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index("ix_clip_events_event_id", "clip_events", ["event_id"], unique=True)
    op.create_index("ix_clip_events_api_key_id", "clip_events", ["api_key_id"])
    op.create_index("ix_clip_events_status_end", "clip_events", ["status", "end_at"])
    op.create_index(
        "ix_clip_events_one_open",
        "clip_events",
        [sa.text("coalesce(api_key_id, 0)"), "identifier"],
        unique=True,
        sqlite_where=sa.text("status = 'recording'"),
    )

    op.create_table(
        "clips",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("clip_id", sa.String(36), nullable=False),
        sa.Column(
            "event_id",
            sa.String(36),
            sa.ForeignKey("clip_events.event_id"),
            nullable=False,
        ),
        sa.Column("identifier", sa.String(64), nullable=False),
        sa.Column("camera_id", sa.String(64), nullable=False),
        sa.Column("camera_name", sa.String(255), nullable=False),
        sa.Column("camera_safe_name", sa.String(255), nullable=False),
        sa.Column("start_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("file_path", sa.String(512), nullable=True),
        sa.Column("file_size", sa.BigInteger(), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index("ix_clips_clip_id", "clips", ["clip_id"], unique=True)
    op.create_index("ix_clips_event_id", "clips", ["event_id"])
    op.create_index("ix_clips_camera_id", "clips", ["camera_id"])
    op.create_index("ix_clips_start_at", "clips", ["start_at"])
    op.create_index("ix_clips_status_next", "clips", ["status", "next_attempt_at"])


def downgrade() -> None:
    op.drop_table("clips")
    op.drop_table("clip_events")
    op.drop_table("api_keys")
