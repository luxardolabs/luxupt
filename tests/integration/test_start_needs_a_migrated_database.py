"""The app never migrates its database: it refuses one the deploy has not migrated, saying what to run.

Started on such a database, every page and the sign-in would read tables or columns that are not
there. A database a NEWER build migrated is a rollback, and starts.
"""

import os
import subprocess
import sys
from pathlib import Path

from alembic.script import ScriptDirectory

import app.db

_MIGRATIONS = Path(app.db.__file__).parent / "migrations"
_INIT_DB = "import asyncio; from app.db.database import init_db; asyncio.run(init_db())"


def _run(data_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    # A process of its own: the app's engine is bound to DATABASE_DIR when the module is imported,
    # and the test harness refuses any SQLite file but the suite's own.
    return subprocess.run(
        [sys.executable, *args],
        env={**os.environ, "DATABASE_DIR": str(data_dir)},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _migrate(data_dir: Path, revision: str) -> None:
    """The deploy's command, as the README and the Makefile run it."""
    run = _run(data_dir, "-m", "alembic", "-c", "app/alembic.ini", "upgrade", revision)
    assert run.returncode == 0, run.stderr[-2000:]


def _stamp(data_dir: Path, revision: str) -> None:
    script = (
        "import sqlite3, sys\n"
        "with sqlite3.connect(sys.argv[1]) as conn:\n"
        "    conn.execute('UPDATE alembic_version SET version_num = ?', (sys.argv[2],))"
    )
    run = _run(data_dir, "-c", script, str(data_dir / "timelapse.db"), revision)
    assert run.returncode == 0, run.stderr[-2000:]


def test_an_empty_database_is_refused_with_the_command_to_run(tmp_path: Path) -> None:
    started = _run(tmp_path, "-c", _INIT_DB)

    assert started.returncode != 0
    assert "alembic -c app/alembic.ini upgrade head" in started.stderr


def test_a_database_one_version_behind_is_refused(tmp_path: Path) -> None:
    script = ScriptDirectory(str(_MIGRATIONS))
    head = script.get_revision(script.get_current_head())
    _migrate(tmp_path, str(head.down_revision))

    started = _run(tmp_path, "-c", _INIT_DB)

    assert started.returncode != 0
    assert str(head.down_revision) in started.stderr


def test_a_migrated_database_starts(tmp_path: Path) -> None:
    _migrate(tmp_path, "head")

    started = _run(tmp_path, "-c", _INIT_DB)

    assert started.returncode == 0, started.stderr[-2000:]


def test_a_database_a_newer_version_migrated_starts(tmp_path: Path) -> None:
    _migrate(tmp_path, "head")
    _stamp(tmp_path, "fromthefuture")

    started = _run(tmp_path, "-c", _INIT_DB)

    assert started.returncode == 0, started.stderr[-2000:]
