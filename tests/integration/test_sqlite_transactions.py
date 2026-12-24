"""The app's SQLite engine under the transaction recipe the test harness needs.

Two failures an adversarial pass reproduced on the app's engine, each fixed in app/db/database.py:

* a fresh database must still start and get incremental auto-vacuum: `VACUUM` cannot run inside a
  transaction, so init_db runs it on an autocommit connection the BEGIN listener leaves alone;
* a transaction that reads, then writes while another connection commits, must not fail with
  "database is locked": transactions begin IMMEDIATE, so the write lock is taken before the first
  read and the other writer waits for it (busy_timeout) instead.
"""

import asyncio
import os
import subprocess
import sys
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db.database import engine

_INIT_DB_ON_A_FRESH_DIRECTORY = """
import asyncio
from sqlalchemy import text
from app.db.database import engine, init_db

async def main() -> None:
    await init_db()
    async with engine.connect() as conn:
        print((await conn.execute(text("PRAGMA auto_vacuum"))).scalar())

asyncio.run(main())
"""

_RECLAIM_TWENTY_PAGES = """
import asyncio
from sqlalchemy import text
from app.db.database import get_db_context, init_db
from app.db.maintenance import incremental_vacuum

async def free() -> int:
    async with get_db_context(read_only=True) as db:
        return await db.scalar(text("PRAGMA freelist_count"))

async def main() -> None:
    await init_db()
    async with get_db_context() as db:
        await db.execute(text("CREATE TABLE filler (v BLOB)"))
        for _ in range(60):
            await db.execute(text("INSERT INTO filler VALUES (zeroblob(4000))"))
    async with get_db_context() as db:
        await db.execute(text("DELETE FROM filler"))
    before = await free()
    async with get_db_context() as db:
        await incremental_vacuum(db, 20)
    print(before - await free())

asyncio.run(main())
"""


def _run_on_a_fresh_database(tmp_path: Path, script: str) -> str:
    """The last line a script prints on a database of its own, migrated to head."""
    # A process of its own: the app's engine is bound to DATABASE_DIR when the module is imported.
    env = {**os.environ, "DATABASE_DIR": str(tmp_path)}
    migrated = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "app/alembic.ini", "upgrade", "head"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert migrated.returncode == 0, migrated.stderr[-2000:]
    run = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert run.returncode == 0, run.stderr[-2000:]
    return run.stdout.strip().splitlines()[-1]


def test_init_db_starts_a_fresh_database_with_incremental_vacuum(
    tmp_path: Path,
) -> None:
    mode = _run_on_a_fresh_database(tmp_path, _INIT_DB_ON_A_FRESH_DIRECTORY)
    assert mode == "2"  # INCREMENTAL


def test_reclaiming_space_frees_every_page_asked_for(tmp_path: Path) -> None:
    assert _run_on_a_fresh_database(tmp_path, _RECLAIM_TWENTY_PAGES) == "20"


async def test_read_then_write_survives_a_writer_committing_in_between(
    real_commits: None,
) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("CREATE TABLE busy_probe (id INTEGER PRIMARY KEY, v TEXT)")
        )
        await conn.execute(text("INSERT INTO busy_probe (v) VALUES ('seed')"))
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async def fetch_worker_commits_a_capture() -> None:
        async with maker() as worker:
            await worker.execute(text("INSERT INTO busy_probe (v) VALUES ('capture')"))
            await worker.commit()

    try:
        # A login: it reads (authenticate), the fetch worker commits meanwhile, then it writes
        # (update_last_login). Both must land; the worker waits for the lock if it has to.
        async with maker() as web:
            await web.execute(text("SELECT count(*) FROM busy_probe"))
            worker = asyncio.create_task(fetch_worker_commits_a_capture())
            await asyncio.sleep(0.2)
            await web.execute(text("UPDATE busy_probe SET v = 'login' WHERE id = 1"))
            await web.commit()
        await worker
        async with maker() as reader:
            rows = await reader.execute(text("SELECT v FROM busy_probe ORDER BY id"))
            assert list(rows.scalars().all()) == ["login", "capture"]
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DROP TABLE busy_probe"))


async def test_a_failed_write_keeps_its_bound_values_out_of_the_error(
    real_commits: None,
) -> None:
    # A settings write carries the Protect password as a bound value; the error it raises is
    # logged, so the engine leaves bound values out of every error message.
    secret = "Never-In-A-Log-123"
    async with engine.begin() as conn:
        await conn.execute(
            text("CREATE TABLE hidden_probe (v TEXT NOT NULL, n TEXT NOT NULL)")
        )
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO hidden_probe (v, n) VALUES (:v, :n)"),
                {"v": secret, "n": None},
            )
    except IntegrityError as e:
        assert secret not in str(e)
    else:
        raise AssertionError("the NOT NULL insert did not fail")
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DROP TABLE hidden_probe"))


_HEALTH_OF_A_FILE_THAT_BECAME_UNREADABLE = """
import asyncio
from fastapi import Request, Response
from app.db.database import DATABASE_PATH, init_db
from app.web.main import app, health_check

async def database_status() -> str:
    report = await health_check(Request({"type": "http", "app": app}), Response())
    return str(report.checks["database"].status)

async def main() -> None:
    await init_db()
    first = await database_status()
    # The database and its WAL files, spoiled in place, as failing storage would.
    for suffix in ("", "-wal", "-shm"):
        path = DATABASE_PATH.with_name(DATABASE_PATH.name + suffix)
        with path.open("r+b") as spoiled:
            spoiled.write(bytes([255]) * path.stat().st_size)
    print(first, await database_status())

asyncio.run(main())
"""


def test_health_notices_an_unreadable_database(tmp_path: Path) -> None:
    said = _run_on_a_fresh_database(tmp_path, _HEALTH_OF_A_FILE_THAT_BECAME_UNREADABLE)
    assert said == "healthy unhealthy"
