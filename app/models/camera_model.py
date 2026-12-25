"""Camera SQLAlchemy model."""

from datetime import UTC, datetime, time
from typing import TYPE_CHECKING, Any

from sqlalchemy import Boolean, Integer, String, Time
from sqlalchemy.dialects.sqlite import JSON
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin
from app.db.types import UtcDateTime
from app.models.enum_model import CaptureMethod, CaptureTimesKind, str_enum

if TYPE_CHECKING:
    from app.models.capture_model import Capture
    from app.models.timelapse_model import Timelapse


class Camera(Base, TimestampMixin):
    """Represents a UniFi Protect camera."""

    __tablename__ = "cameras"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    camera_id: Mapped[str] = mapped_column(
        String(64), unique=True, nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    safe_name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    mac: Mapped[str | None] = mapped_column(String(17), nullable=True)
    model_key: Mapped[str] = mapped_column(String(32), default="camera", nullable=False)
    # What Protect tells a signed-in account; null without a username and password for it
    market_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    firmware_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    host: Mapped[str | None] = mapped_column(String(255), nullable=True)
    video_mode: Mapped[str] = mapped_column(
        String(32), default="default", nullable=False
    )
    hdr_type: Mapped[str] = mapped_column(String(16), default="auto", nullable=False)

    is_connected: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_recording: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    supports_full_hd_snapshot: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )
    has_hdr: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    has_mic: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    has_speaker: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    smart_detect_types: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)

    state: Mapped[str] = mapped_column(
        String(32), default="DISCONNECTED", nullable=False
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    last_capture_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)

    # Per-camera capture settings
    capture_method: Mapped[CaptureMethod] = mapped_column(
        str_enum(CaptureMethod), default=CaptureMethod.AUTO, nullable=False
    )
    rtsp_quality: Mapped[str] = mapped_column(
        String(16), default="high", nullable=False
    )

    # Intervals enabled for this camera (JSON list, null = use global settings)
    enabled_intervals: Mapped[list[int] | None] = mapped_column(JSON, nullable=True)

    # The part of the day this camera is captured (app/utils/capture_times.py)
    capture_times: Mapped[CaptureTimesKind] = mapped_column(
        str_enum(CaptureTimesKind),
        default=CaptureTimesKind.ALL_DAY,
        server_default=CaptureTimesKind.ALL_DAY.value,
        nullable=False,
    )
    capture_start: Mapped[time | None] = mapped_column(Time, nullable=True)
    capture_end: Mapped[time | None] = mapped_column(Time, nullable=True)
    minutes_before_sunrise: Mapped[int] = mapped_column(
        Integer, default=30, server_default="30", nullable=False
    )
    minutes_after_sunset: Mapped[int] = mapped_column(
        Integer, default=30, server_default="30", nullable=False
    )

    # Capability detection results (set during sync/test)
    api_max_resolution: Mapped[str | None] = mapped_column(String(32), nullable=True)
    rtsp_max_resolution: Mapped[str | None] = mapped_column(String(32), nullable=True)
    recommended_method: Mapped[CaptureMethod | None] = mapped_column(
        str_enum(CaptureMethod), nullable=True
    )

    # Discovery tracking
    first_discovered_at: Mapped[datetime | None] = mapped_column(
        UtcDateTime, nullable=True
    )

    # Relationships
    captures: Mapped[list[Capture]] = relationship(
        "Capture", back_populates="camera", lazy="dynamic"
    )
    timelapses: Mapped[list[Timelapse]] = relationship(
        "Timelapse", back_populates="camera", lazy="dynamic"
    )

    def __repr__(self) -> str:
        return f"<Camera(id={self.id}, name={self.name}, safe_name={self.safe_name})>"

    @classmethod
    def from_api_response(cls, camera_data: dict[str, Any]) -> Camera:
        """Create a Camera instance from UniFi Protect API response."""
        name = camera_data.get("name", "Unknown")
        safe_name = "".join(
            c if c.isalnum() or c in ("-", "_") else "_" for c in name.lower()
        )
        feature_flags = camera_data.get("featureFlags", {})

        return cls(
            camera_id=camera_data.get("id", ""),
            name=name,
            safe_name=safe_name,
            mac=camera_data.get("mac"),
            model_key=camera_data.get("modelKey", "camera"),
            video_mode=camera_data.get("videoMode", "default"),
            hdr_type=camera_data.get("hdrType", "auto"),
            is_connected=camera_data.get("state") == "CONNECTED",
            is_recording=camera_data.get("isRecording", False),
            supports_full_hd_snapshot=feature_flags.get("supportFullHdSnapshot", False),
            has_hdr=feature_flags.get("hasHdr", False),
            has_mic=feature_flags.get("hasMic", False),
            has_speaker=feature_flags.get("hasSpeaker", False),
            smart_detect_types=feature_flags.get("smartDetectTypes"),
            state=camera_data.get("state", "DISCONNECTED"),
            last_seen_at=datetime.now(UTC)
            if camera_data.get("state") == "CONNECTED"
            else None,
        )
