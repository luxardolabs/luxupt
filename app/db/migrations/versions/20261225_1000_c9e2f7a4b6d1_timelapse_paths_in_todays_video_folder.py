"""timelapses: point the videos stored under an earlier folder at today's video folder

The app plays a video only from inside VIDEO_OUTPUT_PATH, so a row written when that folder had
another path is refused although its file came along. Inside the folder a video is always
year/month/camera/interval/name, so the file is looked for there.

A row is corrected only when that file is on disk and no other row holds it: two rows on one file
would let deleting either take the other's video. Every other row is left as it is, and counted in
the log. No file is moved.

The downgrade changes nothing: the corrected path is right for the earlier release too.

Revision ID: c9e2f7a4b6d1
Revises: e1b6d4f7a902
"""

import logging
from collections.abc import Sequence
from pathlib import Path

import sqlalchemy as sa
from alembic import op

from app.core import config

revision: str = "c9e2f7a4b6d1"
down_revision: str | None = "e1b6d4f7a902"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger(__name__)

# year/month/camera/interval/name
_VIDEO_PATH_PARTS = 5


def _is_inside(path: Path, folder: Path) -> bool:
    return path.resolve().is_relative_to(folder.resolve())


def _in_todays_folder(stored: str) -> Path | None:
    """The file at this path's place in today's video folder, or None when there is none."""
    parts = Path(stored).parts
    if len(parts) < _VIDEO_PATH_PARTS:
        return None
    folder = config.VIDEO_OUTPUT_PATH
    moved = folder.joinpath(*parts[-_VIDEO_PATH_PARTS:])
    return moved if _is_inside(moved, folder) and moved.is_file() else None


def upgrade() -> None:
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT id, file_path, thumbnail_path FROM timelapses "
            "WHERE file_path IS NOT NULL ORDER BY id"
        )
    ).all()
    outside = [
        row for row in rows if not _is_inside(Path(row[1]), config.VIDEO_OUTPUT_PATH)
    ]
    held = {Path(row[1]).resolve() for row in rows}
    corrected = 0
    for timelapse_id, file_path, thumbnail_path in outside:
        video = _in_todays_folder(file_path)
        if video is None or video.resolve() in held:
            continue
        held.add(video.resolve())
        thumbnail = _in_todays_folder(thumbnail_path) if thumbnail_path else None
        bind.execute(
            sa.text(
                "UPDATE timelapses SET file_path = :video, thumbnail_path = :thumbnail "
                "WHERE id = :id"
            ),
            {
                "video": str(video),
                "thumbnail": str(thumbnail) if thumbnail else thumbnail_path,
                "id": timelapse_id,
            },
        )
        corrected += 1
    if outside:
        logger.info(
            "Timelapses stored outside the video folder",
            extra={"corrected": corrected, "left": len(outside) - corrected},
        )


def downgrade() -> None:
    pass
