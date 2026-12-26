"""Filesystem cleanup for deleted captures (sync, best-effort).

Lives in utils (not the core service) so the irreversible unlinks run outside the
request-path service: CaptureCleanupCoreService defers this to after_commit (ADR-003 /
fw.side_effects_after_commit), so a rollback never leaves capture rows pointing at deleted
files. Runs in a worker thread — never inline on the request path.
"""

import logging
import math
import os
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any

from app.core import config

logger = logging.getLogger(__name__)

# camera/interval/year/month/day/name
IMAGE_PATH_PARTS = 6


def delete_capture_files(file_info: list[dict[str, Any]]) -> tuple[int, int]:
    """Delete deleted captures' image files and only their own thumbnails.

    Thumbnail folders are named by camera safe_name, which a same-named camera shares, so
    each folder loses only the deleted captures' `{timestamp}_{size}.webp` files.

    Each item carries camera (safe_name), date, interval, timestamp, file_path. Returns
    (files_deleted, thumbnails_deleted). Best-effort: a failed delete is logged, not raised.
    """
    return delete_images(file_info)[0], delete_thumbnails(file_info)


def delete_images(
    file_info: list[dict[str, Any]], *, written_by: float = math.inf
) -> tuple[int, set[str], set[str]]:
    """Delete these captures' image files, none written after `written_by` (epoch seconds).

    Returns how many were deleted, the stored paths of those that may still be there (any failure
    but "no such file" is one, a folder that cannot be entered included), and those kept because
    they are newer: another capture's image, written under the same name since.
    """
    deleted = 0
    stuck: set[str] = set()
    newer: set[str] = set()
    for stored in {item["file_path"] for item in file_info if item["file_path"]}:
        paths = image_paths(stored)
        if any(_written_after(path, written_by) for path in paths):
            newer.add(stored)
            continue
        outcomes = [_unlink(path) for path in paths]
        if None in outcomes:
            stuck.add(stored)
        elif any(outcomes):
            deleted += 1
    return deleted, stuck, newer


def _written_after(path: Path, moment: float) -> bool:
    """Whether a file was written after a moment. One that cannot be looked at was not."""
    try:
        return path.stat().st_mtime > moment
    # swallowed-exceptions: no file there, or no way in, which the delete that follows reports
    except OSError:
        return False


def image_paths(stored: str) -> list[Path]:
    """Where a capture's image may be: its stored path, and its place in today's image folder.

    The folder may have been moved since the capture (another mount, another IMAGE_OUTPUT_PATH).
    Inside it an image is always camera/interval/year/month/day/name.
    """
    path = Path(stored)
    if len(path.parts) < IMAGE_PATH_PARTS:
        return [path]
    moved = config.IMAGE_OUTPUT_PATH.joinpath(*path.parts[-IMAGE_PATH_PARTS:])
    return [path] if moved == path else [path, moved]


def images_are_away(file_info: list[dict[str, Any]]) -> bool:
    """Whether the image folder is missing or empty and none of these captures' images is found.

    That is a disk that is not mounted, not a set of images already deleted.
    """
    stored = [item["file_path"] for item in file_info if item["file_path"]]
    root = config.IMAGE_OUTPUT_PATH
    if not stored or (root.is_dir() and any(root.iterdir())):
        return False
    return not any(path.exists() for item in stored for path in image_paths(item))


def delete_thumbnails(file_info: list[dict[str, Any]]) -> int:
    """Delete these captures' own thumbnails. Returns how many went."""
    timestamps_by_dir: dict[Path, set[str]] = defaultdict(set)
    for item in file_info:
        timestamps_by_dir[_thumbnail_dir(item)].add(str(item["timestamp"]))

    # One listing per folder.
    thumbnails_deleted = 0
    for thumb_dir, timestamps in timestamps_by_dir.items():
        try:
            entries = list(os.scandir(thumb_dir))
        # swallowed-exceptions: a folder no thumbnail was ever cached in holds none to delete
        except FileNotFoundError:
            continue
        except OSError as e:
            logger.warning(
                "Failed to read thumbnail folder",
                extra={"path": str(thumb_dir), "error_type": type(e).__name__},
                exc_info=True,
            )
            continue
        for entry in entries:
            timestamp, _, rest = entry.name.partition("_")
            if (
                rest.endswith(".webp")
                and timestamp in timestamps
                and _unlink(Path(entry.path))
            ):
                thumbnails_deleted += 1
    return thumbnails_deleted


def _unlink(path: Path) -> bool | None:
    """Remove one file. False when it was already gone, None when it could not be removed (logged)."""
    try:
        path.unlink()
    # A path through a plain file names nothing either.
    except FileNotFoundError, NotADirectoryError:
        return False
    except OSError as e:
        logger.warning(
            "Failed to delete capture file",
            extra={"path": str(path), "error_type": type(e).__name__},
            exc_info=True,
        )
        return None
    return True


def _thumbnail_dir(item: dict[str, Any]) -> Path:
    """The thumbnail cache folder of one capture's camera, interval and day."""
    camera: str = item["camera"]
    day: date = item["date"]
    return (
        config.THUMBNAIL_CACHE_PATH
        / camera
        / f"{item['interval']}s"
        / f"{day.year:04d}"
        / f"{day.month:02d}"
        / f"{day.day:02d}"
    )
