"""
Middleware for the web interface.

Contains security headers, request logging, and authentication middleware.
"""

import logging
import time
import uuid

from fastapi import Request
from fastapi.responses import RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

from app.services.views.admin_bootstrap_view_service import AdminBootstrapViewService

from .auth import (
    COOKIE_NAME,
    is_https_request,
    needs_setup,
    session_user,
)

logger = logging.getLogger(__name__)

_NO_ROUTE = "(no route)"


def _logged_route(request: Request) -> str:
    """The matched route's template (`/system/users/{user_id}`), never the request's own path: a
    path parameter or an unmatched path is whatever the client sent. The route's own template is
    relative to its router, so the router's prefix is read off the front of the path; this app's
    prefixes are literal."""
    route = request.scope.get("route")
    template = getattr(route, "path_format", None)
    if not isinstance(template, str):
        return _NO_ROUTE
    params = request.scope.get("path_params") or {}
    try:
        tail = template.format_map({name: str(value) for name, value in params.items()})
    except KeyError, IndexError, ValueError:
        return template
    path = request.url.path
    if not path.endswith(tail):
        return template
    return path[: len(path) - len(tail)] + template


def write_security_headers(request: Request, response: Response) -> None:
    """
    Put the app's security headers on a response.

    They work regardless of HTTP/HTTPS and provide defense-in-depth:
    - X-Frame-Options: Prevent clickjacking
    - X-Content-Type-Options: Prevent MIME sniffing
    - X-XSS-Protection: Legacy XSS protection
    - Referrer-Policy: Control referrer information
    - Content-Security-Policy: Restrict resource loading
    - Strict-Transport-Security: HTTPS enforcement (only when accessed via HTTPS)
    """
    # Prevent clickjacking
    response.headers["X-Frame-Options"] = "DENY"

    # Prevent MIME type sniffing
    response.headers["X-Content-Type-Options"] = "nosniff"

    # XSS protection (legacy but still useful for older browsers)
    response.headers["X-XSS-Protection"] = "1; mode=block"

    # Control referrer information. An answer that set its own, stricter policy keeps it (a refused
    # Host does), and so for the Content-Security-Policy below.
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")

    # Content Security Policy - restrict resource loading
    # Note: 'unsafe-eval' required for Alpine.js dynamic expressions
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; "
        "font-src 'self'; "
        "connect-src 'self'; "
        "frame-ancestors 'none';",
    )

    # Add HSTS header only when accessed via HTTPS
    # This tells browsers to always use HTTPS in the future
    if is_https_request(request):
        response.headers["Strict-Transport-Security"] = (
            "max-age=31536000; includeSubDomains"
        )


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Add the security headers to every response the app and its other middleware give."""

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        """Add security headers to every response."""
        response = await call_next(request)
        write_security_headers(request, response)
        return response


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    """
    Log all HTTP requests with timing information.

    Skips logging for static files unless there's an error.
    """

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        """Log request method, route, status code, and timing. Skip static files unless errored.

        Each request gets an id minted here, never copied from the client: it is
        `request.state.request_id` for every handler below (the error handlers log and show it as
        the reference), it is on this middleware's log lines, and every response this middleware
        returns echoes it as `X-Request-ID`. A 500 is built outside it, by the error handler, so
        that page shows the id as its reference instead.

        The line names the matched route's template, never the path or its query string, and a
        failure's exception TYPE, never its text or traceback (the error handler logs that once):
        a path or query value, or an exception's message, can quote what the client sent."""
        request_id = uuid.uuid4().hex
        request.state.request_id = request_id
        start_time = time.time()
        try:
            response = await call_next(request)
            response.headers["X-Request-ID"] = request_id
            process_time = time.time() - start_time

            # Only log non-static requests or errors
            if (
                not request.url.path.startswith("/static")
                or response.status_code >= 400
            ):
                logger.info(
                    "HTTP request completed",
                    extra={
                        "request_id": request_id,
                        "method": request.method,
                        "route": _logged_route(request),
                        "status_code": response.status_code,
                        "process_time_s": round(process_time, 3),
                    },
                )

            return response
        except Exception as e:
            _log_failure(request, request_id, type(e), time.time() - start_time)
            raise


def _log_failure(
    request: Request, request_id: str, exc_type: type[BaseException], elapsed: float
) -> None:
    """The failed request's line: its exception TYPE only. The error handler logs the traceback
    once, on its own line with the same request id; this line repeats none of its text."""
    logger.error(
        "HTTP request failed",
        extra={
            "request_id": request_id,
            "method": request.method,
            "route": _logged_route(request),
            "exception_type": exc_type.__qualname__,
            "process_time_s": round(elapsed, 3),
        },
    )


class AuthRedirectMiddleware(BaseHTTPMiddleware):
    """
    Handle authentication redirects automatically.

    - Public paths (/login, /setup, /health, /static) are allowed without auth
    - If setup is needed (no env auth AND no DB users), redirect to /setup
    - The JSON API (/api/) checks an API key of its own, never the session
    - Page requests redirect to login page if not authenticated
    """

    # The routes that don't require authentication, by NAME (fw.urls_from_route_names): sign-in,
    # first-run setup, and the health and metrics probes. Static files are the `static` mount.
    PUBLIC_ROUTES = (
        "pages.login_page",
        "admin.setup",
        "health.health_check",
        "health.liveness_check",
        "health.readiness_check",
        "health.prometheus_metrics",
    )

    def _is_public(self, request: Request) -> bool:
        path = request.url.path
        if path.startswith(request.url_for("static", path="").path):
            return True
        return path in {request.url_for(name).path for name in self.PUBLIC_ROUTES}

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        """Check authentication and redirect to login or setup if needed."""
        # The JSON API never reads the session cookie: each of its routes requires an API key
        # (app/api/deps.py), so a signed-in browser cannot be made to call it.
        if self._is_public(request) or request.url.path.startswith("/api/"):
            return await call_next(request)

        # Check authentication
        token = request.cookies.get(COOKIE_NAME)

        if not token:
            return await self._handle_unauthenticated(request)

        # The token must still belong to a user: a deleted or renamed user, a reset and a password
        # change all end the sessions issued before them (session_user). Closed before the route
        # opens its own session, never nested.
        from app.db.database import get_db_context  # noqa: PLC0415

        # A seeded, reset or admin-assigned password is changed before ANY other page, not just
        # at sign-in: the same cookie must not reach the rest of the app on a temporary password.
        forced = ""
        async with get_db_context(read_only=True) as db:
            user = await session_user(db, token)
            if user is not None:
                request.state.session_is_admin = user.is_admin
                request.state.session_user_id = user.id
                forced = await AdminBootstrapViewService().forced_change_redirect(
                    request, db, user.username, request.url.path
                )
        if user is None:
            response = await self._create_auth_redirect(request)
            response.delete_cookie(COOKIE_NAME)
            return response
        if forced:
            return self._redirect(request, forced)

        return await call_next(request)

    def _is_htmx_request(self, request: Request) -> bool:
        """Check if this is an HTMX request."""
        return request.headers.get("HX-Request") == "true"

    async def _needs_setup_check(self, request: Request) -> bool:
        """Check if setup is needed: there are no users yet."""
        from app.db.database import (  # noqa: PLC0415
            get_db_context,
        )

        async with get_db_context(read_only=True) as db:
            return await needs_setup(request, db)

    async def _create_auth_redirect(self, request: Request) -> Response:
        """Create appropriate redirect based on request type and auth state."""
        setup_needed = await self._needs_setup_check(request)
        name = "admin.setup" if setup_needed else "pages.login_page"
        return self._redirect(request, request.url_for(name).path)

    def _redirect(self, request: Request, redirect_url: str) -> Response:
        """A full-page redirect: HX-Redirect for an HTMX request, else a 302."""
        if self._is_htmx_request(request):
            # For HTMX requests, use HX-Redirect header for full page navigation
            response = Response(status_code=200)
            response.headers["HX-Redirect"] = redirect_url
            return response
        else:
            # For regular requests, use HTTP redirect
            return RedirectResponse(url=redirect_url, status_code=302)

    async def _handle_unauthenticated(self, request: Request) -> Response:
        """Send an unauthenticated page or HTMX request to login or setup."""
        return await self._create_auth_redirect(request)
