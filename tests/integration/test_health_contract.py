"""Health probes return their declared response_model, and the status code follows the body.

Under ASGITransport the lifespan is skipped, so there is no camera manager: /health is at
best degraded (200) and the storage paths may be missing (503). Either way the body must
match the schema and 503 must mean ``status == "unhealthy"``.
"""

from httpx import AsyncClient

from app.core import config
from app.models.enum_model import HealthStatus
from app.schemas.health_schema import HealthReport, LivenessReport, ReadinessReport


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
