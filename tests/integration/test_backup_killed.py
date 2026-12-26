"""What a backup killed by a restart leaves behind."""

import asyncio
import multiprocessing
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.crud.backup_settings_crud import backup_settings_crud
from app.services.core import backup_core_service
from app.services.core.backup_core_service import BackupCoreService

Maker = async_sessionmaker[AsyncSession]


def _run_backup(source: str, dest: str) -> None:
    BackupCoreService()._backup_sync(source, dest)


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A backup folder of its own, and a database big enough to be killed in."""
    monkeypatch.setattr(backup_core_service, "OUTPUT_DIR", tmp_path)
    source = tmp_path / "timelapse.db"
    with closing(sqlite3.connect(source)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE t (b BLOB)")
        db.executemany(
            "INSERT INTO t VALUES (zeroblob(1000000))", [() for _ in range(300)]
        )
        db.commit()
    monkeypatch.setattr(backup_core_service, "DATABASE_PATH", source)
    made = tmp_path / "backups"
    made.mkdir()
    return made


async def _keep(durable_db: Maker, retention: int) -> None:
    async with durable_db() as db:
        await backup_settings_crud.update_settings(db, obj_in={"retention": retention})
        await db.commit()


def _names(folder: Path) -> list[str]:
    return [path.name for path in folder.iterdir()]


def _kill_a_backup(folder: Path) -> int | None:
    """Kill a process once its backup has written a part. Returns how the process ended."""
    dest = folder / "timelapse_20260101_000000.db"
    child = multiprocessing.get_context("fork").Process(
        target=_run_backup, args=(str(folder.parent / "timelapse.db"), str(dest))
    )
    child.start()
    until = time.monotonic() + 30
    while time.monotonic() < until and child.is_alive():
        if sum(path.stat().st_size for path in folder.glob("*.part")) > 1_000_000:
            break
        time.sleep(0.001)
    child.kill()
    child.join()
    return child.exitcode


async def test_a_whole_backup_leaves_one_file(durable_db: Maker, folder: Path) -> None:
    await _keep(durable_db, 1)

    made = await BackupCoreService().backup_now()

    assert made is not None
    assert _names(folder) == [made.name]


async def test_a_killed_backup_is_cleared_away_by_the_next(
    durable_db: Maker, folder: Path
) -> None:
    await _keep(durable_db, 1)
    assert await asyncio.to_thread(_kill_a_backup, folder) == -9
    assert _names(folder)

    made = await BackupCoreService().backup_now()

    assert made is not None
    assert _names(folder) == [made.name]
