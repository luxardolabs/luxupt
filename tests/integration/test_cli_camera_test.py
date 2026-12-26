"""`python -m app.main test` ends, says what it found, and exits non-zero unless every camera answered."""

import asyncio
from collections.abc import Callable

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.cli.commands import handle_cli_command
from app.clients.camera_manager import CameraManager
from app.core import config
from app.models.capture_model import Capture
from app.models.fetch_settings_model import FetchSettings

KEY = "The-Protect-Api-Key"
JPEG = {"Content-Type": "image/jpeg"}
Answer = Callable[[httpx.Request], httpx.Response]


def _camera(number: int) -> dict[str, str]:
    return {"id": f"cam-{number}", "name": f"Yard {number}", "state": "CONNECTED"}


@pytest.fixture
async def console(
    durable_db: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> Callable[[Answer], None]:
    """Protect is set up, and answers with what the test gives."""
    monkeypatch.setattr(config, "UNIFI_PROTECT_BASE_URL", "https://protect.invalid")
    monkeypatch.setattr(config, "UNIFI_PROTECT_API_KEY", KEY)

    def answer_with(answer: Answer) -> None:
        async def enter(self: CameraManager) -> CameraManager:
            self.client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
            return self

        monkeypatch.setattr(CameraManager, "__aenter__", enter)

    return answer_with


async def _run(capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    """(the exit code, the report)."""
    code = 0
    async with asyncio.timeout(20):
        try:
            await handle_cli_command("test")
        except SystemExit as e:
            code = int(e.code or 0)
    report = "".join(
        line
        for line in capsys.readouterr().out.splitlines(keepends=True)
        if not line.startswith("{")
    )
    return code, report


async def test_without_protect_it_says_so_and_exits_1(
    durable_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(config, "UNIFI_PROTECT_BASE_URL", None)
    monkeypatch.setattr(config, "UNIFI_PROTECT_API_KEY", None)
    async with durable_db() as db:
        settings = await db.get(FetchSettings, 1)
        assert settings is not None
        settings.base_url = settings.api_key = None
        await db.commit()

    code, report = await _run(capsys)

    assert code == 1
    assert "UniFi Protect is not set up" in report


@pytest.mark.parametrize("status", [401, 502])
async def test_a_console_that_refuses_exits_1(
    console: Callable[[Answer], None], capsys: pytest.CaptureFixture[str], status: int
) -> None:
    console(lambda _request: httpx.Response(status))

    code, report = await _run(capsys)

    assert code == 1
    assert str(status) in report
    assert KEY not in report


async def test_a_console_that_is_down_exits_1(
    console: Callable[[Answer], None], capsys: pytest.CaptureFixture[str]
) -> None:
    def refuse(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused")

    console(refuse)

    code, report = await _run(capsys)

    assert code == 1
    assert "Connection refused" in report


async def test_a_console_without_protect_exits_1(
    console: Callable[[Answer], None], capsys: pytest.CaptureFixture[str]
) -> None:
    console(lambda _request: httpx.Response(200, html="<html></html>"))

    code, report = await _run(capsys)

    assert code == 1
    assert "Protect integration API not available" in report


async def test_each_camera_is_reported_and_nothing_is_recorded(
    console: Callable[[Answer], None],
    durable_db: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    def one_fails(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/cameras"):
            return httpx.Response(200, json=[_camera(1), _camera(2)])
        if "cam-2" in request.url.path:
            return httpx.Response(503)
        return httpx.Response(200, headers=JPEG, content=b"x" * 5000)

    console(one_fails)

    code, report = await _run(capsys)

    assert code == 1
    assert "Yard 1: OK\n" in report
    assert "Yard 2: failed" in report
    assert "1 of 2 cameras gave a snapshot" in report
    async with durable_db() as db:
        assert await db.scalar(select(func.count()).select_from(Capture)) == 0


async def test_every_camera_answering_is_a_success(
    console: Callable[[Answer], None], capsys: pytest.CaptureFixture[str]
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/cameras"):
            return httpx.Response(200, json=[_camera(1)])
        return httpx.Response(200, headers=JPEG, content=b"x" * 5000)

    console(answer)

    assert await _run(capsys) == (0, "Yard 1: OK\n1 of 1 cameras gave a snapshot\n")


@pytest.mark.parametrize(
    "address",
    ["https://protect.invalid:port/x", "https://127.0.0.1:74433/x", "protect/x"],
)
async def test_a_mistyped_address_is_reported(
    durable_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    address: str,
) -> None:
    monkeypatch.setattr(config, "UNIFI_PROTECT_BASE_URL", address)
    monkeypatch.setattr(config, "UNIFI_PROTECT_API_KEY", KEY)

    code, report = await _run(capsys)

    assert code == 1
    assert "its address is not a valid https:// address" in report


async def test_an_answer_that_is_not_a_list_is_reported(
    console: Callable[[Answer], None], capsys: pytest.CaptureFixture[str]
) -> None:
    console(lambda _request: httpx.Response(200, json=5))

    code, report = await _run(capsys)

    assert code == 1
    assert "not a list of cameras" in report


async def test_a_password_in_the_address_is_not_printed(
    console: Callable[[Answer], None],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        config, "UNIFI_PROTECT_BASE_URL", "https://me:HiddenPw@protect.invalid/x"
    )
    console(lambda _request: httpx.Response(401))

    code, report = await _run(capsys)

    assert code == 1
    assert "HiddenPw" not in report


async def test_a_key_that_cannot_be_sent_is_not_printed(
    durable_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async def listen(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.close()

    server = await asyncio.start_server(listen, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr(config, "UNIFI_PROTECT_BASE_URL", f"http://127.0.0.1:{port}/x")
    monkeypatch.setattr(config, "UNIFI_PROTECT_API_KEY", f"{KEY}\nsecond-line")

    code, report = await _run(capsys)
    server.close()

    assert code == 1
    assert "a character that cannot be sent" in report
    assert KEY not in report


async def test_the_snapshots_keep_to_the_request_limit(
    console: Callable[[Answer], None],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    waits: list[float] = []

    async def wait(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr("app.cli.commands.asyncio.sleep", wait)

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/cameras"):
            return httpx.Response(200, json=[_camera(1), _camera(2)])
        return httpx.Response(200, headers=JPEG, content=b"x" * 5000)

    console(answer)

    code, _report = await _run(capsys)

    assert code == 0
    # 10 requests a second, less the 20 % kept back
    assert waits == [pytest.approx(0.125)] * 2
