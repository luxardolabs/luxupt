"""What each settings form may submit: the raw form, validated before anything is saved.

Each schema states every bound its form's own inputs show (min/max, the select's options), so a
value the browser would refuse is refused here too: the browser's min/max is only a hint. A
checkbox the browser leaves out is False. An emptied Protect URL, username or location clears it; an emptied
API key, password or number leaves the stored value as it is; every other field has an explicit default. The views build
the save payload from these alone (`to_update()`), never from the raw form.
"""

import re
from datetime import UTC, date, datetime, time, timedelta
from pathlib import PurePosixPath
from typing import Any, Literal, Self, get_args

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.config import MAX_CLIP_RETENTION_DAYS
from app.models.enum_model import CaptureTimesKind, ScheduleSource

# The ffmpeg tokens the scheduler panel offers (its selects are built from these).
PixelFormat = Literal["yuv420p", "yuv444p", "rgb24"]
Preset = Literal[
    "ultrafast",
    "superfast",
    "veryfast",
    "faster",
    "fast",
    "medium",
    "slow",
    "slower",
    "veryslow",
]
PIXEL_FORMATS: tuple[str, ...] = get_args(PixelFormat)
PRESETS: tuple[str, ...] = get_args(Preset)

# A backup folder, relative to the output directory.
_BACKUP_DIR = re.compile(r"[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*")

CaptureChoice = Literal["auto", "api", "rtsp"]
RtspQuality = Literal["high", "medium", "low"]


def _checkbox(value: object) -> bool:
    """A checkbox is on when the browser sent its value; an unchecked one sends nothing."""
    if isinstance(value, bool):
        return value
    return isinstance(value, str) and value.strip().lower() in {"true", "on", "1"}


def _blank_to_none(value: object) -> object:
    """An empty text input means "no value"."""
    if isinstance(value, str) and not value.strip():
        return None
    return value


def _intervals(value: list[int] | None) -> list[int] | None:
    """Capture intervals: each 5 to 3600 seconds (the form's bounds), deduplicated and sorted."""
    if not value:
        return None
    for interval in value:
        if not 5 <= interval <= 3600:
            raise ValueError("each interval must be between 5 and 3600 seconds")
    return sorted(set(value))


class _SettingsForm(BaseModel):
    """Shared config: unknown fields are ignored; NaN and infinity are never a number."""

    model_config = ConfigDict(extra="ignore", allow_inf_nan=False)


class FetchSettingsForm(_SettingsForm):
    """The fetch-settings panel (partials/cameras/fetch_settings_panel.html)."""

    enabled: bool = False
    verify_ssl: bool = False
    high_quality_snapshots: bool = False

    intervals: list[int] | None = None
    default_capture_method: CaptureChoice = "auto"
    default_rtsp_quality: RtspQuality = "high"

    # The Protect connection: an emptied field clears the stored value.
    base_url: str | None = Field(default=None, max_length=512)
    username: str | None = Field(default=None, max_length=255)
    # The secrets are never sent to the page, so an empty field keeps the stored value. Only the
    # remove toggle clears it, and a value typed in the field wins over the toggle.
    api_key: str | None = Field(default=None, max_length=256)
    password: str | None = Field(default=None, max_length=255)
    remove_api_key: bool = False
    remove_password: bool = False

    # The numbers: an emptied field (None) leaves the stored value as it is.
    max_retries: int | None = Field(default=None, ge=0, le=10)
    retry_delay: int | None = Field(default=None, ge=1, le=30)
    request_timeout: int | None = Field(default=None, ge=5, le=120)
    rate_limit: int | None = Field(default=None, ge=1, le=100)
    rate_limit_buffer: float | None = Field(default=None, ge=0.1, le=1.0)
    min_offset_seconds: int | None = Field(default=None, ge=1, le=60)
    max_offset_seconds: int | None = Field(default=None, ge=1, le=300)
    camera_refresh_interval: int | None = Field(default=None, ge=60, le=3600)

    # The site's location: both or neither, and emptied fields clear it.
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)

    rtsp_output_format: Literal["png", "jpg"] = "png"
    png_compression_level: int | None = Field(default=None, ge=0, le=9)
    rtsp_capture_timeout: int | None = Field(default=None, ge=5, le=60)

    _checkboxes = field_validator(
        "enabled",
        "verify_ssl",
        "high_quality_snapshots",
        "remove_api_key",
        "remove_password",
        mode="before",
    )(_checkbox)
    _clearable = field_validator(
        "api_key", "base_url", "username", "password", mode="before"
    )(_blank_to_none)
    _blank_numbers = field_validator(
        "max_retries",
        "retry_delay",
        "request_timeout",
        "rate_limit",
        "rate_limit_buffer",
        "min_offset_seconds",
        "max_offset_seconds",
        "camera_refresh_interval",
        "latitude",
        "longitude",
        "png_compression_level",
        "rtsp_capture_timeout",
        mode="before",
    )(_blank_to_none)
    _interval_list = field_validator("intervals")(_intervals)

    @model_validator(mode="after")
    def _whole_location(self) -> Self:
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError("enter both the latitude and the longitude, or neither")
        return self

    def to_update(self) -> dict[str, Any]:
        """The fetch_settings columns this form sets: no intervals means 60s; a number only when sent."""
        update = self.model_dump(exclude=_FETCH_NUMBERS | _FETCH_SECRET_FIELDS)
        update.update(self.model_dump(include=_FETCH_NUMBERS, exclude_none=True))
        update["intervals"] = self.intervals or [60]
        if self.api_key is not None or self.remove_api_key:
            update["api_key"] = self.api_key
        if self.password is not None or self.remove_password:
            update["password"] = self.password
        return update


_FETCH_NUMBERS = {
    name
    for name, field in FetchSettingsForm.model_fields.items()
    if field.annotation in (int | None, float | None)
    and name not in ("latitude", "longitude")
}
_FETCH_SECRET_FIELDS = {"api_key", "password", "remove_api_key", "remove_password"}


class CameraSettingsForm(_SettingsForm):
    """One camera's settings panel (partials/cameras/camera_settings_panel.html)."""

    capture_method: CaptureChoice = "auto"
    rtsp_quality: RtspQuality = "high"
    is_active: bool = False
    # None: the camera captures at every global interval.
    enabled_intervals: list[int] | None = None

    # The panel sends only the fields of the chosen kind: the others keep what is stored.
    capture_times: CaptureTimesKind | None = None
    capture_start: time | None = None
    capture_end: time | None = None
    minutes_before_sunrise: int | None = Field(default=None, ge=0, le=180)
    minutes_after_sunset: int | None = Field(default=None, ge=0, le=180)

    _checkbox_active = field_validator("is_active", mode="before")(_checkbox)
    _interval_list = field_validator("enabled_intervals")(_intervals)
    _blank_times = field_validator(
        "capture_times",
        "capture_start",
        "capture_end",
        "minutes_before_sunrise",
        "minutes_after_sunset",
        mode="before",
    )(_blank_to_none)

    @model_validator(mode="after")
    def _whole_window(self) -> Self:
        if self.capture_times is CaptureTimesKind.FIXED:
            if self.capture_start is None or self.capture_end is None:
                raise ValueError("choose both a start and an end time")
            if self.capture_start == self.capture_end:
                raise ValueError(
                    "the start and end times are the same: choose All day to capture all day"
                )
            start, end = (
                datetime.combine(date.min, at, tzinfo=UTC)
                for at in (self.capture_start, self.capture_end)
            )
            if end < start:
                end += timedelta(days=1)
            longest = max(self.enabled_intervals or [0])
            if end - start < timedelta(seconds=longest):
                raise ValueError(
                    "the start and end times are closer together than this camera's longest "
                    f"interval ({longest} seconds), so a day could pass without a picture"
                )
        return self

    def to_update(self) -> dict[str, Any]:
        """The camera columns this form sets."""
        times = {
            "capture_times",
            "capture_start",
            "capture_end",
            "minutes_before_sunrise",
            "minutes_after_sunset",
        }
        update = self.model_dump(exclude=times)
        update.update(self.model_dump(include=times, exclude_none=True))
        return update


class SchedulerSettingsForm(_SettingsForm):
    """The scheduler panel (partials/timelapses/scheduler_panel.html)."""

    enabled: bool = False
    run_time: time
    days_ago: int = Field(ge=1, le=30)
    source: ScheduleSource = ScheduleSource.CAPTURED
    concurrent_jobs: int = Field(ge=1, le=8)
    keep_images: bool = False
    recreate_existing: bool = False
    # None: every camera / every interval.
    enabled_cameras: list[str] | None = None
    enabled_intervals: list[int] | None = None

    # The encoder settings: a form that does not carry them leaves the stored ones as they are.
    frame_rate: int | None = Field(default=None, ge=1, le=120)
    crf: int | None = Field(default=None, ge=0, le=51)
    preset: Preset | None = None
    pixel_format: PixelFormat | None = None
    ffmpeg_timeout: int | None = Field(default=None, ge=300, le=86400)

    _checkboxes = field_validator(
        "enabled", "keep_images", "recreate_existing", mode="before"
    )(_checkbox)
    _blank_encoding = field_validator(
        "frame_rate", "crf", "preset", "pixel_format", "ffmpeg_timeout", mode="before"
    )(_blank_to_none)
    _interval_list = field_validator("enabled_intervals")(_intervals)

    @field_validator("enabled_cameras")
    @classmethod
    def _cameras(cls, value: list[str] | None) -> list[str] | None:
        if not value:
            return None
        for name in value:
            if not name or len(name) > 255:
                raise ValueError("each camera must be a name of 1 to 255 characters")
        return value

    def to_update(self) -> dict[str, Any]:
        """The scheduler columns this form sets; encoder fields only when the form sent them."""
        encoder = {"frame_rate", "crf", "preset", "pixel_format", "ffmpeg_timeout"}
        update = self.model_dump(exclude=encoder)
        update.update(self.model_dump(include=encoder, exclude_none=True))
        return update


class BackupSettingsForm(_SettingsForm):
    """The backup panel (partials/system/backup_settings_panel.html)."""

    enabled: bool = False
    # Turned off, the panel sends none of these.
    retention: int | None = Field(default=None, ge=1, le=100)
    interval_hours: int | None = Field(default=None, ge=1, le=168)
    backup_dir: str = Field(default="backups", max_length=256)

    _checkbox_enabled = field_validator("enabled", mode="before")(_checkbox)

    @field_validator("backup_dir")
    @classmethod
    def _dir(cls, value: str) -> str:
        """A folder under the output directory: relative, no `..`, letters, digits, `_ - . /`."""
        value = value.strip()
        if not value:
            return "backups"
        value = value.rstrip("/")
        if not _BACKUP_DIR.fullmatch(value) or ".." in PurePosixPath(value).parts:
            raise ValueError("must be a folder name inside the output directory")
        return value

    @model_validator(mode="after")
    def _whole_schedule(self) -> Self:
        if self.enabled and (self.retention is None or self.interval_hours is None):
            raise ValueError("enter how many backups to keep and how often to make one")
        return self

    def to_update(self) -> dict[str, Any]:
        """The backup_settings columns. Retention 0 means backups are off: where and how often
        they were made stays stored for when they are turned on again."""
        if not self.enabled or self.interval_hours is None:
            return {"retention": 0}
        return {
            "retention": self.retention,
            "interval": self.interval_hours * 3600,
            "backup_dir": self.backup_dir,
        }


class ClipSettingsForm(_SettingsForm):
    """The clip settings panel (partials/clips/clip_settings_panel.html)."""

    clip_retention_days: int = Field(ge=0, le=MAX_CLIP_RETENTION_DAYS)
    # The number of days the administrator agreed may delete clips. It says nothing about another.
    confirmed_days: int | None = None

    _blank_confirmation = field_validator("confirmed_days", mode="before")(
        _blank_to_none
    )
