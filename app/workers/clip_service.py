"""The clip worker: close finished events, export their footage from Protect, prune old clips.

Every step is its own short transaction and no transaction is open during a download. All state is
in the database, so a restart resumes: a window that ended while the app was down is still in
Protect's recordings, and a clip caught mid-export goes back in the queue.
"""

import asyncio
import logging
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.clients.protect_client import ProtectAuthError, ProtectClient
from app.core import config
from app.crud.clip_crud import clip_crud
from app.db.database import get_db_context
from app.models.enum_model import ClipStatus
from app.schemas.clip_schema import ClipExport
from app.services.core.clip_core_service import ClipCoreService
from app.services.core.settings_core_service import SettingsCoreService
from app.utils import async_fs
from app.utils.timezones import to_display

logger = logging.getLogger(__name__)

POLL_SECONDS = 5
PRUNE_INTERVAL = timedelta(hours=1)
# The wait after each failed attempt; the last repeats. Together most of a day, so a Protect update,
# a restart or a storage outage delays a clip instead of losing it.
RETRY_MINUTES = (1, 5, 15, 60, 180, 360, 720)
# How long to leave Protect alone after it refused a sign-in: it limits them.
SIGN_IN_PAUSE = timedelta(minutes=5)
_REFUSED = "Protect refused the account. Check its username, password and permissions"
# The sign-in answers that hold for every clip, and what the page says about them.
_PAUSES = {
    401: _REFUSED,
    403: _REFUSED,
    429: "Protect is limiting sign-ins. The export is tried again shortly",
}
# Protect answers a stretch it holds no footage for with a tiny, empty file.
MIN_CLIP_BYTES = 300


class ClipExportError(Exception):
    """An export that produced no usable footage. Its text is shown on the page."""


async def read_protect_credentials() -> tuple[str, str, str, bool]:
    """The Protect account in effect, read in a transaction that ends before any call to it."""
    async with get_db_context(read_only=True) as db:
        return await SettingsCoreService(db).get_protect_credentials()


def clip_file(export: ClipExport) -> Path:
    """Where a clip is saved, relative to the clip folder: by local date and camera, never by anything a caller sent."""
    started = to_display(export.start_at)
    name = f"{export.camera_safe_name}_{started:%Y%m%d_%H%M%S}_{export.clip_id[:8]}.mp4"
    return Path(f"{started:%Y/%m/%d}") / name


class ClipService:
    """The background loop."""

    def __init__(self) -> None:
        self.running = False
        self._pruned_at: datetime | None = None
        self._requeued = False
        # One signed-in client for as long as the credentials stand: Protect limits logins.
        self._client: ProtectClient | None = None
        self._credentials: tuple[str, str, str, bool] | None = None
        self._refused_at: datetime | None = None

    async def start(self) -> None:
        """Run until stopped."""
        self.running = True
        logger.info("Clip service started")
        try:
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
        finally:
            await self._close_client()

    async def stop(self) -> None:
        """Stop after the current step."""
        self.running = False
        logger.info("Clip service stopped")

    async def run_once(self) -> bool:
        """Close due events and export at most one clip. True when a clip was attempted."""
        try:
            return await self._step()
        except Exception:
            # The clip in hand may still be marked as exporting. This loop is the only one that
            # claims, so the next step can put it back.
            self._requeued = False
            raise

    async def _step(self) -> bool:
        """One step of the loop."""
        now = datetime.now(UTC)
        if not self._requeued:
            # After a start or a failed step, the two that leave a clip mid-export.
            async with get_db_context() as db:
                await clip_crud.requeue_interrupted(db)
            self._requeued = True
        async with get_db_context() as db:
            await ClipCoreService(db).close_due(now)
        if self._pruned_at is None or now - self._pruned_at > PRUNE_INTERVAL:
            async with get_db_context() as db:
                pruned = await ClipCoreService(db).prune(now)
            # A batch a step until none is left, then not for a while.
            self._pruned_at = None if pruned else now
        if await self._signed_out(now):
            return False
        async with get_db_context() as db:
            clip = await clip_crud.claim_next(db, now)
            export = ClipExport.model_validate(clip) if clip else None
        if export is None:
            return False
        await self._export(export)
        return True

    async def _export(self, export: ClipExport) -> None:
        """Export one claimed clip and record how it went."""
        file_path = clip_file(export)
        target = config.CLIP_OUTPUT_PATH / file_path
        partial = target.with_suffix(".part")
        try:
            await self._download(export, partial)
            stat = await async_fs.path_stat(partial)
            if stat.st_size < MIN_CLIP_BYTES:
                raise ClipExportError("Protect has no footage for this time")
            await asyncio.to_thread(partial.replace, target)
        except Exception as exc:
            logger.exception(
                "Clip export failed",
                extra={"clip_id": export.clip_id, "attempt": export.attempts},
            )
            # The disk may be what failed: the clean-up must not stop the failure being recorded.
            with suppress(OSError):
                await async_fs.path_unlink(partial, missing_ok=True)
            await self._record_failure(export, exc)
            return
        async with get_db_context() as db:
            saved = await clip_crud.finish(
                db,
                export.clip_id,
                file_path=str(file_path),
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
        client = await self._protect()
        async with asyncio.timeout(config.CLIP_EXPORT_TIMEOUT_SECONDS):
            await client.historical_video(
                export.camera_id, export.start_at, export.end_at, partial
            )

    async def _signed_out(self, now: datetime) -> bool:
        """Whether Protect just refused these credentials: every clip would be refused too."""
        if self._refused_at is None:
            return False
        if (
            now - self._refused_at < SIGN_IN_PAUSE
            and await read_protect_credentials() == self._credentials
        ):
            return True
        self._refused_at = None
        return False

    async def _protect(self) -> ProtectClient:
        """The signed-in client, replaced when the credentials change."""
        credentials = await read_protect_credentials()
        base_url, username, password, verify_ssl = credentials
        if not (base_url and username and password):
            raise ClipExportError("Protect username and password are not set")
        if self._client is None or credentials != self._credentials:
            await self._close_client()
            self._client = ProtectClient(
                base_url, username, password, verify_ssl=verify_ssl
            )
            self._credentials = credentials
        return self._client

    async def _close_client(self) -> None:
        """Close the client's connections, if it has any."""
        if self._client is not None:
            await self._client.close()
            self._client = None

    async def _record_failure(self, export: ClipExport, exc: Exception) -> None:
        """Queue another attempt, or mark the clip failed after the last one."""
        last = export.attempts >= config.CLIP_MAX_ATTEMPTS
        wait = RETRY_MINUTES[min(export.attempts, len(RETRY_MINUTES)) - 1]
        if isinstance(exc, ClipExportError):
            error = str(exc)
        elif isinstance(exc, ProtectAuthError) and exc.status in _PAUSES:
            self._refused_at = datetime.now(UTC)
            error = _PAUSES[exc.status]
            async with get_db_context() as db:
                await clip_crud.hold_waiting(db, error)
        elif isinstance(exc, TimeoutError):
            error = "The export from Protect took too long"
        else:
            error = "The export from Protect failed. See the log."
        async with get_db_context() as db:
            await clip_crud.set_back(
                db,
                export.clip_id,
                status=ClipStatus.FAILED if last else ClipStatus.PENDING,
                error=error,
                next_attempt_at=datetime.now(UTC) + timedelta(minutes=wait),
            )
