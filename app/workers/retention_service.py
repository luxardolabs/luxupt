"""Removes history past its retention age: nightly in the background, or once from the CLI.

Every batch is its own short transaction, with a pause after it, so captures and pages carry on
during a removal of any size. It can stop at any point: what is left is removed the next time.
"""

import asyncio
import logging
from datetime import UTC, date, datetime, timedelta
from typing import Any

from app.core import config
from app.db.database import get_db_context
from app.schemas.retention_schema import PruneCounts
from app.services.core.retention_core_service import RetentionCoreService
from app.utils.capture_files import (
    delete_images,
    delete_thumbnails,
    images_are_away,
)
from app.utils.timezones import business_day

logger = logging.getLogger(__name__)

BATCH_ROWS = 500
# The write lock is free for at least this long between batches.
PAUSE_SECONDS = 0.05
CHECK_SECONDS = 3600
LOG_EVERY_BATCHES = 100


class PruneRefusedError(RuntimeError):
    """The removal stopped; the message says why, and `removed` what went before that."""

    def __init__(self, reason: str, removed: PruneCounts) -> None:
        """Keep the counts so far with the reason."""
        super().__init__(reason)
        self.removed = removed


class StuckImageError(PruneRefusedError):
    """An image could not be deleted or found where it should be, so its capture is kept."""


async def count_older(before: date) -> PruneCounts:
    """What a removal of everything older than `before` would remove."""
    async with get_db_context(read_only=True) as db:
        return await RetentionCoreService(db).older_than(before)


def _delete_files(captures: list[dict[str, Any]]) -> tuple[int, set[str]]:
    """Delete these captures' images and thumbnails.

    Returns how many images were deleted, and the paths of those that may still be there.
    """
    deleted, stuck = delete_images(captures)
    delete_thumbnails([c for c in captures if c["file_path"] not in stuck])
    return deleted, stuck


async def prune_captures(before: date) -> PruneCounts:
    """Remove the captures of every day earlier than `before`: rows, images and thumbnails.

    A batch's files go before its rows. Stopped between the two, it leaves rows without an image,
    which the next run removes; the other way round, nothing would name the files that are left.
    """
    removed = PruneCounts(before=before)
    batches = 0
    while True:
        async with get_db_context(read_only=True) as db:
            retention = RetentionCoreService(db)
            if await retention.has_active_job(before):
                raise PruneRefusedError(
                    f"a timelapse of a day before {before} is waiting or being made",
                    removed,
                )
            files = await retention.oldest_captures(before, BATCH_ROWS)
        if not files:
            return removed
        if await asyncio.to_thread(images_are_away, files):
            raise StuckImageError(
                f"the image folder {config.IMAGE_OUTPUT_PATH} is empty: is its disk mounted?",
                removed,
            )
        deleted, stuck = await asyncio.to_thread(_delete_files, files)
        gone = [capture for capture in files if capture["file_path"] not in stuck]
        async with get_db_context() as db:
            removed.captures += await RetentionCoreService(db).delete_captures(
                before, gone
            )
        async with get_db_context() as db:
            await RetentionCoreService(db).reclaim_space()
        removed.images += deleted
        if stuck:
            raise StuckImageError(
                f"{len(stuck)} images could not be deleted, {min(stuck)} among them",
                removed,
            )
        batches += 1
        if batches % LOG_EVERY_BATCHES == 0:
            logger.info(
                "Removing old captures",
                extra={"removed": removed.captures, "before": str(before)},
            )
        await asyncio.sleep(PAUSE_SECONDS)


async def prune_activities(before: date) -> PruneCounts:
    """Remove the activity log entries older than `before`."""
    removed = PruneCounts(before=before)
    while True:
        async with get_db_context() as db:
            retention = RetentionCoreService(db)
            count = await retention.delete_activities(before, BATCH_ROWS)
            if count:
                await retention.reclaim_space()
        if not count:
            return removed
        removed.activities += count
        await asyncio.sleep(PAUSE_SECONDS)


class RetentionService:
    """Applies CAPTURE_RETENTION_DAYS and ACTIVITY_RETENTION_DAYS once a day.

    A capture the nightly timelapse has still to be made from is kept, however old it is.
    """

    def __init__(self) -> None:
        """Start with nothing done today."""
        self.running = False
        self._done_for: date | None = None

    async def start(self) -> None:
        """Run until stopped."""
        self.running = True
        logger.info(
            "Retention service started",
            extra={
                "capture_days": config.CAPTURE_RETENTION_DAYS,
                "activity_days": config.ACTIVITY_RETENTION_DAYS,
            },
        )
        while self.running:
            try:
                await self.run_once()
            except StuckImageError as e:
                logger.warning(
                    "Retention stopped at images it cannot delete; trying again in an hour",
                    extra={"error_type": type(e).__name__},
                    exc_info=True,
                )
            except PruneRefusedError:
                logger.info(
                    "Retention waits for a timelapse of the days it would remove"
                )
            except Exception as e:
                logger.exception(
                    "Retention failed; trying again in an hour",
                    extra={"error_type": type(e).__name__},
                )
            await asyncio.sleep(CHECK_SECONDS)

    async def stop(self) -> None:
        """Stop after the current batch."""
        self.running = False
        logger.info("Retention service stopped")

    async def run_once(self) -> None:
        """Remove what is past its age, unless that is already done today. An age of 0 keeps all."""
        today = business_day(datetime.now(UTC))
        if self._done_for == today:
            return
        if config.ACTIVITY_RETENTION_DAYS:
            activities = await prune_activities(
                today - timedelta(days=config.ACTIVITY_RETENTION_DAYS)
            )
            logger.info(
                "Old activity log entries removed",
                extra={"removed": activities.activities},
            )
        if config.CAPTURE_RETENTION_DAYS:
            async with get_db_context(read_only=True) as db:
                needed = await RetentionCoreService(db).days_still_needed()
            captures = await prune_captures(
                today - timedelta(days=max(config.CAPTURE_RETENTION_DAYS, needed))
            )
            logger.info(
                "Old captures removed",
                extra={"removed": captures.captures, "images": captures.images},
            )
        self._done_for = today
