"""Canonical enum module — closed-set values are enum-typed at every layer (LUXARCH ADR-001).

StrEnum members compare and render as their value, and str_enum() keeps the
column VARCHAR (values stored, not member names) — no migration needed.
"""

from enum import StrEnum

from sqlalchemy import Enum as SAEnum


def str_enum(enum_cls: type[StrEnum], length: int = 32) -> SAEnum:
    """VARCHAR-backed SQLAlchemy Enum type storing member *values* (not names).

    validate_strings: a string outside the enum is refused at bind time instead of being stored,
    where every later read of the row would raise LookupError (fw.enum_validates_strings). A
    comparison against a non-member raises the same way, so filters on these columns stay
    enum-typed.
    """
    return SAEnum(
        enum_cls,
        values_callable=lambda e: [m.value for m in e],
        native_enum=False,
        length=length,
        validate_strings=True,
    )


class CaptureStatus(StrEnum):
    """Outcome of a single snapshot capture."""

    SUCCESS = "success"
    FAILED = "failed"


class CaptureMethod(StrEnum):
    """How a snapshot is (or should be) captured."""

    AUTO = "auto"  # resolve per-camera at fetch time
    API = "api"  # Protect snapshot API
    RTSP = "rtsp"  # RTSP stream frame grab
    PROTECT_HISTORICAL = "protect_historical"  # recording-snapshot backfill


class CaptureTimesKind(StrEnum):
    """Which part of the day a camera is captured."""

    ALL_DAY = "all_day"
    FIXED = "fixed"  # between two wall-clock times
    SOLAR = "solar"  # from sunrise to sunset, with a margin


class TimelapseStatus(StrEnum):
    """Lifecycle of a rendered timelapse video."""

    PENDING = "pending"
    COMPLETED = "completed"
    FAILED = "failed"


class HealthStatus(StrEnum):
    """Outcome of a health probe or one of its subsystem checks."""

    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNHEALTHY = "unhealthy"


class JobType(StrEnum):
    """Kind of timelapse job."""

    LIVE_DAILY = "live_daily"
    HISTORICAL = "historical"
    HISTORICAL_COMBINED = "historical_combined"
    COMBINED_EXISTING = "combined_existing"


# One video of several days, in a file of its own beside each day's.
COMBINED_JOB_TYPES = (JobType.HISTORICAL_COMBINED, JobType.COMBINED_EXISTING)


class ScheduleSource(StrEnum):
    """Where the scheduler's nightly timelapse gets its frames."""

    CAPTURED = (
        "captured"  # compile from images LuxUPT captured live (needs capture running)
    )
    HISTORICAL = (
        "historical"  # fetch the day's frames from Protect's recordings each night
    )


class JobStatus(StrEnum):
    """Lifecycle of a timelapse job."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


# A job that has not ended: it can be cancelled, and its record must not be removed.
LIVE_JOB_STATUSES = (JobStatus.PENDING, JobStatus.RUNNING)


class HistoricalFailure(StrEnum):
    """Why a recordings job could not get its images: a job row's `result_details["reason"]`."""

    PROTECT_FAILED = "protect_failed"  # Protect did not answer, or refused the login
    NO_RECORDING = "no_recording"  # Protect answered that it has none


class ClipEventStatus(StrEnum):
    """Lifecycle of a trigger's window: open for repeat triggers, then handed to export."""

    RECORDING = "recording"
    CLOSED = "closed"
    CANCELLED = "cancelled"


class ClipStatus(StrEnum):
    """Lifecycle of one camera's clip of a closed event."""

    PENDING = "pending"
    EXPORTING = "exporting"
    COMPLETED = "completed"
    FAILED = "failed"


class ActivityType(StrEnum):
    """Category of an activity-log entry."""

    CAPTURE_SUCCESS = "capture_success"
    CAPTURE_FAILED = "capture_failed"
    CAMERA_ONLINE = "camera_online"
    CAMERA_OFFLINE = "camera_offline"
    TIMELAPSE_STARTED = "timelapse_started"
    TIMELAPSE_COMPLETED = "timelapse_completed"
    TIMELAPSE_FAILED = "timelapse_failed"
    SERVICE_STARTED = "service_started"
    SERVICE_STOPPED = "service_stopped"
    WEB_REQUEST = "web_request"
    # Referenced by the stats aggregate and fetch-cycle-skip logging; was missing
    # from the old constants class (latent AttributeError surfaced by enum typing).
    ERROR = "error"


# Human-facing labels — the single source of truth for UI dropdowns/filters so the
# activity-type list can never drift from the enum. Every member must have a label.
ACTIVITY_TYPE_LABELS: dict[ActivityType, str] = {
    ActivityType.CAPTURE_SUCCESS: "Capture success",
    ActivityType.CAPTURE_FAILED: "Capture failed",
    ActivityType.CAMERA_ONLINE: "Camera online",
    ActivityType.CAMERA_OFFLINE: "Camera offline",
    ActivityType.TIMELAPSE_STARTED: "Timelapse started",
    ActivityType.TIMELAPSE_COMPLETED: "Timelapse completed",
    ActivityType.TIMELAPSE_FAILED: "Timelapse failed",
    ActivityType.SERVICE_STARTED: "Service started",
    ActivityType.SERVICE_STOPPED: "Service stopped",
    ActivityType.WEB_REQUEST: "Web request",
    ActivityType.ERROR: "Error",
}
