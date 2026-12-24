"""The app's security headers are on every answer: no proxy in front of it adds them."""

from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient, Headers

from app.services.views.timelapses_view_service import TimelapsesViewService
from app.web.main import app

EXPECTED = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
}


def _assert_headers(headers: Headers) -> None:
    assert {name: headers.get(name) for name in EXPECTED} == EXPECTED
    assert "frame-ancestors 'none'" in headers.get("Content-Security-Policy", "")


async def test_the_redirect_to_sign_in_carries_them(client: AsyncClient) -> None:
    resp = await client.get("/")

    assert resp.is_redirect
    _assert_headers(resp.headers)


async def test_a_refused_host_carries_them_and_keeps_its_stricter_policy(
    client: AsyncClient,
) -> None:
    resp = await client.get("/login", headers={"Host": "other.example.test"})

    assert resp.status_code == 400
    # its own policy, stricter than a page's, is kept
    assert resp.headers["Content-Security-Policy"].startswith("default-src 'none'")
    assert resp.headers["Referrer-Policy"] == "no-referrer"
    for name in (
        "X-Frame-Options",
        "X-Content-Type-Options",
        "Strict-Transport-Security",
    ):
        assert resp.headers[name] == EXPECTED[name]


@pytest.fixture
async def failing_client(auth_client: AsyncClient) -> AsyncIterator[AsyncClient]:
    """The signed-in client, over a transport that returns a 500 instead of raising it."""
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(
        transport=transport, base_url="https://test", cookies=auth_client.cookies
    ) as ac:
        yield ac


async def test_an_unexpected_error_carries_them(
    failing_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError

    monkeypatch.setattr(TimelapsesViewService, "get_stats_context", _boom)

    resp = await failing_client.get("/timelapses/jobs")

    assert resp.status_code == 500
    _assert_headers(resp.headers)
