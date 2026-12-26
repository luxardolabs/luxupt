"""A save of the capture settings closes the camera client it opened, however it ends."""

import asyncio
import functools
from collections.abc import Iterator

import httpx
import pytest
from httpx import AsyncClient

from app.workers.fetch_service import FetchService

FETCH_URL = "/cameras/fetch-settings"
CONNECTION = {
    "rtsp_output_format": "png",
    "base_url": "https://console.invalid/v1",
    "api_key": "key",
}


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[httpx.AsyncClient]]:
    """Every HTTP client a camera manager opens. The console lists no camera."""
    clients: list[httpx.AsyncClient] = []
    real = functools.partial(
        httpx.AsyncClient,
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=[])),
    )

    def build(
        *,
        verify: bool,
        limits: httpx.Limits,
        timeout: httpx.Timeout,
        headers: dict[str, str],
    ) -> httpx.AsyncClient:
        clients.append(
            real(verify=verify, limits=limits, timeout=timeout, headers=headers)
        )
        return clients[-1]

    monkeypatch.setattr("app.clients.camera_manager.httpx.AsyncClient", build)
    yield clients


@pytest.mark.parametrize("fails", [False, True], ids=["success", "failure"])
async def test_a_save_closes_the_camera_client_it_opened(
    auth_client: AsyncClient,
    opened: list[httpx.AsyncClient],
    monkeypatch: pytest.MonkeyPatch,
    fails: bool,
) -> None:
    if fails:

        async def no_answer(self: FetchService) -> None:
            raise RuntimeError("no answer")

        monkeypatch.setattr(FetchService, "_sync_cameras_to_db", no_answer)

    saved = await auth_client.post(
        FETCH_URL,
        data=CONNECTION,
    )

    assert ("connection failed" if fails else "Found 0 camera") in saved.text
    assert [client.is_closed for client in opened] == [True]


async def test_a_save_cut_off_closes_the_camera_client_too(
    auth_client: AsyncClient,
    opened: list[httpx.AsyncClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waiting = asyncio.Event()

    async def never(self: FetchService) -> None:
        waiting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(FetchService, "_sync_cameras_to_db", never)
    save = asyncio.create_task(
        auth_client.post(
            FETCH_URL,
            data=CONNECTION,
        )
    )
    async with asyncio.timeout(10):
        await waiting.wait()
    save.cancel()
    await asyncio.gather(save, return_exceptions=True)

    assert [client.is_closed for client in opened] == [True]
