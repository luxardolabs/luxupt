"""Timelapse SQLAlchemy model."""

import time
from datetime import date, datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    BigInteger,
    Date,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin
from app.db.types import UtcDateTime
from app.models.enum_model import TimelapseStatus, str_enum

if TYPE_CHECKING:
    from app.models.camera_model import Camera


def _new_id() -> int:
    """Microseconds since 1970: larger than any id before it, and exact in JavaScript."""
    return time.time_ns() // 1000


class Timelapse(Base, TimestampMixin):
    """Represents a generated timelapse video."""

    __tablename__ = "timelapses"

    # The time it is made: SQLite's own numbering gives a deleted row's number to the next one, and
    # a page left open would then delete another video
    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=_new_id)

    # Camera reference
    camera_db_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("cameras.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    camera_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    camera_safe_name: Mapped[str] = mapped_column(
        String(255), nullable=False, index=True
    )

    # Timelapse metadata
    timelapse_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    # For combined-range timelapses, the last day in the span. Null = single-day.
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    interval: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    frame_count: Mapped[int] = mapped_column(Integer, nullable=False)
    frame_rate: Mapped[int] = mapped_column(Integer, nullable=False)
    duration_seconds: Mapped[float] = mapped_column(Float, nullable=False)

    # File information
    file_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    file_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    file_size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    resolution: Mapped[str | None] = mapped_column(
        String(32), nullable=True
    )  # e.g., "1920x1080"
    thumbnail_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # The images it was made from (app/utils/timestamp_sets.py); None: not known
    image_timestamps: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)

    # Status tracking
    status: Mapped[TimelapseStatus] = mapped_column(
        str_enum(TimelapseStatus),
        default=TimelapseStatus.PENDING,
        nullable=False,
        index=True,
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Processing metadata
    started_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    processing_time_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)

    # Relationship
    camera: Mapped[Camera] = relationship("Camera", back_populates="timelapses")

    __table_args__ = (
        # Primary query indexes using camera_id
        Index("ix_timelapses_camera_id_date", "camera_id", "timelapse_date"),
        Index("ix_timelapses_camera_id_interval", "camera_id", "interval"),
        Index("ix_timelapses_date_interval", "timelapse_date", "interval"),
        # Legacy indexes using camera_safe_name (for display/file path lookups)
        Index("ix_timelapses_camera_date", "camera_safe_name", "timelapse_date"),
        Index("ix_timelapses_camera_interval", "camera_safe_name", "interval"),
    )

    def __repr__(self) -> str:
        return f"<Timelapse(id={self.id}, camera={self.camera_safe_name}, date={self.timelapse_date})>"
