# app/cli/commands.py

"""CLI commands for the application."""

import asyncio
import getpass
import logging
import signal
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path

import httpx

from app.clients.camera_manager import (
    Camera,
    CameraManager,
    ProtectApiUnavailableError,
)
from app.core.startup import print_banner, print_configuration
from app.db.database import DATABASE_PATH, get_db_context, init_db
from app.db.restore import RestoreRefusedError, restore_database
from app.schemas.retention_schema import PruneCounts
from app.services.core.settings_core_service import SettingsCoreService
from app.utils.timezones import business_day
from app.web.main import start_web_server
from app.workers.fetch_service import FetchService
from app.workers.nightly_timelapse_service import LOCK_FILE, NightlyTimelapseService
from app.workers.retention_service import (
    PruneRefusedError,
    count_older,
    prune_activities,
    prune_captures,
)

logger = logging.getLogger(__name__)


async def run_fetch_only() -> None:
    """Run only the fetch service."""
    fetch_service = FetchService()

    try:
        await fetch_service.start()
    except KeyboardInterrupt:
        logger.info("Interrupted by user")
    except Exception as e:
        logger.exception("Fetch service error", extra={"error_type": type(e).__name__})
    finally:
        await fetch_service.stop()


async def run_timelapse_only() -> None:
    """Run only the time-lapse service."""
    timelapse_service = NightlyTimelapseService()

    try:
        await timelapse_service.start()
    except KeyboardInterrupt:
        logger.info("Interrupted by user")
    except Exception as e:
        logger.exception(
            "Timelapse service error", extra={"error_type": type(e).__name__}
        )
    finally:
        await timelapse_service.stop()


async def run_web_only() -> None:
    """Run only the web interface."""
    try:
        await start_web_server()
    except ImportError as e:
        logger.exception(
            "Web interface dependencies not available",
            extra={"error_type": type(e).__name__},
        )
    except Exception as e:
        logger.exception("Web server error", extra={"error_type": type(e).__name__})


async def create_timelapse_now() -> None:
    """Create time-lapse videos immediately and exit."""
    timelapse_service = NightlyTimelapseService()

    try:
        await timelapse_service.create_timelapse_now()
        logger.info("Timelapse creation completed")
    except Exception as e:
        logger.exception(
            "Error creating timelapse", extra={"error_type": type(e).__name__}
        )


async def test_cameras() -> bool:
    """Ask UniFi Protect for its cameras and one snapshot of each. True when every one answered.

    Nothing is kept: the snapshots go to a temporary folder, and no capture is recorded. The report
    goes to standard output: it is the command's answer, whatever LOG_LEVEL is.
    """
    await init_db()
    async with get_db_context(read_only=True) as db:
        settings = await SettingsCoreService(db).get_camera_manager_settings()
    if not settings.base_url or not settings.api_key:
        sys.stdout.write(
            "UniFi Protect is not set up: its address or API key is missing. Set both under "
            "Cameras → Capture Settings, or in the environment\n"
        )
        return False
    async with CameraManager(settings) as manager:
        try:
            _check_port(settings.base_url)
            cameras = await manager.get_cameras(force_refresh=True)
        except (
            httpx.HTTPError,
            httpx.InvalidURL,
            ProtectApiUnavailableError,
            TimeoutError,
            TypeError,
            ValueError,
        ) as e:
            sys.stdout.write(
                f"UniFi Protect did not give its list of cameras: {_why_no_list(e)}\n"
            )
            return False
        if not cameras:
            sys.stdout.write("UniFi Protect answered, but it has no cameras\n")
            return False
        return await _snapshot_each(manager, cameras)


def _check_port(address: str) -> None:
    """Refuse a port no address can have: the client passes it on, and the connection breaks on it."""
    if (httpx.URL(address).port or 0) > 65535:
        raise httpx.InvalidURL("The port is above 65535")


def _why_no_list(error: Exception) -> str:
    """What went wrong, in words. The client's own text can quote the address, a password in it
    included, or the API key, so it is shown only where it names neither."""
    match error:
        case httpx.HTTPStatusError():
            status = error.response.status_code
            hint = ". Check the API key" if status in (401, 403) else ""
            return f"it answered HTTP {status}{hint}"
        case TimeoutError() | httpx.TimeoutException():
            return "it did not answer in time"
        case httpx.ConnectError() | ProtectApiUnavailableError():
            return str(error)
        case httpx.InvalidURL() | httpx.UnsupportedProtocol():
            return "its address is not a valid https:// address"
        case httpx.LocalProtocolError() | UnicodeError():
            return "the address or the API key holds a character that cannot be sent"
        case httpx.HTTPError():
            return "the connection was lost"
        case _:
            return "its answer is not a list of cameras"


async def _snapshot_each(manager: CameraManager, cameras: list[Camera]) -> bool:
    """Take one snapshot of each camera, and say how it went."""
    working = 0
    with tempfile.TemporaryDirectory() as folder:
        for number, camera in enumerate(cameras):
            # Within the request limit, or Protect refuses a camera that works
            await asyncio.sleep(1 / manager.settings.effective_rate_limit)
            result = await manager.capture_snapshot(
                camera,
                str(Path(folder) / f"{number}.jpg"),
                interval=60,
                timestamp=int(datetime.now(UTC).timestamp()),
                retry_count=0,
                high_quality=False,
            )
            working += result.success
            outcome = "OK" if result.success else f"failed: {result.error_message}"
            sys.stdout.write(f"{camera.name}: {outcome}\n")
    sys.stdout.write(f"{working} of {len(cameras)} cameras gave a snapshot\n")
    return working == len(cameras)


async def set_protect_creds(username: str, password: str) -> None:
    """Store UniFi Protect username/password in fetch_settings.

    Used to set the credentials required for private-API endpoints
    (recording-snapshot, video/export). The Setup UI does the same thing.
    """
    # Through the core service, not straight into crud: only core touches crud, and reaching
    # it from here skips the core method layer exactly as importing crud would
    # (fw.no_crud_reach_through). get_db_context owns the transaction, so no commit here.
    async with get_db_context() as db:
        await SettingsCoreService(db).update_fetch_settings(
            {"username": username, "password": password}
        )
    logger.info(
        "Stored Protect credentials in fetch_settings",
        extra={"username": username},
    )


async def prune(before: date, only: str | None, *, apply: bool) -> None:
    """Report what is older than `before`, and with `apply` remove it.

    The report goes to standard output: it is the command's answer, whatever LOG_LEVEL is.
    """
    found = await count_older(before)
    size_mb = round(found.captures_size / 1024 / 1024)
    sys.stdout.write(
        f"Before {before}: {found.captures} captures ({size_mb} MB of images) and "
        f"{found.activities} activity log entries\n"
    )
    if not apply:
        sys.stdout.write("Nothing was removed. Add --apply yes to remove it\n")
        return
    if only in (None, "activities"):
        try:
            activities = await prune_activities(before)
        except PruneRefusedError as e:
            _print_removed_activities(e.removed)
            raise
        _print_removed_activities(activities)
    if only in (None, "captures"):
        try:
            captures = await prune_captures(before)
        except PruneRefusedError as e:
            _print_removed(e.removed)
            raise
        _print_removed(captures)


def _print_removed_activities(removed: PruneCounts) -> None:
    sys.stdout.write(f"Removed {removed.activities} activity log entries\n")


def _print_removed(removed: PruneCounts) -> None:
    sys.stdout.write(
        f"Removed {removed.captures} captures and {removed.images} image files\n"
    )


def _prune_flags(argv: list[str]) -> dict[str, str]:
    """The flags as `--name value` or `--name=value`. Any other word is refused, never skipped: a
    mistyped `--only` that was ignored would remove more than was asked."""
    flags: dict[str, str] = {}
    words = iter(argv)
    for word in words:
        name, equals, value = word.partition("=")
        if name not in ("--before", "--only", "--apply"):
            raise ValueError(f"does not know {word!r}")
        if name[2:] in flags:
            raise ValueError(f"{name} is given twice")
        flags[name[2:]] = value if equals else next(words, "")
    return flags


async def _run_prune(argv: list[str]) -> None:
    """Read the prune command's flags and run it. A wrong flag or a refusal exits non-zero."""
    try:
        flags = _prune_flags(argv)
        before = date.fromisoformat(flags.get("before", ""))
        today = business_day()
        if before > today:
            raise ValueError(
                f"--before is in the future: use {today}, today, or an earlier date"
            )
        only = flags.get("only")
        if only not in (None, "captures", "activities"):
            raise ValueError("--only takes captures or activities")
        if flags.get("apply", "no") not in ("yes", "no"):
            raise ValueError("--apply takes yes or no")
    except ValueError as e:
        sys.stderr.write(
            f"prune: {e}. Usage: prune --before YYYY-MM-DD "
            "[--only captures|activities] [--apply yes]\n"
        )
        sys.exit(2)
    try:
        await prune(before, only, apply=flags.get("apply") == "yes")
    except PruneRefusedError as e:
        sys.stderr.write(
            f"prune stopped: {e}. Once that is settled, run it again to finish\n"
        )
        sys.exit(1)


@contextmanager
def _ctrl_c_ends_it(outcome: str) -> Iterator[None]:
    """Have Ctrl-C end the command where it is, say `outcome` and exit 130.

    asyncio's own handler only cancels the task, which code that awaits nothing never sees: it
    would go on to its end, and the command exit 0.
    """
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        yield
    except KeyboardInterrupt:
        sys.stderr.write(f"\n{outcome}\n")
        sys.exit(130)
    finally:
        signal.signal(signal.SIGINT, before)


def _restore(argv: list[str]) -> None:
    """Put a backup in the database's place. A wrong flag exits 2, a refusal 1."""
    flags = argv if len(argv) != 1 else argv[0].split("=", 1)
    if len(flags) != 2 or flags[0] != "--backup" or not flags[1]:
        sys.stderr.write("Usage: restore --backup output/backups/timelapse_….db\n")
        sys.exit(2)
    try:
        with _ctrl_c_ends_it("Nothing was restored"):
            kept = restore_database(
                Path(flags[1]), DATABASE_PATH, DATABASE_PATH.with_name(LOCK_FILE)
            )
    except RestoreRefusedError as e:
        sys.stderr.write(f"Nothing was restored: {e}\n")
        sys.exit(1)
    sys.stdout.write(f"Restored {flags[1]}\n")
    if kept:
        sys.stdout.write(f"The database it replaced is kept as {kept}\n")


def _parse_kv_args(argv: list[str]) -> dict[str, str]:
    """Parse --key=value or --key value pairs from argv. Stops at first non-flag."""
    out: dict[str, str] = {}
    i = 0
    while i < len(argv):
        arg = argv[i]
        if not arg.startswith("--"):
            i += 1
            continue
        if "=" in arg:
            key, value = arg[2:].split("=", 1)
            out[key] = value
            i += 1
        else:
            key = arg[2:]
            if i + 1 >= len(argv) or argv[i + 1].startswith("--"):
                raise ValueError(f"flag --{key} expects a value")
            out[key] = argv[i + 1]
            i += 2
    return out


def _read_password() -> str:
    """The Protect password, typed unseen, or the first line of what is piped in.

    An argument would stay in the shell's history and show in the machine's process list.
    """
    if sys.stdin is None:
        return ""
    if sys.stdin.isatty():
        with _ctrl_c_ends_it("Nothing was stored"):
            try:
                return getpass.getpass("Protect password: ")
            except EOFError:
                return ""
    sys.stderr.write("Reading the Protect password from standard input\n")
    return sys.stdin.readline().rstrip("\r\n")


def show_help() -> None:
    """Show CLI help message."""
    logger.info(
        "CLI usage",
        extra={
            "application": "LuxUPT",
            "normal_operation": "uvicorn web.main:app --host 0.0.0.0 --port 8080",
            "commands": {
                "test": "Test camera connectivity and exit",
                "create": "Create time-lapse videos now and exit",
                "fetch": "Run only the image fetch service",
                "timelapse": "Run only the time-lapse creation service",
                "web": "Run only the web interface (dev)",
                "set-protect-creds": "Store the Protect login (--username X). It asks for the password, or reads it from a pipe",
                "prune": "Remove old captures and activity log entries (--before YYYY-MM-DD [--only captures|activities] [--apply yes])",
                "restore": "Put a backup in the database's place, with LuxUPT stopped (--backup FILE)",
                "help": "Show this help message",
            },
        },
    )


async def handle_cli_command(command: str) -> bool:
    """
    Handle CLI command.

    Returns True if a command was handled, False if no command matched or its arguments were not
    usable: main then exits 2, so a script that runs a mistyped mode sees it fail.
    """
    if command == "test":
        print_banner()
        logger.info("Running camera connectivity test")
        if not await test_cameras():
            sys.exit(1)
        return True

    elif command == "create":
        print_banner()
        logger.info("Creating timelapse videos now")
        await create_timelapse_now()
        return True

    elif command in ["fetch", "capture"]:
        print_banner()
        print_configuration()
        logger.info("Starting fetch service only")
        await run_fetch_only()
        return True

    elif command in ["timelapse", "video"]:
        print_banner()
        print_configuration()
        logger.info("Starting timelapse service only")
        await run_timelapse_only()
        return True

    elif command == "web":
        print_banner()
        print_configuration()
        logger.info("Starting web interface only")
        await run_web_only()
        return True

    elif command == "set-protect-creds":
        try:
            kv = _parse_kv_args(sys.argv[2:])
        except ValueError as e:
            logger.exception(
                "Argument parse error", extra={"error_type": type(e).__name__}
            )
            return False
        username = kv.get("username")
        password = kv.get("password")
        if username and not password:
            password = _read_password()
        if not username or not password:
            logger.error(
                "set-protect-creds needs --username and a password",
                extra={
                    "example": "python -m app.main set-protect-creds --username admin"
                },
            )
            return False
        await set_protect_creds(username, password)
        return True

    elif command == "prune":
        await _run_prune(sys.argv[2:])
        return True

    elif command == "restore":
        _restore(sys.argv[2:])
        return True

    elif command in ["help", "-h", "--help"]:
        show_help()
        return True

    else:
        logger.error(
            "Unknown command",
            extra={"command": command, "hint": "Use 'python -m app.main help'"},
        )
        return False
