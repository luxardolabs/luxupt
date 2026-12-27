"""The sign-in, the readiness probe and the error log lines, as the request path runs them.

- The login signs in through the admin-bootstrap core's `sign_in`, which refuses an account whose
  `is_active` is false (FLEET-ADMIN-BOOTSTRAP-STANDARD).
- `/health/ready`, the container healthcheck's route, answers 503 when the database does not
  answer (fw.compose_app_healthcheck_ready), before it asks anything else.
- A 500 on a router's root route logs that route's template, not "(no route)".
- A refused /setup token logs nothing the client typed.
"""

import logging
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

import app.services.core.admin_bootstrap_core_service as core_mod
import app.web.main as web_main
from app.clients.camera_manager import CameraManager
from app.core.trusted_host import AllowedHostsMiddleware
from app.crud.user_crud import user_crud
from app.db.db_wait import Readiness
from app.services.core.admin_bootstrap_core_service import AdminBootstrapCoreService
from app.services.views.timelapses_view_service import TimelapsesViewService
from app.web.main import app

PASSWORD = "a-long-enough-password"


async def test_an_inactive_account_cannot_sign_in(
    db: AsyncSession, client: AsyncClient
) -> None:
    user = await user_crud.create_user(db, username="dormant", password=PASSWORD)
    user.is_active = False
    await db.flush()

    resp = await client.post(
        "/login", data={"username": "dormant", "password": PASSWORD}
    )

    assert resp.status_code == 400
    assert "Invalid username or password" in resp.text


async def test_an_active_account_signs_in_through_the_core(
    db: AsyncSession, client: AsyncClient
) -> None:
    await user_crud.create_user(db, username="awake", password=PASSWORD)

    resp = await client.post("/login", data={"username": "awake", "password": PASSWORD})

    assert resp.status_code in (302, 303)


async def test_readiness_is_503_when_the_database_does_not_answer(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _silent(_factory: object) -> Readiness:
        return Readiness(
            ok=False,
            state="no_answer",
            detail="Database did not answer",
            reason="no answer within 1.5 s",
            seconds=1.5,
        )

    monkeypatch.setattr(web_main, "database_ready", _silent)

    resp = await client.get("/health/ready")

    assert resp.status_code == 503


async def test_readiness_never_asks_protect(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A console not configured yet, rebooting or unreachable leaves every page working, so the
    container healthcheck's route answers 200 without asking it."""
    asked: list[str] = []

    async def unreachable(
        self: CameraManager, force_refresh: bool = False
    ) -> list[object]:
        asked.append("get_cameras")
        raise RuntimeError("Protect is unreachable")

    monkeypatch.setattr(CameraManager, "get_cameras", unreachable)

    resp = await client.get("/health/ready")

    assert resp.status_code == 200
    assert asked == []


async def test_readiness_is_200_when_the_database_answers(client: AsyncClient) -> None:
    resp = await client.get("/health/ready")

    assert resp.status_code == 200


@pytest_asyncio.fixture
async def failing_client(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    """A signed-in client that receives the app's 500 response instead of the re-raised error."""
    await user_crud.create_user(db, username="rootroute", password=PASSWORD)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="https://test") as ac:
        resp = await ac.post(
            "/login", data={"username": "rootroute", "password": PASSWORD}
        )
        assert resp.status_code in (302, 303)
        yield ac


async def test_a_500_on_a_routers_root_route_logs_its_template(
    failing_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def _boom(self: TimelapsesViewService, **_kwargs: object) -> None:
        raise RuntimeError("forced failure")

    monkeypatch.setattr(TimelapsesViewService, "get_browser_context", _boom)

    with caplog.at_level(logging.ERROR, logger="app.utils.exception_handlers"):
        resp = await failing_client.get("/timelapses")

    assert resp.status_code == 500
    [rec] = [r for r in caplog.records if r.getMessage() == "unhandled_exception"]
    assert rec.__dict__["route"] == "/timelapses"


async def test_a_refused_setup_token_logs_nothing_typed(
    db: AsyncSession,
    client: AsyncClient,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(core_mod, "SETUP_TOKEN_FILE", tmp_path / "admin-setup-token")
    for key in ("INITIAL_ADMIN_USERNAME", "INITIAL_ADMIN_PASSWORD"):
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv(f"{key}_FILE", raising=False)
    await AdminBootstrapCoreService().bootstrap(db)

    with caplog.at_level(logging.WARNING):
        resp = await client.post(
            "/setup",
            data={
                "token": "wrong",
                "login": "Hunter2-typed",
                "password": PASSWORD,
                "password_confirm": PASSWORD,
            },
        )

    assert resp.status_code == 403
    [rec] = [r for r in caplog.records if r.getMessage() == "admin_setup_token_refused"]
    assert "login" not in rec.__dict__
    assert all("Hunter2-typed" not in str(v) for v in rec.__dict__.values())


def test_the_container_probe_paths_pass_the_trusted_host_check() -> None:
    """scripts/healthcheck.py asks /health/ready from the loopback with Host 127.0.0.1:<port>, a
    Host a deployment's ALLOWED_HOSTS never lists: the trusted-host check must let the probe's path
    through (the suite's own ALLOWED_HOSTS lists 127.0.0.1, so this reads the wiring itself)."""
    [mw] = [m for m in app.user_middleware if m.cls is AllowedHostsMiddleware]

    assert set(mw.kwargs["health_paths"]) == {"/health/ready", "/health/live"}
