"""Pydantic schemas for Camera operations."""

from datetime import datetime, time

from pydantic import BaseModel, ConfigDict, Field

from app.models.enum_model import CaptureMethod, CaptureTimesKind


class CameraBase(BaseModel):
    """Base schema for Camera data."""

    camera_id: str = Field(..., max_length=64)
    name: str = Field(..., max_length=255)
    safe_name: str = Field(..., max_length=255)
    mac: str | None = Field(default=None, max_length=17)
    model_key: str = Field(default="camera", max_length=32)
    market_name: str | None = Field(default=None, max_length=64)
    firmware_version: str | None = Field(default=None, max_length=64)
    host: str | None = Field(default=None, max_length=255)
    video_mode: str = Field(default="default", max_length=32)
    hdr_type: str = Field(default="auto", max_length=16)
    is_connected: bool = False
    is_recording: bool = False
    is_active: bool = True
    supports_full_hd_snapshot: bool = False
    has_hdr: bool = False
    has_mic: bool = False
    has_speaker: bool = False
    smart_detect_types: list[str] | None = None
    state: str = Field(default="DISCONNECTED", max_length=32)

    # Per-camera capture settings
    capture_method: CaptureMethod = CaptureMethod.AUTO
    rtsp_quality: str = Field(default="high", max_length=16)
    enabled_intervals: list[int] | None = None
    capture_times: CaptureTimesKind = CaptureTimesKind.ALL_DAY
    capture_start: time | None = None
    capture_end: time | None = None
    minutes_before_sunrise: int = 30
    minutes_after_sunset: int = 30

    # Capability detection results
    api_max_resolution: str | None = Field(default=None, max_length=32)
    rtsp_max_resolution: str | None = Field(default=None, max_length=32)
    recommended_method: CaptureMethod | None = None


class CameraCreate(CameraBase):
    """Schema for creating a new Camera."""


class CameraUpdate(BaseModel):
    """Schema for updating a Camera."""

    name: str | None = Field(default=None, max_length=255)
    is_connected: bool | None = None
    is_recording: bool | None = None
    is_active: bool | None = None
    state: str | None = Field(default=None, max_length=32)
    last_seen_at: datetime | None = None
    last_capture_at: datetime | None = None

    # Per-camera capture settings (user-editable)
    capture_method: CaptureMethod | None = None
    rtsp_quality: str | None = Field(default=None, max_length=16)
    enabled_intervals: list[int] | None = None

    # Capability detection (updated by system)
    api_max_resolution: str | None = Field(default=None, max_length=32)
    rtsp_max_resolution: str | None = Field(default=None, max_length=32)
    recommended_method: CaptureMethod | None = None


class CameraRead(CameraBase):
    """Schema for reading Camera data."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    last_seen_at: datetime | None = None
    last_capture_at: datetime | None = None
    first_discovered_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
