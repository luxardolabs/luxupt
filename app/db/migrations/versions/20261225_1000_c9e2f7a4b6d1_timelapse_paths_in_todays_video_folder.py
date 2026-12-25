"""timelapses: point the videos stored under an earlier folder at today's video folder

The app plays a video only from inside VIDEO_OUTPUT_PATH, so a row written when that folder had
another path is refused although its file came along. Inside the folder a video is always
year/month/camera/interval/name, so the file is looked for there.

A row is corrected only when that file is on disk and no other row holds it: two rows on one file
would let deleting either take the other's video. Every other row is left as it is. No file is
moved. A row left behind may only mean a disk that is not mounted, so that is a warning, with the
commands that look again.

Every file is looked for before the first UPDATE: that takes SQLite's write lock, and the app may
still be running on the earlier release. A row the app changed meanwhile is not written over.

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


def _resolved(path: Path) -> Path | None:
    """The real path, or None when the stored text cannot name one."""
    try:
        return path.resolve()
    except ValueError, OSError:
        return None


def _is_inside(path: Path, folder: Path) -> bool:
    resolved = _resolved(path)
    return resolved is not None and resolved.is_relative_to(folder.resolve())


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
    held = {_resolved(Path(row[1])) for row in rows}
    corrections: list[dict[str, str | int | None]] = []
    for timelapse_id, file_path, thumbnail_path in outside:
        video = _in_todays_folder(file_path)
        if video is None or _resolved(video) in held:
            continue
        held.add(_resolved(video))
        # Only the video's own: deleting a timelapse deletes the thumbnail it names.
        thumbnail = video.with_name(f"{video.stem}_thumb.jpg")
        corrections.append(
            {
                "video": str(video),
                "thumbnail": str(thumbnail) if thumbnail.is_file() else thumbnail_path,
                "id": timelapse_id,
                "stored": file_path,
            }
        )
    if corrections:
        bind.execute(
            sa.text(
                "UPDATE timelapses SET file_path = :video, thumbnail_path = :thumbnail "
                "WHERE id = :id AND file_path = :stored"
            ),
            corrections,
        )
        logger.info(
            "Timelapses now stored in the video folder",
            extra={"corrected": len(corrections)},
        )
    left = len(outside) - len(corrections)
    if left:
        logger.warning(
            "Timelapses still stored under an earlier folder: their files are not in the video "
            "folder, or another timelapse has them. If the folder's disk was not mounted or "
            "could not be read, put that right, then run: alembic -c app/alembic.ini downgrade "
            "%s && alembic -c app/alembic.ini upgrade head",
            down_revision,
            extra={"left": left},
        )


def downgrade() -> None:
    pass
