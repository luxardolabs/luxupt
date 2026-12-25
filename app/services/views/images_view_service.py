"""Images view service for preparing image browser template data."""

import asyncio
from collections.abc import Sequence
from datetime import date
from typing import Any
from urllib.parse import urlencode

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse

from app.schemas.pagination_schema import build_pagination
from app.services.core.camera_core_service import CameraCoreService
from app.services.core.capture_cleanup_core_service import (
    CaptureCleanupCoreService,
    CapturesChangedError,
    UnfilteredDeleteError,
)
from app.services.core.capture_core_service import CaptureCoreService
from app.services.core.image_core_service import image_service
from app.services.views._camera_options import (
    CaptureIdentity,
    build_camera_options,
    build_date_options,
    thumbnail_url,
)
from app.utils import async_fs
from app.utils.route_paths import route_paths


class ImagesViewService:
    """Prepares data for image browsing pages."""

    def __init__(
        self,
        camera_service: CameraCoreService,
        capture_service: CaptureCoreService,
        cleanup_service: CaptureCleanupCoreService,
        request: Request,
    ):
        """Initialize with core services, and the request every URL is resolved through."""
        self.path = route_paths(request.app)
        self.camera_service = camera_service
        self.capture_service = capture_service
        self.cleanup_service = cleanup_service

    def _page_urls(self) -> dict[str, str]:
        """The image pages' and panels' own endpoints, resolved from route names."""
        return {
            "grid": str(self.path("images.image_grid_partial")),
            "delete_panel": str(self.path("images.delete_images_panel")),
            "delete_preview": str(self.path("images.delete_images_preview")),
        }

    @staticmethod
    def _grid_query_params(
        camera: str | None,
        capture_date: date | None,
        interval: int | None,
        per_page: int,
    ) -> dict[str, str | int | None]:
        """The grid filters each pagination link carries, named as the grid route reads them."""
        return {
            "camera": camera,
            "date": capture_date.isoformat() if capture_date else None,
            "interval": interval,
            "per_page": per_page,
        }

    async def serve_thumbnail(
        self, camera: str, interval: int, capture_date: date, timestamp: int, size: int
    ) -> FileResponse:
        """Resolve a capture thumbnail and build the response for it.

        The view owns the RESPONSE (fw.no_passthrough_view_service): it resolves the path
        via core, tolerates the generation queue still working, and shapes the FileResponse
        with its cache headers. The router just returns what this hands back.
        """
        thumb_path = image_service.build_thumbnail_path(
            camera, interval, capture_date, timestamp, size
        )

        if not await async_fs.path_exists(thumb_path):
            # Thumbnail may still be in the generation queue — wait briefly
            for _ in range(40):
                await asyncio.sleep(0.05)
                if await async_fs.path_exists(thumb_path):
                    break
            else:
                raise HTTPException(status_code=404, detail="Thumbnail not found")

        return FileResponse(
            thumb_path,
            media_type="image/webp",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    async def get_capture_path(
        self, camera_safe_name: str, timestamp: int, interval: int | None = None
    ) -> tuple[str | None, bool]:
        """Get capture file path with path traversal protection.

        Args:
            camera_safe_name: Camera safe name (from URL path)
            timestamp: Capture timestamp
            interval: Capture interval (required to disambiguate when same timestamp exists at multiple intervals)

        Returns:
            Tuple of (file_path, exists_on_disk)
        """
        # Lookup camera to get camera_id for queries. Both reads are owned and committed, so the
        # disk check that follows runs with no transaction open.
        camera = await self.camera_service.get_by_safe_name_owned(camera_safe_name)
        if not camera:
            return None, False

        return await self.capture_service.get_validated_file_path(
            camera.camera_id, timestamp, interval
        )

    def _build_image_cards[C: CaptureIdentity](
        self,
        images: Sequence[C],
        *,
        camera: str | None,
        date_str: str | None,
    ) -> list[dict[str, C | str]]:
        """Each capture paired with its lightbox and thumbnail URLs (fw.url_assembly_in_view).

        Paired rather than handed over as a map keyed by capture id: indexing that map per
        card is a dynamic lookup in the render layer (fw.no_template_logic).

        The card macro used to assemble this itself: three conditional appends, a join, and a
        concat — real logic in the render layer. Each URL carries the active filters so
        lightbox navigation stays inside the current result set, plus the capture's OWN
        interval, because the same timestamp can exist at several intervals — which is why
        this deliberately does NOT take the active interval FILTER: it would be the wrong
        value to put in the URL. urlencode escapes the values; the string concatenation did
        not.
        """
        cards: list[dict[str, C | str]] = []
        for image in images:
            query = urlencode(
                {
                    key: value
                    for key, value in (
                        ("camera", camera),
                        ("date", date_str),
                        ("interval", image.interval),
                    )
                    if value
                }
            )
            lightbox = self.path(
                "images.image_lightbox",
                camera_safe_name=image.camera_safe_name,
                timestamp=image.timestamp,
            )
            lightbox_url = f"{lightbox}?{query}"
            cards.append(
                {
                    "capture": image,
                    "lightbox_url": lightbox_url,
                    "thumbnail_url": thumbnail_url(
                        self.path,
                        camera=image.camera_safe_name,
                        interval=image.interval,
                        capture_date=image.capture_date,
                        timestamp=image.timestamp,
                        size=256,
                    ),
                }
            )
        return cards

    async def get_browser_context(
        self,
        *,
        camera: str | None = None,
        date_str: str | None = None,
        interval: int | None = None,
        page: int = 1,
        per_page: int = 100,
    ) -> dict[str, Any]:
        """Get all data needed for images browser page."""
        # Parse date string if provided
        capture_date = date.fromisoformat(date_str) if date_str else None

        # Get total count for pagination
        total = await self.capture_service.count_by_filters(
            camera=camera,
            capture_date=capture_date,
            interval=interval,
            status="success",
        )

        # Get images with filters and pagination
        skip = (page - 1) * per_page
        images = await self.capture_service.get_by_filters(
            camera=camera,
            capture_date=capture_date,
            interval=interval,
            status="success",
            skip=skip,
            limit=per_page,
        )

        # Get filter options
        cameras = await self.camera_service.get_active()
        available_dates = await self.capture_service.get_available_dates(camera=camera)
        available_intervals = await self.capture_service.get_available_intervals(
            camera=camera
        )

        # Get stats for total storage size
        capture_stats = await self.capture_service.get_capture_stats()
        total_size_gb = round(capture_stats.total_file_size / 1024 / 1024 / 1024, 2)

        return {
            "page_urls": self._page_urls(),
            "images": images,
            "image_cards": self._build_image_cards(
                images, camera=camera, date_str=date_str
            ),
            "cameras": cameras,
            "camera_options": build_camera_options(cameras),
            "available_dates": available_dates,
            "available_date_options": build_date_options(available_dates),
            "available_intervals": available_intervals,
            "total_size_gb": total_size_gb,
            "filters": {
                "camera": camera,
                "date": capture_date,
                "interval": interval,
            },
            "pagination": build_pagination(page=page, per_page=per_page, total=total),
            "query_params": self._grid_query_params(
                camera, capture_date, interval, per_page
            ),
        }

    async def get_image_grid_context(
        self,
        *,
        camera: str | None = None,
        date_str: str | None = None,
        interval: int | None = None,
        page: int = 1,
        per_page: int = 100,
    ) -> dict[str, Any]:
        """Get data for image grid partial (HTMX)."""
        # Parse date string if provided
        capture_date = date.fromisoformat(date_str) if date_str else None

        # Get total count for pagination
        total = await self.capture_service.count_by_filters(
            camera=camera,
            capture_date=capture_date,
            interval=interval,
            status="success",
        )

        # Get images with filters and pagination
        skip = (page - 1) * per_page
        images = await self.capture_service.get_by_filters(
            camera=camera,
            capture_date=capture_date,
            interval=interval,
            status="success",
            skip=skip,
            limit=per_page,
        )

        return {
            "page_urls": self._page_urls(),
            "images": images,
            "image_cards": self._build_image_cards(
                images, camera=camera, date_str=date_str
            ),
            "filters": {
                "camera": camera,
                "date": capture_date,
                "interval": interval,
            },
            "pagination": build_pagination(page=page, per_page=per_page, total=total),
            "query_params": self._grid_query_params(
                camera, capture_date, interval, per_page
            ),
        }

    async def get_lightbox_context(
        self,
        camera_safe_name: str,
        timestamp: int,
        *,
        filter_camera: str | None = None,
        date_str: str | None = None,
        interval: int | None = None,
    ) -> dict[str, Any]:
        """Get lightbox context with current image and prev/next for navigation."""
        # Parse date string if provided
        capture_date = date.fromisoformat(date_str) if date_str else None

        # Lookup camera to get camera_id for queries
        camera = await self.camera_service.get_by_safe_name(camera_safe_name)
        if not camera:
            return {
                "image": None,
                "image_url": None,
                "prev_image": None,
                "next_image": None,
                "prev_url": None,
                "next_url": None,
            }

        camera_id = camera.camera_id

        # Get the current image (include interval to handle same-timestamp different-interval captures)
        image = await self.capture_service.get_by_camera_and_timestamp(
            camera_id,
            timestamp,
            interval=interval,
        )

        if not image:
            return {
                "image": None,
                "image_url": None,
                "prev_image": None,
                "next_image": None,
                "prev_url": None,
                "next_url": None,
            }

        # Get prev/next images respecting filters
        prev_image = await self.capture_service.get_adjacent_image(
            camera_id=camera_id,
            timestamp=timestamp,
            current_id=image.id,
            direction="prev",
            filter_camera=filter_camera,
            capture_date=capture_date,
            interval=interval,
        )

        next_image = await self.capture_service.get_adjacent_image(
            camera_id=camera_id,
            timestamp=timestamp,
            current_id=image.id,
            direction="next",
            filter_camera=filter_camera,
            capture_date=capture_date,
            interval=interval,
        )

        # The view assembles the navigation URLs; the template renders them
        # (fw.no_template_logic). Each URL carries the image's OWN interval so navigation is
        # unambiguous, plus whatever filters are active. urlencode escapes the values, which
        # the previous string concatenation in the template did not.
        def _nav_url(safe_name: str, timestamp: int, target_interval: int) -> str:
            query = urlencode(
                {
                    key: value
                    for key, value in (
                        ("camera", filter_camera),
                        ("date", date_str),
                        ("interval", target_interval),
                    )
                    if value
                }
            )
            content = self.path(
                "images.image_lightbox_content",
                camera_safe_name=safe_name,
                timestamp=timestamp,
            )
            return f"{content}?{query}"

        return {
            "image": image,
            "image_url": str(
                self.path(
                    "images.get_image_file",
                    camera=image.camera_safe_name,
                    interval=str(image.interval),
                    timestamp=str(image.timestamp),
                )
            ),
            "prev_image": prev_image,
            "next_image": next_image,
            "prev_url": (
                _nav_url(
                    prev_image.camera_safe_name,
                    prev_image.timestamp,
                    prev_image.interval,
                )
                if prev_image
                else None
            ),
            "next_url": (
                _nav_url(
                    next_image.camera_safe_name,
                    next_image.timestamp,
                    next_image.interval,
                )
                if next_image
                else None
            ),
        }

    async def get_delete_panel_context(self) -> dict[str, Any]:
        """Get context for the image deletion panel including initial preview."""
        camera_ids = await self.capture_service.get_available_cameras()
        dates = await self.capture_service.get_available_dates()
        intervals = await self.capture_service.get_available_intervals()

        # Get camera objects for display names
        all_cameras = await self.camera_service.get_all()
        camera_map = {c.camera_id: c for c in all_cameras}

        # Build camera options with value/label for dropdowns
        camera_options = [
            {
                "value": cid,
                "label": camera_map[cid].safe_name.replace("_", " ")
                if cid in camera_map
                else cid,
            }
            for cid in camera_ids
        ]

        # Get initial preview (all images, no filters)
        preview_data = await self.cleanup_service.get_deletion_preview()

        return {
            "page_urls": self._page_urls(),
            "cameras": camera_options,
            "available_dates": dates,
            "available_date_options": build_date_options(dates),
            "available_intervals": intervals,
            # Initial preview data
            "preview": preview_data.get("preview", []),
            "total_count": preview_data.get("total_count", 0),
            "total_size": preview_data.get("total_size", 0),
            "filters": {"camera": None, "date": None, "interval": None},
            "delete_url": None,
        }

    def _delete_url(
        self,
        camera: str | None,
        capture_date: date | None,
        interval: int | None,
        total_count: int,
        timestamp_sum: int,
    ) -> str | None:
        """The delete request for this preview, None when no filter narrows it or nothing matches.

        It carries the count and timestamp sum shown, so a delete refuses a set changed since.
        """
        query: dict[str, Any] = {
            key: value
            for key, value in (
                ("camera", camera),
                ("date", capture_date),
                ("interval", interval),
            )
            if value
        }
        if not query or not total_count:
            return None
        query["expected_count"] = total_count
        query["expected_timestamp_sum"] = timestamp_sum
        return f"{self.path('images.delete_images')}?{urlencode(query)}"

    async def get_deletion_preview(
        self,
        *,
        camera: str | None = None,
        date_str: str | None = None,
        interval: int | None = None,
    ) -> dict[str, Any]:
        """Get preview of what would be deleted with cascading filter options.

        Args:
            camera: camera_id (UUID) from dropdown.
        """
        # Parse date string if provided
        capture_date = date.fromisoformat(date_str) if date_str else None

        # Get filtered dropdown options based on current selections
        # Cameras: always show all available
        camera_ids = await self.capture_service.get_available_cameras()

        # Get camera objects for display names
        all_cameras = await self.camera_service.get_all()
        camera_map = {c.camera_id: c for c in all_cameras}

        # Build camera options with value/label for dropdowns
        camera_options = [
            {
                "value": cid,
                "label": camera_map[cid].safe_name.replace("_", " ")
                if cid in camera_map
                else cid,
            }
            for cid in camera_ids
        ]

        # Dates: filter by selected camera. A date or interval the new options lack falls back to
        # All, as its dropdown does, so the rows shown always match the filters shown. That widens
        # what was asked for, so it offers no delete until the user picks again.
        chosen = (date_str or None, interval or None)
        dates = await self.capture_service.get_available_dates(camera=camera)
        if capture_date not in dates:
            capture_date = None
        # Intervals: filter by selected camera and date
        intervals = await self.capture_service.get_available_intervals(
            camera=camera, capture_date=capture_date
        )
        if interval not in intervals:
            interval = None

        result = await self.cleanup_service.get_deletion_preview(
            camera=camera,
            capture_date=capture_date,
            interval=interval,
        )

        return {
            **result,
            "cameras": camera_options,
            "available_dates": dates,
            "available_date_options": build_date_options(dates),
            "available_intervals": intervals,
            "filters": {
                "camera": camera,
                "date": capture_date,
                "interval": interval,
            },
            # The template was hand-assembling this query string with chained `~` and
            # inline conditionals — real logic in the render layer (fw.no_template_logic).
            # urlencode also escapes the values, which the concatenation did not.
            "delete_url": (
                self._delete_url(
                    camera,
                    capture_date,
                    interval,
                    result.get("total_count", 0),
                    result.get("timestamp_sum", 0),
                )
                if (capture_date and capture_date.isoformat(), interval or None)
                == chosen
                else None
            ),
        }

    async def delete_images(
        self,
        *,
        camera: str | None = None,
        date_str: str | None = None,
        interval: int | None = None,
        expected_count: int | None = None,
        expected_timestamp_sum: int | None = None,
    ) -> dict[str, Any]:
        """Delete images matching filters including files, thumbnails, and DB records."""
        # Parse date string if provided
        capture_date = date.fromisoformat(date_str) if date_str else None

        changed = (
            "The images changed since this preview. If capture is still running, wait for it or "
            "stop it, then check the preview and try again."
        )
        if expected_count is None or expected_timestamp_sum is None:
            return {"refused": changed}
        try:
            result = await self.cleanup_service.delete_by_filters(
                camera=camera,
                capture_date=capture_date,
                interval=interval,
                expected_count=expected_count,
                expected_timestamp_sum=expected_timestamp_sum,
            )
        except UnfilteredDeleteError:
            return {"refused": "Choose a camera, date or interval first."}
        except CapturesChangedError:
            return {"refused": changed}
        return {"refused": None, **result}
