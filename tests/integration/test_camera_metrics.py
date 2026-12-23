"""The camera gauges on /metrics count every camera, each state on its own."""

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.camera_model import Camera


def _gauge(text: str, name: str) -> int:
    (value,) = [
        line.split()[-1] for line in text.splitlines() if line.startswith(f"{name} ")
    ]
    return int(float(value))


async def test_each_camera_gauge_counts_its_own_state(
    client: AsyncClient, db: AsyncSession
) -> None:
    states = [
        # active, connected, recording
        (True, True, True),
        (True, True, False),
        (True, False, False),
        (False, True, False),
        (False, False, False),
    ]
    for i, (active, connected, recording) in enumerate(states):
        db.add(
            Camera(
                camera_id=f"cam{i}",
                name=f"cam{i}",
                safe_name=f"cam{i}",
                is_active=active,
                is_connected=connected,
                is_recording=recording,
            )
        )
    await db.commit()

    text = (await client.get("/metrics")).text

    assert _gauge(text, "unifi_timelapse_cameras_total") == 5
    assert _gauge(text, "unifi_timelapse_cameras_active") == 3
    assert _gauge(text, "unifi_timelapse_cameras_connected") == 3
    assert _gauge(text, "unifi_timelapse_cameras_recording") == 1


async def test_more_cameras_than_a_page_are_all_counted(
    client: AsyncClient, db: AsyncSession
) -> None:
    db.add_all(
        Camera(camera_id=f"many{i}", name=f"many{i}", safe_name=f"many{i}")
        for i in range(1001)
    )
    await db.commit()

    text = (await client.get("/metrics")).text

    assert _gauge(text, "unifi_timelapse_cameras_total") == 1001


async def test_no_cameras_are_zeroes(client: AsyncClient) -> None:
    text = (await client.get("/metrics")).text

    for state in ("total", "active", "connected", "recording"):
        assert _gauge(text, f"unifi_timelapse_cameras_{state}") == 0
