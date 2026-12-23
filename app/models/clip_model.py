"""Clips: a trigger's window of time, and the footage saved for each of its cameras."""

from datetime import datetime
from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    false,
    text,
)
from sqlalchemy.dialects.sqlite import JSON
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin
from app.db.types import UtcDateTime
from app.models.enum_model import ClipEventStatus, ClipStatus, str_enum


def new_public_id() -> str:
    """A random id for URLs and answers, so none can be guessed from another."""
    return str(uuid4())


class ClipEvent(Base, TimestampMixin):
    """One trigger's window. While it is recording, the same identifier extends it."""

    __tablename__ = "clip_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(
        String(36), unique=True, nullable=False, default=new_public_id, index=True
    )
    # The caller's name for the event. Shown as text only: it is never part of a file path.
    identifier: Mapped[str] = mapped_column(String(64), nullable=False)
    # The key that opened it; null when it was saved from the web page.
    api_key_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("api_keys.id"), nullable=True, index=True
    )
    status: Mapped[ClipEventStatus] = mapped_column(
        str_enum(ClipEventStatus), default=ClipEventStatus.RECORDING, nullable=False
    )
    start_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    end_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    # How long footage is still wanted. Past `end_at` when repeat triggers outgrew the longest
    # event: closing this one then opens another from where it ended.
    wanted_until: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    trigger_count: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    all_cameras: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    camera_ids: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)

    __table_args__ = (
        Index("ix_clip_events_status_end", "status", "end_at"),
        # One open event per caller and identifier, held by the database itself.
        Index(
            "ix_clip_events_one_open",
            text("coalesce(api_key_id, 0)"),
            "identifier",
            unique=True,
            sqlite_where=text("status = 'recording'"),
        ),
    )


class Clip(Base, TimestampMixin):
    """One camera's footage for one closed event."""

    __tablename__ = "clips"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    clip_id: Mapped[str] = mapped_column(
        String(36), unique=True, nullable=False, default=new_public_id, index=True
    )
    event_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("clip_events.event_id"), nullable=False, index=True
    )
    identifier: Mapped[str] = mapped_column(String(64), nullable=False)
    camera_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    camera_name: Mapped[str] = mapped_column(String(255), nullable=False)
    camera_safe_name: Mapped[str] = mapped_column(String(255), nullable=False)
    start_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False, index=True)
    end_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    status: Mapped[ClipStatus] = mapped_column(
        str_enum(ClipStatus), default=ClipStatus.PENDING, nullable=False
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    next_attempt_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    file_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    file_size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)

    __table_args__ = (Index("ix_clips_status_next", "status", "next_attempt_at"),)
