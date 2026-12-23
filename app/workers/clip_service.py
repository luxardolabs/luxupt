"""The clip worker: close finished events, export their footage from Protect, prune old clips.

Every step is its own short transaction and no transaction is open during a download. All state is
in the database, so a restart resumes: a window that ended while the app was down is still in
Protect's recordings, and a clip caught mid-export goes back in the queue.
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.clients.protect_client import ProtectClient
from app.core import config
from app.crud.clip_crud import clip_crud
from app.db.database import get_db_context
from app.models.enum_model import ClipStatus
from app.schemas.clip_schema import ClipExport
from app.services.core._protect_calls_durable import read_protect_credentials
from app.services.core.clip_core_service import ClipCoreService
from app.utils import async_fs
from app.utils.timezones import to_display

logger = logging.getLogger(__name__)

POLL_SECONDS = 5
PRUNE_INTERVAL = timedelta(hours=1)
RETRY_BASE = timedelta(seconds=30)
# Protect answers a stretch it holds no footage for with a tiny, empty file.
MIN_CLIP_BYTES = 300


class ClipExportError(Exception):
    """An export that produced no usable footage. Its text is shown on the page."""


def clip_file(export: ClipExport) -> Path:
    """Where a clip is saved: by local date and camera, never by anything a caller sent."""
    started = to_display(export.start_at)
    name = f"{export.camera_safe_name}_{started:%Y%m%d_%H%M%S}_{export.clip_id[:8]}.mp4"
    return config.CLIP_OUTPUT_PATH / f"{started:%Y/%m/%d}" / name


class ClipService:
    """The background loop."""

    def __init__(self) -> None:
        self.running = False
        self._pruned_at: datetime | None = None

    async def start(self) -> None:
        """Run until stopped."""
        self.running = True
        async with get_db_context() as db:
            requeued = await clip_crud.requeue_interrupted(db)
        logger.info("Clip service started", extra={"requeued": requeued})
        while self.running:
            try:
                worked = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Clip service error")
                worked = False
            if not worked:
                await asyncio.sleep(POLL_SECONDS)

    async def stop(self) -> None:
        """Stop after the current step."""
        self.running = False
        logger.info("Clip service stopped")

    async def run_once(self) -> bool:
        """Close due events and export at most one clip. True when a clip was attempted."""
        now = datetime.now(UTC)
        async with get_db_context() as db:
            await ClipCoreService(db).close_due(now)
        if self._pruned_at is None or now - self._pruned_at > PRUNE_INTERVAL:
            async with get_db_context() as db:
                await ClipCoreService(db).prune(now)
            self._pruned_at = now
        async with get_db_context() as db:
            clip = await clip_crud.claim_next(db, now)
            export = ClipExport.model_validate(clip) if clip else None
        if export is None:
            return False
        await self._export(export)
        return True

    async def _export(self, export: ClipExport) -> None:
        """Export one claimed clip and record how it went."""
        target = clip_file(export)
        partial = target.with_suffix(".part")
        try:
            await self._download(export, partial)
            stat = await async_fs.path_stat(partial)
            if stat.st_size < MIN_CLIP_BYTES:
                raise ClipExportError("Protect has no footage for this time")
            await asyncio.to_thread(partial.replace, target)
        except Exception as exc:
            await async_fs.path_unlink(partial, missing_ok=True)
            await self._record_failure(export, exc)
            return
        async with get_db_context() as db:
            saved = await clip_crud.finish(
                db,
                export.clip_id,
                file_path=str(target),
                file_size=stat.st_size,
                completed_at=datetime.now(UTC),
            )
        if not saved:
            await async_fs.path_unlink(target, missing_ok=True)
            return
        logger.info(
            "Clip saved", extra={"clip_id": export.clip_id, "bytes": stat.st_size}
        )

    async def _download(self, export: ClipExport, partial: Path) -> None:
        """Stream the recording to `partial`, bounded in time."""
        base_url, username, password, verify_ssl = await read_protect_credentials()
        if not (base_url and username and password):
            raise ClipExportError("Protect username and password are not set")
        async with (
            asyncio.timeout(config.CLIP_EXPORT_TIMEOUT_SECONDS),
            ProtectClient(
                base_url, username, password, verify_ssl=verify_ssl
            ) as client,
        ):
            await client.historical_video(
                export.camera_id, export.start_at, export.end_at, partial
            )

    async def _record_failure(self, export: ClipExport, exc: Exception) -> None:
        """Queue another attempt, or mark the clip failed after the last one."""
        last = export.attempts >= config.CLIP_MAX_ATTEMPTS
        if isinstance(exc, ClipExportError):
            error = str(exc)
        elif isinstance(exc, TimeoutError):
            error = "The export from Protect took too long"
        else:
            error = "The export from Protect failed. See the log."
        logger.warning(
            "Clip export failed",
            extra={"clip_id": export.clip_id, "attempt": export.attempts, "last": last},
            exc_info=exc,
        )
        async with get_db_context() as db:
            await clip_crud.set_back(
                db,
                export.clip_id,
                status=ClipStatus.FAILED if last else ClipStatus.PENDING,
                error=error,
                next_attempt_at=datetime.now(UTC)
                + RETRY_BASE * 2 ** (export.attempts - 1),
            )
