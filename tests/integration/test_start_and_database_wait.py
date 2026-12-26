"""The container's start (`python -m app.web`) and its database wait, as this app wires them.

- The start configures the fleet logging module, then runs ONE uvicorn process with
  log_config=None (repo.logging_canonical): the rate limit and sign-in throttle are per process.
- The lifespan's first await is the emitted wait_for_database on the app's session factory: it
  returns at once on a database that answers, and a factory bound to nothing fails the start
  instead of hanging it.
- The branded error pages degrade to plain text when the template engine is gone.
"""

from typing import Any

import pytest
from fastapi import Request
from slowapi.errors import RateLimitExceeded
from sqlalchemy.ext.asyncio import async_sessionmaker
from starlette.exceptions import HTTPException as StarletteHTTPException

import app.web.__main__ as web_start
from app.db.database import async_session
from app.db.db_wait import DatabaseWaitError, database_ready, wait_for_database
from app.web.error_pages import web_error_page
from app.web.main import app


def test_the_start_runs_one_uvicorn_process_on_the_fleet_logging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, Any]] = []
    monkeypatch.setattr(
        web_start, "configure_logging", lambda **kw: calls.append(("logging", kw))
    )
    monkeypatch.setattr(
        web_start.uvicorn, "run", lambda target, **kw: calls.append((target, kw))
    )

    web_start.main()

    assert [name for name, _ in calls] == ["logging", "app.web.main:app"]
    run = calls[1][1]
    assert run["workers"] == 1
    assert run["reload"] is False
    assert run["log_config"] is None


def test_the_start_refuses_a_healthcheck_port_the_app_does_not_listen_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran: list[object] = []
    monkeypatch.setattr(web_start, "configure_logging", lambda **_kw: None)
    monkeypatch.setattr(web_start.uvicorn, "run", lambda *a, **kw: ran.append(a))
    monkeypatch.setattr(web_start.config, "WEB_PORT", 9000)
    monkeypatch.setenv("PORT", "8080")

    with pytest.raises(SystemExit) as refused:
        web_start.main()

    assert "set PORT to 9000" in str(refused.value.code)
    assert ran == []


def test_a_matching_or_unset_probe_port_is_no_mismatch() -> None:
    assert web_start.probe_port_mismatch({"PORT": "9000"}, 9000) is None
    assert web_start.probe_port_mismatch({}, 9000) is None


async def test_the_database_wait_returns_on_a_database_that_answers() -> None:
    await wait_for_database(async_session, deadline=5.0)

    assert (await database_ready(async_session)).ok


async def test_a_factory_bound_to_nothing_fails_the_start_and_the_probe() -> None:
    unbound: async_sessionmaker[Any] = async_sessionmaker()

    with pytest.raises(DatabaseWaitError):
        await wait_for_database(unbound, deadline=0.5)
    ready = await database_ready(unbound)

    assert not ready.ok
    assert ready.state == "error"


def _request(with_templates: bool) -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/nowhere",
        "headers": [],
        "query_string": b"",
        "app": app,
    }
    request = Request(scope)
    if not with_templates:
        state: dict[str, Any] = {}
        scope["app"] = type("NoTemplates", (), {"state": type("S", (), state)()})()
    return request


def test_an_http_error_without_templates_is_plain_text() -> None:
    response = web_error_page(
        _request(with_templates=False), StarletteHTTPException(404, "Not Found"), 404
    )

    assert response is not None
    assert response.status_code == 404
    assert bytes(response.body) == b"404 Not Found"


@pytest.mark.parametrize("status", [403, 500, 503])
def test_an_http_error_has_its_page(status: int) -> None:
    request = _request(with_templates=True)
    request.scope["router"] = app.router

    response = web_error_page(request, StarletteHTTPException(status, "no"), status)

    assert response is not None
    assert response.status_code == status
    assert b"<html" in bytes(response.body)


def test_an_error_that_is_neither_is_left_to_the_default() -> None:
    assert web_error_page(_request(with_templates=True), ValueError("x"), 500) is None


def test_a_rate_limit_off_the_login_page_is_a_plain_message() -> None:
    exc = RateLimitExceeded.__new__(RateLimitExceeded)
    exc.limit = None
    exc.status_code = 429
    exc.detail = "limited"

    response = web_error_page(_request(with_templates=True), exc, 429)

    assert response is not None
    assert response.status_code == 429
    assert "Retry-After" in response.headers
