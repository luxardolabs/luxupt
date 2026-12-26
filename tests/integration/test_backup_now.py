"""Back up now: one whole backup at a time, whoever asked for it, and nothing of it in a log or a page."""

import asyncio
import logging
import re
import sqlite3
import threading
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.crud.user_crud import user_crud
from app.models.backup_settings_model import BackupSettings
from app.models.enum_model import JobStatus
from app.services.core import backup_core_service
from app.services.core.backup_core_service import (
    PARTIAL_NAME,
    BackupCoreService,
    BackupRuns,
)
from app.utils import async_fs
from app.web.main import app

SECRET = "The-Protect-Password-In-The-Database"
START = app.url_path_for("system.start_backup")
WATCH = app.url_path_for("system.backup_run")
PANEL = app.url_path_for("system.backup_settings_panel")


@pytest.fixture
def output(
    durable_db: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    """An output folder with a small database in it, and no backup started yet."""
    database = tmp_path / "timelapse.db"
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TABLE secrets (value TEXT)")
        conn.executemany("INSERT INTO secrets VALUES (?)", [(SECRET,)] * 500)
    conn.close()
    monkeypatch.setattr(backup_core_service, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(backup_core_service, "DATABASE_PATH", database)
    monkeypatch.setattr(backup_core_service, "backup_runs", BackupRuns())
    return tmp_path


@pytest.fixture
async def admin(
    durable_db: async_sessionmaker[AsyncSession], client: AsyncClient
) -> AsyncClient:
    """A client signed in as an administrator whose account is committed."""
    login = {"username": "backup-admin", "password": "a-long-enough-password"}
    async with durable_db() as db:
        await user_crud.create_user(db, **login, is_admin=True)
        await db.commit()
    assert (await client.post("/login", data=login)).status_code in (302, 303)
    return client


@pytest.fixture
async def held(
    output: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[threading.Event]:
    """Each copy waits, half made, until the event is set."""
    release = threading.Event()
    copy = BackupCoreService._backup_sync

    def slow_copy(self: BackupCoreService, source: Path, dest: Path) -> None:
        dest.write_bytes(b"half a backup")
        assert release.wait(10)
        dest.unlink()
        copy(self, source, dest)

    monkeypatch.setattr(BackupCoreService, "_backup_sync", slow_copy)
    yield release
    release.set()
    await _finished()


async def _keep(maker: async_sessionmaker[AsyncSession], retention: int) -> None:
    async with maker() as db:
        settings = await db.get(BackupSettings, 1)
        assert settings is not None
        settings.retention = retention
        await db.commit()


def _names(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir())


def _backups(output: Path) -> list[Path]:
    return sorted((output / "backups").glob("timelapse_*.db"))


async def _finished() -> None:
    task = backup_core_service.backup_runs.task
    if task is not None:
        await task


async def _partial_exists(output: Path) -> None:
    partial = output / "backups" / PARTIAL_NAME
    async with asyncio.timeout(5):
        while not await async_fs.path_exists(partial):
            await asyncio.sleep(0.01)


def _rows(backup: Path) -> int:
    conn = sqlite3.connect(backup)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        return int(conn.execute("SELECT count(*) FROM secrets").fetchone()[0])
    finally:
        conn.close()


async def test_the_button_makes_a_whole_backup_and_names_it(
    admin: AsyncClient, output: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    started = await admin.post(START)
    await _finished()
    done = await admin.get(WATCH)

    assert started.status_code == 200
    assert "Backing up the database" in started.text
    [backup] = _backups(output)
    assert _rows(backup) == 500
    assert f"backups/{backup.name}" in done.text
    assert re.search(r"\(\d+\.\d KB\)", done.text)
    assert WATCH not in done.text  # it stops asking
    assert SECRET not in started.text + done.text + caplog.text
    assert _names(output / "backups") == [backup.name]


async def test_the_answer_comes_before_the_copy_is_made(
    admin: AsyncClient, output: Path, held: threading.Event
) -> None:
    started = await admin.post(START)

    assert started.status_code == 200
    assert WATCH in started.text
    assert re.search(r"<button[^>]*\sdisabled\s", started.text)
    assert (await admin.get(WATCH)).status_code == 204
    reopened = await admin.get(PANEL)
    assert "Backing up the database" in reopened.text


async def test_two_presses_make_one_backup(
    admin: AsyncClient, output: Path, held: threading.Event
) -> None:
    first = await admin.post(START)
    second = await admin.post(START)
    await _partial_exists(output)
    assert _backups(output) == []  # a half-made copy never has a backup's name
    held.set()
    await _finished()

    assert first.status_code == second.status_code == 200
    [backup] = _backups(output)
    assert _rows(backup) == 500


async def test_a_press_during_the_scheduled_backup_joins_it(
    admin: AsyncClient,
    durable_db: async_sessionmaker[AsyncSession],
    output: Path,
    held: threading.Event,
) -> None:
    await _keep(durable_db, 3)
    schedule = asyncio.create_task(BackupCoreService().start())
    await _partial_exists(output)

    pressed = await admin.post(START)
    held.set()
    await _finished()
    schedule.cancel()
    await asyncio.gather(schedule, return_exceptions=True)

    assert "Backing up the database" in pressed.text
    [backup] = _backups(output)
    assert _rows(backup) == 500


async def test_a_waiter_that_goes_away_does_not_stop_the_backup(
    output: Path, held: threading.Event
) -> None:
    waiter = asyncio.create_task(BackupCoreService().backup_now())
    await _partial_exists(output)
    waiter.cancel()
    await asyncio.gather(waiter, return_exceptions=True)
    held.set()
    await _finished()

    assert _rows(_backups(output)[0]) == 500


async def test_what_a_killed_process_left_is_not_kept(output: Path) -> None:
    folder = output / "backups"
    folder.mkdir()
    (folder / PARTIAL_NAME).write_bytes(b"half a backup")
    (folder / f"{PARTIAL_NAME}-journal").write_bytes(b"an old journal")

    backup = await BackupCoreService().backup_now()

    assert backup is not None
    assert _rows(backup) == 500
    assert _names(folder) == [backup.name]


async def test_a_failed_backup_says_so_and_leaves_no_file(
    admin: AsyncClient, output: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full_disk(self: BackupCoreService, source: Path, dest: Path) -> None:
        dest.write_bytes(b"half a backup")
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(BackupCoreService, "_backup_sync", full_disk)
    await admin.post(START)
    await _finished()
    failed = await admin.get(WATCH)

    assert "Backup failed" in failed.text
    assert "free space" in failed.text
    assert str(output) not in failed.text
    assert _names(output / "backups") == []


async def test_a_missing_database_is_a_failure_not_an_empty_backup(
    output: Path,
) -> None:
    (output / "timelapse.db").unlink()

    assert await BackupCoreService().backup_now() is None

    latest = BackupCoreService().latest_backup()
    assert latest is not None
    assert latest.status == JobStatus.FAILED
    assert not (output / "timelapse.db").exists()
    assert _backups(output) == []


async def test_backups_are_all_kept_while_the_schedule_is_off(
    durable_db: async_sessionmaker[AsyncSession], output: Path
) -> None:
    await _keep(durable_db, 0)
    folder = output / "backups"
    folder.mkdir()
    for day in (1, 2, 3):
        (folder / f"timelapse_2026010{day}_000000.db").touch()

    await BackupCoreService().backup_now()
    assert len(_backups(output)) == 4

    await _keep(durable_db, 2)
    await BackupCoreService().backup_now()
    assert len(_backups(output)) == 2


async def test_a_panel_left_open_over_a_restart_does_not_wait_for_ever(
    admin: AsyncClient, output: Path
) -> None:
    watching = await admin.get(WATCH)

    assert "LuxUPT was restarted" in watching.text


async def test_an_old_result_is_not_shown_when_the_panel_opens(
    admin: AsyncClient, output: Path
) -> None:
    await BackupCoreService().backup_now()

    panel = await admin.get(PANEL)

    assert panel.status_code == 200
    assert "Backup saved" not in panel.text
    assert START in panel.text


async def test_the_backup_just_made_stays_after_the_clock_was_set_back(
    durable_db: async_sessionmaker[AsyncSession], output: Path
) -> None:
    await _keep(durable_db, 2)
    folder = output / "backups"
    folder.mkdir()
    for year in (2097, 2098, 2099):
        (folder / f"timelapse_{year}0101_000000.db").touch()

    made = await BackupCoreService().backup_now()

    assert made is not None
    assert _names(folder) == [made.name, "timelapse_20990101_000000.db"]


async def test_a_copy_with_another_name_is_not_pruned(
    durable_db: async_sessionmaker[AsyncSession], output: Path
) -> None:
    await _keep(durable_db, 1)
    folder = output / "backups"
    folder.mkdir()
    for name in ("timelapse_before_upgrade.db", "timelapse_20200101_000000.db"):
        (folder / name).touch()

    made = await BackupCoreService().backup_now()

    assert made is not None
    assert _names(folder) == [made.name, "timelapse_before_upgrade.db"]


async def test_an_admin_demoted_while_watching_gets_a_message_in_the_panel(
    admin: AsyncClient,
    durable_db: async_sessionmaker[AsyncSession],
    output: Path,
    held: threading.Event,
) -> None:
    await admin.post(START)
    async with durable_db() as db:
        user = await user_crud.get_by_username(db, "backup-admin")
        assert user is not None
        user.is_admin = False
        await db.commit()

    refused = await admin.get(WATCH, headers={"HX-Request": "true"})

    assert refused.status_code == 403
    assert "Administrators only" in refused.text
    assert "<html" not in refused.text
    assert WATCH not in refused.text
