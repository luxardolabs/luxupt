"""Removes history past its retention age: nightly in the background, or once from the CLI.

Every batch is its own short transaction, with a pause after it, so captures and pages carry on
during a removal of any size. It can stop at any point: what is left is removed the next time.
"""

import asyncio
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy.exc import OperationalError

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
# The write lock is free for at least this long between batches: SQLite looks for it again every
# 100 ms at the most, so a waiting capture or page gets its turn.
PAUSE_SECONDS = 0.15
# A batch that finds the database in use past DATABASE_BUSY_TIMEOUT is tried again after these
# waits, the last one repeated, until it has been kept out for this long.
RETRY_SECONDS = (1, 2, 5, 10, 30)
GIVE_UP_SECONDS = 1800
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


class DatabaseBusyError(PruneRefusedError):
    """Other writers held the database for GIVE_UP_SECONDS without a gap."""


async def _in_transaction[T](
    work: Callable[[RetentionCoreService], Awaitable[T]],
    removed: PruneCounts,
    *,
    read_only: bool = False,
) -> T:
    """Do `work` in a transaction of its own, again and again while the database is in use.

    A try that found it locked did nothing: its transaction never began, or was rolled back.
    """
    started = time.monotonic()
    tries = 0
    while True:
        try:
            async with get_db_context(read_only=read_only) as db:
                return await work(RetentionCoreService(db))
        except (OperationalError, sqlite3.OperationalError) as e:
            if not _is_locked(e):
                raise
            waited = round(time.monotonic() - started)
            if waited >= GIVE_UP_SECONDS:
                raise DatabaseBusyError(
                    f"the database was in use for {waited // 60} minutes without a gap",
                    removed,
                ) from e
        wait = RETRY_SECONDS[min(tries, len(RETRY_SECONDS) - 1)]
        tries += 1
        logger.warning(
            "The database is in use; the removal goes on when it is free",
            extra={"waited_seconds": waited, "next_try_seconds": wait},
        )
        await asyncio.sleep(wait)


def _is_locked(error: OperationalError | sqlite3.OperationalError) -> bool:
    """Whether another connection holding the database is what stopped the statement."""
    cause = error.orig if isinstance(error, OperationalError) else error
    return "database is locked" in str(cause)


async def count_older(before: date) -> PruneCounts:
    """What a removal of everything older than `before` would remove."""
    return await _in_transaction(
        lambda retention: retention.older_than(before),
        PruneCounts(before=before),
        read_only=True,
    )


def _delete_files(
    captures: list[dict[str, Any]], read_at: float
) -> tuple[int, set[str], set[str]]:
    """Delete the images and thumbnails of these captures, which were read at `read_at`.

    Returns how many images were deleted, the paths of those that may still be there, and of those
    written again since: a recordings job may have started for the same day.
    """
    deleted, stuck, newer = delete_images(captures, written_by=read_at)
    kept = stuck | newer
    delete_thumbnails([c for c in captures if c["file_path"] not in kept])
    return deleted, stuck, newer


def _deletion_of(
    captures: list[dict[str, Any]], before: date
) -> Callable[[RetentionCoreService], Awaitable[int]]:
    """The step that deletes the rows of these captures."""
    return lambda retention: retention.delete_captures(before, captures)


async def prune_captures(before: date) -> PruneCounts:
    """Remove the captures of every day earlier than `before`: rows, images and thumbnails.

    A batch's files go before its rows. Stopped between the two, it leaves rows without an image,
    which the next run removes; the other way round, nothing would name the files that are left.
    """
    removed = PruneCounts(before=before)

    async def next_batch(retention: RetentionCoreService) -> list[dict[str, Any]]:
        if await retention.has_active_job(before):
            raise PruneRefusedError(
                f"a timelapse of a day before {before} is waiting or being made",
                removed,
            )
        return await retention.oldest_captures(before, BATCH_ROWS)

    batches = 0
    while True:
        read_at = time.time()
        files = await _in_transaction(next_batch, removed, read_only=True)
        if not files:
            return removed
        if await asyncio.to_thread(images_are_away, files):
            raise StuckImageError(
                f"the image folder {config.IMAGE_OUTPUT_PATH} is empty: is its disk mounted?",
                removed,
            )
        deleted, stuck, newer = await asyncio.to_thread(_delete_files, files, read_at)
        removed.images += deleted
        kept = stuck | newer
        gone = [capture for capture in files if capture["file_path"] not in kept]
        removed.captures += await _in_transaction(_deletion_of(gone, before), removed)
        await _in_transaction(RetentionCoreService.reclaim_space, removed)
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

    async def delete_batch(retention: RetentionCoreService) -> int:
        count = await retention.delete_activities(before, BATCH_ROWS)
        if count:
            await retention.reclaim_space()
        return count

    while True:
        count = await _in_transaction(delete_batch, removed)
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
            except DatabaseBusyError:
                logger.warning(
                    "Retention stopped: the database stayed busy; trying again in an hour"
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
