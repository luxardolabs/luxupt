"""`c9e2f7a4b6d1` points a video stored under an earlier folder at today's, when it is there."""

import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

from app.core import config

APP_DIR = Path(__file__).resolve().parents[2] / "app"
BEFORE = "e1b6d4f7a902"
REVISION = "c9e2f7a4b6d1"
OLD = "/somewhere/else/videos"
PLACE = "2026/01/Gate/60s"


@pytest.fixture
def videos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Today's video folder, set as a deployment sets it: relative to the working folder."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "VIDEO_OUTPUT_PATH", Path("output/videos"))
    folder = tmp_path / "output" / "videos"
    (folder / PLACE).mkdir(parents=True)
    return folder


def _upgrade(
    tmp_path: Path, rows: list[tuple[str | None, str | None]]
) -> list[tuple[str | None, str | None]]:
    """The rows' video and thumbnail paths after the upgrade, a downgrade and it again."""
    db_file = tmp_path / "timelapse.db"
    cfg = Config(str(APP_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(APP_DIR / "db" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_file}")
    command.upgrade(cfg, BEFORE)
    with closing(sqlite3.connect(db_file)) as conn, conn:
        conn.executemany(
            "INSERT INTO timelapses (camera_id, camera_safe_name, timelapse_date, interval, "
            "frame_count, frame_rate, duration_seconds, status, file_path, thumbnail_path) "
            "VALUES ('c', 'Gate', '2026-01-28', 60, 1, 30, 1.0, 'completed', ?, ?)",
            rows,
        )
    seen = []
    for _ in range(2):
        command.upgrade(cfg, REVISION)
        with closing(sqlite3.connect(db_file)) as reader:
            seen.append(
                reader.execute(
                    "SELECT file_path, thumbnail_path FROM timelapses ORDER BY id"
                ).fetchall()
            )
        command.downgrade(cfg, BEFORE)
    assert seen[0] == seen[1]
    return seen[0]


def test_a_video_that_came_along_is_found_in_todays_folder(
    tmp_path: Path, videos: Path
) -> None:
    (videos / PLACE / "a.mp4").touch()
    (videos / PLACE / "a_thumb.jpg").touch()

    after = _upgrade(tmp_path, [(f"{OLD}/{PLACE}/a.mp4", f"{OLD}/{PLACE}/a_thumb.jpg")])

    assert after == [
        (f"output/videos/{PLACE}/a.mp4", f"output/videos/{PLACE}/a_thumb.jpg")
    ]


def test_a_missing_thumbnail_does_not_keep_the_video_back(
    tmp_path: Path, videos: Path
) -> None:
    (videos / PLACE / "a.mp4").touch()
    thumbnail = f"{OLD}/{PLACE}/a_thumb.jpg"

    after = _upgrade(
        tmp_path, [(f"{OLD}/{PLACE}/a.mp4", thumbnail), (f"{OLD}/{PLACE}/b.mp4", None)]
    )

    assert after == [
        (f"output/videos/{PLACE}/a.mp4", thumbnail),
        (f"{OLD}/{PLACE}/b.mp4", None),
    ]


def test_every_other_row_is_left_as_it_is(tmp_path: Path, videos: Path) -> None:
    (videos / PLACE / "held.mp4").touch()
    (tmp_path / "secret.mp4").touch()
    rows: list[tuple[str | None, str | None]] = [
        (f"output/videos/{PLACE}/held.mp4", None),
        # Its place in today's folder is the row above's video
        (f"{OLD}/{PLACE}/held.mp4", None),
        # Text no path can hold
        (f"{OLD}/{PLACE}/a\x00.mp4", None),
        # Not on disk
        (f"{OLD}/{PLACE}/gone.mp4", None),
        # Its place would be outside the folder
        (f"{OLD}/2026/../../../secret.mp4", None),
        (f"{OLD[:10]}/a.mp4", None),
        # In today's folder already, though the file is gone
        (f"{videos}/{PLACE}/gone.mp4", None),
        (None, None),
    ]

    assert _upgrade(tmp_path, rows) == rows


def test_only_the_videos_own_thumbnail_is_taken(tmp_path: Path, videos: Path) -> None:
    for name in ("a.mp4", "b.mp4"):
        (videos / PLACE / name).touch()

    after = _upgrade(
        tmp_path,
        [
            (f"output/videos/{PLACE}/a.mp4", None),
            (f"{OLD}/{PLACE}/b.mp4", f"{OLD}/{PLACE}/a.mp4"),
        ],
    )

    assert after[1] == (f"output/videos/{PLACE}/b.mp4", f"{OLD}/{PLACE}/a.mp4")


@pytest.mark.parametrize("mounted", [True, False])
def test_an_empty_video_folder_is_warned_about(
    tmp_path: Path, videos: Path, capfd: pytest.CaptureFixture[str], mounted: bool
) -> None:
    if not mounted:
        shutil.rmtree(videos)
        videos.mkdir()

    _upgrade(tmp_path, [(f"{OLD}/{PLACE}/a.mp4", None)])

    logged = "".join(capfd.readouterr())
    assert (f"downgrade {BEFORE} && " in logged) is not mounted
