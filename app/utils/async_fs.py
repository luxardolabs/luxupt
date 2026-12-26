"""Async wrappers for blocking filesystem operations."""

import asyncio
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)


async def path_exists(p: Path) -> bool:
    """Check if a path exists without blocking the event loop."""
    return await asyncio.to_thread(p.exists)


async def path_stat(p: Path) -> os.stat_result:
    """Get file stat information without blocking the event loop."""
    return await asyncio.to_thread(p.stat)


async def path_unlink(p: Path, missing_ok: bool = False) -> None:
    """Delete a file without blocking the event loop."""
    await asyncio.to_thread(p.unlink, missing_ok)


async def path_replace(source: Path, target: Path) -> None:
    """Move a file onto another in one step, off the event loop."""
    await asyncio.to_thread(source.replace, target)


async def write_through(p: Path) -> None:
    """Have a file's contents, or a folder's names, on the disk and not only in memory."""

    def _sync() -> None:
        handle = os.open(p, os.O_RDONLY)
        try:
            os.fsync(handle)
        finally:
            os.close(handle)

    await asyncio.to_thread(_sync)


async def path_mkdir(p: Path, parents: bool = False, exist_ok: bool = False) -> None:
    """Create a directory without blocking the event loop."""
    await asyncio.to_thread(p.mkdir, parents=parents, exist_ok=exist_ok)


async def path_glob(p: Path, pattern: str) -> list[Path]:
    """Glob a directory pattern without blocking the event loop."""
    return await asyncio.to_thread(lambda: list(p.glob(pattern)))


async def makedirs(path: str, exist_ok: bool = False) -> None:
    """Create directories recursively without blocking the event loop."""
    await asyncio.to_thread(os.makedirs, path, exist_ok=exist_ok)


async def write_file_bytes(path: str, data: bytes) -> None:
    """Write binary data to a file without blocking the event loop."""

    def _write() -> None:
        """Write bytes to disk."""
        with open(path, "wb") as f:
            f.write(data)

    await asyncio.to_thread(_write)


async def file_exists_and_size(path: str) -> tuple[bool, int]:
    """Check existence and get size in one thread dispatch."""

    def _check() -> tuple[bool, int]:
        """Return (exists, size) for the given path."""
        if os.path.exists(path) and os.path.getsize(path) > 0:
            return True, os.path.getsize(path)
        return False, 0

    return await asyncio.to_thread(_check)


def remove_file(path: Path) -> None:
    """Delete a file whose row is gone, for `after_commit`, which is synchronous.

    One that cannot be deleted is logged, so it does not stop the others queued with it.
    """
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.exception("Could not delete a file", extra={"path": str(path)})
