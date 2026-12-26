"""Cameras view service for preparing camera template data."""

import base64
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode, urlparse

from fastapi import HTTPException, Request
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.camera_manager import Camera as ApiCamera
from app.clients.camera_manager import CameraManager, SnapshotError
from app.clients.protect_client import (
    ProtectAuthError,
    ProtectClient,
    ProtectRequestError,
)
from app.models.enum_model import CaptureTimesKind
from app.schemas.camera_schema import CameraRead
from app.schemas.capture_schema import CaptureRead
from app.schemas.fetch_settings_schema import FetchSettingsRead
from app.schemas.settings_form_schema import CameraSettingsForm, FetchSettingsForm
from app.services.core.camera_core_service import CameraCoreService
from app.services.core.capture_core_service import CaptureCoreService
from app.services.core.capture_stats_core_service import CaptureStatsCoreService
from app.services.core.settings_core_service import (
    SettingsCoreService,
    SettingsRefusedError,
)
from app.services.views._camera_options import (
    build_camera_card_urls,
    build_camera_options,
    thumbnail_url,
    with_query,
)
from app.services.views._settings_validation import validation_message
from app.utils.capture_times import CaptureTimes, daylight
from app.utils.error_text import shown_error
from app.utils.route_paths import route_paths
from app.utils.timezones import business_day, display_zone
from app.workers.fetch_service import FetchService

logger = logging.getLogger(__name__)

# Bucket sizes for capture statistics time series (period -> seconds per bucket)
CAPTURE_STATS_BUCKET_SIZES = {
    "1h": 60,  # 1 minute buckets for 1 hour
    "6h": 300,  # 5 minute buckets for 6 hours
    "24h": 900,  # 15 minute buckets for 24 hours
    "7d": 3600,  # 1 hour buckets for 7 days
    "30d": 86400,  # 1 day buckets for 30 days
}
CAPTURE_STATS_DEFAULT_BUCKET = 900  # 15 minutes


def _is_capturing(camera: CameraRead, fetch_settings: FetchSettingsRead) -> bool:
    """Whether pictures are being taken of this camera: capture on for all, for it, at some interval."""
    return (
        fetch_settings.enabled
        and camera.is_active
        and bool(
            set(camera.enabled_intervals or []) & set(fetch_settings.get_intervals())
        )
    )


def _resumes_at(
    camera: CameraRead, fetch_settings: FetchSettingsRead
) -> datetime | None:
    """When a camera outside its capture times is captured again; None inside them."""
    return CaptureTimes.of(
        camera,
        latitude=fetch_settings.latitude,
        longitude=fetch_settings.longitude,
    ).resumes_at(datetime.now(UTC))


def _api_camera(camera: CameraRead) -> ApiCamera:
    """The stored camera as the Protect client takes it."""
    return ApiCamera(
        id=camera.camera_id,
        name=camera.name,
        state=camera.state,
        mac=camera.mac or "",
        is_connected=camera.is_connected,
        is_recording=camera.is_recording,
        model_key=camera.model_key,
        video_mode=camera.video_mode,
        hdr_type=camera.hdr_type,
        supports_full_hd_snapshot=camera.supports_full_hd_snapshot,
        has_hdr=camera.has_hdr,
        has_mic=camera.has_mic,
        has_speaker=camera.has_speaker,
        smart_detect_types=camera.smart_detect_types,
    )


class CamerasViewService:
    """Prepares data for camera pages."""

    def __init__(
        self,
        db: AsyncSession,
        camera_service: CameraCoreService,
        capture_service: CaptureCoreService,
        capture_stats_service: CaptureStatsCoreService,
        settings_service: SettingsCoreService,
        request: Request,
    ):
        """Initialize with services, and the request every URL is resolved through."""
        self.path = route_paths(request.app)
        self.db = db
        self.camera_service = camera_service
        self.capture_service = capture_service
        self.capture_stats_service = capture_stats_service
        self.settings_service = settings_service

    async def get_camera_card_context(self, safe_name: str) -> dict[str, Any]:
        """Get data for a single camera card."""
        camera = await self.camera_service.get_by_safe_name(safe_name)
        if not camera:
            return {
                "camera": None,
                "latest_capture": None,
                "has_thumbnail": False,
                "is_capturing": False,
                "resumes_at": None,
                "urls": None,
            }

        latest_capture = await self.capture_service.get_latest_by_camera(
            camera.camera_id
        )
        fetch_settings = await self.settings_service.get_fetch_settings()

        return {
            "camera": camera,
            "latest_capture": latest_capture,
            "has_thumbnail": latest_capture is not None,
            "is_capturing": _is_capturing(camera, fetch_settings),
            "resumes_at": _resumes_at(camera, fetch_settings),
            "urls": build_camera_card_urls(
                self.path,
                camera.camera_id,
                thumbnail=self._latest_thumbnail(camera.safe_name, latest_capture),
            ),
        }

    async def get_fetch_settings_context(self) -> dict[str, Any]:
        """Get data for fetch settings panel."""
        settings = await self.settings_service.get_fetch_settings()

        # Get effective API config from core service (handles env var priority)
        api_config = await self.settings_service.get_effective_api_config()

        # The page gets whether a secret is saved, never the secret.
        has_saved_api_key = bool(settings.api_key)
        has_saved_password = bool(settings.password)
        settings = settings.model_copy(update={"api_key": None, "password": None})
        del api_config["api_key"], api_config["password"]

        # Add display-only fields for template
        api_config["base_url_display"] = (
            self._mask_url(api_config["base_url"]) if api_config["base_url"] else None
        )

        # Highlight API section if not configured
        needs_api = not api_config["has_api_key"] and not api_config["has_base_url"]

        # Get disabled cameras so users can re-enable them
        inactive_cameras = await self.camera_service.get_inactive()

        return {
            "settings": settings,
            "has_saved_api_key": has_saved_api_key,
            "has_saved_password": has_saved_password,
            "api_config": api_config,
            "needs_api": needs_api,
            "inactive_cameras": inactive_cameras,
            "save_url": str(self.path("cameras.save_fetch_settings")),
            "test_connection_url": str(self.path("cameras.test_protect_connection")),
        }

    def _latest_thumbnail(
        self, camera_safe_name: str, latest_capture: CaptureRead | None
    ) -> str:
        """The card/panel thumbnail of a camera's latest capture, "" when it has none."""
        if latest_capture is None or not latest_capture.timestamp:
            return ""
        return thumbnail_url(
            self.path,
            camera=camera_safe_name,
            interval=latest_capture.interval,
            capture_date=latest_capture.capture_date,
            timestamp=latest_capture.timestamp,
            size=512,
        )

    def _mask_url(self, url: str) -> str:
        """Extract domain from URL for safe display."""
        try:
            parsed = urlparse(url)
            return f"{parsed.scheme}://{parsed.netloc}/..."
        except ValueError:
            # urlparse refuses a malformed netloc (an unclosed IPv6 bracket): show no part of it.
            return "configured"

    async def get_camera_settings_context(self, camera_id: str) -> dict[str, Any]:
        """Get data for camera settings panel."""
        camera = await self.camera_service.get_by_id(camera_id)
        if not camera:
            return {"camera": None, "intervals": []}

        fetch_settings = await self.settings_service.get_fetch_settings()
        intervals = fetch_settings.get_intervals()
        latitude, longitude = fetch_settings.latitude, fetch_settings.longitude
        has_location = latitude is not None and longitude is not None

        return {
            "camera": camera,
            "intervals": intervals,
            "has_location": has_location,
            "daylight_today": (
                daylight(latitude, longitude, business_day())
                if latitude is not None and longitude is not None
                else None
            ),
            "time_zone": display_zone().key,
            # The view assembles URLs; the template renders them (fw.no_template_logic).
            "camera_delete_url": str(
                self.path("cameras.delete_camera", camera_id=camera.camera_id)
            ),
            "camera_settings_post_url": str(
                self.path("cameras.save_camera_settings", camera_id=camera.camera_id)
            ),
            "camera_detect_url": str(
                self.path(
                    "cameras.detect_camera_capabilities", camera_id=camera.camera_id
                )
            ),
        }

    async def get_capture_stats_context(self) -> dict[str, Any]:
        """Get data for capture statistics panel."""
        cameras = await self.camera_service.get_active()
        intervals = await self.capture_service.get_available_intervals()

        return {
            "cameras": cameras,
            "camera_options": build_camera_options(cameras),
            "intervals": intervals,
            "charts_url": str(self.path("cameras.capture_stats_charts")),
        }

    async def get_capture_stats_charts_context(
        self,
        *,
        camera: str | None = None,
        interval: int | None = None,
        period: str = "24h",
        offset: int = 0,
    ) -> dict[str, Any]:
        """Get data for capture statistics charts."""
        # Period configuration: seconds and max history windows
        period_config = {
            "1h": {"seconds": 60 * 60, "max_back": 48},
            "6h": {"seconds": 6 * 60 * 60, "max_back": 28},
            "24h": {"seconds": 24 * 60 * 60, "max_back": 30},
            "7d": {"seconds": 7 * 24 * 60 * 60, "max_back": 8},
        }
        cfg = period_config.get(period, period_config["24h"])
        seconds = cfg["seconds"]
        max_back = cfg["max_back"]

        # Clamp offset
        offset = max(offset, -max_back)
        offset = min(offset, 0)

        # Calculate time range
        now = int(time.time())
        end_timestamp = now + (offset * seconds) + seconds
        since_timestamp = end_timestamp - seconds

        if offset == 0:
            end_timestamp = now
            since_timestamp = now - seconds

        # Navigation state
        can_navigate_back = offset > -max_back
        can_navigate_forward = offset < 0

        # Datetime range for template formatting
        start_dt = datetime.fromtimestamp(since_timestamp, UTC)
        end_dt = datetime.fromtimestamp(end_timestamp, UTC)

        # Get bucket size for time series
        bucket_seconds = CAPTURE_STATS_BUCKET_SIZES.get(
            period, CAPTURE_STATS_DEFAULT_BUCKET
        )

        # Get time series data
        time_series = await self.capture_stats_service.get_time_series(
            camera=camera,
            interval=interval,
            since_timestamp=since_timestamp,
            until_timestamp=end_timestamp,
            bucket_seconds=bucket_seconds,
        )

        # Prepare chart data
        duration_data = []
        size_data = []
        for item in time_series:
            duration_data.append(
                {
                    "timestamp": item["timestamp"],
                    "value": item["avg_duration_ms"],
                    "count": item["total_count"],
                    "cameras": {
                        k: v["duration_ms"] for k, v in item["cameras"].items()
                    },
                }
            )
            size_data.append(
                {
                    "timestamp": item["timestamp"],
                    "value": item["avg_file_size"],
                    "count": item["total_count"],
                    "cameras": {k: v["file_size"] for k, v in item["cameras"].items()},
                }
            )

        # Get success/failure stats and timeseries
        sf_stats = await self.capture_stats_service.get_success_failure(
            camera=camera,
            interval=interval,
            since_timestamp=since_timestamp,
            until_timestamp=end_timestamp,
        )
        sf_timeseries = await self.capture_stats_service.get_success_failure_timeseries(
            camera=camera,
            interval=interval,
            since_timestamp=since_timestamp,
            until_timestamp=end_timestamp,
            bucket_seconds=bucket_seconds,
        )

        # Prepare success/failure chart data
        success_data = [[item["timestamp"], item["success"]] for item in sf_timeseries]
        failure_data = [[item["timestamp"], item["failed"]] for item in sf_timeseries]

        # Get camera breakdown
        camera_breakdown = []
        if not camera:
            camera_breakdown = await self.capture_stats_service.get_camera_breakdown(
                interval=interval,
                since_timestamp=since_timestamp,
                until_timestamp=end_timestamp,
            )

        # Get filtered average stats
        avg_stats = await self.capture_stats_service.get_averages(
            camera=camera,
            interval=interval,
            since_timestamp=since_timestamp,
            until_timestamp=end_timestamp,
        )

        # Pre-calculate percentage for camera breakdown bars
        max_count = camera_breakdown[0]["count"] if camera_breakdown else 1
        for item in camera_breakdown:
            item["percentage"] = (
                round(item["count"] / max_count * 100) if max_count > 0 else 0
            )

        def _chart_url(target_offset: int) -> str:
            """Build a chart-navigation URL carrying the current period and filters."""
            query = urlencode(
                {
                    key: value
                    for key, value in (
                        ("period", period),
                        ("offset", target_offset),
                        ("camera", camera),
                        ("interval", interval),
                    )
                    if value or key == "offset"
                }
            )
            return f"{self.path('cameras.capture_stats_charts')}?{query}"

        return {
            "duration_data": duration_data,
            "size_data": size_data,
            "success_data": success_data,
            "failure_data": failure_data,
            "sf_stats": sf_stats,
            "camera_breakdown": camera_breakdown,
            "avg_duration_ms": int(round(avg_stats["avg_duration_ms"])),
            "avg_file_size_kb": int(round(avg_stats["avg_file_size"] / 1024)),
            "period": period,
            "offset": offset,
            "camera": camera,
            "interval": interval,
            "start_dt": start_dt,
            "end_dt": end_dt,
            "can_navigate_back": can_navigate_back,
            "can_navigate_forward": can_navigate_forward,
            # The view assembles the navigation URLs; the template renders them
            # (fw.no_template_logic). urlencode also escapes the filter values.
            "chart_prev_url": _chart_url(offset - 1),
            "chart_next_url": _chart_url(offset + 1),
            "chart_reset_url": _chart_url(0),
        }

    async def get_camera_panel_context(self, camera_id: str) -> dict[str, Any]:
        """Get data for camera detail panel."""
        camera = await self.camera_service.get_by_id(camera_id)
        if not camera:
            return {
                "camera": None,
                "latest_capture": None,
                "stats": {},
                "images_url": None,
                "timelapses_url": None,
                "latest_capture_url": None,
                "latest_capture_thumbnail_url": "",
            }

        latest_capture = await self.capture_service.get_latest_by_camera(
            camera.camera_id
        )
        fetch_settings = await self.settings_service.get_fetch_settings()
        global_intervals = fetch_settings.get_intervals()
        stats = await self.camera_service.get_stats(
            camera.camera_id,
            global_intervals=global_intervals,
            latitude=fetch_settings.latitude,
            longitude=fetch_settings.longitude,
        )

        return {
            "camera": camera,
            "latest_capture": latest_capture,
            "stats": stats,
            "latest_capture_thumbnail_url": self._latest_thumbnail(
                camera.safe_name, latest_capture
            ),
            # The view assembles URLs; the template renders them (fw.no_template_logic).
            # camera_id (the Protect UUID), NOT safe_name: every browse filter queries
            # Capture.camera_id / Timelapse.camera_id, and the filter dropdowns already send
            # the UUID. Sending safe_name here matched zero rows, so both links returned an
            # empty list. safe_name is not unique and changes on a rename; the UUID does not.
            "images_url": with_query(
                self.path("images.images_page"), camera=camera.camera_id
            ),
            "timelapses_url": with_query(
                self.path("timelapses.timelapses_page"), camera=camera.camera_id
            ),
            "camera_settings_url": str(
                self.path("cameras.camera_settings_panel", camera_id=camera.camera_id)
            ),
            "camera_delete_url": str(
                self.path("cameras.delete_camera", camera_id=camera.camera_id)
            ),
        }

    async def get_camera_detail_context(self, safe_name: str) -> dict[str, Any]:
        """Get data for camera detail page."""
        camera = await self.camera_service.get_by_safe_name(safe_name)
        if not camera:
            return {
                "camera": None,
                "latest_capture": None,
                "stats": {},
                "latest_capture_thumbnail_url": "",
            }

        latest_capture = await self.capture_service.get_latest_by_camera(
            camera.camera_id
        )
        fetch_settings = await self.settings_service.get_fetch_settings()
        global_intervals = fetch_settings.get_intervals()
        stats = await self.camera_service.get_stats(
            camera.camera_id,
            global_intervals=global_intervals,
            latitude=fetch_settings.latitude,
            longitude=fetch_settings.longitude,
        )

        return {
            "camera": camera,
            "latest_capture": latest_capture,
            "stats": stats,
            "latest_capture_thumbnail_url": self._latest_thumbnail(
                camera.safe_name, latest_capture
            ),
            "cameras_url": str(self.path("cameras.cameras_page")),
            # Route knowledge lives in ONE place (fw.url_assembly_in_view). These also carry
            # camera_id, not safe_name: the browse filters query Capture/Timelapse.camera_id,
            # so the old safe_name links matched nothing.
            "images_url": with_query(
                self.path("images.images_page"), camera=camera.camera_id
            ),
            "timelapses_url": with_query(
                self.path("timelapses.timelapses_page"), camera=camera.camera_id
            ),
            "latest_capture_url": (
                str(
                    self.path(
                        "images.get_image_file",
                        camera=camera.safe_name,
                        interval=latest_capture.interval,
                        timestamp=latest_capture.timestamp,
                    )
                )
                if latest_capture
                else None
            ),
        }

    async def save_fetch_settings(
        self,
        *,
        authorize: Callable[[AsyncSession], Awaitable[object]],
        enabled: str | None,
        intervals: list[int] | None,
        default_capture_method: str,
        default_rtsp_quality: str,
        api_key: str | None,
        base_url: str | None,
        username: str | None,
        password: str | None,
        remove_api_key: str | None,
        remove_password: str | None,
        verify_ssl: str | None,
        max_retries: int | None,
        retry_delay: int | None,
        request_timeout: int | None,
        rate_limit: int | None,
        rate_limit_buffer: float | None,
        min_offset_seconds: int | None,
        max_offset_seconds: int | None,
        camera_refresh_interval: int | None,
        high_quality_snapshots: str | None,
        rtsp_output_format: str | None,
        png_compression_level: int | None,
        rtsp_capture_timeout: int | None,
        latitude: float | None,
        longitude: float | None,
        reactivate_cameras: list[str] | None,
    ) -> tuple[bool, str, int | None, bool]:
        """Build the settings payload from raw form values, save, and re-enable toggled cameras.

        `authorize(db)` runs in the save's own transaction and raises when the session has ended.
        Returns (success, message, cameras_synced, reactivated).
        """
        try:
            form = FetchSettingsForm.model_validate(
                {
                    "enabled": enabled,
                    "intervals": intervals,
                    "default_capture_method": default_capture_method,
                    "default_rtsp_quality": default_rtsp_quality,
                    "api_key": api_key,
                    "base_url": base_url,
                    "username": username,
                    "password": password,
                    "remove_api_key": remove_api_key,
                    "remove_password": remove_password,
                    "verify_ssl": verify_ssl,
                    "max_retries": max_retries,
                    "retry_delay": retry_delay,
                    "request_timeout": request_timeout,
                    "rate_limit": rate_limit,
                    "rate_limit_buffer": rate_limit_buffer,
                    "min_offset_seconds": min_offset_seconds,
                    "max_offset_seconds": max_offset_seconds,
                    "camera_refresh_interval": camera_refresh_interval,
                    "high_quality_snapshots": high_quality_snapshots,
                    "rtsp_output_format": rtsp_output_format,
                    "png_compression_level": png_compression_level,
                    "rtsp_capture_timeout": rtsp_capture_timeout,
                    "latitude": latitude,
                    "longitude": longitude,
                }
            )
        except ValidationError as e:
            return False, validation_message(e), None, False
        update_data = form.to_update()

        success, message, cameras_synced = await self.update_fetch_settings(
            update_data,
            reactivate_cameras=reactivate_cameras or (),
            authorize=authorize,
        )

        if not success:
            return success, message, cameras_synced, False

        # Field names only: the payload carries the Protect API key and password.
        logger.info(
            "Updated fetch settings",
            extra={"fields": sorted(update_data), "cameras_synced": cameras_synced},
        )
        return success, message, cameras_synced, bool(reactivate_cameras)

    async def save_camera_settings(
        self,
        camera_id: str,
        *,
        capture_method: str,
        rtsp_quality: str,
        enabled_intervals: list[int] | None,
        is_active: str | None,
        capture_times: str | None,
        capture_start: str | None,
        capture_end: str | None,
        minutes_before_sunrise: int | None,
        minutes_after_sunset: int | None,
    ) -> tuple[bool, str]:
        """Validate the per-camera settings form and save it.

        Capture times the form leaves out keep what is stored, and are checked with the rest: the
        interval, the start and the end have to work together, whichever of them changed.
        """
        stored = await self.camera_service.get_by_id(camera_id)
        if stored is None:
            return False, "Camera not found"
        try:
            form = CameraSettingsForm.model_validate(
                {
                    "capture_method": capture_method,
                    "rtsp_quality": rtsp_quality,
                    "is_active": is_active,
                    "enabled_intervals": enabled_intervals,
                    "capture_times": (capture_times or "").strip()
                    or stored.capture_times,
                    "capture_start": (capture_start or "").strip()
                    or stored.capture_start,
                    "capture_end": (capture_end or "").strip() or stored.capture_end,
                    "minutes_before_sunrise": minutes_before_sunrise,
                    "minutes_after_sunset": minutes_after_sunset,
                }
            )
        except ValidationError as e:
            return False, validation_message(e)
        if form.capture_times is CaptureTimesKind.SOLAR:
            site = await self.settings_service.get_fetch_settings()
            if site.latitude is None:
                return (
                    False,
                    "Not saved: set the location in Capture Settings first, "
                    "so sunrise and sunset can be worked out.",
                )
        update_data = form.to_update()
        success, message = await self.update_camera_settings(camera_id, update_data)
        if success:
            logger.info(
                "Updated camera settings",
                extra={"camera_id": camera_id, "update_data": update_data},
            )
        return success, message

    async def test_protect_connection(self) -> dict[str, Any]:
        """Verify the configured Protect username/password by pulling one recent snapshot.

        Returns template context: {"ok": bool, "message"/"error": str}. Its inputs are read in
        owned, committed transactions so the request's own session holds no lock across the
        console call.
        """
        (
            base_url,
            username,
            password,
            verify_ssl,
        ) = await self.settings_service.read_protect_credentials_owned()

        if not base_url:
            return {
                "ok": False,
                "error": "Base URL is not set. Save the API connection first.",
            }
        if not username or not password:
            return {"ok": False, "error": "Username and password required."}

        cameras = await self.camera_service.get_active_owned()
        if not cameras:
            return {
                "ok": False,
                "error": "No cameras to test against. Discover cameras first.",
            }
        test_camera = cameras[0]

        # Try a historical snapshot a minute ago (recording-write lag means now() can 404)
        ts = datetime.now(UTC) - timedelta(minutes=1)

        try:
            async with ProtectClient(
                base_url=base_url,
                username=username,
                password=password,
                verify_ssl=verify_ssl,
            ) as pc:
                jpg = await pc.historical_snapshot(test_camera.camera_id, ts)
            logger.info(
                "Protect connection test OK",
                extra={"camera": test_camera.name, "bytes": len(jpg)},
            )
            return {
                "ok": True,
                "message": f"Connected. Pulled {len(jpg):,} bytes from {test_camera.name}.",
            }
        except ProtectAuthError as e:
            logger.warning(
                "Protect connection test failed (auth)",
                extra={"error_type": type(e).__name__},
                exc_info=True,
            )
            return {"ok": False, "error": f"Auth failed: {str(e)[:200]}"}
        except ProtectRequestError as e:
            logger.warning(
                "Protect connection test failed (request)",
                extra={"error_type": type(e).__name__},
                exc_info=True,
            )
            return {"ok": False, "error": f"Request failed: {str(e)[:200]}"}
        except Exception as e:
            logger.exception(
                "Protect connection test failed",
                extra={"error_type": type(e).__name__, "type": type(e).__name__},
            )
            return {
                "ok": False,
                "error": f"Error ({type(e).__name__}): {shown_error(e)[:200]}",
            }

    async def update_fetch_settings(
        self,
        update_data: dict[str, Any],
        *,
        reactivate_cameras: Sequence[str],
        authorize: Callable[[AsyncSession], Awaitable[object]],
    ) -> tuple[bool, str, int | None]:
        """Update fetch settings and sync cameras if API configured.

        Returns (success, message, cameras_synced).
        cameras_synced is None if no API settings, -1 on connection error, or count on success.
        """
        try:
            # Persist settings in their OWN committed transaction so the FetchService worker
            # (a separate session) reads the new values before sync_cameras() runs (§5e
            # cross-process read). This view stays transaction-agnostic (fw.no_redundant_commit).
            # The effective API config comes back from the save's own session: this request's
            # session must run nothing before sync_cameras() opens another, or that session waits
            # for the write lock this one would hold.
            api_config = await self.settings_service.save_fetch_settings_durable(
                update_data,
                reactivate_cameras=reactivate_cameras,
                authorize=authorize,
            )
            if not api_config["has_base_url"] or not api_config["has_api_key"]:
                return True, "Settings saved.", None

            # Sync cameras using FetchService
            fetch_service = FetchService()
            try:
                synced = await fetch_service.sync_cameras()
            finally:
                await fetch_service.close()

            if synced >= 0:
                return (
                    True,
                    f"Settings saved. Connected! Found {synced} camera(s).",
                    synced,
                )
            else:
                return True, "Settings saved, but connection failed.", synced

        except SettingsRefusedError as e:
            # Refused before the write: nothing was saved and nothing was sent.
            return False, str(e), None
        except HTTPException:
            raise  # the session ended before the save: the error page answers
        except Exception as e:
            logger.exception(
                "Error updating fetch settings", extra={"error_type": type(e).__name__}
            )
            return False, shown_error(e), None

    async def update_camera_settings(
        self, camera_id: str, update_data: dict[str, Any]
    ) -> tuple[bool, str]:
        """Update camera settings."""
        try:
            camera = await self.camera_service.get_by_id(camera_id)
            if not camera:
                return False, "Camera not found"

            await self.camera_service.update_settings(camera_id, update_data)
            return True, f"Settings saved for {camera.name}"
        except Exception as e:
            logger.exception(
                "Error updating camera settings",
                extra={"camera_id": camera_id, "error_type": type(e).__name__},
            )
            return False, shown_error(e)

    async def run_capability_detection(self, camera_id: str) -> dict[str, Any] | None:
        """Load CameraManager settings and run capability detection for a camera.

        Every read and the result's write run in owned, committed transactions, so the request's
        own session holds no lock across the probe to the camera.
        """
        cm_settings = await self.settings_service.read_camera_manager_settings_owned()
        async with CameraManager(cm_settings) as manager:
            capabilities = await self.detect_camera_capabilities(camera_id, manager)
        if capabilities is not None:
            logger.info(
                "Capability detection complete",
                extra={"camera_id": camera_id, "capabilities": capabilities},
            )
        return capabilities

    async def detect_camera_capabilities(
        self, camera_id: str, camera_manager: CameraManager
    ) -> dict[str, Any] | None:
        """Run capability detection for a camera."""
        camera = await self.camera_service.get_by_id_owned(camera_id)
        if not camera:
            return None

        if not camera.is_connected:
            return None

        # Run capability detection
        capabilities = await camera_manager.detect_camera_capabilities(
            _api_camera(camera)
        )

        # Update camera with detection results
        await self.camera_service.update_capability_detection_owned(
            camera_id,
            api_max_resolution=capabilities.get("api_max_resolution"),
            rtsp_max_resolution=capabilities.get("rtsp_max_resolution"),
            recommended_method=capabilities.get("recommended_method"),
        )

        return capabilities

    async def get_camera_preview_context(
        self, camera_id: str, *, allowed: bool
    ) -> tuple[dict[str, Any], int]:
        """What the camera sees right now, for the preview window, and the response's status.

        The picture travels inside the page and is kept nowhere. The camera and the
        connection are read in owned transactions: none is open while the console answers.
        """
        camera = await self.camera_service.get_by_id_owned(camera_id)
        context: dict[str, Any] = {
            "camera_name": camera.name if camera else "Camera",
            "picture_url": None,
            "taken_at": None,
            "resolution": None,
            "stream_failed": False,
            "error": None,
            "preview_url": str(
                self.path("cameras.camera_preview", camera_id=camera_id)
            ),
        }
        if camera is None:
            return {**context, "error": "Camera not found."}, 404
        if not allowed:
            return {
                **context,
                "error": "Too many previews. Wait a minute, then try again.",
            }, 429
        cm_settings = await self.settings_service.read_camera_manager_settings_owned()
        try:
            async with CameraManager(cm_settings) as manager:
                preview = await manager.preview(_api_camera(camera))
        except SnapshotError as e:
            return {**context, "error": f"No picture from this camera: {e}."}, 200
        return {
            **context,
            "picture_url": f"data:image/jpeg;base64,{base64.b64encode(preview.picture).decode()}",
            "taken_at": datetime.now(UTC),
            "resolution": f"{preview.width} × {preview.height}",
            "stream_failed": preview.stream_failed,
        }, 200

    async def delete_camera(self, camera_id: str) -> tuple[bool, str]:
        """Delete a camera.

        Returns (success, message).
        """
        try:
            camera = await self.camera_service.get_by_id(camera_id)
            if not camera:
                return False, "Camera not found"

            camera_name = camera.name
            deleted = await self.camera_service.delete(camera_id)

            if deleted:
                logger.info(
                    "Deleted camera",
                    extra={"camera_id": camera_id, "camera_name": camera_name},
                )
                return True, f"Deleted camera: {camera_name}"
            else:
                return False, "Failed to delete camera"
        except Exception as e:
            logger.exception(
                "Error deleting camera",
                extra={"camera_id": camera_id, "error_type": type(e).__name__},
            )
            return False, shown_error(e)

    async def get_camera_cards_context(self) -> dict[str, Any]:
        """Get data for the cameras page's card grid.

        Moved here from the retired DashboardViewService: it was the only method of
        that class still reachable, and the page it serves is this one.
        """
        # The ones capture is turned off for come last.
        cameras = [
            *await self.camera_service.get_active(),
            *await self.camera_service.get_inactive(),
        ]
        latest_captures = await self.capture_service.get_latest_captures_all()
        capture_stats = await self.capture_stats_service.get_stats()
        recent_failures = await self.capture_service.get_recent_failures(limit=10)

        fetch_settings = await self.settings_service.get_fetch_settings()
        global_intervals = fetch_settings.get_intervals()

        # One batched call, not one per camera: this renders the cameras page, so the old
        # per-card `get_stats` was 6 queries x N cameras against a captures table with
        # hundreds of thousands of rows.
        stats_by_camera = await self.camera_service.get_stats_bulk(
            [c.camera_id for c in cameras],
            global_intervals=global_intervals,
            latitude=fetch_settings.latitude,
            longitude=fetch_settings.longitude,
        )

        camera_cards = []
        for camera in cameras:
            latest = latest_captures.get(camera.camera_id)
            camera_cards.append(
                {
                    "camera": camera,
                    "latest_capture": latest,
                    "has_thumbnail": latest is not None,
                    "is_capturing": _is_capturing(camera, fetch_settings),
                    "resumes_at": _resumes_at(camera, fetch_settings),
                    "stats": stats_by_camera.get(camera.camera_id, {}),
                    "urls": build_camera_card_urls(
                        self.path,
                        camera.camera_id,
                        thumbnail=self._latest_thumbnail(camera.safe_name, latest),
                    ),
                }
            )

        return {
            "camera_cards": camera_cards,
            "page_urls": {
                "fetch_settings": str(self.path("cameras.fetch_settings_panel")),
                "capture_stats": str(self.path("cameras.capture_stats_panel")),
                "camera_list": str(self.path("cameras.camera_list_partial")),
            },
            # post-db-filter: counted off the camera list the page already loaded and shows (added 2026-10-30)
            "total_cameras": len(cameras),
            # post-db-filter: counts the uncapped list the page draws its cards from (added 2026-12-23)
            "connected_cameras": sum(1 for c in cameras if c.is_connected),
            "total_captures": capture_stats.total_captures,
            "successful_captures": capture_stats.successful_captures,
            "failed_captures": capture_stats.failed_captures,
            "recent_failures": recent_failures,
        }
