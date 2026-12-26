"""`restore` puts a backup in the database's place, or leaves everything as it was."""

import fcntl
import shutil
import signal
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

import app.cli.commands as cli
import app.main as cli_main
from app.db.restore import RestoreRefusedError, restore_database

# The files here are the test's own, opened as a restore opens them
pytestmark = pytest.mark.usefixtures("real_commits")

HEAD = "e5c9b2d7a814"
OLDER = "e1b6d4f7a902"


def _database(path: Path, mark: str, revision: str = HEAD) -> Path:
    """A database with what a restore reads of LuxUPT's, and a mark to know it by."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.executescript(
            "PRAGMA journal_mode = WAL;"
            "CREATE TABLE alembic_version (version_num);"
            "CREATE TABLE captures (id); CREATE TABLE timelapses (id);"
            "CREATE TABLE jobs (status, error, pid, completed_at);"
            "CREATE TABLE marks (mark);"
            "CREATE TABLE backup_settings (retention); CREATE TABLE fetch_settings (id);"
            "CREATE TABLE scheduler_settings (keep_images);"
            "INSERT INTO backup_settings VALUES (3); INSERT INTO fetch_settings VALUES (1);"
            "INSERT INTO scheduler_settings VALUES (0);"
        )
        db.execute("INSERT INTO alembic_version VALUES (?)", (revision,))
        db.execute("INSERT INTO marks VALUES (?)", (mark,))
        db.commit()
    return path


def _read(path: Path, sql: str = "SELECT mark FROM marks") -> list[tuple[str, ...]]:
    with closing(sqlite3.connect(path)) as db:
        return db.execute(sql).fetchall()


@pytest.fixture(autouse=True)
def ctrl_c() -> Iterator[None]:
    """A restore leaves Ctrl-C ignored for its caller to put back."""
    before = signal.getsignal(signal.SIGINT)
    yield
    signal.signal(signal.SIGINT, before)


@pytest.fixture
def live(tmp_path: Path) -> Path:
    return _database(tmp_path / "timelapse.db", "live")


def _restore(backup: Path, live: Path) -> Path | None:
    return restore_database(backup, live, live.with_name("nightly.lock"))


def _left(live: Path) -> set[str]:
    return {p.name for p in live.parent.iterdir() if p.is_file()} - {"nightly.lock"}


@pytest.mark.parametrize("revision", [HEAD, OLDER])
def test_the_backup_takes_the_place_and_the_database_is_kept(
    live: Path, revision: str
) -> None:
    backup = _database(live.parent / "backups" / "b.db", "backup", revision)
    kept = _restore(backup, live)
    assert kept
    assert _read(live) == [("backup",)]
    assert _read(kept) == [("live",)]
    assert _read(backup) == [("backup",)]


def test_a_second_restore_keeps_the_first_database_and_either_undoes(
    live: Path,
) -> None:
    first = _restore(_database(live.parent / "backups" / "b1.db", "b1"), live)
    _restore(_database(live.parent / "backups" / "b2.db", "b2"), live)
    assert first
    assert _read(live) == [("b2",)]
    assert _read(first) == [("live",)]
    _restore(first, live)
    assert _read(live) == [("live",)]


def _killed(live: Path) -> Path:
    """The database as a kill leaves it: its last commit is only in the log."""
    writer = sqlite3.connect(live)
    writer.execute("UPDATE marks SET mark = 'only in the log'")
    writer.commit()
    folder = live.parent / "killed"
    folder.mkdir()
    for name in ("timelapse.db", "timelapse.db-wal"):
        shutil.copy(live.with_name(name), folder / name)
    writer.close()
    return folder / "timelapse.db"


def test_what_a_killed_luxupt_left_in_the_log_is_kept_with_it(live: Path) -> None:
    killed = _killed(live)
    kept = _restore(_database(live.parent / "backups" / "b.db", "backup"), killed)

    assert kept
    assert _read(killed) == [("backup",)]
    assert _read(kept) == [("only in the log",)]


def test_a_log_whose_database_was_moved_is_not_read_into_the_backup(live: Path) -> None:
    killed = _killed(live)
    killed.rename(killed.with_name("timelapse.db.bad"))

    kept = _restore(_database(live.parent / "backups" / "b.db", "backup"), killed)

    assert kept is None
    assert _read(killed) == [("backup",)]


def test_a_last_move_that_fails_puts_the_database_back(
    live: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    move = Path.rename

    def fail_on_the_copy(path: Path, target: Path) -> Path:
        if path.name == "timelapse.db.restoring":
            raise OSError(5, "Input/output error")
        return move(path, target)

    monkeypatch.setattr(Path, "rename", fail_on_the_copy)
    with pytest.raises(RestoreRefusedError, match="Input/output error"):
        _restore(_database(live.parent / "backups" / "b.db", "backup"), live)
    assert _read(live) == [("live",)]
    assert _left(live) == {"timelapse.db"}


def test_live_jobs_of_the_backup_are_ended(live: Path) -> None:
    """At its start LuxUPT removes the unrecorded video of a job it finds live."""
    backup = _database(live.parent / "backups" / "b.db", "backup")
    with closing(sqlite3.connect(backup)) as db:
        db.executemany(
            "INSERT INTO jobs (status, pid) VALUES (?, 7)",
            [("running",), ("pending",), ("completed",)],
        )
        db.commit()
    _restore(backup, live)
    rows = _read(live, "SELECT status, pid, error IS NULL FROM jobs ORDER BY rowid")
    assert rows == [("failed", None, 0), ("failed", None, 0), ("completed", 7, 1)]


def _set_limits(path: Path, backups: int, clip_days: int, keep_images: int) -> None:
    with closing(sqlite3.connect(path)) as db:
        db.execute("ALTER TABLE fetch_settings ADD COLUMN clip_retention_days")
        db.execute("UPDATE backup_settings SET retention = ?", (backups,))
        db.execute("UPDATE fetch_settings SET clip_retention_days = ?", (clip_days,))
        db.execute("UPDATE scheduler_settings SET keep_images = ?", (keep_images,))
        db.commit()


@pytest.mark.parametrize("older", [False, True], ids=["same", "before-the-setting"])
def test_files_are_deleted_by_the_limits_set_now(live: Path, older: bool) -> None:
    """LuxUPT applies them in its first seconds, before anyone can raise them again."""
    backup = _database(live.parent / "backups" / "b.db", "backup")
    if not older:
        _set_limits(backup, 3, 90, 0)
    _set_limits(live, 30, 0, 1)
    _restore(backup, live)
    assert _read(live) == [("backup",)]
    limits = _read(
        live,
        "SELECT retention, clip_retention_days, keep_images "
        "FROM backup_settings, fetch_settings, scheduler_settings",
    )
    assert limits == [(30, 0, 1)]


def test_an_emptied_database_keeps_its_log(live: Path) -> None:
    killed = _killed(live)
    killed.write_bytes(b"")
    kept = _restore(_database(live.parent / "backups" / "b.db", "backup"), killed)
    assert kept
    assert kept.with_name(f"{kept.name}-wal").stat().st_size > 0
    assert _read(killed) == [("backup",)]


def _with_a_journal(path: Path) -> Path:
    """As a kill leaves a backup written over an older one: a mix that passes SQLite's check."""
    _database(path, "backup")
    path.with_name(f"{path.name}-journal").write_bytes(b"the older one's pages")
    return path


def _cut_short(path: Path) -> Path:
    whole = path.read_bytes()
    path.write_bytes(whole[: len(whole) // 2])
    return path


def _other_program(path: Path) -> Path:
    path.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE other (id)")
    return path


def _text(path: Path) -> Path:
    path.parent.mkdir(exist_ok=True)
    path.write_text("not a database, but long enough to be read as one" * 100)
    return path


@pytest.mark.parametrize(
    "make",
    [
        lambda path: path,
        lambda path: _cut_short(_database(path, "backup")),
        _with_a_journal,
        _other_program,
        _text,
        lambda path: _database(path, "backup", "fffffffffff0"),
        lambda path: path.parent.parent / "timelapse.db",
    ],
    ids=["missing", "cut-short", "journal", "another", "text", "newer", "itself"],
)
def test_an_unusable_backup_changes_nothing(live: Path, make: object) -> None:
    assert callable(make)
    with pytest.raises(RestoreRefusedError):
        _restore(make(live.parent / "backups" / "b.db"), live)
    assert _read(live) == [("live",)]
    assert _left(live) == {"timelapse.db"}


def test_a_copy_that_fails_halfway_changes_nothing(live: Path) -> None:
    """Any error of SQLite's while the copy is made ready, a full disk's among them."""
    backup = _database(live.parent / "backups" / "b.db", "backup")
    with closing(sqlite3.connect(backup)) as db:
        db.execute("ALTER TABLE jobs DROP COLUMN pid")
        db.commit()
    with pytest.raises(RestoreRefusedError, match="could not be copied"):
        _restore(backup, live)
    assert _read(live) == [("live",)]
    assert _left(live) == {"timelapse.db"}


def test_a_running_luxupt_is_not_restored_under(live: Path) -> None:
    backup = _database(live.parent / "backups" / "b.db", "backup")
    with live.with_name("nightly.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(RestoreRefusedError, match="Stop it first"):
            _restore(backup, live)
    assert _read(live) == [("live",)]


@pytest.mark.parametrize(
    ("arguments", "code"),
    [
        ([], 2),
        (["--backup"], 2),
        (["output/b.db"], 2),
        (["--backup", ""], 2),
        (["--backup", "missing.db"], 1),
        (["--backup=missing.db"], 1),
    ],
)
async def test_the_command_says_when_it_did_nothing(
    live: Path, monkeypatch: pytest.MonkeyPatch, arguments: list[str], code: int
) -> None:
    monkeypatch.setattr(cli, "DATABASE_PATH", live)
    monkeypatch.setattr(cli.sys, "argv", ["app.main", "restore", *arguments])
    monkeypatch.setattr(cli_main, "configure_logging", lambda **_kw: None)
    with pytest.raises(SystemExit) as exited:
        await cli_main.main()
    assert exited.value.code == code
    assert _read(live) == [("live",)]


async def test_the_command_restores_and_names_the_kept_file(
    live: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    backup = _database(live.parent / "backups" / "b.db", "backup")
    monkeypatch.setattr(cli, "DATABASE_PATH", live)
    monkeypatch.setattr(
        cli.sys, "argv", ["app.main", "restore", "--backup", str(backup)]
    )
    monkeypatch.setattr(cli_main, "configure_logging", lambda **_kw: None)
    await cli_main.main()
    assert "timelapse_replaced_" in capsys.readouterr().out
    assert _read(live) == [("backup",)]


async def test_ctrl_c_before_the_files_move_restores_nothing_and_says_so(
    live: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    backup = _database(live.parent / "backups" / "b.db", "backup")

    def pressed(_database: Path, _copy: Path) -> None:
        signal.raise_signal(signal.SIGINT)

    monkeypatch.setattr(shutil, "copymode", pressed)
    monkeypatch.setattr(cli, "DATABASE_PATH", live)
    monkeypatch.setattr(
        cli.sys, "argv", ["app.main", "restore", "--backup", str(backup)]
    )
    monkeypatch.setattr(cli_main, "configure_logging", lambda **_kw: None)
    before = signal.getsignal(signal.SIGINT)
    with pytest.raises(SystemExit) as exited:
        await cli_main.main()
    assert exited.value.code == 130
    assert "Nothing was restored" in capsys.readouterr().err
    assert _read(live) == [("live",)]
    assert _left(live) == {"timelapse.db"}
    assert signal.getsignal(signal.SIGINT) is before
