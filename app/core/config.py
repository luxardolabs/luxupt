# app/core/config.py
"""
Minimal configuration - startup-time settings only.

Most settings are now stored in the database (FetchSettings, SchedulerSettings).
This file only contains settings that MUST be known at startup before the database
is available, or settings that cannot change at runtime (like file paths).
"""

import os
from pathlib import Path

from pydantic_settings import BaseSettings

from app.core.trusted_host import AllowedHosts

# =============================================================================
# UNIFI PROTECT API (env var fallback when not set in database)
# =============================================================================

UNIFI_PROTECT_BASE_URL = os.getenv("UNIFI_PROTECT_BASE_URL", "")
UNIFI_PROTECT_API_KEY = os.getenv("UNIFI_PROTECT_API_KEY", "")
UNIFI_PROTECT_USERNAME = os.getenv("UNIFI_PROTECT_USERNAME", "")
UNIFI_PROTECT_PASSWORD = os.getenv("UNIFI_PROTECT_PASSWORD", "")
UNIFI_PROTECT_VERIFY_SSL = os.getenv("UNIFI_PROTECT_VERIFY_SSL", "false").lower() in [
    "true",
    "1",
    "yes",
]

# =============================================================================
# PATH CONFIGURATIONS (cannot change at runtime)
# =============================================================================
# All paths default to subdirectories under output/. For tiered storage
# (e.g., NVMe scratch + HDD archive), mount separate host paths to each
# subdirectory in Docker — no env var changes needed. See docs/configuration.md.

# Captured snapshots (write-heavy, ephemeral — deleted after timelapse compilation)
IMAGE_OUTPUT_PATH = Path(os.getenv("IMAGE_OUTPUT_PATH", "output/images"))

# Compiled timelapse videos (write-once, archival — kept long-term)
VIDEO_OUTPUT_PATH = Path(os.getenv("VIDEO_OUTPUT_PATH", "output/videos"))

# Days of history kept; 0 keeps everything. A capture goes with its image and thumbnails.
# Timelapses and clips are never removed by these. A week at least; a century is for ever.
_MIN_RETENTION_DAYS = 7
_MAX_RETENTION_DAYS = 36500


def retention_days(name: str) -> int:
    """The setting's number of days, or 0 when it is off."""
    days = int(os.getenv(name, "0") or 0)
    return min(_MAX_RETENTION_DAYS, max(_MIN_RETENTION_DAYS, days)) if days > 0 else 0


CAPTURE_RETENTION_DAYS = retention_days("CAPTURE_RETENTION_DAYS")
ACTIVITY_RETENTION_DAYS = retention_days("ACTIVITY_RETENTION_DAYS")

# Cached thumbnails for web UI (ephemeral, regenerated as needed)
THUMBNAIL_CACHE_PATH = Path(os.getenv("THUMBNAIL_CACHE_PATH", "output/thumbnails"))

# Clips saved from Protect's recordings when a trigger fires (kept CLIP_RETENTION_DAYS)
CLIP_OUTPUT_PATH = Path(os.getenv("CLIP_OUTPUT_PATH", "output/clips"))

# =============================================================================
# CLIPS (footage saved around a trigger) AND THE API KEYS THAT TRIGGER THEM
# =============================================================================

# Minutes saved before and after a trigger that names neither.
CLIP_DEFAULT_PAST_MINUTES = int(os.getenv("CLIP_DEFAULT_PAST_MINUTES", "5"))
CLIP_DEFAULT_FUTURE_MINUTES = int(os.getenv("CLIP_DEFAULT_FUTURE_MINUTES", "5"))
# The longest one event may grow, repeat triggers included. Never over an hour: a longer single
# export can crash the Protect application.
CLIP_MAX_MINUTES = max(1, min(60, int(os.getenv("CLIP_MAX_MINUTES", "60"))))
# How many events one API key may have recording at once.
CLIP_MAX_OPEN_EVENTS = int(os.getenv("CLIP_MAX_OPEN_EVENTS", "10"))
# Minutes of footage one API key may have waiting to be saved, and may save in 24 hours. They bound
# what a leaked key or a stuck button can put in the queue and on the disk. A day is more than 24
# hours: a sensor's events overlap by the minutes before each trigger, up to twice the real time.
CLIP_MAX_WAITING_MINUTES = int(os.getenv("CLIP_MAX_WAITING_MINUTES", "600"))
CLIP_MAX_DAILY_MINUTES = int(os.getenv("CLIP_MAX_DAILY_MINUTES", "2880"))
# Days a finished clip is kept; 0 keeps every clip.
# Clip Settings on the Clips page replaces it once saved.
CLIP_RETENTION_DAYS = max(0, int(os.getenv("CLIP_RETENTION_DAYS", "90")))
MAX_CLIP_RETENTION_DAYS = 36500
CLIP_MAX_ATTEMPTS = max(1, int(os.getenv("CLIP_MAX_ATTEMPTS", "8")))
CLIP_EXPORT_TIMEOUT_SECONDS = int(os.getenv("CLIP_EXPORT_TIMEOUT_SECONDS", "900"))
# Requests per minute to the API from one address, refused keys included, and with one key.
API_KEY_RATE_LIMIT = int(os.getenv("API_KEY_RATE_LIMIT", "60"))

# =============================================================================
# THUMBNAIL SETTINGS (startup-time, affects worker count)
# =============================================================================

THUMBNAIL_SIZE_DEFAULT = int(os.getenv("THUMBNAIL_SIZE_DEFAULT", "256"))
THUMBNAIL_SIZE_LARGE = int(os.getenv("THUMBNAIL_SIZE_LARGE", "512"))
THUMBNAIL_WORKERS = int(os.getenv("THUMBNAIL_WORKERS", "4"))

# =============================================================================
# TIME ZONE (display + business-day boundary)
# =============================================================================
# Every stored timestamp is an aware UTC instant (luxarch --playbook datetime-utc). This
# setting is NOT storage — it is the zone a human means, and it is used for exactly two
# things:
#
#   1. DISPLAY — rendering an instant at the edge.
#   2. The BUSINESS-DAY BOUNDARY — which calendar day an instant belongs to. That is a real
#      decision, not a formatting detail: the image and video archives are foldered by day
#      (output/videos/YYYY/MM/, one timelapse per "date"), so computing the day in UTC would
#      file every capture after ~6pm US-Central under tomorrow, and would make the EXISTING
#      on-disk archive unreachable. The day is therefore always computed in this zone.
#
# Defaults to the container TZ, which is how the app has always behaved.
DISPLAY_TIMEZONE = os.getenv("DISPLAY_TIMEZONE", os.getenv("TZ", "UTC"))

# =============================================================================
# DATABASE SETTINGS (connection-time)
# =============================================================================

DATABASE_TIMEOUT = int(os.getenv("DATABASE_TIMEOUT", "30"))
DATABASE_BUSY_TIMEOUT = int(os.getenv("DATABASE_BUSY_TIMEOUT", "30000"))
DATABASE_MMAP_SIZE = int(os.getenv("DATABASE_MMAP_SIZE", str(64 * 1024 * 1024)))  # 64MB
DATABASE_CACHE_SIZE_KB = int(os.getenv("DATABASE_CACHE_SIZE_KB", "20000"))  # 20MB
DATABASE_POOL_SIZE = int(os.getenv("DATABASE_POOL_SIZE", "20"))
DATABASE_POOL_MAX_OVERFLOW = int(os.getenv("DATABASE_POOL_MAX_OVERFLOW", "40"))

# =============================================================================
# LOGGING CONFIGURATION (startup-time)
# =============================================================================

# The fleet logging module (app/core/logging_config.py) reads LOG_LEVEL, LOG_FORMAT and
# LOG_MODULE_LEVELS itself; LOG_LEVEL is mirrored here because DEBUG also gates dev-only pages.
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

SERVICE_NAME = "luxupt"
# Stamped into the image as BUILD_VERSION (FLEET-BUILD-DEPLOY-STANDARD); "dev" outside an image.
BUILD_VERSION = os.getenv("BUILD_VERSION", "dev")
# The short git SHA the image was built from (also the OCI revision and the cache-bust token).
BUILD_COMMIT = os.getenv("BUILD_COMMIT", "dev")

# The code's default per-logger levels: third-party chatter down to WARNING. LOG_MODULE_LEVELS
# (a JSON object) overrides any of these at runtime without a deploy.
LOG_LEVELS: dict[str, str] = {
    "uvicorn": "WARNING",
    "uvicorn.access": "WARNING",
    "uvicorn.error": "INFO",
    "httpx": "WARNING",
    "httpcore": "WARNING",
    "aiosqlite": "WARNING",
    "sqlalchemy": "WARNING",
    "asyncio": "WARNING",
    "PIL": "WARNING",
}

# =============================================================================
# WEB INTERFACE CONFIGURATION (startup-time)
# =============================================================================

WEB_PORT = int(os.getenv("WEB_PORT", "8080"))

# Host headers the app answers (comma list in .env.<env>): REQUIRED, no default. nginx forwards the
# client's Host unchanged, so without this the app answers any name pointed at it. Unset, empty, `*`
# or a host with a port refuses to start (app/core/trusted_host.py). localhost is NOT listed: the
# container health check passes through AllowedHostsMiddleware's loopback-probe exemption instead.


class HostSettings(BaseSettings):
    """The settings read through pydantic: a required, validated value with no default."""

    ALLOWED_HOSTS: AllowedHosts


host_settings = (
    HostSettings()
)  # reads the environment; refuses an unusable ALLOWED_HOSTS

# The ports people reach the site on, for SameOriginMiddleware: a page on another port of one of the
# names above is another site. The browser vouches for the site's own forms, so a port missing here
# stops only a browser too old to say where a request came from.
PUBLIC_PORTS = [
    int(port)
    for port in (os.getenv("PUBLIC_PORTS") or f"443,{WEB_PORT}").split(",")
    if port.strip()
]

WEB_DEV_RELOAD = os.getenv("WEB_DEV_RELOAD", "False").lower() in ["true", "1", "yes"]
WEB_SESSION_SECRET = os.getenv("WEB_SESSION_SECRET", "")  # Auto-generated if empty
WEB_CORS_ORIGINS = (
    os.getenv("WEB_CORS_ORIGINS", "").split(",")
    if os.getenv("WEB_CORS_ORIGINS")
    else []
)

WEB_TRUST_PROXY_HEADERS = os.getenv("WEB_TRUST_PROXY_HEADERS", "True").lower() in [
    "true",
    "1",
    "yes",
]

# Login rate limiting
WEB_LOGIN_RATE_LIMIT = int(os.getenv("WEB_LOGIN_RATE_LIMIT", "5"))
WEB_LOGIN_RATE_WINDOW_SECONDS = int(os.getenv("WEB_LOGIN_RATE_WINDOW_SECONDS", "60"))

# JWT token expiry
ACCESS_TOKEN_EXPIRE_MINUTES = int(
    os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "10080")
)  # 7 days

# =============================================================================
# PAGINATION DEFAULTS
# =============================================================================

DEFAULT_PAGE_SIZE = int(os.getenv("DEFAULT_PAGE_SIZE", "100"))
MAX_PAGE_SIZE = int(os.getenv("MAX_PAGE_SIZE", "1000"))
RECENT_ITEMS_LIMIT = int(os.getenv("RECENT_ITEMS_LIMIT", "10"))

# =============================================================================
# SETTINGS RELOAD (how often to check DB for setting changes)
# =============================================================================

SETTINGS_RELOAD_INTERVAL = int(os.getenv("SETTINGS_RELOAD_INTERVAL", "15"))

# =============================================================================
# PROGRESS UPDATE INTERVALS
# =============================================================================

# How often progress updates (UI + DB) fire during timelapse encoding (seconds)
PROGRESS_UPDATE_INTERVAL = float(os.getenv("PROGRESS_UPDATE_INTERVAL", "15.0"))

# =============================================================================
# HELPER FUNCTIONS
# =============================================================================


def ensure_directories() -> None:
    """Create necessary output directories."""
    IMAGE_OUTPUT_PATH.mkdir(parents=True, exist_ok=True)
    VIDEO_OUTPUT_PATH.mkdir(parents=True, exist_ok=True)
    THUMBNAIL_CACHE_PATH.mkdir(parents=True, exist_ok=True)
    CLIP_OUTPUT_PATH.mkdir(parents=True, exist_ok=True)
