"""
Authentication for the web interface.

Users sign in against the users table, the only credential store. The first admin comes from
INITIAL_ADMIN_* or /setup, and a locked-out owner recovers with
``python -m app.cli reset-password <username>`` (luxarch --doc FLEET-ADMIN-BOOTSTRAP-STANDARD).
A user on a seeded, reset or admin-assigned password is sent to the change form at sign-in.

Security features:
- Secure cookies: a browser keeps the session over HTTPS only
- Rate limiting on login attempts to prevent brute force
- HTTPOnly cookies to prevent XSS token theft
- SameSite=Lax cookies, and a refusal of any change another site's page sends (SameOriginMiddleware)
- Signing out ends every session of the user on the server, not only this browser's cookie
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import jwt
from fastapi import Form, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import config
from app.core.session_secret import session_secret
from app.crud import admin_bootstrap_crud
from app.crud.user_crud import user_crud
from app.db.database import get_db_context
from app.models.user_model import User
from app.services.core.admin_bootstrap_core_service import (
    DEVICE_COOKIE_NAME,
    AdminBootstrapCoreService,
)
from app.services.views.admin_bootstrap_view_service import AdminBootstrapViewService
from app.utils.password_hash import hash_password, verify_password
from app.web.deps import DbSession
from app.web.rate_limit import client_ip

logger = logging.getLogger(__name__)

# Password hashing lives in one home — app/utils/password_hash.py (argon2, no length limit).

SECRET_KEY = session_secret()
ALGORITHM = "HS256"
COOKIE_NAME = f"access_token_{config.WEB_PORT}"


def is_https_request(request: Request) -> bool:
    """
    Detect if the request came over HTTPS.

    Checks X-Forwarded-Proto header (from reverse proxy) or request URL scheme.
    This allows proper cookie security when behind nginx/traefik with SSL termination.
    """
    if config.WEB_TRUST_PROXY_HEADERS:
        # Check reverse proxy header first
        forwarded_proto = request.headers.get("X-Forwarded-Proto", "").lower()
        if forwarded_proto == "https":
            return True

    # Fall back to request URL scheme
    return request.url.scheme == "https"


async def needs_setup(request: Request, db: AsyncSession) -> bool:
    """True while there are no users: the login page and the auth redirect go to /setup."""
    return bool(await AdminBootstrapViewService().login_page_redirect(request, db))


class AuthService:
    """Authentication service."""

    @staticmethod
    def verify_password(plain_password: str, hashed_password: str) -> bool:
        """Verify a password against its hash."""
        return verify_password(plain_password, hashed_password)

    @staticmethod
    def get_password_hash(password: str) -> str:
        """Hash a password."""
        return hash_password(password)

    @staticmethod
    def create_access_token(
        data: dict[str, Any], expires_delta: timedelta | None = None
    ) -> str:
        """Create JWT access token."""
        to_encode = data.copy()

        if expires_delta:
            expire = datetime.now(UTC) + expires_delta
        else:
            expire = datetime.now(UTC) + timedelta(
                minutes=config.ACCESS_TOKEN_EXPIRE_MINUTES
            )

        to_encode.update({"exp": expire})
        return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)

    @staticmethod
    def decode_session(token: str) -> tuple[str, int] | None:
        """(username, session_version) from a valid token, or None."""
        try:
            payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        except jwt.PyJWTError:
            return None
        username = payload.get("sub")
        version = payload.get("sv")
        if not isinstance(username, str) or not isinstance(version, int):
            return None
        return username, version

    @staticmethod
    def verify_token(token: str) -> str | None:
        """Verify JWT token and return username."""
        try:
            payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
            username: str | None = payload.get("sub")
            if username is None:
                return None
            return username
        except jwt.PyJWTError:
            return None


async def session_user(db: AsyncSession, token: str) -> User | None:
    """The user a session token still belongs to, or None.

    The signature alone is not enough: a token outlives a deleted or renamed user, a password
    reset and a password change unless it is checked against the row. Each of those makes this
    return None, so the session ends at its next request.
    """
    claims = AuthService.decode_session(token)
    if claims is None:
        return None
    username, version = claims
    user = await user_crud.get_by_login(db, username)
    if user is None or user.session_version != version:
        return None
    return user


def _session_ended() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Your session has ended. Sign in again.",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _refuse_non_admin(*, is_admin: bool) -> None:
    if not is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Administrators only"
        )


async def require_admin(request: Request) -> str:
    """The signed-in username, refusing a user who is not an admin.

    For a page only administrators see, and for the state-changing routes that write in transactions
    of their own; every other state-changing route uses `require_admin_locked`.
    The session gate (AuthRedirectMiddleware) runs before the body arrives, and a client may hold
    the body back for as long as it likes. So a request that changes something has its session read
    again here, once the body is in. The read is closed before the route runs: a route that calls
    Protect holds no lock while it waits.
    """
    username = get_current_user(request)
    is_admin = getattr(request.state, "session_is_admin", False)
    if request.method not in {"GET", "HEAD"}:
        async with get_db_context(read_only=True) as db:
            user = await session_user(db, request.cookies[COOKIE_NAME])
        if user is None:
            raise _session_ended()
        is_admin = user.is_admin
    _refuse_non_admin(is_admin=is_admin)
    return username


async def signed_in_locked(request: Request, db: AsyncSession) -> User:
    """The session's user, read again under the write lock of the transaction that `db` is in.

    A password reset or change either committed before this read, which then refuses the session,
    or waits until that transaction has committed.
    """
    claims = AuthService.decode_session(request.cookies.get(COOKIE_NAME, ""))
    if claims is None:
        raise _session_ended()
    username, version = claims
    user = await admin_bootstrap_crud.get_by_login_for_update(db, username)
    if user is None or user.session_version != version:
        raise _session_ended()
    return user


async def admin_locked(request: Request, db: AsyncSession) -> User:
    """`signed_in_locked`, refusing a user who is not an admin."""
    user = await signed_in_locked(request, db)
    _refuse_non_admin(is_admin=user.is_admin)
    return user


async def require_admin_locked(request: Request, db: DbSession) -> str:
    """`require_admin` for a route that writes on the request's own transaction.

    A caller the route refuses is refused by `require_admin`, before anything waits for the lock.
    """
    await require_admin(request)
    return (await admin_locked(request, db)).username


def get_current_user(request: Request) -> str:
    """Get current authenticated user from session."""
    token = request.cookies.get(COOKIE_NAME)

    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )

    username = AuthService.verify_token(token)
    if username is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return username


async def login_form(request: Request) -> Response:
    """Display login form, or redirect to setup if no users exist."""
    # While there are no users there is nobody to sign in as: the login page is /setup.
    async with get_db_context(read_only=True) as db:
        setup_path = await AdminBootstrapViewService().login_page_redirect(request, db)
    if setup_path:
        return RedirectResponse(url=setup_path, status_code=302)

    templates = request.app.state.templates
    # Declared, not omitted: the template reads both, so the route OWNS providing them.
    # Leaving them out rendered empty under Jinja's default Undefined and raises under
    # StrictUndefined -- the context is the contract (fw.jinja_strict_undefined).
    context: dict[str, Any] = {"success": None, "error": None}

    # Show success message if redirected from setup
    if request.query_params.get("setup_complete") == "1":
        context["success"] = "Account created successfully. Please sign in."
    elif request.query_params.get("password_changed") == "1":
        context["success"] = "Password changed. Please sign in with the new one."

    return cast(
        Response, templates.TemplateResponse(request, "pages/login.html", context)
    )


async def login(
    request: Request,
    db: AsyncSession,
    username: str = Form(...),
    password: str = Form(...),
) -> Response:
    """Process the login form (rate-limited at the route) and set the session cookie.

    Uses the caller's request-scoped session; get_db() owns the commit.
    """
    templates = request.app.state.templates
    # The attempt limit is enforced BEFORE this runs: POST /login carries @limiter.limit
    # (app/web/rate_limit.py), which refuses with a 429. This only logs the address.
    address = client_ip(request)

    # THE sign-in (FLEET-ADMIN-BOOTSTRAP-STANDARD): the password is checked on the row it locks, so
    # a recovery reset that lands meanwhile refuses this sign-in or ends the session issued here.
    # Logins are stored stripped, and sign-in accepts any whitespace around one (user_model's
    # LOGIN_WHITESPACE is str.strip's set): strip before the core's length bound reads it.
    # Each address uvicorn sees has its own throttle schedule. Behind a proxy that is the visitor's
    # only when FORWARDED_ALLOW_IPS names the proxy (docs/configuration.md); a browser that signed in
    # before keeps its trust either way.
    user = await AdminBootstrapCoreService().sign_in(
        db,
        username.strip(),
        password,
        client=request.client.host if request.client else "",
        device=request.cookies.get(DEVICE_COOKIE_NAME),
    )

    if user is None:
        # Never what was typed: a password typed into the username field would be written here,
        # at any length the client chose.
        logger.warning("Failed login attempt", extra={"client_ip": address})
        return cast(
            Response,
            templates.TemplateResponse(
                request,
                "pages/login.html",
                # login.html reads `success` and `error` unguarded (StrictUndefined); pass both.
                {"success": None, "error": "Invalid username or password"},
                status_code=400,
            ),
        )

    signed_in = await user_crud.update_last_login(db, user.id)
    if signed_in is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)

    # The stored login, never what was typed: sign-in accepts any whitespace around it.
    logger.info(
        "Successful login",
        extra={"username": signed_in.username, "client_ip": address},
    )

    # Create access token
    access_token_expires = timedelta(minutes=config.ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = AuthService.create_access_token(
        data={"sub": signed_in.username, "sv": signed_in.session_version},
        expires_delta=access_token_expires,
    )

    # Redirect to cameras with the session cookie. Cookie flags are hard literals
    # (fw.secure_cookies): the app is always served over HTTPS behind nginx.
    # A seeded, reset or admin-assigned password goes to the change form before any other page.
    destination = await AdminBootstrapViewService().login_destination(
        request, db, username, request.app.url_path_for("cameras.cameras_page")
    )
    response = RedirectResponse(url=destination, status_code=302)
    response.set_cookie(
        key=COOKIE_NAME,
        value=access_token,
        max_age=config.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        httponly=True,
        secure=True,
        samesite="lax",
    )
    AdminBootstrapViewService().set_device_cookie(response, user)
    return response


async def logout(request: Request, db: AsyncSession) -> Response:
    """Sign the user out everywhere, so a cookie copied before this opens nothing after it
    (FLEET-AUTH-SESSION-STANDARD section 2.1). get_db() owns the commit."""
    claims = AuthService.decode_session(request.cookies.get(COOKIE_NAME, ""))
    if claims is not None:
        username, version = claims
        await user_crud.end_sessions(db, username, session_version=version)
    # 303: the browser follows a form's POST with a GET.
    response = RedirectResponse(
        url=request.app.url_path_for("pages.login_page"),
        status_code=status.HTTP_303_SEE_OTHER,
    )
    response.delete_cookie(COOKIE_NAME)
    return response
