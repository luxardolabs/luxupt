"""The app's web answer to an HTTP error or a rate limit: the branded error pages.

The emitted exception handler (`app/utils/exception_handlers.py`, `luxarch --emit exception-handler`)
owns every error answer and asks `web_error` (its one EDIT THIS region) for the web page first; that
region calls `web_error_page` here. A plain `def` throughout: slowapi calls the 429 handler
synchronously.
"""

from typing import cast

from fastapi import Request, Response
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates
from slowapi.errors import RateLimitExceeded
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core import config

_ERROR_TITLES = {
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    500: "Server Error",
    503: "Service Unavailable",
}
# The statuses with a page of their own under pages/errors/; any other uses error.html.
_DEDICATED_PAGES = frozenset(_ERROR_TITLES)


def web_error_page(request: Request, exc: Exception, status: int) -> Response | None:
    """The page for `exc` at `status`, or None to leave it to the handler's default."""
    if isinstance(exc, RateLimitExceeded):
        return _rate_limited(request, exc)
    if isinstance(exc, StarletteHTTPException):
        return _http_error(request, exc)
    return None


def _http_error(request: Request, exc: StarletteHTTPException) -> Response:
    """An HTTP error as its branded page, or as a message where HTMX asked for part of a page."""
    templates: Jinja2Templates | None = getattr(request.app.state, "templates", None)
    if templates is None:
        # Last resort: the template engine itself is unavailable, so a template cannot be the
        # answer. Plain text keeps markup out of Python entirely (fw.no_inline_html).
        return PlainTextResponse(
            f"{exc.status_code} {exc.detail}", status_code=exc.status_code
        )
    title = _ERROR_TITLES.get(exc.status_code, f"Error {exc.status_code}")
    headers = request.headers
    if headers.get("HX-Request") == "true" and headers.get("HX-Boosted") != "true":
        return templates.TemplateResponse(
            request,
            "partials/errors/refused.html",
            {"title": title, "message": exc.detail},
            status_code=exc.status_code,
        )
    template_name = (
        f"pages/errors/{exc.status_code}.html"
        if exc.status_code in _DEDICATED_PAGES
        else "pages/errors/error.html"
    )
    return templates.TemplateResponse(
        request,
        template_name,
        {
            "status_code": exc.status_code,
            "title": title,
            "message": exc.detail,
            "request_id": getattr(request.state, "request_id", None),
        },
        status_code=exc.status_code,
    )


def _rate_limited(request: Request, exc: RateLimitExceeded) -> Response:
    """Refuse an over-limit request: 429 + Retry-After. The login form gets its own page back;
    any other limited form (/setup, /account/password) gets a plain message, never the login page."""
    # slowapi always attaches the Limit it refused on; the window is the honest upper bound.
    retry_after = (
        exc.limit.limit.get_expiry()
        if exc.limit is not None
        else config.WEB_LOGIN_RATE_WINDOW_SECONDS
    )
    if request.url.path != request.app.url_path_for("pages.login_page"):
        refused: Response = HTMLResponse(
            f"Too many attempts. Please wait {retry_after} seconds and try again.",
            status_code=429,
        )
        refused.headers["Retry-After"] = str(retry_after)
        return refused
    templates = request.app.state.templates
    response = cast(
        Response,
        templates.TemplateResponse(
            request,
            "pages/login.html",
            {
                "success": None,
                "error": f"Too many login attempts. Please wait {retry_after} seconds.",
            },
            status_code=429,
        ),
    )
    response.headers["Retry-After"] = str(retry_after)
    return response
