"""Path security utilities to prevent path traversal attacks."""

import logging
from pathlib import Path

from app.core import config

logger = logging.getLogger(__name__)


def is_safe_image_path(file_path: str | None) -> bool:
    """Check if a path is safely within the image output directory."""
    if not file_path:
        return False
    return _is_safe_path(file_path, config.IMAGE_OUTPUT_PATH)


def is_safe_video_path(file_path: str | None) -> bool:
    """Check if a path is safely within the video output directory."""
    if not file_path:
        return False
    return _is_safe_path(file_path, config.VIDEO_OUTPUT_PATH)


def is_safe_thumbnail_path(file_path: str | None) -> bool:
    """Check if a path is safely within the thumbnail cache directory."""
    if not file_path:
        return False
    return _is_safe_path(file_path, config.THUMBNAIL_CACHE_PATH)


def saved_clip_path(file_path: str | None) -> Path | None:
    """A clip's file on disk, or None when it is not inside the clip folder.

    The stored path is relative to that folder, so the folder can be moved with its files.
    """
    if not file_path:
        return None
    saved = config.CLIP_OUTPUT_PATH / file_path
    return saved if _is_safe_path(str(saved), config.CLIP_OUTPUT_PATH) else None


def _is_safe_path(file_path: str, allowed_base: Path) -> bool:
    """Check if a path is safely within the allowed base directory.

    Uses Path.resolve() to resolve symlinks and '..' components,
    then verifies the result is within the allowed directory.
    """
    try:
        resolved = Path(file_path).resolve()
        allowed_resolved = allowed_base.resolve()
        return resolved.is_relative_to(allowed_resolved)
    except ValueError, OSError:
        return False


def validate_image_path(
    file_path: str | None, *, camera_id: str, timestamp: int
) -> str | None:
    """Validate an image path and return it if safe, None otherwise."""
    if not file_path:
        return None

    if not is_safe_image_path(file_path):
        logger.warning(
            "Path traversal attempt blocked for image",
            extra={"path": file_path, "camera_id": camera_id, "timestamp": timestamp},
        )
        return None

    return file_path


def validate_video_path(
    file_path: str | None, *, timelapse_id: int, kind: str = "video"
) -> str | None:
    """Validate a video path and return it if safe, None otherwise."""
    if not file_path:
        return None

    if not is_safe_video_path(file_path):
        logger.warning(
            "Path traversal attempt blocked for video",
            extra={"path": file_path, "timelapse_id": timelapse_id, "kind": kind},
        )
        return None

    return file_path


def validate_thumbnail_path(file_path: str | None, *, timelapse_id: int) -> str | None:
    """Validate a thumbnail path and return it if safe, None otherwise."""
    if not file_path:
        return None

    if not is_safe_thumbnail_path(file_path):
        logger.warning(
            "Path traversal attempt blocked for thumbnail",
            extra={"path": file_path, "timelapse_id": timelapse_id},
        )
        return None

    return file_path
