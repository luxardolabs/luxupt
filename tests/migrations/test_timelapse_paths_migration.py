"""`c9e2f7a4b6d1` points a video stored under an earlier folder at today's, when it is there."""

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


@pytest.mark.parametrize("found", [True, False])
def test_a_row_left_behind_is_warned_about(
    tmp_path: Path,
    videos: Path,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    found: bool,
) -> None:
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    (videos / PLACE / "a.mp4").touch()
    rows: list[tuple[str | None, str | None]] = [(f"{OLD}/{PLACE}/a.mp4", None)]
    if not found:
        rows.append((f"{OLD}/{PLACE}/b.mp4", None))

    _upgrade(tmp_path, rows)

    logged = "".join(capfd.readouterr())
    # Once for each of the two upgrades
    assert logged.count(f"downgrade {BEFORE} && ") == (0 if found else 2)


def test_files_are_looked_for_before_the_database_is_locked(
    tmp_path: Path, videos: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    looked_for = []
    is_file = Path.is_file

    def writes_while_looking(path: Path) -> bool:
        with closing(sqlite3.connect(tmp_path / "timelapse.db", timeout=0)) as app:
            app.execute("BEGIN IMMEDIATE")
        looked_for.append(path.name)
        return is_file(path)

    rows: list[tuple[str | None, str | None]] = []
    for name in ("a.mp4", "b.mp4"):
        (videos / PLACE / name).touch()
        rows.append((f"{OLD}/{PLACE}/{name}", None))
    # Alembic itself looks for its own files before the upgrade starts
    monkeypatch.setattr(
        Path,
        "is_file",
        lambda path: (
            writes_while_looking(path) if PLACE in str(path) else is_file(path)
        ),
    )

    _upgrade(tmp_path, rows)

    assert looked_for[:4] == ["a.mp4", "a_thumb.jpg", "b.mp4", "b_thumb.jpg"]


def test_one_file_goes_to_one_row(tmp_path: Path, videos: Path) -> None:
    (videos / PLACE / "a.mp4").touch()

    after = _upgrade(
        tmp_path, [(f"{OLD}/{PLACE}/a.mp4", None), (f"/older/{PLACE}/a.mp4", None)]
    )

    assert after == [
        (f"output/videos/{PLACE}/a.mp4", None),
        (f"/older/{PLACE}/a.mp4", None),
    ]


def test_a_row_the_app_changes_meanwhile_is_not_written_over(
    tmp_path: Path, videos: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (videos / PLACE / "a.mp4").touch()
    new = f"output/videos/{PLACE}/new.mp4"
    is_file = Path.is_file

    def changes_the_row(path: Path) -> bool:
        if path.name == "a.mp4":
            with closing(sqlite3.connect(tmp_path / "timelapse.db")) as app, app:
                app.execute("UPDATE timelapses SET file_path = ?", (new,))
        return is_file(path)

    monkeypatch.setattr(Path, "is_file", changes_the_row)

    assert _upgrade(tmp_path, [(f"{OLD}/{PLACE}/a.mp4", None)]) == [(new, None)]
