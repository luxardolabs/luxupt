"""An RTSP capture records how long it took, whether it worked or failed."""

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.clients.camera_manager import CameraManager, CameraManagerSettings

FFMPEG_SECONDS = 0.2


@pytest.mark.parametrize("returncode", [0, 1])
async def test_the_duration_covers_the_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, returncode: int
) -> None:
    frame = tmp_path / "frame.png"

    async def communicate() -> tuple[bytes, bytes]:
        await asyncio.sleep(FFMPEG_SECONDS)
        frame.write_bytes(b"x" * 6000)
        return b"", b"Conversion failed!"

    async def start_ffmpeg(*_: object, **__: object) -> SimpleNamespace:
        return SimpleNamespace(returncode=returncode, communicate=communicate)

    async def stream_url(*_: object, **__: object) -> str:
        return "rtsps://nvr-console.invalid:7441/alias"

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start_ffmpeg)
    manager = CameraManager(
        CameraManagerSettings(
            base_url="https://nvr-console.invalid/proxy/protect/integration/v1",
            api_key="k",
            verify_ssl=False,
            request_timeout=5,
            rate_limit=10,
            rate_limit_buffer=0.8,
            min_offset_seconds=1,
            max_offset_seconds=30,
            camera_refresh_interval=300,
        )
    )
    manager.client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(500))
    )
    monkeypatch.setattr(manager, "get_rtsps_url", stream_url)
    camera = SimpleNamespace(
        id="cam", name="Cam", safe_name="cam", is_connected=True, state="CONNECTED"
    )

    started = time.monotonic()
    result = await manager.capture_snapshot_rtsp(
        camera,
        str(frame),
        60,
        1_700_000_000,
        quality="high",
        output_format="png",
        png_compression_level=6,
        capture_timeout=5,
    )
    elapsed_ms = (time.monotonic() - started) * 1000
    await manager.client.aclose()

    assert result.success is (returncode == 0)
    assert result.capture_duration_ms is not None
    assert FFMPEG_SECONDS * 900 <= result.capture_duration_ms <= elapsed_ms + 50
