"""Health probes return their declared response_model, and the status code follows the body.

Under ASGITransport the lifespan is skipped, so no service runs: /health is at
best degraded (200) and the storage paths may be missing (503). Either way the body must
match the schema and 503 must mean ``status == "unhealthy"``.
"""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.camera_manager import CameraManager
from app.core import config
from app.models import Camera
from app.models.enum_model import HealthStatus
from app.schemas.health_schema import HealthReport, LivenessReport, ReadinessReport
from app.web.main import app


async def test_health_matches_contract(client: AsyncClient) -> None:
    resp = await client.get("/health")
    report = HealthReport.model_validate(resp.json())
    assert resp.status_code == (503 if report.status == HealthStatus.UNHEALTHY else 200)
    assert {
        "database",
        "camera_manager",
        "storage",
        "services",
        "database_size",
    } <= report.checks.keys()
    # exclude_none keeps the per-check payload as it was: no null camera/services keys.
    assert "services" not in resp.json()["checks"]["database"]
    assert report.timestamp.endswith("+00:00")


async def test_liveness_matches_contract(client: AsyncClient) -> None:
    resp = await client.get("/health/live")
    assert resp.status_code == 200
    report = LivenessReport.model_validate(resp.json())
    assert report.status == HealthStatus.HEALTHY


async def test_readiness_matches_contract(client: AsyncClient) -> None:
    resp = await client.get("/health/ready")
    report = ReadinessReport.model_validate(resp.json())
    assert resp.status_code == (503 if report.status == HealthStatus.UNHEALTHY else 200)


async def test_liveness_names_the_build_commit(client: AsyncClient) -> None:
    # make smoke proves the deployed stack runs THIS build from /health/live, which answers 200
    # whatever a dependency (the Protect controller) is doing; /health may rightly be 503.
    resp = await client.get("/health/live")
    report = LivenessReport.model_validate(resp.json())
    assert report.commit


async def test_liveness_names_the_release_for_prod_deploy(client: AsyncClient) -> None:
    # make prod-deploy proves the release is live from /health/live's `version` (PROD_VERSION_PATH),
    # which answers 200 whatever the Protect controller is doing.
    resp = await client.get("/health/live")
    assert resp.status_code == 200
    assert resp.json()["version"] == config.BUILD_VERSION


async def test_health_reports_how_long_the_app_has_run(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = datetime.now(UTC) - timedelta(hours=2)
    monkeypatch.setattr(app.state, "start_time", started, raising=False)

    report = (await client.get("/health")).json()

    assert 7200 <= report["uptime_seconds"] < 7260


def _camera(name: str, *, connected: bool) -> Camera:
    return Camera(
        camera_id=name,
        name=name,
        safe_name=name,
        is_active=True,
        is_connected=connected,
    )


async def test_a_console_that_never_answers_does_not_delay_health(
    client: AsyncClient, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []

    async def silent(self: CameraManager, force_refresh: bool = False) -> list[object]:
        asked.append("get_cameras")
        await asyncio.Event().wait()
        return []

    monkeypatch.setattr(CameraManager, "get_cameras", silent)
    db.add(_camera("gate", connected=True))
    await db.flush()

    async with asyncio.timeout(5):
        resp = await client.get("/health")

    assert asked == []
    assert resp.json()["checks"]["camera_manager"]["status"] == HealthStatus.HEALTHY


async def test_health_counts_the_cameras_as_they_are_now(
    client: AsyncClient, db: AsyncSession
) -> None:
    async def check() -> dict[str, object]:
        report: dict[str, object] = (await client.get("/health")).json()["checks"][
            "camera_manager"
        ]
        return report

    assert await check() == {
        "status": "degraded",
        "message": "No cameras discovered",
        "cameras_total": 0,
        "cameras_connected": 0,
    }
    gate, yard = _camera("gate", connected=True), _camera("yard", connected=False)
    db.add_all([gate, yard])
    await db.flush()
    assert await check() == {
        "status": "healthy",
        "message": "Camera manager operational",
        "cameras_total": 2,
        "cameras_connected": 1,
    }
    gate.is_connected = False
    await db.flush()
    assert await check() == {
        "status": "degraded",
        "message": "No cameras connected",
        "cameras_total": 2,
        "cameras_connected": 0,
    }
