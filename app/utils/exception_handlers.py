# luxarch:exception-handler asset v14 - DO NOT edit this marker line; it is how repo.emitted_assets_current knows your copy is current. Re-emit with `luxarch --emit exception-handler`.
# luxarch:exception-handler example v1 - emitted asset, re-emit to update; do not hand-edit.
"""Canonical fleet exception handler — ONE content-negotiating handler for UNEXPECTED errors.

Emitted by ``luxarch --emit exception-handler``. Wire it in your app factory, after every sub-app is mounted:

    from app.utils.exception_handlers import install_error_handlers
    install_error_handlers(app, headers=apply_security_headers)

``headers`` is the app's own security-headers writer, ``(request, response) -> None``, the one its
middleware applies (a full Content-Security-Policy, HSTS, ``X-Request-ID``); leave it out when the app
has none.

``install_error_handlers`` registers ``general_exception_handler`` (below),
``validation_exception_handler``, ``http_exception_handler`` and, when slowapi is importable,
``rate_limit_exceeded_handler`` on the app AND on every FastAPI/Starlette sub-app mounted on it, at any
depth. A mounted sub-app has its own outermost middleware, which answers its own 500 with a plain-text
body and none of ``ERROR_HEADERS`` unless the handler is registered on it too; the helper also records the
mount's template for the log line, and a sub-app without ``state.templates`` uses the app's. Registering by
hand, on the app alone, covers the app's own routes only.

The fleet ruling (``luxarch --playbook htmx-error-ux``): a route handler NEVER
wraps its body in a broad ``except Exception`` to render an error partial. That idiom (a) reports a
bug to the user as a normal 200 and to monitoring as a success, and (b) makes ``filterwarnings =
error`` INERT on that route — a raised DeprecationWarning is caught by the route's own ``except`` and
returned 200, so the route-smoke early-warning system silently does nothing on exactly the routes it
exists for. ``fw.route_no_broad_except`` reds that shape.

Instead an unexpected exception PROPAGATES to this single handler, which decides the body by request
type, always at status 500:

  * an ``/api`` or ``/api/…`` path, or a JSON client anywhere -> JSON (a machine client)
  * an ``HX-Request`` header -> an HTML error PARTIAL inside ``<div class="htmx-error-card">``, with
                                ``HX-Error-Swap: true`` (the client swaps it) and
                                ``HX-Reselect: .htmx-error-card`` (an ``hx-select`` still swaps it)
  * otherwise                -> a full HTML error page

A JSON client is a request whose ``Accept`` names ``application/json`` or a ``+json`` type, does not
name ``text/html``, and is not HTMX's: an MCP server mounted at ``/mcp`` (the Streamable HTTP
transport requires its client to send ``Accept: application/json, text/event-stream``) gets the
JSON error body like the API does. A browser, an HTMX request and a client that accepts anything
(``*/*``) keep the page. Everything said below of an API path holds for a JSON client too.

A request that FAILS VALIDATION (``RequestValidationError``) is not unexpected, so it has its own handler,
``validation_exception_handler`` (``install_error_handlers`` wires it). It answers 422 by the same negotiation (JSON ``{"error": "VALIDATION_ERROR", "errors": [{"loc", "type"}]}``
for an API path; ``partials/errors/validation.html`` for an HTMX request, with ``HX-Error-Swap``;
``pages/errors/422.html`` otherwise; each template receives ``request_id`` and ``errors``, a list of
``{"loc": "body.email", "type": "missing"}``). It logs ``request_validation_failed`` at WARNING with
the route template, the request id and ``fields`` (``["body.email:missing"]``), and adds a span event
of the same name when OpenTelemetry is importable. It NEVER echoes the submitted input: FastAPI's
default 422 body carries each rejected value (a password included) in ``input``, and a message can
quote one, so only the field path and the error type leave the handler. Only a name the route's
model DECLARES is written: a dict key, an extra field the client sent, a union tag, and everything
below one, is written ``(key)``. A template that cannot be rendered (a repo that wired the handler and
has no ``422`` template yet) answers the JSON 422 instead, and the failure is logged without its
traceback.

A traceback whose exception chain holds a FastAPI ``ValidationException`` (request, response and websocket
validation errors) or a pydantic ``ValidationError`` is never logged with that chain: their text quotes the submitted input. The line keeps the
frames and names the exception type; the message is withheld.

Limits, stated because no static reader can close them: a validation error's text that the application
puts in a string itself (``f"failed: {err}"``, ``str(err)``) is already text when the log call is made,
and reaches the line unchanged; and OpenTelemetry's ``exception.message`` span attribute carries the
text of an exception recorded on a span (the telemetry asset's ``configure_tracing(exception_text="withhold")`` is the one place that
withholds it). A websocket whose connection fails validation closes with code 1008 and field paths and
error types only.

An ``HTTPException`` (FastAPI's or Starlette's, a 404 for a path no route matches, a 405, and slowapi's
``RateLimitExceeded``, a 429) on an API path answers the same error body at its own status, with the
exception's headers: ``{"error": "<CODE>", "message": <its detail when that is text, else the status's
phrase>, "errors": [], "request_id": ...}``, ``<CODE>`` named from the status (``NOT_FOUND``,
``TOO_MANY_REQUESTS``, ``HTTP_<status>`` for one with no name here). Off an API path it is the app's own
web answer first: ``web_error`` (the first ``EDIT THIS`` region) returns the branded page, the sign-in
redirect on a 401 or an HTMX toast, and returns ``None`` for what it leaves to the default, which is
FastAPI's own handler, unchanged; so is a status that carries no body (204, 304). When slowapi is importable a
``RateLimitExceeded`` handler is registered by its exact type too, because slowapi's middleware looks
handlers up by exact type and otherwise answers with its own body; every 429 it answers, to any client,
carries ``Retry-After`` (the limiter's own, or the refusing limit's window where the limiter writes no
headers, slowapi's default) and the ``X-RateLimit-*`` headers of a limiter that writes them. Off an API path ``web_error``
answers first; when it returns ``None`` the 429 negotiates like a 422: ``partials/errors/rate_limited.html``
for an HTMX request, ``pages/errors/429.html`` otherwise, each given ``request_id`` and ``route``, and
slowapi's own answer while the repo has neither template. ``web_error`` is never called for an API
path, a 422 or a 500: those answers are the standard's.

Every answer the handlers build (a 500, a 422, an ``HTTPException`` on an API path or off it, a status
with no body, a 429) is then shown to ``on_error(request, exc, status, route)``, the last ``EDIT
THIS`` region, once per request: ``status`` is the answer's own status and ``route`` the matched route's
template (``(no route)`` for a path no route matches). It is where an app counts its errors
(``exceptions_total{exception_type, endpoint}``); it returns nothing and cannot change the answer. An
observer that raises is logged as ``error_observer_failed`` with its type only, and the answer still
goes out; ``install_error_handlers`` refuses an ``async def on_error``.

An API version its consumers already read keeps the errors it released: ``FROZEN_API_VERSIONS`` names
it once a later version is served beside it, and ``frozen_error(request, exc, response)`` gives its
answer from the one built here (its status, its headers, the exception); a header it does not set is the
built one's. Every other version answers the
one error model. ``fw.api_contract_errors`` holds each version named to a committed baseline and a later
version.

Every JSON error body of those, at 422, 429, 500 or any ``HTTPException`` status, has the same four keys:
``error``, ``message``, ``errors`` and ``request_id``. That is ``ErrorResponse`` in ``luxarch --emit
api-envelope`` (``app/schemas/envelope_schema.py``), the model the app publishes for every 4XX and 5XX
answer in its OpenAPI spec (``FastAPI(responses=ERROR_RESPONSES)``). This module builds the body as a
plain dict, so it lands unchanged in any repo; the two assets are tested together to agree.

Pair it with the client swap: ``luxarch --emit htmx-error-swap`` (HTMX 2 does not swap non-2xx by
default, so without it an HX request would leave the page unchanged). Adapt the template accessor
(``request.app.state.templates`` here) and the partial/page paths to your repo's conventions; the
NEGOTIATION and the 500 status are the standard, not these exact paths.

The log line names the matched route's TEMPLATE (``route``: ``/dashboard/user/{user_id}``, or
``(no route)``), never the request path: a path parameter can carry personal data, and the line is
an ERROR that is kept. The template includes every router prefix and mount in front of the route.
Find the request by its ``request_id``, which is read from ``request.state.request_id`` (set it in
your request-id middleware; with none set it is ``None``) and is logged and echoed only
when it has an id's shape (letters, digits, ``._:-``, up to 64): a middleware that copies a
client's ``X-Request-ID`` would otherwise put whatever the client sent there. A route TEMPLATE is
code: register it from literals, never from data (``app.get(f"/users/{email}")``).

A 500 is built by Starlette's outermost middleware, outside your security-headers middleware, so the
handler applies the app's own headers itself: every answer it builds (the 500, a 422, an
``HTTPException``, a 429, and FastAPI's or slowapi's own answer it hands back) goes through the
``headers`` writer given to ``install_error_handlers``. On a 500, ``ERROR_HEADERS`` is the floor under
the app's: a name the writer left unset gets its value, ``Cache-Control`` is always ``no-store`` and
``X-Content-Type-Options`` always ``nosniff``, and a policy of ``frame-ancestors 'none'`` is added unless
a Content-Security-Policy already enforces it (read as a browser reads it: the first
``frame-ancestors`` of a policy counts; browsers enforce every policy sent, so the app's own is kept
as written). The root app's writer covers every mounted sub-app, including one its own factory
wired. A writer that raises is logged as ``error_headers_failed`` with its type only,
and the answer still goes out with the floor.

Every error template is rendered by a literal name (the module's ``_PAGE_*`` / ``_PARTIAL_*``
constants), so the orphan-template rules still judge the app that installs this file.
"""

from __future__ import annotations

import collections.abc
import functools
import http
import importlib
import inspect
import logging
import re
import types
import typing
from typing import Any

from fastapi import Request, WebSocket, params
from fastapi.exception_handlers import http_exception_handler as fastapi_http_handler
from fastapi.exceptions import (
    RequestValidationError,
    ValidationException,
    WebSocketRequestValidationError,
)
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ValidationError
from starlette.applications import Starlette
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import HTTPConnection
from starlette.responses import Response
from starlette.routing import Host, Mount

logger = logging.getLogger(__name__)


# --- EDIT THIS: the app's web answer to an HTTP error or a rate limit off the API paths (a branded
# page, the sign-in redirect on a 401, an HTMX toast); None keeps the default below. A plain `def`:
# slowapi calls the 429 handler synchronously, and install_error_handlers refuses an `async def`.
def web_error(request: Request, exc: Exception, status: int) -> Response | None:
    # The branded pages live in app/web/error_pages.py; create_app puts the function on app.state,
    # since app.web imports this module.
    page: (
        collections.abc.Callable[[Request, Exception, int], Response | None] | None
    ) = getattr(request.app.state, "web_error_page", None)
    return page(request, exc, status) if page is not None else None


# --- EDIT THIS: the API versions the app froze, each served beside a later one and held to its
# committed baseline (openapi/v<N>.json), and the error answer each released: from the one the handlers
# built, its own shape at the same status, or None to leave it as built. Called for those versions'
# paths alone. A plain `def`.
FROZEN_API_VERSIONS: tuple[str, ...] = ()


def frozen_error(
    request: Request, exc: Exception, response: Response
) -> Response | None:
    return None


# --- EDIT THIS: the app's observer of every error answer the handlers build (a counter such as
# `exceptions_total{exception_type, endpoint}`, a span event); it returns nothing and cannot change the
# answer. `route` is the matched route's template, never the request path. A plain `def`.
def on_error(request: Request, exc: Exception, status: int, route: str) -> None:
    return None


def _chain_holds_input(exc: BaseException | None, seen: set[int]) -> bool:
    """Whether ``exc`` or anything in its cause/context chain (or exception group) quotes input."""
    if exc is None or id(exc) in seen:
        return False
    seen.add(id(exc))
    if isinstance(exc, ValidationException | ValidationError):
        return True
    members = getattr(exc, "exceptions", None)
    inner = (
        [m for m in members if isinstance(m, BaseException)]
        if isinstance(members, tuple)
        else []
    )
    return any(
        _chain_holds_input(e, seen) for e in [exc.__cause__, exc.__context__, *inner]
    )


def _loggable(exc: BaseException) -> Any:
    """``exc`` for ``exc_info=``, or, when its chain holds a validation error, the same frames under a
    message that names the type and withholds the text (it quotes the submitted input)."""
    if not _chain_holds_input(exc, set()):
        return exc
    kept = RuntimeError(
        f"{type(exc).__qualname__} (message withheld: its chain holds a validation error's input)"
    )
    return (RuntimeError, kept, exc.__traceback__)


# What the 500's log line names instead of the request path: the matched route's template
# (`/dashboard/user/{user_id}`), never its values. A path parameter can hold personal data (an
# email, an end-user id), and an ERROR line is kept and shipped wherever the logs go.
_NO_ROUTE = "(no route)"


# What formatting a route template with the request's parameters can raise.
_TEMPLATE_ERRORS = (KeyError, IndexError, ValueError)


_PARAM_NAME = re.compile(r"\{(\w+)\}")
# Where `install_error_handlers` records the template of the mount a sub-app sits under.
_MOUNT_REMAINDER = re.compile(
    r"/\{path\}$"
)  # the tail parameter Starlette adds to a mount
_MOUNT_ATTR = "error_handler_mount_template"
_LOGGED = "error_handler_logged"  # a flag in the request scope
_OBSERVED = "error_handler_observed"  # a flag in the request scope
_ROOT_ATTR = "error_handler_root"
_UNWRAP_LIMIT = 16  # wrappers to look through for a mounted Starlette app


def _prefix_template(
    request: HTTPConnection, route: object, relative: str
) -> str | None:
    """The proxy root, mounts and router prefixes in front of ``relative`` (the matched route's own
    template), with each path parameter among them written as ``{name}``; ``None`` when they cannot be
    read back from the request without guessing.

    A mount's template is the one ``install_error_handlers`` recorded on the sub-app: a mount's
    parameter shares ``path_params`` with the route's, and one named like the route's overwrites it, so
    its value is not recoverable from the request. A mount with no recorded template is unreadable."""
    scope = request.scope
    params = scope.get("path_params") or {}
    own = set(getattr(route, "param_convertors", None) or {})
    try:
        tail = relative.format_map({name: str(params[name]) for name in own})
    except _TEMPLATE_ERRORS:
        return None
    path = str(scope.get("path") or "")
    root = str(scope.get("root_path") or "")
    base = str(scope.get("app_root_path") or "")
    if not (path.startswith(root) and root.startswith(base)):
        return None
    mounted = ""
    skip = set(own)
    if len(root) > len(base):
        mounted = (
            getattr(getattr(scope.get("app"), "state", None), _MOUNT_ATTR, None) or ""
        )
        if not mounted:
            return None
        skip |= set(_PARAM_NAME.findall(mounted))
        skip.add("path")  # Starlette's own remainder parameter of a mount
    rest = path[len(root) :]
    if not rest.endswith(tail):
        return None
    prefix = rest[: len(rest) - len(tail)]
    out: list[str] = [base, mounted]
    pos = 0
    for name, value in params.items():
        if name in skip:
            continue
        text = str(value)
        at = prefix.find(text, pos) if text else -1
        if at < 0:
            return None
        out.append(prefix[pos:at])
        out.append("{" + name + "}")
        pos = at + len(text)
    out.append(prefix[pos:])
    return "".join(out)


def _route_template(request: HTTPConnection) -> str:
    """The template of the route Starlette matched (`scope["route"]`) with the prefixes of the
    routers and mounts it sits under, or a fixed token when none matched or it carries no template:
    never the request's own path. The matched route's own template is relative to its router, so
    the prefix comes from the request's path, where each prefix parameter's value is written as its
    name; a prefix value that equals an earlier literal segment of the prefix is written at that
    segment, which exposes nothing the literal does not. A prefix that cannot be read back that way
    leaves the route's own template."""
    route = request.scope.get("route")
    template = getattr(route, "path_format", None)
    if not isinstance(template, str):  # "" is a router's root route under its prefix
        return _NO_ROUTE
    prefix = _prefix_template(request, route, template)
    if prefix is None:  # the route's own template, which for a root route is empty
        return template or _NO_ROUTE
    return prefix + template


def _below_root(request: Request) -> str:
    """The request's path below the proxy's root path."""
    scope = request.scope
    path = str(scope.get("path") or "")
    base = scope.get("app_root_path")
    root = str(scope.get("root_path") or "") if base is None else str(base)
    # The ASGI path holds the app's root path, which ends where a path segment does: "/ap" is no part
    # of "/api", and one written "/" or "/stos/" leaves the path below it its leading slash.
    below = root.rstrip("/")
    if path == below or path.startswith(below + "/"):
        path = path[len(below) :]
    if root.endswith("/"):
        path = "/" + path.lstrip("/")
    return path


def _is_api(request: Request) -> bool:
    """An `/api` path, or one under `/api/`, below the proxy's root path: `/apiary` is not one, and
    a sub-app mounted at `/api` is."""
    path = _below_root(request)
    return path == "/api" or path.startswith("/api/")


def _as_released(request: Request, exc: Exception, response: Response) -> Response:
    """The answer in the shape its API version released, for a version the app froze, with every
    header of the built one it does not set itself (the app's own, a 500's floor, ``Retry-After``,
    ``WWW-Authenticate``). A region that raises is logged by its type only, and the answer goes out as
    built."""
    if not _below_root(request).startswith(
        tuple(f"/api/{v}/" for v in FROZEN_API_VERSIONS)
    ):
        return response
    failure = None
    try:
        own = frozen_error(request, exc, response)
    except Exception as err:
        own, failure = None, type(err).__qualname__
    if failure is not None:
        logger.error("frozen_error_failed", extra={"failure": failure})
    if own is None:
        return response
    # the body is the region's, so are its length and type
    unset = [
        (name, value)
        for name, value in response.headers.items()
        if name not in own.headers and name not in ("content-length", "content-type")
    ]
    for name, value in unset:
        own.headers.append(name, value)
    return own


def _accepted(accept: str) -> set[str]:
    """The media types an ``Accept`` header names with a non-zero ``q``, lowercased."""
    out: set[str] = set()
    for item in accept.split(","):
        kind, *params = (part.strip() for part in item.split(";"))
        q = 1.0
        for param in params:
            name, _, value = param.partition("=")
            if name.strip().lower() == "q":
                try:
                    q = float(value)
                except ValueError:
                    q = 0.0
        if kind and q > 0:
            out.add(kind.lower())
    return out


def _json_client(request: Request) -> bool:
    """A request that asks for JSON and not for a page: an ``Accept`` that names ``application/json``
    or a ``+json`` type and does not name ``text/html``, on a request that is not HTMX's. An MCP
    client (Streamable HTTP must send ``application/json, text/event-stream``) is one; a browser
    (``text/html``), an HTMX request and a client that accepts anything (``*/*``) are not."""
    if _is_htmx(request):
        return False
    kinds = _accepted(request.headers.get("accept", ""))
    if "text/html" in kinds:
        return False
    return any(k == "application/json" or k.endswith("+json") for k in kinds)


def _answers_json(request: Request) -> bool:
    """The error is answered with the one JSON error body: an API path, or a JSON client anywhere
    (an MCP server mounted beside the API, a probe's JSON caller)."""
    return _is_api(request) or _json_client(request)


# A request id the app minted is an opaque token. One a middleware copied from a client header
# (`X-Request-ID`) can hold anything, an email included: only an id shape is logged and echoed.
_REQUEST_ID = re.compile(r"[A-Za-z0-9._:-]{1,64}")
_UNTRUSTED_ID = "(unrecognised request id)"


def _request_id(request: Request) -> str | None:
    value = getattr(request.state, "request_id", None)
    if value is None:
        return None
    text = str(value)
    return text if _REQUEST_ID.fullmatch(text) else _UNTRUSTED_ID


# A 500 is built by Starlette's outermost middleware, outside the app's own headers middleware, so
# the handler sets these itself. `setdefault` keeps one a template already set.
ERROR_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}
# The floor values a 500 always carries, whatever the app's writer set.
_FORCED = ("Cache-Control", "X-Content-Type-Options")
_CSP = "Content-Security-Policy"
_CSP_SPACE = " \t\n\r\x0c"  # the whitespace a browser splits a policy on: ASCII only
_HEADERS_ATTR = "error_handler_headers"  # the app's own writer, on the root app's state


def _with_error_headers(response: Response) -> Response:
    """``ERROR_HEADERS`` as the floor of a 500, under whatever the app's writer set."""
    headers = response.headers
    for name, value in ERROR_HEADERS.items():
        if name in _FORCED:
            headers[name] = value
        elif name != _CSP:
            headers.setdefault(name, value)
    if not any(_forbids_framing(value) for value in headers.getlist(_CSP)):
        headers.append(_CSP, ERROR_HEADERS[_CSP])
    return response


def _forbids_framing(value: str) -> bool:
    """Whether a policy in a Content-Security-Policy value enforces ``frame-ancestors 'none'``, read as
    a browser reads it: policies split at ``,``, directives at ``;``, the name ended by ASCII
    whitespace, and only the FIRST directive of a name enforced."""
    for policy in value.split(","):
        seen: set[str] = set()
        for directive in policy.split(";"):
            tokens = [t for t in re.split(f"[{_CSP_SPACE}]+", directive) if t]
            if not tokens or tokens[0].lower() in seen:
                continue
            seen.add(tokens[0].lower())
            if tokens[0].lower() == "frame-ancestors":
                if [t.lower() for t in tokens[1:]] == ["'none'"]:
                    return True
                break
    return False


def _with_app_headers(request: Request, response: Response) -> Response:
    """The app's own security headers (the writer given to ``install_error_handlers``) on an answer
    this module builds; a writer that raises is logged by its type and the answer still goes out."""
    app = request.app
    # the root app's writer first: a sub-app its own factory wired has a writer of its own (often
    # none), and the root's install is the one that covers every mount
    root = getattr(getattr(app, "state", None), _ROOT_ATTR, None)
    for candidate in (root, app):
        state = getattr(candidate, "state", None)
        if state is not None and hasattr(state, _HEADERS_ATTR):
            writer = getattr(state, _HEADERS_ATTR)
            break
    else:
        return response
    if writer is None:
        return response
    failure = _call_writer(writer, request, response)
    if failure is not None:
        logger.error("error_headers_failed", extra={"failure": failure})
    return response


def _call_writer(
    writer: collections.abc.Callable[[Request, Response], object],
    request: Request,
    response: Response,
) -> str | None:
    """Run the app's writer; the type of what it raised, or ``None``. Only the type is kept: its text
    can quote the request, and its traceback would chain whatever the request failed on."""
    try:
        result = writer(request, response)
    except Exception as err:
        return type(err).__qualname__
    if inspect.isawaitable(result):
        # a plain function that hands back a coroutine (a wrapper around an `async def`): it never
        # ran, so the headers are not on the answer
        close = getattr(result, "close", None)
        if callable(close):
            close()
        return "coroutine"
    return None


def _error_answer(request: Request, response: Response) -> Response:
    """A 500: the app's own headers, then the floor."""
    return _with_error_headers(_with_app_headers(request, response))


def _observed(request: Request, exc: Exception, response: Response) -> Response:
    """Tell the app's ``on_error`` about the answer, once per request: a 500 below a mount passes
    through each app's handler on its way out. An observer that raises is logged by its type only (its
    text can quote the request) and the answer still goes out."""
    response = _as_released(request, exc, response)
    if request.scope.get(_OBSERVED):
        return response
    request.scope[_OBSERVED] = True
    failure = None
    try:
        on_error(request, exc, response.status_code, _route_template(request))
    except Exception as err:
        failure = type(err).__qualname__
    if failure is not None:
        logger.error("error_observer_failed", extra={"failure": failure})
    return response


def _is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") is not None


# The root every HTMX error partial is answered inside. The requesting element's `hx-select` would
# pick its own selector out of the card and swap in nothing; `HX-Reselect` overrides it with this
# root, which the handler writes, so it matches whatever the repo's partial holds.
_CARD_ROOT = b'<div class="htmx-error-card">'
_CARD_SELECT = ".htmx-error-card"


def _htmx_error(partial: Response) -> Response:
    """A rendered HTMX error partial, answered inside the card root and marked for the client swap
    (``luxarch --emit htmx-error-swap``): ``HX-Error-Swap`` and ``HX-Reselect``."""
    card = HTMLResponse(
        _CARD_ROOT + bytes(partial.body) + b"</div>",
        status_code=partial.status_code,
    )
    # the client swaps ONLY responses carrying this marker header
    card.headers["HX-Error-Swap"] = "true"
    card.headers["HX-Reselect"] = _CARD_SELECT
    return card


async def general_exception_handler(request: Request, exc: Exception) -> Response:
    """Handle every UNEXPECTED exception once, at status 500, negotiating the body by request type."""
    return _observed(request, exc, _general_answer(request, exc))


def _general_answer(request: Request, exc: Exception) -> Response:
    request_id = _request_id(request)
    # An exception escaping a mounted sub-app reaches the handler of each app on its way out, with
    # the one request scope: the request is logged once.
    if not request.scope.get(_LOGGED):
        request.scope[_LOGGED] = True
        logger.error(
            "unhandled_exception",
            exc_info=_loggable(exc),
            extra={"route": _route_template(request), "request_id": request_id},
        )

    if _answers_json(request):
        return _error_answer(request, _error_json(request_id))

    context = {"request_id": request_id}
    htmx = _is_htmx(request)
    if htmx:
        name = _PARTIAL_500
        resp, failure = _render(
            request,
            lambda t: t.TemplateResponse(
                request, _PARTIAL_500, context, status_code=500
            ),
        )
    else:
        name = _PAGE_500
        resp, failure = _render(
            request,
            lambda t: t.TemplateResponse(request, _PAGE_500, context, status_code=500),
        )
    if resp is None:
        if failure is not None:
            logger.error(
                "error_template_failed",
                extra={"template": name, "failure": failure},
            )
        return _error_answer(request, _error_json(request_id))
    if htmx:
        resp = _htmx_error(resp)
    return _error_answer(request, resp)


def _error_body(
    code: str,
    message: str,
    request_id: str | None,
    errors: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """The one JSON error body (``ErrorResponse`` in the api-envelope asset), at every status."""
    return {
        "error": code,
        "message": message,
        "errors": list(errors or []),
        "request_id": request_id,
    }


def _error_json(request_id: str | None) -> Response:
    return JSONResponse(
        status_code=500,
        content=_error_body(
            "INTERNAL_ERROR", "An unexpected error occurred", request_id
        ),
    )


def _templates(request: Request) -> Jinja2Templates | None:
    """The sub-app's ``state.templates``, else the root app's, looked up now: a handler installed
    before the templates were set still finds them."""
    app = request.app
    for candidate in (app, getattr(app.state, _ROOT_ATTR, None)):
        found = getattr(getattr(candidate, "state", None), "templates", None)
        if isinstance(found, Jinja2Templates):
            return found
    return None


# The error templates, each rendered by its literal name at its one call site: a render by a computed
# name would leave the orphan-template rules unable to judge the app that installs this file.
_PAGE_500 = "pages/errors/500.html"
_PARTIAL_500 = "partials/errors/error.html"
_PAGE_422 = "pages/errors/422.html"
_PARTIAL_422 = "partials/errors/validation.html"
_PAGE_429 = "pages/errors/429.html"
_PARTIAL_429 = "partials/errors/rate_limited.html"


def _render(
    request: Request, render: collections.abc.Callable[[Jinja2Templates], Response]
) -> tuple[Response | None, str | None]:
    """``render``'s template response, or ``None`` and why not: no templates at all (``None``), or the
    type of what rendering raised (kept out of the traceback, which would chain a validation error)."""
    templates = _templates(request)
    if templates is None:
        return None, None
    try:
        return render(templates), None
    except Exception as err:
        return None, type(err).__qualname__


# The kind of a validation error is the library's identifier (`missing`, `extra_forbidden`).
_FIELD = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_KEY = "(key)"
_SEQUENCES = (list, set, frozenset, collections.abc.Sequence, collections.abc.Set)


def _members(tp: object) -> list[object]:
    """The concrete types a (possibly Annotated / Optional / union) annotation allows."""
    origin = typing.get_origin(tp)
    if origin is typing.Annotated:
        return _members(typing.get_args(tp)[0])
    if origin is typing.Union or origin is types.UnionType:
        return [m for arg in typing.get_args(tp) for m in _members(arg)]
    return [tp]


def _names(name: str, info: object) -> set[str]:
    """Every name a declared field answers to: its own, its alias and its validation aliases."""
    validation = getattr(info, "validation_alias", None)
    choices = getattr(validation, "choices", None) or [validation]
    named = [name, getattr(info, "alias", None), *choices]
    return {n for n in named if isinstance(n, str)}


def _declared_name(tp: object, name: str) -> tuple[bool, object]:
    """The annotation of the field ``name`` of a model in ``tp``, when one DECLARES it."""
    for member in _members(tp):
        if isinstance(member, type) and issubclass(member, BaseModel):
            for key, info in member.model_fields.items():
                if name in _names(key, info):
                    return True, info.annotation
    return False, None


def _declared_index(tp: object, index: int) -> tuple[bool, object]:
    """The element annotation of a list/tuple/set in ``tp`` (an index is the caller's position, not a name)."""
    for member in _members(tp):
        origin = typing.get_origin(member)
        args = typing.get_args(member)
        if origin is tuple and args:
            if len(args) == 2 and args[1] is Ellipsis:
                return True, args[0]
            if 0 <= index < len(args):
                return True, args[index]
        elif isinstance(origin, type) and issubclass(origin, _SEQUENCES) and args:
            return True, args[0]
    return False, None


_SOURCES = {
    "query": "query_params",
    "header": "header_params",
    "cookie": "cookie_params",
    "path": "path_params",
    "body": "body_params",
}


def _inputs(request: HTTPConnection) -> dict[str, list[Any]]:
    """The route's declared inputs by source (``query``, ``header``, ``cookie``, ``path``, ``body``),
    sub-dependencies included; empty when the route is not one that declares them."""
    found: dict[str, list[Any]] = {source: [] for source in _SOURCES}
    todo = [getattr(request.scope.get("route"), "dependant", None)]
    while todo:
        dependant = todo.pop()
        if dependant is None:
            continue
        for source, attribute in _SOURCES.items():
            found[source].extend(getattr(dependant, attribute, None) or [])
        todo.extend(getattr(dependant, "dependencies", None) or [])
    return found


def _field_type(field: Any) -> object:
    return getattr(getattr(field, "field_info", None), "annotation", None)


def _declared_path(tp: object, rest: list[Any], header: bool = False) -> list[str]:
    """``rest``, a location read against the type ``tp``: each element ``tp`` declares, and ``(key)``
    from the first one it does not. A header model's ``x_token`` is reported as ``x-token``."""
    parts: list[str] = []
    known = True
    for element in rest:
        if known and isinstance(element, str):
            known, below = _declared_name(tp, element)
            if header and not known:
                known, below = _declared_name(tp, element.replace("-", "_"))
            tp = below
        elif known and isinstance(element, int) and not isinstance(element, bool):
            known, tp = _declared_index(tp, element)
        else:
            known = False
        parts.append(str(element) if known else _KEY)
    return parts


def _is_whole_body(fields: list[Any]) -> bool:
    """The body is the one declared parameter itself (``user: User``), whose name no location holds.
    A ``Form`` or ``File`` parameter is a named part of the form, however many the route declares, and
    so is an embedded one. One parameter that two dependencies declare is one."""
    info = fields[0].field_info
    return (
        len({f.name for f in fields}) == 1
        and not isinstance(info, params.Form)
        and not getattr(info, "embed", False)
    )


def _safe_loc(loc: object, inputs: dict[str, list[Any]]) -> str:
    """A validation error's location with every element the route does not DECLARE written ``(key)``,
    and everything below such an element too: a dict key, an extra field, a union tag, an index into
    anything but a list/tuple/set. An element is read as the parameter it names, or as a field of a
    parameter that is a model of the whole source (``Annotated[Filters, Query()]``, a form model)."""
    if not isinstance(loc, tuple | list) or not loc:
        return _KEY
    source = str(loc[0])
    if source not in inputs:
        return ".".join([_KEY] * len(loc))
    fields = inputs[source]
    rest = list(loc[1:])
    header = source == "header"
    readings = [_declared_path(_field_type(f), rest, header) for f in fields]
    if rest and fields and not (source == "body" and _is_whole_body(fields)):
        readings += [
            [str(rest[0]), *_declared_path(_field_type(f), rest[1:])]
            for f in fields
            if rest[0] in _names(f.name, f.field_info) | {getattr(f, "alias", None)}
        ]
    best = min(readings, key=lambda r: r.count(_KEY), default=[_KEY] * len(rest))
    return ".".join([source, *best])


def _safe_errors(
    request: HTTPConnection, exc: ValidationException
) -> list[dict[str, str]]:
    """Each error as ``{"loc": "body.email", "type": "missing"}``: the field path and the error type,
    never ``input``, ``ctx``, ``msg`` or ``url`` (they quote the submitted value)."""
    inputs = _inputs(request)
    out: list[dict[str, str]] = []
    for err in exc.errors():
        kind = str(err.get("type", ""))
        out.append(
            {
                "loc": _safe_loc(err.get("loc"), inputs),
                "type": kind if _FIELD.fullmatch(kind) else "invalid",
            }
        )
    return out


def _record_on_span(errors: list[dict[str, str]]) -> None:
    """Add a ``request_validation_failed`` event to the current span when OpenTelemetry is importable."""
    try:
        trace = importlib.import_module("opentelemetry.trace")
    except ImportError:
        return
    trace.get_current_span().add_event(
        "request_validation_failed",
        {"validation.fields": [f"{e['loc']}:{e['type']}" for e in errors]},
    )


def _validation_json(errors: list[dict[str, str]], request_id: str | None) -> Response:
    return JSONResponse(
        status_code=422,
        content=_error_body(
            "VALIDATION_ERROR", "The request was invalid", request_id, errors
        ),
    )


async def validation_exception_handler(request: Request, exc: Exception) -> Response:
    """Handle a ``RequestValidationError`` once, at status 422, negotiating the body by request type
    and never echoing the submitted input."""
    if not isinstance(exc, RequestValidationError):
        raise exc
    return _observed(request, exc, _validation_answer(request, exc))


def _validation_answer(request: Request, exc: RequestValidationError) -> Response:
    errors = _safe_errors(request, exc)
    request_id = _request_id(request)
    route = _route_template(request)
    fields = [f"{e['loc']}:{e['type']}" for e in errors]
    logger.warning(
        "request_validation_failed",
        extra={"route": route, "request_id": request_id, "fields": fields},
    )
    _record_on_span(errors)

    if _answers_json(request):
        return _with_app_headers(request, _validation_json(errors, request_id))

    context = {"request_id": request_id, "errors": errors}
    htmx = _is_htmx(request)
    if htmx:
        name = _PARTIAL_422
        resp, failure = _render(
            request,
            lambda t: t.TemplateResponse(
                request, _PARTIAL_422, context, status_code=422
            ),
        )
    else:
        name = _PAGE_422
        resp, failure = _render(
            request,
            lambda t: t.TemplateResponse(request, _PAGE_422, context, status_code=422),
        )
    if resp is None:
        if failure is not None:
            # No traceback: it would chain the validation error, whose text quotes the input.
            logger.error(
                "validation_template_failed",
                extra={"route": route, "template": name, "failure": failure},
            )
        return _with_app_headers(request, _validation_json(errors, request_id))
    if htmx:
        resp = _htmx_error(resp)
    return _with_app_headers(request, resp)


# The machine code of an `HTTPException`'s body, by status; any other status is `HTTP_<status>`. Fixed
# here, not read from `http.HTTPStatus`, whose names change between Python versions (422).
_HTTP_CODES = {
    400: "BAD_REQUEST",
    401: "UNAUTHORIZED",
    402: "PAYMENT_REQUIRED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    406: "NOT_ACCEPTABLE",
    408: "REQUEST_TIMEOUT",
    409: "CONFLICT",
    410: "GONE",
    411: "LENGTH_REQUIRED",
    412: "PRECONDITION_FAILED",
    413: "CONTENT_TOO_LARGE",
    415: "UNSUPPORTED_MEDIA_TYPE",
    422: "UNPROCESSABLE_CONTENT",
    423: "LOCKED",
    428: "PRECONDITION_REQUIRED",
    429: "TOO_MANY_REQUESTS",
    500: "INTERNAL_ERROR",
    501: "NOT_IMPLEMENTED",
    502: "BAD_GATEWAY",
    503: "SERVICE_UNAVAILABLE",
    504: "GATEWAY_TIMEOUT",
}


def _http_error_json(request: Request, exc: StarletteHTTPException) -> Response:
    """An ``HTTPException`` on an API path as the one error body, at its status, with its headers."""
    status = exc.status_code
    detail = exc.detail
    if isinstance(detail, str) and detail:
        message = detail
    else:
        try:
            message = http.HTTPStatus(status).phrase
        except ValueError:
            message = "Error"
    return JSONResponse(
        status_code=status,
        content=_error_body(
            _HTTP_CODES.get(status, f"HTTP_{status}"), message, _request_id(request)
        ),
        headers=getattr(exc, "headers", None),
    )


def _has_body(status: int) -> bool:
    return not (status < 200 or status in (204, 205, 304))


async def http_exception_handler(request: Request, exc: Exception) -> Response:
    """An ``HTTPException`` (404, 405, 401, 429, …): the one error body on an API path (FastAPI's own
    handler for a status that carries no body); off one, the app's ``web_error``, else FastAPI's own."""
    if not isinstance(exc, StarletteHTTPException):
        raise exc
    return _observed(request, exc, await _http_answer(request, exc))


async def _http_answer(request: Request, exc: StarletteHTTPException) -> Response:
    if not _has_body(exc.status_code):
        return _with_app_headers(request, await fastapi_http_handler(request, exc))
    if _answers_json(request):
        return _with_app_headers(request, _http_error_json(request, exc))
    custom = web_error(request, exc, exc.status_code)
    if custom is not None:
        return _with_app_headers(request, custom)
    return _with_app_headers(request, await fastapi_http_handler(request, exc))


def _slowapi() -> tuple[type[Exception], Any] | None:
    """slowapi's ``RateLimitExceeded`` and its own handler, when slowapi is importable."""
    try:
        errors = importlib.import_module("slowapi.errors")
        extension = importlib.import_module("slowapi.extension")
    except ImportError:
        return None
    return errors.RateLimitExceeded, extension._rate_limit_exceeded_handler


def rate_limit_exceeded_handler(request: Request, exc: Exception) -> Response:
    """slowapi's 429: the one error body on an API path; off one, ``partials/errors/rate_limited.html``
    for an HTMX request (with ``HX-Error-Swap``) or ``pages/errors/429.html``, each given ``request_id``
    and ``route`` (the matched route's template, so a form can say which action waits), and slowapi's
    own answer when the template cannot be rendered. The limiter's headers (``Retry-After``,
    ``X-RateLimit-*``) are added as slowapi's own handler adds them, and ``Retry-After`` where the
    limiter writes none. A plain function, not a coroutine:
    ``SlowAPIMiddleware`` calls a registered handler only when it is synchronous, and answers with
    slowapi's own body otherwise."""
    found = _slowapi()
    if found is None or not isinstance(exc, found[0]):
        raise exc
    return _observed(request, exc, _rate_limit_answer(request, exc, found[1]))


def _with_retry_after(response: Response, exc: Exception) -> Response:
    """Every 429 says when to retry (``--doc FLEET-RATE-LIMIT-STANDARD`` §1.1). slowapi writes its
    headers only for a ``Limiter(headers_enabled=True)``, which is not its default, so an answer
    without ``Retry-After`` gets the window of the limit that refused: the longest the wait can be."""
    item = getattr(getattr(exc, "limit", None), "limit", None)
    if item is not None and "Retry-After" not in response.headers:
        response.headers["Retry-After"] = str(item.get_expiry())
    return response


def _rate_limit_answer(request: Request, exc: Exception, own: Any) -> Response:
    response: Response
    custom = None if _answers_json(request) else web_error(request, exc, 429)
    if _answers_json(request):
        response = _http_error_json(request, typing.cast(StarletteHTTPException, exc))
    elif custom is not None:
        response = custom
    else:
        # the page negotiates like a 422: a partial for HTMX, a page otherwise, slowapi's own
        # answer when the repo has no such template yet
        context = {
            "request_id": _request_id(request),
            "route": _route_template(request),
        }
        htmx = _is_htmx(request)
        if htmx:
            page, _failure = _render(
                request,
                lambda t: t.TemplateResponse(
                    request, _PARTIAL_429, context, status_code=429
                ),
            )
        else:
            page, _failure = _render(
                request,
                lambda t: t.TemplateResponse(
                    request, _PAGE_429, context, status_code=429
                ),
            )
        if page is None:
            answer = typing.cast(Response, own(request, exc))
            return _with_app_headers(request, _with_retry_after(answer, exc))
        if htmx:
            page = _htmx_error(page)
        response = page
    limiter = getattr(request.app.state, "limiter", None)
    if limiter is not None:
        response = limiter._inject_headers(
            response, getattr(request.state, "view_rate_limit", None)
        )
    return _with_app_headers(request, _with_retry_after(response, exc))


_WS_POLICY_VIOLATION = 1008
_WS_REASON_BYTES = 123  # a close frame's reason is at most 123 bytes


async def websocket_validation_exception_handler(
    websocket: WebSocket, exc: Exception
) -> None:
    """Close a websocket whose connection failed validation with code 1008 and a fixed reason that
    names field paths and error types only, never the input (FastAPI's default reason is the full
    error list, input included)."""
    errors = (
        _safe_errors(websocket, exc) if isinstance(exc, ValidationException) else []
    )
    fields = [f"{e['loc']}:{e['type']}" for e in errors]
    logger.warning(
        "request_validation_failed",
        extra={"route": _route_template(websocket), "fields": fields},
    )
    reason = ("invalid: " + ", ".join(fields)).encode()[:_WS_REASON_BYTES]
    await websocket.close(
        code=_WS_POLICY_VIOLATION, reason=reason.decode(errors="ignore")
    )


def install_error_handlers(
    app: Starlette,
    *,
    headers: collections.abc.Callable[[Request, Response], None] | None = None,
) -> None:
    """Register the handlers on ``app`` and on every FastAPI/Starlette sub-app mounted on it, at any
    depth, so a 500 or a 422 raised below a mount gets the same negotiated body, headers and log line.

    ``headers`` is the app's own security-headers writer, ``(request, response) -> None``: every answer
    the handlers build goes through it (on a 500, ``ERROR_HEADERS`` stays the floor under it). It
    must be a plain function, like ``web_error``, passed by keyword; one that returns a coroutine is
    logged as ``error_headers_failed`` and its headers are missing.

    Call it once, after the sub-apps are mounted. It walks ``Mount`` and ``Host`` routes, looks
    through a mount's ``middleware=`` or any ASGI wrapper that exposes ``.app`` / ``_base_app``, and
    into the routes of a mount built from ``routes=``. A mounted app that is not Starlette (a
    static-files app, a bare ASGI callable) needs no handler of its own: the app's handler answers
    its 500. One that cannot be looked through within ``_UNWRAP_LIMIT`` wrappers (or loops) is listed
    in one warning. Templates are looked up when a request fails, on the sub-app and then on this
    app, so the order of ``app.state.templates`` and this call does not matter. Each sub-app also
    records the template of its mount for the log line. It raises ``TypeError`` when ``web_error``,
    ``frozen_error``, ``on_error`` or ``headers`` is an ``async def``, or ``headers`` is not callable."""
    if inspect.iscoroutinefunction(web_error):
        raise TypeError(
            "web_error must be a plain `def`: slowapi calls the 429 handler synchronously, so a "
            "coroutine would be returned as the response"
        )
    if _is_coroutine_callable(frozen_error):
        raise TypeError(
            "frozen_error must be a plain `def`: the handlers call it synchronously, so a coroutine "
            "would be returned as the response"
        )
    if _is_coroutine_callable(on_error):
        raise TypeError(
            "on_error must be a plain `def`: the handlers call it synchronously, so a coroutine "
            "would never run and the answer would go uncounted"
        )
    if headers is not None and (
        not callable(headers) or _is_coroutine_callable(headers)
    ):
        raise TypeError(
            "headers must be a plain `def (request, response) -> None`: a coroutine would never "
            "run, and the answer would go out without the app's headers"
        )
    setattr(app.state, _HEADERS_ATTR, headers)
    skipped: list[str] = []
    _install(app, app, "", skipped)
    if skipped:
        logger.warning("error_handlers_not_installed", extra={"mounts": skipped})


def _is_coroutine_callable(fn: object) -> bool:
    """A coroutine function, or an object whose ``__call__`` is one, or a partial of either."""
    while isinstance(fn, functools.partial):
        fn = fn.func
    return inspect.iscoroutinefunction(fn) or inspect.iscoroutinefunction(
        type(fn).__call__
    )


def _unwrap(app: object) -> tuple[Starlette | None, list[Any] | None, bool]:
    """Look through ``_base_app`` / ``.app`` wrappers: the Starlette app inside, else the routes of a
    router, else neither; the last value is true when the depth limit was reached."""
    for _ in range(_UNWRAP_LIMIT):
        if isinstance(app, Starlette):
            return app, None, False
        routes = getattr(app, "routes", None)
        if isinstance(routes, list):
            return None, routes, False
        app = getattr(app, "_base_app", None) or getattr(app, "app", None)
        if app is None:
            return None, None, False
    return None, None, True


def _starlette_app(app: object) -> Starlette | None:
    """The Starlette app inside ``app``, through ``_base_app`` / ``.app`` wrappers, or ``None``."""
    return _unwrap(app)[0]


def _install(root: Starlette, app: Starlette, prefix: str, skipped: list[str]) -> None:
    app.add_exception_handler(Exception, general_exception_handler)
    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)
    found = _slowapi()
    if found is not None:
        app.add_exception_handler(found[0], rate_limit_exceeded_handler)
    app.add_exception_handler(
        WebSocketRequestValidationError, websocket_validation_exception_handler
    )
    _walk(root, app.routes, prefix, skipped)


def _walk(root: Starlette, routes: list[Any], prefix: str, skipped: list[str]) -> None:
    for route in routes:
        if not isinstance(route, Mount | Host):
            continue
        # a Host adds no path to the request; a Mount adds its template
        here = prefix
        if isinstance(route, Mount):
            here += _MOUNT_REMAINDER.sub("", str(getattr(route, "path_format", "")))
        sub, inner, too_deep = _unwrap(getattr(route, "_base_app", None) or route.app)
        if sub is not None:
            setattr(sub.state, _MOUNT_ATTR, here)
            setattr(sub.state, _ROOT_ATTR, root)
            _install(root, sub, here, skipped)
        elif inner is not None:
            _walk(root, inner, here, skipped)
        elif too_deep:
            skipped.append(f"{here or '/'}: {type(route.app).__qualname__}")
