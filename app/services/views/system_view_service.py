"""System view service for preparing system/settings template data."""

import asyncio
import logging
import os
import platform
import shutil
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Request
from pydantic import ValidationError

from app.core import config
from app.db.database import DATABASE_PATH
from app.models.enum_model import ACTIVITY_TYPE_LABELS, ActivityType, JobStatus
from app.schemas.backup_run_schema import BackupRunRead
from app.schemas.pagination_schema import build_pagination
from app.schemas.settings_form_schema import BackupSettingsForm
from app.services.core.activity_core_service import ActivityCoreService
from app.services.core.backup_core_service import BackupCoreService
from app.services.core.camera_core_service import CameraCoreService
from app.services.core.capture_stats_core_service import CaptureStatsCoreService
from app.services.core.retention_core_service import RetentionCoreService
from app.services.core.settings_core_service import SettingsCoreService
from app.services.core.timelapse_browser_core_service import TimelapseBrowserCoreService
from app.services.views._camera_options import (
    build_camera_card_urls,
    build_camera_options,
    job_card_urls,
    thumbnail_url,
    with_query,
)
from app.services.views._settings_validation import validation_message
from app.services.views._system_tabs import system_tabs
from app.utils.route_paths import route_paths
from app.utils.timezones import business_day, to_display

logger = logging.getLogger(__name__)

# Icon + accent colour per activity kind (the activity feed's row badge).
ACTIVITY_TYPE_META: dict[str, tuple[str, str]] = {
    ActivityType.CAPTURE_SUCCESS: ("photo", "success"),
    ActivityType.CAPTURE_FAILED: ("x-circle-solid", "danger"),
    ActivityType.CAMERA_ONLINE: ("signal", "success"),
    ActivityType.CAMERA_OFFLINE: ("signal-slash", "danger"),
    ActivityType.TIMELAPSE_STARTED: ("clock", "primary"),
    ActivityType.TIMELAPSE_COMPLETED: ("film", "primary"),
    ActivityType.TIMELAPSE_FAILED: ("exclamation-triangle-solid", "warning"),
    ActivityType.ERROR: ("exclamation-circle-solid", "danger"),
}
DEFAULT_ACTIVITY_META = ("clipboard-document-list", "muted")


class SystemViewService:
    """Prepares data for system and settings pages."""

    def __init__(
        self,
        camera_service: CameraCoreService,
        capture_stats_service: CaptureStatsCoreService,
        timelapse_service: TimelapseBrowserCoreService,
        activity_service: ActivityCoreService,
        settings_service: SettingsCoreService,
        retention_service: RetentionCoreService,
        request: Request,
    ):
        """Initialize with core services, and the request every URL is resolved through."""
        self.path = route_paths(request.app)
        self.session_is_admin = getattr(request.state, "session_is_admin", False)
        self.camera_service = camera_service
        self.capture_stats_service = capture_stats_service
        self.timelapse_service = timelapse_service
        self.activity_service = activity_service
        self.settings_service = settings_service
        self.retention_service = retention_service

    async def get_system_context(self) -> dict[str, Any]:
        """Get all data needed for system page."""
        # Non-DB operations can run in parallel
        system_info, disk_info = await asyncio.gather(
            self._get_system_info(),
            self._get_disk_info(),
        )

        # DB operations must be sequential (single shared session)
        capture_stats = await self.capture_stats_service.get_stats()
        timelapse_stats = await self.timelapse_service.get_stats()
        timelapse_count = await self.timelapse_service.count()
        camera_count = await self.camera_service.count()

        # Build storage info from gathered data
        output_path = config.IMAGE_OUTPUT_PATH.parent
        storage_info = {
            "disk": disk_info,
            "image_size": capture_stats.total_file_size,
            "video_size": timelapse_stats.total_file_size,
            "output_path": str(output_path),
            "image_path": str(config.IMAGE_OUTPUT_PATH),
            "video_path": str(config.VIDEO_OUTPUT_PATH),
        }

        # Build db stats from gathered data
        db_size = await asyncio.to_thread(
            lambda: DATABASE_PATH.stat().st_size if DATABASE_PATH.exists() else 0
        )
        db_stats = {
            "capture_count": capture_stats.total_captures,
            "timelapse_count": timelapse_count,
            "camera_count": camera_count,
            "db_size": db_size,
            "db_size_mb": round(db_size / 1024 / 1024, 1),
            "size_warning": await self.retention_service.size_warning(),
        }

        # Fetch database settings and build status/config
        service_status = await self._get_service_status()
        config_summary = await self._get_config_summary()
        version_info = self._get_version_info()

        return {
            "tabs": system_tabs(self.path, session_is_admin=self.session_is_admin),
            "backup_settings_url": str(self.path("system.backup_settings_panel")),
            "system_info": system_info,
            "storage_info": storage_info,
            "db_stats": db_stats,
            "service_status": service_status,
            "config_summary": config_summary,
            "version_info": version_info,
        }

    async def _get_system_info(self) -> dict[str, Any]:
        """Get system information (platform only, host metrics from external tools)."""
        return {
            "hostname": platform.node(),
            "platform": platform.system(),
            "platform_version": platform.version(),
            "python_version": platform.python_version(),
            "cpu_count": os.cpu_count() or 0,
        }

    async def _get_disk_info(self) -> dict[str, Any]:
        """Get disk usage info."""
        output_path = config.IMAGE_OUTPUT_PATH.parent

        def _get_disk() -> dict[str, Any]:
            """Read disk usage stats for the output volume."""
            if output_path.exists():
                disk_usage = shutil.disk_usage(output_path)
                percent = (
                    (disk_usage.used / disk_usage.total * 100)
                    if disk_usage.total > 0
                    else 0
                )
                return {
                    "total": disk_usage.total,
                    "used": disk_usage.used,
                    "free": disk_usage.free,
                    "percent": round(percent, 1),
                }
            return {"total": 0, "used": 0, "free": 0, "percent": 0}

        return await asyncio.to_thread(_get_disk)

    async def _get_service_status(self) -> dict[str, Any]:
        """Get service status information from database settings."""
        fetch_settings = await self.settings_service.get_fetch_settings()
        scheduler_settings = await self.settings_service.get_scheduler_settings()
        backup_settings = await self.settings_service.get_backup_settings()

        return {
            "web_enabled": True,  # Web always runs
            "fetch_enabled": fetch_settings.enabled,
            "timelapse_enabled": scheduler_settings.enabled,
            "backup_enabled": backup_settings.enabled,
            "capture_method": fetch_settings.default_capture_method,
            "rate_limit": fetch_settings.rate_limit,
            "fetch_intervals": fetch_settings.get_intervals(),
        }

    async def save_backup_settings(
        self,
        *,
        enabled: str | None,
        retention: int | None,
        interval_hours: int | None,
        backup_dir: str,
        updated_by: str,
    ) -> tuple[dict[str, Any], int]:
        """Validate the backup form and save it: (result partial context, HTTP status)."""
        try:
            form = BackupSettingsForm.model_validate(
                {
                    "enabled": enabled,
                    "retention": retention,
                    "interval_hours": interval_hours,
                    "backup_dir": backup_dir,
                }
            )
        except ValidationError as e:
            return {"success": False, "errors": [validation_message(e)]}, 400

        update = form.to_update()
        await self.settings_service.update_backup_settings(update)
        logger.info(
            "Backup settings updated",
            extra={
                "enabled": form.enabled,
                "retention": update["retention"],
                "interval_hours": form.interval_hours,
                "updated_by": updated_by,
            },
        )
        return {"success": True, "message": "Backup settings saved"}, 200

    async def get_backup_settings_context(self) -> dict[str, Any]:
        """Get data for backup settings panel."""
        backup_settings = await self.settings_service.get_backup_settings()
        run = BackupCoreService().latest_backup()

        # Calculate interval in hours for display
        interval_hours = backup_settings.interval // 3600

        return {
            "save_url": str(self.path("system.update_backup_settings")),
            "backup_settings": backup_settings,
            "interval_hours": interval_hours,
            # A backup that ended before the panel opened is not this visit's news.
            **self._backup_run_context(
                run if run and run.status == JobStatus.RUNNING else None
            ),
        }

    def start_backup(self, *, requested_by: str) -> dict[str, Any]:
        """Start a backup (or join the one running) and show it."""
        logger.info("Database backup requested", extra={"requested_by": requested_by})
        return self._backup_run_context(BackupCoreService().start_backup())

    def get_backup_run_context(self) -> dict[str, Any] | None:
        """What a panel watching a backup shows next, or None while it still runs."""
        run = BackupCoreService().latest_backup()
        if run is None:
            run = BackupRunRead(
                status=JobStatus.FAILED,
                problem="LuxUPT was restarted before the backup finished. Start it again.",
            )
        elif run.status == JobStatus.RUNNING:
            return None
        return self._backup_run_context(run)

    def _backup_run_context(self, run: BackupRunRead | None) -> dict[str, Any]:
        return {
            "backup_run": run,
            "backup_size": self._format_file_size(run.size) if run else "",
            "start_backup_url": str(self.path("system.start_backup")),
            "backup_run_url": str(self.path("system.backup_run")),
        }

    async def _get_config_summary(self) -> dict[str, Any]:
        """Get configuration summary from database and config."""
        fetch_settings = await self.settings_service.get_fetch_settings()
        scheduler_settings = await self.settings_service.get_scheduler_settings()

        # Calculate effective rate limit from database settings
        effective_rate = int(
            fetch_settings.rate_limit * fetch_settings.rate_limit_buffer
        )

        return {
            # API Settings (from database)
            "api_url": fetch_settings.base_url or "",
            "verify_ssl": fetch_settings.verify_ssl,
            # Capture settings from database
            "capture_method": fetch_settings.default_capture_method,
            "snapshot_high_quality": fetch_settings.high_quality_snapshots,
            "fetch_intervals": fetch_settings.get_intervals(),
            "fetch_max_retries": fetch_settings.max_retries,
            # Rate limiting from database
            "rate_limit": fetch_settings.rate_limit,
            "rate_limit_buffer": fetch_settings.rate_limit_buffer,
            "rate_limit_buffer_percent": int(fetch_settings.rate_limit_buffer * 100),
            "effective_rate_limit": effective_rate,
            # Timelapse/FFmpeg settings from database
            # Rendered by pages/about.html. Absent until now, so under Jinja's default
            # Undefined the About page showed BLANK values instead of failing
            # (fw.jinja_strict_undefined).
            "concurrent_limit": scheduler_settings.concurrent_jobs,
            "min_offset_seconds": fetch_settings.min_offset_seconds,
            "max_offset_seconds": fetch_settings.max_offset_seconds,
            "timelapse_frame_rate": scheduler_settings.frame_rate,
            "timelapse_crf": scheduler_settings.crf,
            "timelapse_preset": scheduler_settings.preset,
            # Feature toggles from database
            "web_enabled": True,
            "fetch_enabled": fetch_settings.enabled,
            "timelapse_enabled": scheduler_settings.enabled,
            # Paths (env vars - container mount points)
            "output_dir": str(config.IMAGE_OUTPUT_PATH.parent),
            "image_output_path": str(config.IMAGE_OUTPUT_PATH),
            "video_output_path": str(config.VIDEO_OUTPUT_PATH),
        }

    def _get_version_info(self) -> dict[str, Any]:
        """Get version information from environment variables."""
        # Get timezone - try TZ env var first, then system timezone
        tz_name = os.getenv("TZ") or time.tzname[0]
        # The server's own UTC offset, computed from the offset itself rather than by
        # slicing a strftime("%z") string (fw.strftime_is_display_only; the slicing was also
        # fragile — it assumed a fixed-width ±HHMM and silently produced junk otherwise).
        # This reports a configuration FACT about the host, not a timestamp for a viewer.
        offset = to_display(datetime.now(UTC)).utcoffset() or timedelta(0)
        total_minutes = int(offset.total_seconds()) // 60
        sign = "+" if total_minutes >= 0 else "-"
        hours, minutes = divmod(abs(total_minutes), 60)
        utc_offset_formatted = f"UTC{sign}{hours:02d}:{minutes:02d}"

        return {
            "version": os.getenv("BUILD_VERSION", "dev"),
            "build_date": os.getenv("BUILD_TIMESTAMP", "unknown"),
            "python_version": platform.python_version(),
            "platform": f"{platform.system()} {platform.release()}",
            "architecture": platform.machine(),
            "timezone": f"{tz_name} ({utc_offset_formatted})"
            if utc_offset_formatted
            else tz_name,
        }

    # "Problems" = failures + errors (the default view of the log)
    PROBLEM_TYPES = ["capture_failed", "timelapse_failed", "error"]

    # Time-range options: value -> (hours or None for "all", label)
    PERIODS: dict[str, tuple[int | None, str]] = {
        "24h": (24, "Last 24 Hours"),
        "7d": (24 * 7, "Last 7 Days"),
        "30d": (24 * 30, "Last 30 Days"),
        "all": (None, "All Time"),
    }

    async def get_activity_log_context(
        self,
        *,
        show: str = "problems",
        period: str = "7d",
        camera_id: str | None = None,
        page: int = 1,
        per_page: int = 50,
    ) -> dict[str, Any]:
        """Get activity log data — paginated and grouped by day for the feed.

        `show`: 'problems' (default: failures + errors), 'all', or a specific
        activity_type value. `period`: 24h / 7d / 30d / all — bounds the feed and
        the summary to the same window.
        """
        if show == "all":
            activity_types: list[str] | None = None
        elif show in ("", "problems"):
            activity_types = self.PROBLEM_TYPES
        else:
            activity_types = [show]

        hours, period_label = self.PERIODS.get(period, self.PERIODS["7d"])
        since = (
            datetime.now(UTC) - timedelta(hours=hours) if hours is not None else None
        )

        total = await self.activity_service.count(
            activity_types=activity_types,
            camera_id=camera_id,
            since=since,
        )
        activities = await self.activity_service.get_recent(
            limit=per_page,
            skip=(page - 1) * per_page,
            activity_types=activity_types,
            camera_id=camera_id,
            since=since,
        )

        # Group this page's rows by local calendar day (list preserves newest-first order).
        # The day's LABEL is the template's job (the day_label filter) -- grouping is not.
        # Each row carries its icon and accent colour, resolved here from the event kind.
        activity_groups: list[dict[str, Any]] = []
        for a in activities:
            day = business_day(a.timestamp)
            if not activity_groups or activity_groups[-1]["date"] != day:
                activity_groups.append({"date": day, "items": []})
            icon_name, color = ACTIVITY_TYPE_META.get(
                str(a.activity_type), DEFAULT_ACTIVITY_META
            )
            activity_groups[-1]["items"].append(
                {"activity": a, "icon_name": icon_name, "color": color}
            )

        # Summary counts the same window as the feed ("all" -> effectively unbounded)
        summary = await self.activity_service.get_summary(
            hours=hours if hours is not None else 24 * 3660
        )
        cameras = await self.camera_service.get_active()

        # Filter options derived from the enum (single source of truth — can't drift).
        # web_request is an internal request log, not a user-facing event.
        # "All Events" leads; the select's empty placeholder means Problems.
        show_options = [{"value": "all", "label": "All Events"}] + [
            {"value": t.value, "label": ACTIVITY_TYPE_LABELS[t]}
            for t in ActivityType
            if t is not ActivityType.WEB_REQUEST
        ]
        # All time ranges in natural order (the PERIODS dict is ordered 24h→7d→30d→all);
        # the period select has no placeholder (it always has a value).
        period_options = [
            {"value": key, "label": label} for key, (_, label) in self.PERIODS.items()
        ]

        return {
            "feed_url": str(self.path("system.activity_feed_partial")),
            "activity_groups": activity_groups,
            "activity_count": len(activities),
            "summary": summary,
            "summary_label": period_label,
            "cameras": cameras,
            "camera_options": build_camera_options(cameras),
            "show_options": show_options,
            "period_options": period_options,
            "filters": {
                "show": show,
                "period": period,
                "camera_id": camera_id,
            },
            "pagination": build_pagination(page=page, per_page=per_page, total=total),
            "query_params": {
                "show": show,
                "period": period,
                "camera_id": camera_id,
            },
        }

    async def get_about_context(self, uptime_seconds: float = 0) -> dict[str, Any]:
        """Get data for about page."""
        # Get statistics and config from database
        capture_stats = await self.capture_stats_service.get_stats()
        timelapse_stats = await self.timelapse_service.get_stats()
        config_summary = await self._get_config_summary()

        # Pre-calculate display values
        total_size = capture_stats.total_file_size + timelapse_stats.total_file_size
        return {
            "version": self._get_version_info(),
            "system": {
                "uptime": uptime_seconds,
                "uptime_hours": round(uptime_seconds / 3600, 1),
            },
            "config": config_summary,
            "storage": {
                "images": {
                    "size": capture_stats.total_file_size,
                    "files": capture_stats.total_captures,
                    "size_formatted": self._format_file_size(
                        capture_stats.total_file_size
                    ),
                },
                "videos": {
                    "size": timelapse_stats.total_file_size,
                    "files": timelapse_stats.completed_timelapses,
                    "size_formatted": self._format_file_size(
                        timelapse_stats.total_file_size
                    ),
                },
                "total_size_gb": round(total_size / 1024 / 1024 / 1024, 1),
                "total_files": capture_stats.total_captures
                + timelapse_stats.completed_timelapses,
            },
        }

    def _format_file_size(self, size_bytes: float) -> str:
        """Format file size in human readable format."""
        for unit in ["B", "KB", "MB", "GB"]:
            if size_bytes < 1024:
                return f"{size_bytes:.1f} {unit}"
            size_bytes /= 1024
        return f"{size_bytes:.1f} TB"

    def get_components_context(self) -> dict[str, object]:
        """Sample domain objects for the dev-only component showcase.

        The showcase must *render* every data-bound macro (camera_card, the job
        cards, timelapse_card, image_card, pagination_controls), not just import
        it — that is the point of a component library. These macros take live
        domain objects + custom filters, so the fixtures are built here (real
        datetimes, real Pagination DTO) and passed into the template. Never
        hand-roll pagination state in the template (fw.template_pagination)."""
        now = datetime.now(UTC)
        today = business_day(now).isoformat()
        demo_timestamp = int(now.timestamp())
        demo_thumbnail = thumbnail_url(
            self.path,
            camera="front_door",
            interval=60,
            capture_date=today,
            timestamp=demo_timestamp,
            size=512,
        )

        return {
            "tabs": system_tabs(self.path, session_is_admin=self.session_is_admin),
            "demo_urls": {
                "home": str(self.path("pages.root_redirect")),
                "cameras": str(self.path("cameras.cameras_page")),
                "timelapses": str(self.path("timelapses.timelapses_page")),
                "components": str(self.path("system.components_page")),
                "fetch_settings": str(self.path("cameras.fetch_settings_panel")),
                "panel_drawer": with_query(
                    self.path("system.components_panel_demo"), variant="drawer"
                ),
                "panel_shell": with_query(
                    self.path("system.components_panel_demo"), variant="shell"
                ),
                "image_lightbox": with_query(
                    self.path(
                        "images.image_lightbox",
                        camera_safe_name="front_door",
                        timestamp=1730000000,
                    ),
                    interval=60,
                ),
                "image_thumbnail": thumbnail_url(
                    self.path,
                    camera="front_door",
                    interval=60,
                    capture_date=today,
                    timestamp=demo_timestamp,
                    size=256,
                ),
            },
            "demo_camera_urls": build_camera_card_urls(
                self.path, "demo-cam-1", thumbnail=demo_thumbnail
            ),
            "demo_timelapse_urls": {
                "lightbox": str(
                    self.path("timelapses.timelapse_lightbox", timelapse_id="demo-tl-1")
                ),
                "video": str(
                    self.path(
                        "timelapses.serve_timelapse_video", timelapse_id="demo-tl-1"
                    )
                ),
                "delete": str(
                    self.path("timelapses.delete_timelapse", timelapse_id="demo-tl-1")
                ),
                "thumbnail": str(
                    self.path(
                        "timelapses.serve_timelapse_thumbnail", timelapse_id="demo-tl-1"
                    )
                ),
                "target": "#timelapse-demo-tl-1",
            },
            "demo_breadcrumb_items": [
                {"label": "Home", "href": str(self.path("pages.root_redirect"))},
                {
                    "label": "Timelapses",
                    "href": str(self.path("timelapses.timelapses_page")),
                },
                {"label": "Front Door"},
            ],
            "demo_running_job_urls": job_card_urls(self.path, "demo-job-run"),
            "demo_pending_job_urls": job_card_urls(self.path, "demo-job-pend"),
            "demo_completed_job_urls": job_card_urls(self.path, "demo-job-done"),
            "demo_camera": {
                "safe_name": "front_door",
                "camera_id": "demo-cam-1",
                "name": "Front Door",
                "is_connected": True,
            },
            "demo_camera_off": {
                "safe_name": "garage",
                "camera_id": "demo-cam-2",
                "name": "Garage",
                "is_connected": True,
            },
            "demo_camera_waiting": {
                "safe_name": "driveway",
                "camera_id": "demo-cam-3",
                "name": "Driveway",
                "is_connected": True,
            },
            "demo_resumes_at": now + timedelta(hours=7),
            "demo_latest_capture": {
                "timestamp": demo_timestamp,
                "interval": 60,
                "capture_date": today,
                "capture_datetime": now - timedelta(minutes=3),
            },
            "demo_camera_stats": {
                "total_captures": 18432,
                "success_rate": 98.6,
                "timelapse_count": 42,
                "capture_days": 31,
                "captures_today": 1287,
                "today_summary": {
                    "success": 1287,
                    "failed": 3,
                    "expected": 1440,
                    "rate": 89,
                },
                "interval_stats": {
                    60: {"success": 1287, "failed": 3, "expected": 1440, "rate": 89},
                    300: {"success": 288, "failed": 0, "expected": 288, "rate": 100},
                },
            },
            "demo_capture": {
                "interval": 60,
                "camera_safe_name": "front_door",
                "timestamp": demo_timestamp,
                "capture_date": today,
                "capture_datetime": now - timedelta(minutes=3),
            },
            "demo_running_job": {
                "job_id": "demo-job-run",
                "camera_safe_name": "front_door",
                "interval": 60,
                "target_date": today,
                "days": str(today),
                "current_image": None,
                "progress": 63,
                "message": "Encoding frames…",
            },
            "demo_pending_job": {
                "job_id": "demo-job-pend",
                "camera_safe_name": "back_yard",
                "interval": 300,
                "target_date": today,
                "days": str(today),
                "total_frames": 288,
            },
            "demo_completed_job": {
                "job_id": "demo-job-done",
                "status": "completed",
                "camera_safe_name": "front_door",
                "target_date": (now - timedelta(days=1)).date().isoformat(),
                "days": (now - timedelta(days=1)).date().isoformat(),
                "interval": 60,
                "total_frames": 1440,
                "started_at": now - timedelta(minutes=8),
                "completed_at": now - timedelta(minutes=6),
                "created_at": now - timedelta(minutes=9),
                "message": None,
                "error": None,
            },
            "demo_timelapse": {
                "id": "demo-tl-1",
                "status": "completed",
                "file_path": "/demo.mp4",
                "camera_safe_name": "front_door",
                "timelapse_date": now.date(),
                "end_date": None,
                "interval": 60,
                "file_name": "front_door.mp4",
                "frame_count": 1440,
                "duration_seconds": 48.0,
                "resolution": "1920x1080",
                "file_size": 734003200,
            },
            "demo_pagination": build_pagination(page=2, per_page=20, total=97),
        }
