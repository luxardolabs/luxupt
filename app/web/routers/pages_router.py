"""Main pages router for full page renders."""

from typing import Annotated

from fastapi import APIRouter, Form, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from app.web.auth import login, login_form, logout
from app.web.deps import DbSession
from app.web.rate_limit import LOGIN_RATE, limiter

router = APIRouter(tags=["pages"])


@router.get("/", name="pages.root_redirect", response_class=RedirectResponse)
async def root_redirect(request: Request) -> Response:
    """Redirect root to cameras page."""
    return RedirectResponse(
        url=request.app.url_path_for("cameras.cameras_page"), status_code=302
    )


@router.get(
    "/dashboard", name="pages.dashboard_redirect", response_class=RedirectResponse
)
async def dashboard_redirect(request: Request) -> Response:
    """Redirect old dashboard URL to cameras page."""
    return RedirectResponse(
        url=request.app.url_path_for("cameras.cameras_page"), status_code=302
    )


@router.get("/login", name="pages.login_page", response_class=HTMLResponse)
async def login_page(request: Request) -> Response:
    """Login page."""
    return await login_form(request)


@router.post("/login", name="pages.login_submit")
@limiter.limit(LOGIN_RATE)
async def login_submit(
    request: Request,
    db: DbSession,
    username: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
) -> Response:
    """Process login. A field that is not text (a file part) is a 422."""
    return await login(request, db, username, password)


@router.post("/logout", name="pages.logout_page")
async def logout_page(request: Request, db: DbSession) -> Response:
    """Sign out. A POST: it ends sessions, which following a link must not do."""
    return await logout(request, db)
