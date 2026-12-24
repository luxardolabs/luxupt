"""Capture SQLAlchemy model."""

from datetime import date, datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    BigInteger,
    Date,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin
from app.db.types import UtcDateTime
from app.models.enum_model import CaptureMethod, CaptureStatus, str_enum

if TYPE_CHECKING:
    from app.models.camera_model import Camera


class Capture(Base, TimestampMixin):
    """Represents a captured snapshot from a camera."""

    __tablename__ = "captures"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # Camera reference (denormalized for query performance)
    camera_db_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("cameras.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    camera_id: Mapped[str] = mapped_column(String(64), nullable=False)
    camera_safe_name: Mapped[str] = mapped_column(String(255), nullable=False)

    # Capture metadata
    timestamp: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    capture_datetime: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    capture_date: Mapped[date] = mapped_column(Date, nullable=False)
    interval: Mapped[int] = mapped_column(Integer, nullable=False)

    # File information
    file_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    file_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    file_size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    # Status and error tracking
    status: Mapped[CaptureStatus] = mapped_column(
        str_enum(CaptureStatus),
        default=CaptureStatus.SUCCESS,
        nullable=False,
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    capture_method: Mapped[CaptureMethod | None] = mapped_column(
        str_enum(CaptureMethod), nullable=True
    )
    capture_duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Relationship
    camera: Mapped[Camera] = relationship("Camera", back_populates="captures")

    __table_args__ = (
        # Every capture writes every index here, so each one serves a query of its own. Counts and
        # filter lists read capture_totals (CaptureTotal), never this table.
        # One camera's day
        Index("ix_captures_camera_id_date", "camera_id", "capture_date"),
        # One camera's images in time order, and its latest
        Index(
            "ix_captures_camera_id_status_timestamp", "camera_id", "status", "timestamp"
        ),
        # One day, and the oldest days first (retention)
        Index("ix_captures_date_interval", "capture_date", "interval"),
        # Index for image browser: filter by status, order by timestamp DESC, id DESC
        Index("ix_captures_status_timestamp_id", "status", "timestamp", "id"),
        # The frames of one image folder, which is named by camera_safe_name
        Index("ix_captures_camera_timestamp", "camera_safe_name", "timestamp"),
    )

    def __repr__(self) -> str:
        return f"<Capture(id={self.id}, camera={self.camera_safe_name}, timestamp={self.timestamp})>"
