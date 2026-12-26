"""What the settings saves do at their edges: crossed offsets, a missing row, backups."""

import asyncio
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.clients.camera_manager import (
    Camera,
    CameraManager,
    calculate_consecutive_offsets,
)
from app.crud.backup_settings_crud import backup_settings_crud
from app.crud.fetch_settings_crud import fetch_settings_crud
from app.crud.user_crud import user_crud
from app.models.backup_settings_model import BackupSettings
from app.models.fetch_settings_model import FetchSettings
from app.models.scheduler_settings_model import SchedulerSettings
from app.services.core import backup_core_service
from app.services.core.backup_core_service import BackupCoreService
from app.workers.fetch_service import FetchService

FETCH_URL = "/cameras/fetch-settings"
BACKUP_URL = "/system/backup-settings"
Maker = async_sessionmaker[AsyncSession]
FORM = {"rtsp_output_format": "png"}


async def test_the_smallest_offset_alone_spaces_the_cameras(db: AsyncSession) -> None:
    """With 60 above a largest of 10, the cameras would be 60 seconds apart."""
    await fetch_settings_crud.update_settings(
        db, obj_in={"min_offset_seconds": 60, "max_offset_seconds": 10}
    )
    manager = CameraManager(await FetchService()._load_camera_manager_settings())
    cameras = [
        Camera(
            id=name,
            name=name,
            state="CONNECTED",
            mac="",
            is_connected=True,
            is_recording=True,
        )
        for name in ("a", "b", "c")
    ]

    spacing = manager.calculate_optimal_offset_seconds(len(cameras))

    assert calculate_consecutive_offsets(cameras, spacing) == {
        "a": 60,
        "b": 120,
        "c": 180,
    }


async def _offsets(db: AsyncSession) -> tuple[int, int]:
    row = (await db.execute(select(FetchSettings))).scalar_one()
    await db.refresh(row)
    return row.min_offset_seconds, row.max_offset_seconds


@pytest.mark.parametrize(
    ("form", "stored"),
    [
        ({"min_offset_seconds": "60", "max_offset_seconds": "10"}, None),
        ({"min_offset_seconds": "16", "max_offset_seconds": ""}, None),
        ({"min_offset_seconds": "", "max_offset_seconds": "1"}, None),
        ({"min_offset_seconds": "10", "max_offset_seconds": "10"}, (10, 10)),
        ({"min_offset_seconds": "15"}, (15, 15)),
    ],
)
async def test_a_smallest_offset_above_the_largest_is_refused(
    auth_client: AsyncClient,
    db: AsyncSession,
    form: dict[str, str],
    stored: tuple[int, int] | None,
) -> None:
    """The stored offsets are 2 and 15, and an empty field keeps its own."""
    saved = await auth_client.post(FETCH_URL, data={**FORM, **form})

    assert ("larger than Max Offset" in saved.text) is (stored is None)
    assert ("Settings not saved" in saved.text) is (stored is None)
    assert await _offsets(db) == (stored or (2, 15))


async def test_a_save_without_offsets_is_not_held_up_by_crossed_stored_ones(
    auth_client: AsyncClient, db: AsyncSession
) -> None:
    await fetch_settings_crud.update_settings(
        db, obj_in={"min_offset_seconds": 60, "max_offset_seconds": 10}
    )

    saved = await auth_client.post(FETCH_URL, data={**FORM, "max_retries": "4"})

    assert "Settings saved" in saved.text


async def test_the_panel_checks_the_two_offsets_as_they_are_typed(
    auth_client: AsyncClient,
) -> None:
    panel = await auth_client.get(FETCH_URL)

    assert "$el.min = $el.form.min_offset_seconds.value || 1" in panel.text
    assert "this.form.max_offset_seconds.min = this.value || 1" in panel.text


@pytest.mark.parametrize("missing", [FetchSettings, SchedulerSettings, BackupSettings])
@pytest.mark.parametrize(
    "page",
    [
        "/system",
        "/system/about",
        "/cameras",
        FETCH_URL,
        "/timelapses/scheduler",
        "/system/partials/backup-settings",
    ],
)
async def test_a_page_opens_with_a_settings_row_missing(
    auth_client: AsyncClient,
    db: AsyncSession,
    missing: type[FetchSettings | SchedulerSettings | BackupSettings],
    page: str,
) -> None:
    await db.execute(delete(missing))
    await db.flush()

    assert (await auth_client.get(page)).status_code == 200


async def test_a_refusal_is_in_plain_words(auth_client: AsyncClient) -> None:
    refused = await auth_client.post(FETCH_URL, data={**FORM, "max_retries": "99"})

    assert "Not saved: max retries: must be less than or equal to 10." in refused.text


async def test_turning_backups_off_keeps_where_and_how_often(
    auth_client: AsyncClient, db: AsyncSession
) -> None:
    """The panel sends only the toggle, which is unchecked and so sends nothing."""
    form = {
        "enabled": "true",
        "retention": "7",
        "interval_hours": "12",
        "backup_dir": "nightly",
    }
    assert (await auth_client.post(BACKUP_URL, data=form)).status_code == 200

    assert (await auth_client.post(BACKUP_URL)).status_code == 200

    row = await backup_settings_crud.get_settings(db)
    await db.refresh(row)
    assert (row.retention, row.interval, row.backup_dir) == (0, 12 * 3600, "nightly")


@pytest.mark.parametrize("left_out", ["retention", "interval_hours"])
async def test_backups_are_not_turned_on_without_a_number(
    auth_client: AsyncClient, left_out: str
) -> None:
    form = {"enabled": "true", "retention": "7", "interval_hours": "12", left_out: ""}

    refused = await auth_client.post(BACKUP_URL, data=form)

    assert refused.status_code == 400
    assert "how many backups to keep" in refused.text


async def _signed_in(client: AsyncClient, durable_db: Maker) -> None:
    async with durable_db() as db:
        await user_crud.create_user(db, username="saver", password="saver-pass-123")
        await db.commit()
    form = {"username": "saver", "password": "saver-pass-123"}
    assert (await client.post("/login", data=form)).status_code in (302, 303)


async def test_two_backup_saves_at_once_store_one_of_them_whole(
    client: AsyncClient, durable_db: Maker
) -> None:
    await _signed_in(client, durable_db)

    saves = await asyncio.gather(
        *[
            client.post(
                BACKUP_URL,
                data={
                    "enabled": "true",
                    "retention": str(n),
                    "interval_hours": str(n),
                    "backup_dir": f"dir{n}",
                },
            )
            for n in range(1, 7)
        ]
    )

    assert [save.status_code for save in saves] == [200] * 6
    async with durable_db() as db:
        row = await backup_settings_crud.get_settings(db)
    n = row.retention
    assert (row.interval, row.backup_dir) == (n * 3600, f"dir{n}")


@pytest.fixture
def backups(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Four earlier backups, in the folder the service writes to."""
    monkeypatch.setattr(backup_core_service, "OUTPUT_DIR", tmp_path)
    folder = tmp_path / "backups"
    folder.mkdir()
    for n in range(4):
        (folder / f"timelapse_2026010{n + 1}_000000.db").write_bytes(b"")
    return folder


def _files(folder: Path) -> list[Path]:
    return list(folder.iterdir())


@pytest.mark.parametrize(
    ("saved", "left"), [(10, 5), (2, 2), (0, 5)], ids=["more", "fewer", "off"]
)
async def test_a_save_during_a_backup_decides_which_backups_stay(
    durable_db: Maker,
    backups: Path,
    monkeypatch: pytest.MonkeyPatch,
    saved: int,
    left: int,
) -> None:
    async def store(retention: int) -> None:
        async with durable_db() as db:
            await backup_settings_crud.update_settings(
                db, obj_in={"retention": retention}
            )
            await db.commit()

    loop = asyncio.get_running_loop()

    def slow(self: BackupCoreService, folder: Path) -> tuple[Path, int]:
        asyncio.run_coroutine_threadsafe(store(saved), loop).result(10)
        made = folder / f"timelapse_{datetime.now(UTC):%Y%m%d_%H%M%S}.db"
        made.write_bytes(b"")
        return made, 0

    await store(3)
    monkeypatch.setattr(BackupCoreService, "_write_backup_sync", slow)

    made = await BackupCoreService().backup_now()

    kept = _files(backups)
    assert made in kept
    assert len(kept) == left


async def test_a_shorter_interval_counts_without_waiting_for_the_old_one(
    durable_db: Maker, backups: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = 0
    service = BackupCoreService()

    async def store(interval: int) -> None:
        async with durable_db() as db:
            await backup_settings_crud.update_settings(
                db, obj_in={"retention": 5, "interval": interval}
            )
            await db.commit()

    def make(self: BackupCoreService, folder: Path) -> tuple[Path, int]:
        nonlocal made
        made += 1
        if made == 2:
            service.running = False
        return folder / f"timelapse_20260201_00000{made}.db", 0

    monkeypatch.setattr(BackupCoreService, "_write_backup_sync", make)
    monkeypatch.setattr(backup_core_service, "CHECK_SECONDS", 0.05, raising=False)
    await store(168 * 3600)
    running = asyncio.create_task(service.start())
    await asyncio.sleep(0.4)
    first = made
    await store(0)

    try:
        async with asyncio.timeout(10):
            await running
    except TimeoutError:
        pytest.fail(f"{made} backup made: the old interval still counts")

    assert (first, made) == (1, 2)


@pytest.mark.parametrize(
    "panel", [FETCH_URL, "/system/partials/backup-settings", "/clips/settings"]
)
async def test_the_save_button_is_not_marked_twice_for_one_request(
    auth_client: AsyncClient, panel: str
) -> None:
    """htmx never clears the mark of an element that is both the indicator and the disabled one."""
    form = (await auth_client.get(panel)).text

    disabled = set(re.findall(r'hx-disabled-elt="([^"]+)"', form))
    marked = set(re.findall(r'hx-indicator="([^"]+)"', form))
    assert disabled
    assert not disabled & marked


@pytest.mark.parametrize("failures", [0, 1])
async def test_a_backup_folder_unreachable_for_a_moment_costs_no_interval(
    durable_db: Maker,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failures: int,
) -> None:
    """A network disk that answers EIO once, with a week between backups (0: the control)."""
    async with durable_db() as session:
        await backup_settings_crud.update_settings(
            session, obj_in={"retention": 5, "interval": 168 * 3600}
        )
        await session.commit()
    monkeypatch.setattr(backup_core_service, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(backup_core_service, "CHECK_SECONDS", 0.05)
    monkeypatch.setattr(backup_core_service, "RETRY_SECONDS", 0.1)
    tries = 0
    write = BackupCoreService._write_backup_sync

    def flaky(self: BackupCoreService, folder: Path) -> tuple[Path, int]:
        nonlocal tries
        tries += 1
        if tries <= failures:
            raise OSError(5, "Input/output error")
        return write(self, folder)

    monkeypatch.setattr(BackupCoreService, "_write_backup_sync", flaky)
    service = BackupCoreService()
    task = asyncio.create_task(service.start())
    await asyncio.sleep(2)
    # Let the round finish: cancelled while a connection opens, it would leave it open
    service.running = False
    await task

    assert tries == failures + 1
    assert len(_files(tmp_path / "backups")) == 1


@pytest.mark.parametrize("folder", ["backups", "elsewhere"], ids=["control", "moved"])
async def test_a_new_folder_saved_during_a_backup_does_not_thin_the_old_one(
    durable_db: Maker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: str
) -> None:
    """The number saved with another folder is for that folder. (control: same folder, 1 kept.)"""
    monkeypatch.setattr(backup_core_service, "OUTPUT_DIR", tmp_path)
    old = tmp_path / "backups"
    old.mkdir()
    for n in range(20):
        (old / f"timelapse_202601{n + 1:02d}_000000.db").write_bytes(b"")

    async def store(retention: int, backup_dir: str) -> None:
        async with durable_db() as db:
            await backup_settings_crud.update_settings(
                db, obj_in={"retention": retention, "backup_dir": backup_dir}
            )
            await db.commit()

    loop = asyncio.get_running_loop()

    def slow(self: BackupCoreService, target: Path) -> tuple[Path, int]:
        asyncio.run_coroutine_threadsafe(store(1, folder), loop).result(10)
        made = target / f"timelapse_{datetime.now(UTC):%Y%m%d_%H%M%S}.db"
        made.write_bytes(b"")
        return made, 0

    await store(30, "backups")
    monkeypatch.setattr(BackupCoreService, "_write_backup_sync", slow)
    await BackupCoreService().backup_now()

    assert len(_files(old)) == (1 if folder == "backups" else 21)


@pytest.mark.parametrize(
    ("model", "url", "form"),
    [
        (
            FetchSettings,
            "/cameras/fetch-settings",
            {
                "rtsp_output_format": "png",
                "min_offset_seconds": "3",
                "max_offset_seconds": "9",
            },
        ),
        (
            BackupSettings,
            "/system/backup-settings",
            {"enabled": "true", "retention": "3", "interval_hours": "2"},
        ),
        (BackupSettings, "/system/backup-settings", {}),
    ],
)
async def test_a_save_works_with_its_row_missing(
    auth_client: AsyncClient,
    db: AsyncSession,
    model: type[FetchSettings | BackupSettings],
    url: str,
    form: dict[str, str],
) -> None:
    await db.execute(delete(model))
    await db.flush()
    db.expunge_all()

    saved = await auth_client.post(url, data=form)

    assert saved.status_code == 200
    assert "aved" in saved.text
    row = (await db.execute(select(model))).scalar_one()
    assert row.created_at is not None
    assert row.updated_at is not None


@pytest.mark.parametrize(
    ("method", "url"),
    [
        ("GET", "/images/delete"),
        ("GET", "/images/delete/preview?camera=x"),
        ("DELETE", "/images/delete?camera=x&expected_count=0&expected_timestamp_sum=0"),
        ("POST", "/system/backup-settings"),
        ("POST", "/cameras/fetch-settings"),
    ],
)
@pytest.mark.parametrize("signed_in", [True, False])
async def test_only_an_admin_reaches_the_changed_routes(
    client: AsyncClient, db: AsyncSession, method: str, url: str, signed_in: bool
) -> None:
    if signed_in:
        await user_crud.create_user(
            db, username="plain", password="plain-pass-123", is_admin=False
        )
        login = {"username": "plain", "password": "plain-pass-123"}
        assert (await client.post("/login", data=login)).status_code in (302, 303)

    answer = await client.request(method, url, headers={"HX-Request": "true"})

    if signed_in:
        assert answer.status_code == 403
    else:
        assert answer.headers["HX-Redirect"].endswith(("/login", "/setup"))


@pytest.mark.parametrize(
    ("url", "form"),
    [
        (FETCH_URL, {**FORM, "min_offset_seconds": "60", "max_offset_seconds": "10"}),
        (FETCH_URL, {**FORM, "max_retries": "99"}),
        ("/cameras/nowhere/settings", {}),
        ("/timelapses/scheduler", {"days_ago": "99"}),
        (BACKUP_URL, {"enabled": "true", "retention": "500", "interval_hours": "1"}),
    ],
)
async def test_a_refused_save_answers_400(
    auth_client: AsyncClient, url: str, form: dict[str, str]
) -> None:
    """The page tells a refusal by the status, also when the panel that would show it is gone."""
    assert (await auth_client.post(url, data=form)).status_code == 400


async def test_a_backup_cut_short_leaves_no_file_that_counts_as_one(
    backups: Path, monkeypatch: pytest.MonkeyPatch, durable_db: Maker
) -> None:
    before = _files(backups)
    unreadable = backups.parent / "not-a-database"
    unreadable.write_bytes(b"x" * 8192)
    monkeypatch.setattr(backup_core_service, "DATABASE_PATH", unreadable)

    assert await BackupCoreService().backup_now() is None

    assert _files(backups) == before
