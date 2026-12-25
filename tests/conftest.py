"""Shared test fixtures for luxupt (fastapi-web, sqlite + HTML rendering).

The repo's half of the fleet test harness (`luxlint --emit-config conftest`, adapted for SQLite). The
other half is luxarch's test-db-bound block in the repo-root `conftest.py`: for every test it binds
the app's own `async_session` to one connection in a transaction that is rolled back, so a route's
`get_db`, a background job's `get_db_context()` and the test's own `db` session all write inside it.
Nothing here overrides `get_db` or swaps the maker (`luxarch --playbook test-isolation`).

* The schema is built ONCE per run from the MIGRATION CHAIN (`alembic upgrade head`, never
  create_all -- fw.schema_from_migrations) into this run's own SQLite file.
* Env is set BEFORE importing anything under ``app``: ``app/db/database.py`` builds its engine from
  ``DATABASE_DIR`` at import time, so the app's engine is on that same file.
* The singleton settings rows are seeded per test, inside the test's transaction: the block refuses a
  write made while no test holds one.
* ``auth_client`` seeds one database user and logs in through the REAL login route (the database is
  the only credential store).
"""

import os
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy.exc import OperationalError

# --- the dedicated test database (luxlint test.db_isolated) ---------------------------
# ONE fleet mechanism: the suite sources a dedicated TEST_DATABASE_URL with a throwaway
# default -- NEVER the app's DATABASE_DIR/DATABASE_URL. A run without one gets a fresh temp dir.
_TMP = Path(tempfile.mkdtemp(prefix="luxupt-test-"))
TEST_DATABASE_URL = os.environ.setdefault(
    "TEST_DATABASE_URL", f"sqlite+aiosqlite:///{_TMP / 'timelapse.db'}"
)


def _guard_not_the_dev_database(url: str) -> None:
    """Refuse to run the suite against anything but a throwaway test database.

    The durability locks really commit, so pointing the suite at the dev database mutates real
    data. The URL must be visibly test-scoped.
    """
    if "test" not in url.rsplit("/", 1)[-1].lower() and "-test" not in url.lower():
        raise RuntimeError(
            f"TEST_DATABASE_URL does not look like a disposable test database: {url!r}. "
            "The suite must NEVER point at the dev database."
        )


_guard_not_the_dev_database(TEST_DATABASE_URL)


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_setupnodes() -> None:
    """Hand no database to the parallel workers: each then makes its own, in a temp dir of its own.
    The harness settles which database a process is on before a conftest can move it."""
    os.environ.pop("TEST_DATABASE_URL", None)


# app/db/database.py builds its engine from DATABASE_DIR/timelapse.db at import time, so point it at
# the directory the dedicated test URL names -- the test URL stays the single source of truth.
_TEST_DB_PATH = Path(TEST_DATABASE_URL.split("///", 1)[1])
if _TEST_DB_PATH.name != "timelapse.db":
    raise RuntimeError(
        f"TEST_DATABASE_URL must name a file called timelapse.db (the app's engine opens "
        f"DATABASE_DIR/timelapse.db), got {TEST_DATABASE_URL!r}"
    )
_TEST_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
os.environ["DATABASE_DIR"] = str(_TEST_DB_PATH.parent)
os.environ["IMAGE_OUTPUT_PATH"] = str(_TEST_DB_PATH.parent / "images")
os.environ["VIDEO_OUTPUT_PATH"] = str(_TEST_DB_PATH.parent / "videos")
os.environ["THUMBNAIL_CACHE_PATH"] = str(_TEST_DB_PATH.parent / "thumbnails")
os.environ.setdefault(
    "WEB_SESSION_SECRET", "test-only-session-secret-not-for-production"
)
# The suite's client sends Host: test (base_url https://test); localhost for anything in-process.
os.environ.setdefault("ALLOWED_HOSTS", "test,localhost,127.0.0.1")

from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy.ext.asyncio import (  # noqa: E402
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

# «EDIT» — the app's sessionmaker (the one the root conftest's TEST_DB_SESSION_FACTORY names) and
# its seeder
from app.db.database import async_session, engine, seed_singleton_settings  # noqa: E402

# «EDIT» — the app instance (module-level: create_app() registers process-global state such as
# the Prometheus collectors, so it is built once, exactly as in production)
from app.web.main import app  # noqa: E402
from app.web.rate_limit import limiter  # noqa: E402

# «EDIT» — alembic.ini and the migration scripts, by absolute path (the suite runs from the root)
_APP_DIR = Path(__file__).resolve().parents[1] / "app"

TEST_USERNAME = "testadmin"
TEST_PASSWORD = "test-password-123"


def _build_test_schema(url: str) -> None:
    """Build the throwaway DB's schema the SAME WAY dev/prod does — from the MIGRATION CHAIN.

    `Base.metadata.create_all` is banned on an alembic repo (fw.schema_from_migrations): it builds
    from the models, not the chain, so the suite would run on a schema that can silently diverge
    from a real deploy. env.py honours the URL set here (repo.alembic_env_honors_caller_url).
    """
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(_APP_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(_APP_DIR / "db" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")  # sync API — env.py drives the async URL itself


# The schema is built ONCE per run, SYNCHRONOUSLY — no event loop is involved, so nothing created
# here can outlive the loop that made it.
@pytest.fixture(scope="session", autouse=True)
def _schema() -> str:
    """Build this run's database from the migration chain, once. Returns its URL."""
    _guard_not_the_dev_database(TEST_DATABASE_URL)
    _TEST_DB_PATH.unlink(missing_ok=True)
    _build_test_schema(TEST_DATABASE_URL)
    return TEST_DATABASE_URL


@pytest_asyncio.fixture(autouse=True)
async def _seed_settings(_schema: str) -> None:
    """Seed the singleton settings rows exactly as init_db() does in production, in every test.

    The read path deliberately does NOT create them (a GET must not write --
    fw.state_changing_get), so a suite that skipped seeding would exercise a shape production
    never has. Seeded through the app's own seeder, inside this test's transaction (or, in a
    `real_commits` test, committed and emptied with the rest afterwards).
    """
    await seed_singleton_settings()


@pytest_asyncio.fixture
async def db() -> AsyncIterator[AsyncSession]:
    """A session from the app's OWN sessionmaker, bound by the block to this test's transaction.

    What the test writes here, and what any app code writes, is visible to both and gone after the
    test. App code calling `commit()` commits a SAVEPOINT; the outer transaction is rolled back.
    """
    async with async_session() as session:
        yield session


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    """Unauthenticated ASGI client over the app as it is: no dependency override.

    Its `get_db` opens sessions from the same sessionmaker, so a request and the test's assertions
    see one transaction. ASGITransport does not run the app lifespan — so the fetch service /
    camera manager never start. ``app.state.templates`` is wired in ``create_app()`` (not the
    lifespan), so rendering still works. HTTPS base URL: the app issues Secure session cookies
    (fw.secure_cookies), which httpx only sends back over https.
    """
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="https://test") as ac:
        yield ac


@pytest.fixture(autouse=True)
def _reset_rate_limits() -> None:
    """Start every test with empty rate-limit counters — RESET, never disabled.

    Every test logs in from the same ASGI client address, so without this the login limit
    trips a few tests in and every later `auth_client` is refused. Disabling the limiter would
    hide that the limit refuses; resetting keeps it live for the test that proves it does.
    """
    limiter.reset()


@pytest_asyncio.fixture
async def auth_client(client: AsyncClient, db: AsyncSession) -> AsyncClient:
    """Client logged in through the REAL login route as a seeded user; carries the session cookie."""
    from app.crud.user_crud import user_crud

    await user_crud.create_user(db, username=TEST_USERNAME, password=TEST_PASSWORD)
    resp = await client.post(
        "/login",
        data={"username": TEST_USERNAME, "password": TEST_PASSWORD},
    )
    assert resp.status_code in (200, 302, 303), (
        f"login failed: {resp.status_code} — {resp.text[:200]}"
    )
    assert client.cookies, "login did not set a session cookie"
    return client


# ── durability fixtures ─────────────────────────────────────────────────────────────────────────
# Inside the rolled-back transaction nothing commits, so it CANNOT prove cross-session durability. A
# durability lock asks for the block's `real_commits`: its sessions REALLY commit on this run's
# database, and the block empties the tables after it (`luxarch --playbook db-mutations` §7).
@pytest_asyncio.fixture
async def owner_session(real_commits: None) -> AsyncIterator[AsyncSession]:
    """A session that REALLY commits: the writer in a durability lock."""
    async with async_session() as s:
        yield s


@pytest_asyncio.fixture
async def separate_connection(real_commits: None) -> AsyncIterator[AsyncSession]:
    """A DISTINCT connection that sees only COMMITTED rows — the reader in a durability lock."""
    engine = create_async_engine(TEST_DATABASE_URL)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as s:
            yield s
    finally:
        await engine.dispose()


@pytest.fixture
def durable_db(real_commits: None) -> async_sessionmaker[AsyncSession]:
    """The app's own sessionmaker in a `real_commits` test, for locks that need several sessions.

    Each ``durable_db()`` session is a separate connection from the app's pool that REALLY commits,
    so a lock can seed, act and then read back from a fresh connection, with the app's own maker
    settings (``expire_on_commit=False``, ``autoflush=False``).
    """
    return async_session


@pytest.fixture
async def short_lock_waits(
    durable_db: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[None]:
    """Every connection opened in the test waits 0.1 s for the write lock, not 30."""
    monkeypatch.setattr("app.core.config.DATABASE_BUSY_TIMEOUT", 100)
    await engine.dispose()
    yield
    await engine.dispose()


@pytest.fixture
def write_lock_free(real_commits: None) -> Callable[[], Awaitable[bool]]:
    """Whether another connection can take the write lock right now, waiting at most 0.3s.

    A session that may write begins IMMEDIATE, so once it has run any statement it holds the
    database's one write lock until it commits. Call this from inside a stubbed slow call (a camera
    probe, a Protect request): False means the code under test is holding the lock across it, and
    every page and the fetch worker would wait out that call.
    """

    async def probe() -> bool:
        engine = create_async_engine(TEST_DATABASE_URL, connect_args={"timeout": 0.3})
        try:
            async with engine.connect() as conn:
                await conn.exec_driver_sql("BEGIN IMMEDIATE")
                await conn.exec_driver_sql("COMMIT")
            return True
        except OperationalError:
            return False
        finally:
            await engine.dispose()

    return probe


# luxarch:route-smoke asserter v25 — DO NOT edit the marker line above (fw.route_smoke_wired finds it).
#
# WHY THIS FILE EXISTS
# A dependency deprecates an API; your code keeps working (warning only); a later pin makes it RAISE;
# `poetry.lock` bumps — and the code is now broken with nothing failing. Not audit (a deprecation is
# not a CVE), not mypy (the attribute still exists; the behaviour changed), not the lock diff. It bit
# one repo twice in six weeks (Starlette TemplateResponse arg order; pydantic `model_fields` instance
# access), both caught by luck. The canonical pytest config already has `filterwarnings = error` — the
# exact mechanism that turns a DeprecationWarning into a failing test one version EARLY. It was inert
# because no test executed the line. The surfaces where deprecations bite hardest (admin pages, error
# handlers, exports) are the least covered. So the fix is not a warning filter — it is: EVERY registered
# route is exercised by the suite, so `filterwarnings = error` actually fires everywhere it matters.
#
# WHAT THIS DOES
# Records every route the suite hits (via a Starlette-level patch — client/app-agnostic) and, at the
# end of the session, fails if any registered HTTP/WebSocket route was never requested. Binary and
# un-gameable: it is the FACT (the route ran), not line-coverage %, not a static guess.
#
# HOW TO WIRE IT (see: luxarch --playbook route-smoke)
#   1) Save this as tests/conftest.py, or paste its body into your existing tests/conftest.py.
#   2) Set APP_IMPORT below to your app factory / instance import.
#   3) Keep `filterwarnings = error` in your pytest config (canonical). Route-smoke + that pairing is
#      what catches the deprecation BEFORE the pin that makes it fatal — either alone is insufficient.
#   4) Cover the hard routes for real: log in through the REAL login route (never forge a cookie or
#      override the auth dependency); assert a route was REQUESTED, not a response shape (fragment
#      endpoints legitimately return bare HTML); reset the rate-limit counter, don't disable the limiter.
#      For the canonical PATTERNS as a fill-in scaffold, run `luxarch --emit route-smoke-example` — the
#      technique is versioned in the image so you copy it, never a drifting other-repo's tests.
#   5) Exempt only what genuinely has no test surface (health/metrics) — with a comment saying why.
#
# NOTE FOR ADOPTERS AND FOR WHOEVER EDITS THIS ASSET NEXT: this block carries NO module-level imports,
# deliberately. It is pasted BELOW existing code in an existing tests/conftest.py, where
# `from __future__ import …` is a SyntaxError (it must be the first statement) and any other import is
# ruff E402 — and luxlint's emitted-asset exemption drops T201/T203/PLC0415, NOT E402. So an import
# here leaves an adopter choosing between editing a DO-NOT-EDIT block and carrying a permanent red.
# v9 had none; v11 added two and cost an adopter exactly that. Import inside a function if
# you ever need one — PLC0415's exemption already covers that. A name used only in annotations is
# imported under an alias of this block's own (`Iterator as _Iterator`): from Python 3.14 ruff reads an
# annotation against the module's names first, so in a conftest that imports `Iterator` itself the
# block's plain import counts as unused (F401).

# --- EDIT THIS: how your app object is imported (the thing that owns the route table). ---
APP_IMPORT = "app.web.main:app"  # "package.module:attribute"

# --- EDIT THIS: routes a test DELIBERATELY drives to a 5xx (error-handler coverage). Each needs a
# why. Anything not listed here that returns 5xx during the suite is a real bug and fails the run. ---
EXPECT_5XX: frozenset[str] = frozenset(
    {
        # The readiness probe answers 503 under the suite BY DESIGN: the client is an
        # ASGITransport, which does not run the app lifespan, so the fetch service and
        # camera manager never start and the probe correctly reports "not ready". Starting
        # the lifespan in tests would reach the real Protect API. tests/integration/
        # test_pages_render.py::test_health_responds asserts 200-or-503 for this reason.
        "/health",
        # The container healthcheck's route answers 503 when the database does not answer:
        # tests/integration/test_sign_in_readiness_and_error_logs.py drives that 503 deliberately
        # (a silent database_ready) and asserts the 200 on a working database beside it.
        "/health/ready",
    }
)

# --- EDIT THIS: GET routes that ALWAYS redirect by design, and that the suite therefore only ever
# sees as a 3xx. Each needs a why. Ships EMPTY. LUXMOMENTU-76: a suite logged its session-scoped
# client out in one test file, and because `test_route_smoke.py` sorts after it, ALL 46 authenticated
# routes were requested logged out. Each returned 307 to the login page, each satisfied
# `status_code < 500`, and the suite proved the login redirect worked and nothing else. A genuine 500
# — a template reading a context key the handler never set — passed 417 tests.
#
# The bar was "the route RAN", and an auth bounce means the HANDLER never ran: only the middleware
# did. So a GET route the suite never saw produce a non-3xx has not been covered, whatever `_HIT`
# says. Scoped to GET because a POST/PUT/DELETE that always redirects is post-redirect-get and
# correct — excluding those by STRUCTURE rather than by allowlist is what keeps this list short.
#
# Note the shape of the escape: the LUXMOMENTU case would have needed 46 entries here. One line is a
# considered exception; forty-six is a confession.
EXPECT_3XX: frozenset[str] = frozenset(
    {
        "/",  # a bare RedirectResponse to /cameras -- the handler IS the redirect
        "/dashboard",  # the retired dashboard URL, kept as a redirect to /cameras for old links
        "/logout",  # clears the session and redirects to /login; nothing renders by design
    }
)

# --- EDIT THIS: routes with no meaningful test surface. Keep it short; each needs a why. ---
# Ships EMPTY, with the common cases commented — like EXPECT_5XX above. It used to ship `/health`
# and `/metrics` LIVE as "examples", and that is what caused LUXMOMENTU-61: a repo inherited an
# exemption for `/metrics`, the route was never registered (`get_metrics()` had no caller, so the
# Prometheus registry could never be scraped), and the pre-written comment — "prometheus scrape — no
# behaviour to assert" — made an absence that nobody had reviewed read as a decision somebody had.
# An exemption you did not write is the most expensive kind: it survives onboarding and a full
# burn-down because it looks considered. Uncomment only what this app actually serves.
EXEMPT: frozenset[str] = frozenset(
    {
        "/health/live",  # liveness probe — no behaviour to assert
        "/health/ready",  # readiness probe — no behaviour to assert
        "/metrics",  # prometheus scrape — no behaviour to assert
    }
)

# --- EDIT THIS: bodies no test renders yet, counted per template. ---
# A template not listed has none. Written by `luxarch --record-unrendered`, from a full run's own count:
# the failing run names the command. A number only goes down: the run fails when a template has more than
# it says, and when it has fewer, so a body that stops being rendered is always seen. The repo's status
# file shows the total.
UNRENDERED: dict[str, int] = {
    # Recorded by `luxarch --record-unrendered`: a number only goes down.
    "app/templates/web/pages/cameras.html": 2,
    "app/templates/web/partials/activity/activity_feed.html": 2,
    "app/templates/web/partials/cameras/camera_panel.html": 3,
    "app/templates/web/partials/cameras/camera_settings_panel.html": 7,
    "app/templates/web/partials/cameras/capture_stats_charts.html": 9,
    "app/templates/web/partials/cameras/fetch_settings_panel.html": 2,
    "app/templates/web/partials/errors/error.html": 1,
    "app/templates/web/partials/images/lightbox_content.html": 2,
    "app/templates/web/partials/system/user_delete_confirm.html": 1,
    "app/templates/web/partials/system/users_list.html": 3,
    "app/templates/web/partials/timelapses/job_list.html": 2,
    "app/templates/web/partials/timelapses/job_progress.html": 1,
    "app/templates/web/partials/timelapses/lightbox.html": 3,
    "app/templates/web/partials/timelapses/preview.html": 2,
    "app/templates/web/partials/timelapses/scheduler_panel.html": 2,
}

# ── recording (do not edit below) ──────────────────────────────────────────────────────────────
_RS_HIT: set[int] = (
    set()
)  # ids of route objects that were exercised (see _rs_patch_route_class)
_RS_OUTCOMES = {"passed": 0, "failed": 0, "skipped": 0}
# route id -> the 5xx statuses the suite saw from it. --playbook route-smoke line 84
# claims route-smoke "catches ordinary logic bugs that 500 on first request", but nothing recorded
# status, so that sentence was only true when a test author happened to assert on it. Four prod
# 500s shipped while this asserter reported PASS. Recording status is NOT a response-SHAPE
# assertion — a bare-HTML fragment still passes; only a 5xx fails.
_RS_SERVER_ERRORS: dict[int, set[int]] = {}
# route id -> the (status, location-path) pairs the suite saw, and the set of routes that produced at
# least one NON-redirect response. Together these answer "did the handler ever actually run?", which
# `_RS_HIT` cannot: a 307 from auth middleware records a hit for a handler that never executed
# (the logged-out suite above). A 4xx counts as rendered — an explicit refusal is the route answering, where a
# silent bounce to a login page is not.
_RS_REDIRECTS: dict[int, set[tuple[int, str]]] = {}
_RS_RENDERED: set[int] = set()
# Under `pytest -n` (xdist) every worker is its own process with its own recorder, and the CONTROLLER,
# where pytest_sessionfinish certifies, runs no test at all: it saw 0 requests and refused a green run
# outright. Route ids differ per process, so each worker translates its ids to (host, method,
# path) before handing them back, and the controller maps them onto its own ids.
_RS_WORKER_PAYLOADS: list[dict[str, list[object]]] = []


# The functions that pytest or Starlette call with their own objects are defined inside a factory
# that imports those libraries' types (this block may only import inside a function, see the NOTE
# above), so each carries its real signature with no suppression. The module-level names are what
# the factory returns.
def _rs_recorder() -> object:
    # CRITICAL: FastAPI's APIRoute OVERRIDES both handle() and matches() (subclass wins), and FastAPI
    # dispatches by calling `original_route.handle(...)` on the APIRoute directly — so patching only
    # the Starlette parent Route recorded ZERO hits (v1 patched handle, v2 added matches; both missed).
    # Patch APIRoute FIRST, then the Starlette Route (WebSocketRoute etc. still go through Route). The
    # `Match.FULL` enum is shared. (Root-caused, and the fix confirmed live in an adopting repo.)
    import json

    import starlette.routing as _r
    from starlette.types import Message as _Message
    from starlette.types import Receive as _Receive
    from starlette.types import Scope as _Scope
    from starlette.types import Send as _Send

    def _rs_patch_route_class(cls: type[_r.BaseRoute], match_full: _r.Match) -> None:
        # Record the route OBJECT'S IDENTITY, not (method, path). The recorder only ever sees `self`, which
        # knows its UNPREFIXED path, while the mount prefix lives on the parent wrapper — so a string key
        # could never agree between recording and enumeration (they'd both have to reconstruct the full
        # path, and the recorder can't). Keying on `id(route)` makes the two sides agree BY CONSTRUCTION:
        # enumeration walks the same objects and records their ids. (Proven end-to-end on a real repo.)
        # Record on BOTH matches() (fires on a FULL match even if a dep later 403s — import-time deprecations
        # still caught) and handle() (body dispatch). Idempotent per class (`_RS_PATCHED` holds the
        # functions this block installed); `_RS_HIT` is a set so a super() double-record is harmless.
        if cls.handle in _RS_PATCHED:
            return
        _orig_matches = cls.matches

        def matches(self: _r.BaseRoute, scope: _Scope) -> tuple[_r.Match, _Scope]:
            result = _orig_matches(self, scope)
            try:
                if result[0] == match_full:
                    _RS_HIT.add(id(self))
            except Exception:
                pass
            return result

        _orig_handle = cls.handle

        async def handle(
            self: _r.BaseRoute, scope: _Scope, receive: _Receive, send: _Send
        ) -> None:
            _RS_HIT.add(id(self))

            async def _send(message: _Message) -> None:
                # `http.response.start` carries the status. Wrapped rather than inspected after the fact
                # so it works for any client and for streaming responses alike.
                try:
                    if message.get("type") == "http.response.start":
                        status = int(message.get("status", 0))
                        if status >= 500:
                            _RS_SERVER_ERRORS.setdefault(id(self), set()).add(status)
                        headers: dict[bytes, str] = {}
                        for rs_k, rs_v in message.get("headers") or ():
                            # The first of a repeated header, as a client reads `Location`.
                            headers.setdefault(
                                rs_k.lower(), rs_v.decode("latin-1", "replace")
                            )
                        # An htmx request is bounced with 200 + `HX-Redirect` (or `HX-Location`), because
                        # htmx would follow a 3xx inside its XHR and swap the target page into the
                        # fragment. The handler did not render either way, so both are redirects.
                        hx = headers.get(b"hx-redirect") or headers.get(b"hx-location")
                        if 300 <= status < 400 or (hx and status < 400):
                            loc = hx or headers.get(b"location", "")
                            if loc.lstrip().startswith("{"):
                                # HX-Location's JSON form: {"path": "/login", "target": ...}
                                try:
                                    parsed = json.loads(loc)
                                except ValueError:
                                    parsed = None
                                if isinstance(parsed, dict):
                                    loc = str(parsed.get("path", ""))
                            # Query string dropped: `?next=/admin/users` differs per route and would
                            # hide that a dozen routes all bounce to the SAME page.
                            _RS_REDIRECTS.setdefault(id(self), set()).add(
                                (status, loc.split("?")[0])
                            )
                        else:
                            _RS_RENDERED.add(id(self))
                except Exception:
                    pass
                await send(message)

            await _orig_handle(self, scope, receive, _send)

        _RS_PATCHED.update((matches, handle))
        for rs_name, rs_fn in (("matches", matches), ("handle", handle)):
            setattr(cls, rs_name, rs_fn)

    _rs_patch_route_class(_r.Route, _r.Match.FULL)
    try:
        import fastapi.routing as _fr

        _rs_patch_route_class(_fr.APIRoute, _r.Match.FULL)
    except (
        Exception
    ):  # no FastAPI (shouldn't happen for a fastapi-web repo) — Route patch stands
        pass
    return _rs_patch_route_class


# The functions this block installed on Starlette's route classes: a class whose `handle` is one of
# them is already patched.
_RS_PATCHED: set[object] = set()
_rs_patch_route_class = _rs_recorder()


def _rs_registered_route_entries() -> list[tuple[str, str, str, int]]:
    # (HOST, method, FULL prefixed path, id(route)). The id is what matching keys on (agrees with the
    # recorder by construction). The HOST is carried down so shadow-detection keys on (host, method,
    # path): a Host()-composed app reaches the SAME route object once per hostname, and different
    # sub-apps legitimately share `/`, `/docs`, … — neither is a shadow, because Starlette matches
    # exactly ONE host per request (the v8 false positive). The prefix is NOT on the route —
    # it's on the wrapper: `_IncludedRouter.include_context.prefix` (empty on `.original_router.prefix`)
    # and `Mount.path`.
    mod, _, attr = APP_IMPORT.partition(":")
    import importlib
    from collections.abc import Iterable as _Iterable

    app = getattr(importlib.import_module(mod), attr or "app")
    entries: list[tuple[str, str, str, int]] = []
    _RS_UNDESCENDED.clear()

    # The walk reads each route by what it carries, not by its class: Starlette's wrappers differ
    # across versions, so a route is any object here.
    def _walk(routes: _Iterable[object], prefix: str = "", host: str = "") -> None:
        for rs_route in routes:
            # Starlette >=1.x wraps include_router() results instead of flattening — the real routes hang
            # off `.original_router.routes`, and the include prefix lives on the wrapper's include_context.
            inner = getattr(rs_route, "original_router", None)
            if inner is not None:
                ictx = getattr(rs_route, "include_context", None)
                _walk(inner.routes, prefix + (getattr(ictx, "prefix", "") or ""), host)
                continue
            sub = getattr(rs_route, "routes", None)
            kind = type(rs_route).__name__
            if kind == "Mount":  # a Mount (sub-app) carries its prefix on `.path`
                mpath = prefix + (getattr(rs_route, "path", "") or "")
                # Record the mount's OWN path with a sentinel method. A Mount has no `.methods` and a
                # bare ASGI sub-app (`app.mount("/metrics", make_asgi_app())`) has no `.routes`
                # either, so it used to vanish from the walk entirely — invisible to BOTH halves:
                # never reportable as uncovered, and, once v13 added the inverse check, never
                # exemptable either, because the exemption read as stale. The one surface this
                # asserter cannot check was also the one it refused to let you document, and the
                # message said "describing a route that does not exist" about a route that was
                # serving 200s.
                #
                # The sentinel keeps it out of the COVERAGE requirement — a third-party ASGI app's
                # internals are not this asserter's business — while making it visible to the stale
                # check.
                entries.append((host, "MOUNT", mpath, id(rs_route)))
                if sub:
                    _walk(sub, mpath, host)
                continue
            if (
                sub is not None and kind == "Host"
            ):  # discriminates on HOSTNAME → no path prefix, new host
                _walk(
                    sub,
                    prefix,
                    getattr(rs_route, "host", "")
                    or getattr(rs_route, "path", "")
                    or host,
                )
                continue
            path = prefix + getattr(rs_route, "path", "")
            methods = getattr(rs_route, "methods", None)
            if methods:  # APIRoute / Route
                for rs_m in set(methods) - {"HEAD", "OPTIONS"}:
                    entries.append((host, rs_m, path, id(rs_route)))
            elif type(rs_route).__name__ == "WebSocketRoute":
                entries.append(
                    (
                        host,
                        "WS",
                        prefix
                        + str(
                            getattr(rs_route, "path_format", None)
                            or getattr(rs_route, "path", "")
                            or ""
                        ),
                        id(rs_route),
                    )
                )
            elif _rs_holds_routes(rs_route):
                # A node that is no route the walk reads, yet carries routes of its own (or holds an
                # object that does): a container this walk does not descend, so every route under it
                # is invisible to coverage. That is the mis-walk, whatever the route count.
                _RS_UNDESCENDED.append(f"{kind} at {path or '/'!r}")

    _walk(app.routes)
    return entries


# The route-table nodes the last walk met and could not descend (see `_rs_holds_routes`). A walk that
# leaves any behind is mis-walking the table (a Starlette wrapper it does not know), so the run
# certifies nothing. A small app whose every node is read is judged on its routes like any other.
_RS_UNDESCENDED: list[str] = []


def _rs_routes_of(obj: object) -> list[object]:
    try:
        routes = getattr(obj, "routes", None)
    except Exception:  # a property that raises holds nothing this walk can read
        return []
    return list(routes) if isinstance(routes, (list, tuple)) else []


def _rs_holds_routes(node: object) -> bool:
    # True when the node carries a non-empty `.routes`, or holds (as any attribute) an object that
    # does: the shape of every router wrapper, whatever its class or attribute is called.
    if _rs_routes_of(node):
        return True
    try:
        held = list(vars(node).values())
    except TypeError:  # no __dict__ (slots): only its `.routes`, read above
        return False
    return any(_rs_routes_of(v) for v in held if v is not node)


def _rs_by_rid(
    entries: list[tuple[str, str, str, int]],
) -> dict[int, list[tuple[str, str, str]]]:
    out: dict[int, list[tuple[str, str, str]]] = {}
    for rs_h, rs_m, rs_p, rs_rid in entries:
        out.setdefault(rs_rid, []).append((rs_h, rs_m, rs_p))
    return out


def _rs_worker_payload(
    entries: list[tuple[str, str, str, int]],
) -> dict[str, list[object]]:
    """This worker's recordings, keyed by (host, method, path) so another process can read them."""
    by_rid = _rs_by_rid(entries)

    def keyed(rids: set[int]) -> list[tuple[str, str, str]]:
        return sorted({k for r in rids for k in by_rid.get(r, ())})

    return {
        "hit": [list(k) for k in keyed(_RS_HIT)],
        "rendered": [list(k) for k in keyed(_RS_RENDERED)],
        "server_errors": [
            [list(k), sorted(v)]
            for r, v in _RS_SERVER_ERRORS.items()
            for k in by_rid.get(r, ())
        ],
        "redirects": [
            [list(k), [list(x) for x in sorted(v)]]
            for r, v in _RS_REDIRECTS.items()
            for k in by_rid.get(r, ())
        ],
    }


def _rs_route_key(o: object) -> tuple[str, ...] | None:
    return tuple(str(x) for x in o) if isinstance(o, list) else None


def _rs_merge_worker_payloads(entries: list[tuple[str, str, str, int]]) -> None:
    rid_by_key: dict[tuple[str, ...], int] = {
        (h, m, p): rid for h, m, p, rid in entries
    }

    def rid_of(o: object) -> int | None:
        key = _rs_route_key(o)
        return rid_by_key.get(key) if key is not None else None

    for rs_payload in _RS_WORKER_PAYLOADS:
        for rs_k in rs_payload.get("hit", []):
            if (rid := rid_of(rs_k)) is not None:
                _RS_HIT.add(rid)
        for rs_k in rs_payload.get("rendered", []):
            if (rid := rid_of(rs_k)) is not None:
                _RS_RENDERED.add(rid)
        for rs_item in rs_payload.get("server_errors", []):
            if (
                isinstance(rs_item, list)
                and len(rs_item) == 2
                and isinstance(rs_item[1], list)
                and (rid := rid_of(rs_item[0])) is not None
            ):
                _RS_SERVER_ERRORS.setdefault(rid, set()).update(
                    int(str(st)) for st in rs_item[1]
                )
        for rs_item in rs_payload.get("redirects", []):
            if (
                isinstance(rs_item, list)
                and len(rs_item) == 2
                and isinstance(rs_item[1], list)
                and (rid := rid_of(rs_item[0])) is not None
            ):
                _RS_REDIRECTS.setdefault(rid, set()).update(
                    (int(str(x[0])), str(x[1]))
                    for x in rs_item[1]
                    if isinstance(x, list) and len(x) == 2
                )


# ── which template bodies the suite rendered (v25) ─────────────────────────────────────────────
# A route that answers 200 has certified nothing about the part of its page no test reached: a card
# behind `{% if competitors %}` that reads a key the view never provides is a 500 under StrictUndefined
# for the first customer who has one, and every request the suite made took the other branch. So each
# body of an `{% if %}`, an `{% elif %}`, a `{% for %}` and the `{% else %}` of either in the app's page templates
# has to be rendered at least once, by a request or by a test that renders the template.
#
# How it is measured. Jinja compiles a template to Python and starts every such body with a line of its
# own. This block asks the interpreter (`sys.monitoring`, a tool id of its own) which of those lines ran,
# each once, so coverage.py keeps its own tool and its own figure. The template is then compiled again, the
# same way, to read which line starts which body. Not judged: an inline `{{ a if b else c }}`, a body
# Python removes as unreachable (`{% if false %}`), a file that only defines macros, and another
# medium's templates (email, an LLM prompt).
#
# (template, which kind, its place among the template's bodies) -> (rendered, its line, that line's text)
_RS_BODIES: dict[tuple[str, str, int], tuple[bool, int, str]] = {}
_RS_OTHER_MEDIA = frozenset(
    {"email", "emails", "mail", "llm", "prompts", "markdown", "md", "mjml", "pdf"}
)
_RS_PAGE_SUFFIXES = frozenset(
    {".html", ".htm", ".jinja", ".jinja2", ".j2", ".xml", ".txt", ".svg", ".css"}
)
# Why the bodies could not be read. Any entry means this run cannot vouch for them, so it never passes.
_RS_BODY_GAPS: list[str] = []


def _rs_body_recorder() -> object:
    import gc
    import io
    import os
    import sys
    import tempfile
    from collections.abc import Iterator as _Iterator
    from collections.abc import MutableMapping as _MutableMapping
    from types import CodeType

    def _nothing(judge: bool) -> bool:
        return False

    try:
        import jinja2
        from jinja2 import nodes
        from jinja2.compiler import CodeGenerator as _CodeGenerator
        from jinja2.compiler import Frame as _Frame
    except ImportError:  # an app with no templates has no body to render
        return _nothing

    # One recorder a process, whichever conftest pasted this block first: a second copy of it reads the
    # first one's record. `ran`: id(code) -> its lines that ran. `watched`: held, so no id is reused.
    record = vars(jinja2.Template).get("_luxarch_rendered")
    ran: dict[int, set[int]] = {} if record is None else record[0]
    watched: list[jinja2.Template] = [] if record is None else record[1]

    def _codes(code: CodeType) -> _Iterator[CodeType]:
        yield code
        for rs_const in code.co_consts:
            if isinstance(rs_const, CodeType):
                yield from _codes(rs_const)

    def _codes_of(template: jinja2.Template) -> _Iterator[CodeType]:
        for rs_render in (template.root_render_func, *template.blocks.values()):
            yield from _codes(rs_render.__code__)

    def _install() -> str | None:
        """Start recording, or why that cannot be done."""
        monitoring = getattr(sys, "monitoring", None)
        if monitoring is None:
            return "this Python has no sys.monitoring (3.12 or later has it)"
        # Coverage.py holds id 1 and the test block's map the first free one it finds: take one nobody
        # holds.
        free = [i for i in (4, 3, 5, 2, 0) if monitoring.get_tool(i) is None]
        if not free:
            return "every sys.monitoring tool id is taken by another tool"
        tool = free[0]
        monitoring.use_tool_id(tool, "luxarch-route-smoke")
        line_event = monitoring.events.LINE

        def _on_line(code: CodeType, line: int) -> object:
            lines = ran.get(id(code))
            if lines is not None:
                lines.add(line)
            return monitoring.DISABLE

        monitoring.register_callback(tool, line_event, _on_line)

        def _watch(template: jinja2.Template) -> None:
            if template.name is None:  # `from_string`: no file to name
                return
            watched.append(template)
            for rs_code in _codes_of(template):
                ran.setdefault(id(rs_code), set())
                monitoring.set_local_events(tool, rs_code, line_event)

        # Every way a template is loaded ends here, the bytecode cache's included.
        load = vars(jinja2.Template)["from_code"].__func__

        def from_code(
            cls: type[jinja2.Template],
            environment: jinja2.Environment,
            code: CodeType,
            globals: _MutableMapping[str, object],
            uptodate: object = None,
        ) -> jinja2.Template:
            template: jinja2.Template = load(cls, environment, code, globals, uptodate)
            _watch(template)
            return template

        for rs_attribute, rs_value in (
            ("from_code", classmethod(from_code)),
            ("_luxarch_rendered", (ran, watched)),
        ):
            setattr(jinja2.Template, rs_attribute, rs_value)
        # What an app import above this block loaded already. `type()`, not `isinstance`: a library's
        # lazy object answers that with code of its own.
        for rs_held in gc.get_objects():
            if issubclass(type(rs_held), jinja2.Template):
                _watch(rs_held)
        return None

    if record is None and (gap := _install()) is not None:
        _RS_BODY_GAPS.append(gap)
        return _nothing

    began = os.getcwd()  # a test may change it

    def _checkout() -> str:
        """The directory the app's package is in: what its templates are named from."""
        top = sys.modules.get(APP_IMPORT.partition(":")[0].partition(".")[0])
        package = next(iter(getattr(top, "__path__", ())), None)
        found = package or getattr(top, "__file__", None)
        return os.path.dirname(os.path.join(began, str(found))) if found else began

    def _is_page(path: str, home: str) -> bool:
        """A web template of this checkout: under `templates/web/` where the app has one, else under
        `templates/` outside another medium's directory (`templates/email/`, `llm/templates/`)."""
        head, found, rest = path.partition(f"{os.sep}templates{os.sep}")
        if not found or not _inside(path, home):
            return False
        if os.path.isdir(os.path.join(head, "templates", "web")):
            return rest.startswith(f"web{os.sep}")
        media = {*os.path.relpath(head, home).split(os.sep), rest.split(os.sep)[0]}
        return not media & _RS_OTHER_MEDIA

    def _inside(path: str, directory: str) -> bool:
        return (
            path.startswith(directory.rstrip(os.sep) + os.sep)
            and "site-packages" not in path
        )

    def _read(
        environment: jinja2.Environment, source: str, name: str, path: str
    ) -> tuple[set[int], list[tuple[int, int, int, str, str]]]:
        """(every line of the compiled template, its bodies), each body as (its place among them, the
        compiled line that starts it, the template's line, its kind, that line's text)."""
        tree = environment._parse(source, name, path)
        if any(isinstance(n, nodes.Macro) for n in tree.body) and all(
            isinstance(n, (nodes.Macro, nodes.Import, nodes.FromImport, nodes.Assign))
            or (
                isinstance(n, nodes.Output)
                and all(
                    isinstance(t, nodes.TemplateData) and not t.data.strip()
                    for t in n.nodes
                )
            )
            for n in tree.body
        ):
            return set(), []
        starts: dict[int, int] = {}

        base = environment.code_generator_class

        def blockvisit(
            self: _CodeGenerator, body: list[nodes.Node], frame: _Frame
        ) -> None:
            starts[id(body)] = self.code_lineno + 1  # the `pass` Jinja writes first
            base.blockvisit(self, body, frame)

        noting: type[_CodeGenerator] = type(
            "_Noting", (base,), {"blockvisit": blockvisit}
        )
        python = io.StringIO()
        compiler = noting(environment, name, path, python, False, environment.optimized)
        compiler.visit(tree)
        module = compile(python.getvalue(), path, "exec")
        lines = {ln for c in _codes(module) for _, _, ln in c.co_lines() if ln}
        texts = source.splitlines()
        bodies: list[tuple[int, int, int, str, str]] = []
        place = 0
        elifs = {id(e) for n in tree.find_all(nodes.If) for e in n.elif_}
        for rs_node in tree.find_all((nodes.If, nodes.For)):
            if not isinstance(rs_node, (nodes.If, nodes.For)):
                continue
            kind = "for" if isinstance(rs_node, nodes.For) else "if"
            kind = "elif" if id(rs_node) in elifs else kind
            # An `else` carries no line of its own in the tree: it is named by its first line.
            other = rs_node.else_[0].lineno if rs_node.else_ else 0
            for rs_body, rs_at, rs_what in (
                (rs_node.body, rs_node.lineno, kind),
                (rs_node.else_, other, "else"),
            ):
                place += 1
                start = starts.get(id(rs_body), 0)
                if start in lines:
                    text = texts[rs_at - 1].strip()[:80]
                    bodies.append((place, start, rs_at, rs_what, text))
        return lines, bodies

    def _compiles_as(environment: jinja2.Environment, name: str) -> tuple[object, ...]:
        """What decides the Python a template compiles to: environments alike in it share one reading."""
        e = environment
        return (
            (e.block_start_string, e.block_end_string),
            (e.variable_start_string, e.variable_end_string),
            (e.comment_start_string, e.comment_end_string),
            (e.line_statement_prefix, e.line_comment_prefix, e.newline_sequence),
            (e.trim_blocks, e.lstrip_blocks, e.keep_trailing_newline),
            (e.optimized, e.is_async, e.code_generator_class, tuple(e.extensions)),
            e.autoescape(name) if callable(e.autoescape) else e.autoescape,
            (id(e.finalize), frozenset(e.filters), frozenset(e.tests)),
        )

    def _collect(judge: bool) -> bool:
        """Whether any template was loaded, and with `judge`, every body of every page template this
        process can load, with whether it ran here."""
        if not judge:
            return bool(watched)
        read: dict[
            tuple[object, ...], tuple[set[int], list[tuple[int, int, int, str, str]]]
        ] = {}
        readable: set[str] = set()
        unread: dict[str, str] = {}
        seen: set[tuple[int, str]] = set()
        home = _checkout()
        outside: set[str] = set()

        def _note(environment: jinja2.Environment, name: str, t: object) -> None:
            if environment.loader is None:
                return
            where = name
            try:
                source, path, _ = environment.loader.get_source(environment, name)
                if path is None:
                    return
                if isinstance(t, jinja2.Template) and t.filename != path:
                    return  # a test's stub, under the name of a page that is still to be read
                seen.add((id(environment), name))
                path = os.path.join(began, path)
                if not _is_page(path, home):
                    if t is not None and f"{os.sep}templates{os.sep}" in path:
                        outside.add(path)
                    return
                where = os.path.relpath(path, home)
                if t is None and where in readable:
                    return  # nothing loaded it here, and its bodies are known
                if (
                    t is None
                    and environment.line_statement_prefix is None
                    and environment.block_start_string not in source
                ):
                    readable.add(where)  # an icon, a plain partial: it has no body
                    return
                how = (where, *_compiles_as(environment, name))
                if how not in read:
                    read[how] = _read(environment, source, name, path)
            except jinja2.TemplateNotFound:  # a test's own, gone with its directory
                return
            except Exception as exc:
                unread[where] = type(exc).__name__
                return
            readable.add(where)
            lines, bodies = read[how]
            hit: set[int] = set()
            if isinstance(t, jinja2.Template) and bodies:
                own = list(_codes_of(t))
                if not {ln for c in own for _, _, ln in c.co_lines() if ln} <= lines:
                    _RS_BODY_GAPS.append(f"{where} changed while the suite ran")
                    return
                hit = {ln for c in own for ln in ran.get(id(c), ())}
            for rs_place, rs_start, rs_at, rs_what, rs_text in bodies:
                was = _RS_BODIES.get(
                    (where, rs_what, rs_place), (False, rs_at, rs_text)
                )
                _RS_BODIES[where, rs_what, rs_place] = (
                    was[0] or rs_start in hit,
                    *was[1:],
                )

        for rs_template in watched:
            _note(rs_template.environment, str(rs_template.name), rs_template)
        for rs_environment in gc.get_objects():
            if not issubclass(type(rs_environment), jinja2.Environment):
                continue
            if rs_environment.loader is None:
                continue
            try:
                names = rs_environment.list_templates()
            except TypeError:  # a loader that cannot list: only what it loaded is known
                continue
            for rs_name in names:
                suffix = os.path.splitext(rs_name)[1]
                if (
                    suffix in _RS_PAGE_SUFFIXES
                    and (id(rs_environment), rs_name) not in seen
                ):
                    _note(rs_environment, rs_name, None)
        # One environment may lack the filters another one's templates use: a template is unread only
        # when none of them could read it.
        for rs_where, rs_why in sorted(unread.items()):
            if rs_where not in readable:
                _RS_BODY_GAPS.append(f"{rs_where} could not be read ({rs_why})")
        temporary = tempfile.gettempdir()  # where a test writes templates of its own
        elsewhere = sorted(
            path
            for path in outside
            if not _inside(path, home)
            and not _inside(path, temporary)
            and "site-packages" not in path
        )
        if elsewhere and not readable:
            _RS_BODY_GAPS.append(
                f"every template the suite loaded is outside the checkout {home} ({elsewhere[0]})"
            )
        return bool(watched)

    return _collect


_rs_body_collector = _rs_body_recorder()


def _rs_collect_bodies(judge: bool = True) -> bool:
    return callable(_rs_body_collector) and bool(_rs_body_collector(judge))


def _rs_body_rows() -> list[object]:
    """This process's bodies, as rows another process can read."""
    return [[*key, *body] for key, body in sorted(_RS_BODIES.items())]


def _rs_merge_bodies() -> None:
    """The workers' bodies joined to this process's: rendered anywhere is rendered."""
    for rs_payload in _RS_WORKER_PAYLOADS:
        if "bodies" not in rs_payload:
            _RS_BODY_GAPS.append("a worker reported no template bodies")
        _RS_BODY_GAPS.extend(str(g) for g in rs_payload.get("body_gaps", []))
        for rs_row in rs_payload.get("bodies", []):
            if isinstance(rs_row, list) and len(rs_row) == 6:
                key = (str(rs_row[0]), str(rs_row[1]), int(str(rs_row[2])))
                seen = _RS_BODIES.get(key, (False, 0, ""))[0]
                _RS_BODIES[key] = (
                    seen or rs_row[3] is True,
                    int(str(rs_row[4])),
                    str(rs_row[5]),
                )


def _rs_body_verdict() -> str | None:
    """Why the suite's template bodies fail the run, or None when every one was rendered or is in
    UNRENDERED's count for its template."""
    if _RS_BODY_GAPS:
        return (
            "luxarch route-smoke: could not check which template bodies the suite rendered, so this run "
            "vouches for none of them:\n  "
            + "\n  ".join(sorted(set(_RS_BODY_GAPS)))
            + "\nSee luxarch --playbook route-smoke."
        )
    missed: dict[str, list[str]] = {}
    for (rs_path, rs_kind, _place), (rs_ran, rs_line, rs_text) in sorted(
        _RS_BODIES.items(), key=lambda body: (body[0][0], body[1][1], body[0][2])
    ):
        if not rs_ran:
            missed.setdefault(rs_path, []).append(
                f"{rs_path}:{rs_line}  {rs_kind}  {rs_text}"
            )
    over = {p: rows for p, rows in missed.items() if len(rows) > UNRENDERED.get(p, 0)}
    if over:
        return (
            f"luxarch route-smoke: {len(over)} template(s) have more bodies that no test rendered than "
            "UNRENDERED allows them. A value one of them reads that its view never provides is a 500 for "
            "the first user who reaches it. Seed the data that takes each branch, or render the template "
            "in that state:\n  "
            + "\n  ".join(row for rs_path in sorted(over) for row in over[rs_path])
            + "\nOnly for bodies the suite already missed when it took up this check, record where each "
            "template stands, and lower it from there" + _rs_record_line(missed)
        )
    stale = {p: n for p, n in UNRENDERED.items() if n != len(missed.get(p, ()))}
    if stale:
        return (
            f"luxarch route-smoke: {len(stale)} UNRENDERED count(s) are higher than what the suite now "
            "leaves unrendered, and the number only goes down:\n  "
            + "\n  ".join(
                f'"{rs_path}": {n} -> {len(missed.get(rs_path, ()))}'
                for rs_path, n in sorted(stale.items())
            )
            + "\nRecord the lower count"
            + _rs_record_line(missed)
        )
    return None


def _rs_record_line(missed: dict[str, list[str]]) -> str:
    """How to record this run's counts, and the counts themselves, as the line the command reads."""
    import json
    import os.path

    conftest = os.path.relpath(str(globals().get("__file__", "conftest.py")))
    counts = {path: len(rows) for path, rows in sorted(missed.items())}
    return (
        ": pipe this run's output to `luxarch --record-unrendered <this conftest>`, as `--playbook "
        "route-smoke` shows.\nluxarch-unrendered "
        + json.dumps({"conftest": conftest, "counts": counts})
        + "\nSee luxarch --playbook route-smoke."
    )


def _rs_pytest_hooks() -> tuple[object, object, object, object]:
    # The hooks need `pytest` for their types and the xdist decorator, and this block may only import
    # inside a function (see the NOTE above), so they are built here and bound below.
    # v19: bound below rather than registered from a `pytest_configure`. v18 defined
    # `pytest_configure`, and this block is pasted into the repo's own conftest, where Python keeps
    # only the LAST def of a name: it silently replaced the repo's hook (one repo lost three
    # dynamically registered markers, 12 files failed collection under --strict-markers).
    # This block defines no hook name a repo's conftest would also define.
    import sys

    import pytest

    def pytest_runtest_logreport(report: pytest.TestReport) -> None:
        # Count outcomes so the 0-hits net can tell "the request suite SKIPPED (e.g. a DB-less run)" from
        # "tests ran but the recorder saw nothing (real misconfig)". A real skip is decided
        # at SETUP. CRITICAL: an xfail RAN — pytest reports it at the CALL phase with outcome=="skipped" and
        # `wasxfail` set, so it must NOT be counted as a skip, or a single xfail (the fleet's own
        # known-broken idiom) would disarm net #2 and route-smoke would certify nothing.
        if report.when == "setup" and report.outcome == "skipped":
            _RS_OUTCOMES["skipped"] += 1
        elif report.when == "call":
            outcome: str = report.outcome
            if outcome == "skipped" and getattr(report, "wasxfail", False):
                outcome = "xfailed"  # an xfail executed; it is not a skip
            _RS_OUTCOMES[outcome] = _RS_OUTCOMES.get(outcome, 0) + 1

    # The controller collects each worker's payload as the worker goes down. `pytest_testnodedown` is
    # xdist's own hook, so it is marked `optionalhook=True` (inert without xdist).
    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(node: object, error: object) -> None:
        payload = getattr(node, "workeroutput", {}).get("luxarch_route_smoke")
        if payload:
            _RS_WORKER_PAYLOADS.append(payload)
        else:
            _RS_BODY_GAPS.append("a worker ended without reporting what it rendered")

    def _say(session: pytest.Session, text: str) -> None:
        # Through pytest's terminal reporter, as pytest prints its own summary; on stderr when the
        # reporter is switched off (`-p no:terminal`). Never print(): the adopter's lint refuses it.
        manager = getattr(getattr(session, "config", None), "pluginmanager", None)
        reporter = (
            manager.get_plugin("terminalreporter") if manager is not None else None
        )
        if reporter is not None:
            reporter.write_line(text)
        else:
            sys.stderr.write(text + "\n")

    def _rs_session_is_narrowed(session: pytest.Session) -> bool:
        """True when this run deliberately selected a SUBSET of the suite.

        Net #2 exists to catch a blind RECORDER on a run where request tests ran and
        recorded nothing. A focused run (`pytest tests/unit/x.py`, `-k`, a node id) selects no request
        tests at all, so zero hits is the correct outcome — not evidence of misconfiguration. The only
        stand-down signal was the skip count, and a narrowed selection has 0 skips, so every focused
        unit-test run "failed". That is the everyday TDD loop, and a red exit there trains people to
        ignore the exit code, which blunts the loud-fail nets that actually matter.

        Certification requires the WHOLE configured suite; anything narrower says so and stands down."""
        # If narrowing cannot be determined, answer NOT narrowed so every loud-fail net still fires. The
        # opposite default would let an unrecognised session shape stand the asserter down silently —
        # a hollow green, which is the failure this whole file exists to prevent.
        opt = getattr(getattr(session, "config", None), "option", None)
        if opt is None:
            return False
        if getattr(opt, "keyword", "") or getattr(opt, "markexpr", ""):
            return True  # -k / -m
        if getattr(session, "deselected", 0):
            return True
        try:
            testpaths = list(session.config.getini("testpaths") or [])
        except Exception:
            testpaths = []
        try:
            args = [
                rs_a for rs_a in (session.config.args or []) if not rs_a.startswith("-")
            ]
        except Exception:
            return False
        if not args:
            return False  # bare `pytest` with testpaths from config — the full suite
        # Explicit args that are not exactly the configured testpaths = a deliberate subset. A node id
        # (`file::test`) is always narrower than a path.
        if any("::" in rs_a for rs_a in args):
            return True
        import os.path

        # The string comparison below once reported EVERY run as narrowed under the fleet's own
        # canonical config, so route-smoke certified nothing on any repo using it — while
        # fw.route_smoke_wired stayed green and the stand-down message read like normal operation ("run
        # the full suite to certify", when the full suite is what ran). The reporter's probe on a real
        # `make test`:
        #
        #     rootdir /   inifile /pytest.ini   testpaths ['tests']   args ['/w']   deselected 0
        #
        # `luxlint --emit-config pytest` ships `testpaths = tests`, and the fleet pattern mounts that
        # file read-only and runs `pytest -c /pytest.ini` with the repo at the work dir. rootdir becomes
        # `/`, so `testpaths` cannot resolve against it and pytest falls back to collecting from the cwd,
        # setting args to the work dir. Collection is complete; only the comparison breaks. Two guards
        # disagreeing about the same prescribed setup, with the asserter the one that lost.
        #
        # So: pytest's own fallback is not a deliberate subset.
        root = os.path.normpath(str(getattr(session.config, "rootpath", "") or ""))
        here = os.path.normpath(os.getcwd())
        if len(args) == 1 and os.path.normpath(args[0]).rstrip("/") in {root, here}:
            return False
        # v16 also had an "ini file outside the rootdir -> not narrowed" leg here. It is GONE, because it
        # was redundant AND harmful. Redundant: the rootdir/cwd check above already handles
        # every case the narrowed-run report raised — verified against the reporter's probe. Harmful: it returned
        # not-narrowed OUTRIGHT, discarding the args, so `pytest -c /cfg/pytest.ini --rootdir=/app
        # tests/test_tool_gate.py` read as the full suite, recorded zero route hits and the zero-hits net
        # REFUSED. That is the focused-run failure — the everyday focused run goes red — coming back
        # through a new leg. The comment beside it said it should only skip the testpaths COMPARISON; the
        # code switched off the whole determination. Correct intent, broader implementation.
        #
        # Deleted rather than reordered: with the rootdir/cwd check present it has no remaining job, and a
        # leg that does nothing is one someone later has to work out the purpose of.
        #
        # Args are compared BOTH as written and relative to the cwd/rootdir, so `pytest /app/tests` with
        # `testpaths = tests` is recognised as the full suite rather than standing the asserter down —
        # a stand-down is a hollow green, and the absolute spelling of a configured testpath is not a
        # deliberate subset.
        want = {os.path.normpath(t).rstrip("/") for t in testpaths}
        got: set[str] = set()
        for rs_a in args:
            n = os.path.normpath(rs_a).rstrip("/")
            got.add(n)
            for rs_base in (here, root):
                if rs_base and n.startswith(rs_base.rstrip("/") + os.sep):
                    got.add(n[len(rs_base.rstrip("/")) + 1 :])
        if not want:
            # No testpaths to compare against: an explicit FILE is the only thing that still reads as a
            # deliberate subset. A directory arg with no configured testpaths could be the whole suite.
            return any(rs_a.endswith(".py") for rs_a in args)
        # COVERAGE, not intersection. `pytest tests` under `testpaths = ["tests", "integration"]` runs half
        # the suite, and an intersection test would call that the full one — a stand-down, which is a
        # hollow green. Every configured testpath must be named for this to be the whole suite.
        return not want <= got

    def pytest_sessionfinish(
        session: pytest.Session, exitstatus: int | pytest.ExitCode
    ) -> None:
        # Only CERTIFY on a green run — a red suite's route list is untrustworthy (a failed test may have
        # aborted before its route ran). But say so OUT LOUD: a silent skip lets coverage lapse invisibly
        # while the suite is red. Non-enforcing by design; just visible.
        if exitstatus not in (0, None):
            _say(
                session,
                "\nluxarch route-smoke: INERT — suite exitstatus="
                f"{exitstatus}, route certification SKIPPED. NO route is certified until the failing "
                "test(s) are fixed. See luxarch --playbook route-smoke.",
            )
            return
        workeroutput = getattr(getattr(session, "config", None), "workeroutput", None)
        try:
            entries = _rs_registered_route_entries()
        except (
            Exception
        ) as exc:  # app import misconfigured — make it loud, not silently green
            refusal = (
                f"luxarch route-smoke: could not import the app via APP_IMPORT={APP_IMPORT!r} "
                f"({exc}). Set it to your app factory/instance. See luxarch --playbook route-smoke."
            )
            if isinstance(workeroutput, dict):
                # An xdist WORKER hands the refusal to the controller as its `shouldfail`, which the
                # controller stops on: a worker whose session-finish hook raises reports nothing.
                workeroutput["shouldfail"] = refusal
                _say(session, refusal)
                return
            raise SystemExit(refusal) from exc
        if workeroutput is not None:
            # An xdist WORKER: hand the recordings to the controller and certify nothing here. Each worker
            # saw only its share of the suite, so a per-worker verdict would be wrong in both directions.
            narrowed = _rs_session_is_narrowed(session)
            _rs_collect_bodies(not narrowed)
            if narrowed:  # said to a controller that reads the run as the whole suite
                _RS_BODY_GAPS.append("a worker read this run as a subset of the suite")
            workeroutput["luxarch_route_smoke"] = {
                **_rs_worker_payload(entries),
                "bodies": _rs_body_rows(),
                "body_gaps": list(_RS_BODY_GAPS),
            }
            return
        _rs_merge_worker_payloads(entries)
        # Loud-fail net #3: a duplicate (HOST, method, path) — from DISTINCT route objects — means the app
        # registered the same method+path twice under one host, so one handler shadows the other (the
        # shadowed one is dead/unreachable). Keyed on HOST because a Host()-composed app reaches the same
        # route under N hostnames and different sub-apps share `/`, `/docs`, … — those are not shadows
        # (Starlette matches exactly one host per request), so keying on (method, path) alone false-flagged
        # thousands (v8). A collision is real only when two DIFFERENT route ids share it.
        seen: dict[tuple[str, str, str], int] = {}
        shadowed: set[tuple[str, str, str]] = set()
        for rs_h, rs_m, rs_p, rs_rid in entries:
            k = (rs_h, rs_m, rs_p)
            if k in seen and seen[k] != rs_rid:
                shadowed.add(k)
            else:
                seen.setdefault(k, rs_rid)
        if shadowed:
            dupes = sorted(
                f"{rs_m} {rs_p}" + (f" @{rs_h}" if rs_h else "")
                for (rs_h, rs_m, rs_p) in shadowed
            )
            raise SystemExit(
                f"luxarch route-smoke: {len(shadowed)} (host, method, path) registered by more than one "
                f"handler — one SHADOWS the other (the shadowed one is dead/unreachable). Remove the dead "
                f"handler. Duplicates: {dupes}. See --playbook route-smoke."
            )
        # Loud-fail net #1: ZERO routes, or a route-table node the walk could not descend → the
        # enumerator is mis-walking, so a verdict on what it did read would be a hollow green.
        if not entries:
            raise SystemExit(
                "luxarch route-smoke: enumerated 0 routes — the walk found NOTHING, so this run certifies "
                "nothing (a hollow green). Either APP_IMPORT is wrong, or the app composes its routes in a "
                "container the walker doesn't descend (a Host()/Mount sub-app, an unusual router wrapper). "
                "Refusing to certify. Re-emit the asserter (luxarch --emit route-smoke) and check APP_IMPORT. "
                "See --playbook route-smoke."
            )
        if _RS_UNDESCENDED:
            raise SystemExit(
                f"luxarch route-smoke: the route table holds {len(_RS_UNDESCENDED)} node(s) that carry routes "
                f"this walk does not descend ({sorted(_RS_UNDESCENDED)}), so the routes under them are "
                "invisible to coverage: the asserter is mis-walking the route table (Starlette version?). "
                "Refusing to certify — a verdict on the rest would be a hollow green. Update the asserter "
                "(luxarch --emit route-smoke). See --playbook route-smoke."
            )
        # Loud-fail net #2: routes exist but NOTHING was recorded. Two cases, cleanly separable by the skip
        # count: if the request suite SKIPPED (a DB-less `make test` → 0 hits / many skipped),
        # route-smoke simply wasn't exercised this run — that's NOT a misconfiguration; stand down (the
        # DB-full run enforces coverage). Only when tests actually RAN and still recorded nothing is the
        # recorder blind (wrong app / bypassing TestClient) — THAT is the misconfig to fail on.
        if entries and not _RS_HIT:
            if _rs_session_is_narrowed(session):
                _say(
                    session,
                    "luxarch route-smoke: not evaluated — this run selected a SUBSET of the suite, which "
                    "need not contain any route test. Certification requires the full suite.",
                )
                return
            if _RS_OUTCOMES["skipped"]:
                _say(
                    session,
                    f"luxarch route-smoke: not evaluated — 0 requests observed but {_RS_OUTCOMES['skipped']} "
                    "test(s) skipped, so the request suite didn't run this pass (DB-less?). The DB-full run "
                    "enforces coverage.",
                )
                return
            raise SystemExit(
                "luxarch route-smoke: 0 requests were observed across the whole suite while "
                f"{len(entries)} routes are registered and nothing skipped. TWO causes look identical from "
                "zero hits: (a) the recorder isn't observing — wrong APP_IMPORT, or a TestClient that "
                "bypasses the app (e.g. Starlette 1.x needs httpx2 installed, or the test network has no DNS "
                "for db/redis so every request dies before routing); or (b) the suite has NO route tests "
                "yet. Make ONE real request — a single public-page GET — to disambiguate: if it records, "
                "it's (b), you have real coverage gaps to fill (KEEP that probe, it's load-bearing — remove "
                "the last route test and this refusal returns). If it still doesn't record, it's (a), fix "
                "the wiring. Under `pytest -n` the workers' recordings are merged here (asserter v18+); an "
                "OLDER asserter under xdist shows exactly this message on a healthy suite, so re-emit it "
                "(luxarch --emit route-smoke) before hunting (a). Refusing to certify on zero requests "
                "either way. See --playbook route-smoke."
            )
        # Loud-fail net #4: a route the suite REQUESTED returned 5xx. `--playbook
        # route-smoke` line 84 claims route-smoke "catches ordinary logic bugs that 500 on first request",
        # but nothing looked at status, so the claim held only where a test author happened to assert on
        # it. A test that requests POST /vendors and gets a 500 satisfied the old asserter completely;
        # four such 500s shipped to production while this file reported PASS.
        #
        # This is NOT the response-SHAPE assertion the playbook warns against — a fragment endpoint
        # returning bare HTML still passes. Only a 5xx fails, and EXPECT_5XX exempts a route a test drives
        # to an error on purpose.
        if _RS_SERVER_ERRORS:
            by_rid = {rs_rid: (rs_m, p_) for (_h, rs_m, p_, rs_rid) in entries}
            bad = sorted(
                f"{by_rid[rs_rid][0]:4} {by_rid[rs_rid][1]}  -> {sorted(codes)}"
                for rs_rid, codes in _RS_SERVER_ERRORS.items()
                if rs_rid in by_rid and by_rid[rs_rid][1] not in EXPECT_5XX
            )
            if bad:
                session.exitstatus = 1
                raise SystemExit(
                    f"luxarch route-smoke: {len(bad)} route(s) returned 5xx to the suite. The request was "
                    "recorded, so route coverage looks satisfied — but the route is BROKEN. Fix it, or if "
                    "a test drives it to an error deliberately, add the path to EXPECT_5XX with a reason:"
                    "\n  " + "\n  ".join(bad) + "\nSee luxarch --playbook route-smoke."
                )
        # Loud-fail net #5: every response a GET route gave the suite was a REDIRECT.
        # `_RS_HIT` records that the route MATCHED, which an auth bounce satisfies — the middleware ran and
        # the handler did not. A reporting repo logged its session-scoped client out in one test file, and
        # because the smoke file sorts alphabetically after it, all 46 authenticated routes were requested
        # logged out: 46 x 307-to-login, every assertion satisfied, a real 500 sailing through 417 tests.
        #
        # Scoped to GET by STRUCTURE: a POST/PUT/DELETE that always redirects is post-redirect-get and
        # correct, so excluding it needs no allowlist entry and cannot rot.
        methods_by_rid: dict[int, set[str]] = {}
        for _h, rs_m, _p, rs_rid in entries:
            methods_by_rid.setdefault(rs_rid, set()).add(rs_m)
        bounced = {
            rs_rid: (p_, sorted(_RS_REDIRECTS[rs_rid]))
            for (_h, _m, p_, rs_rid) in entries
            if rs_rid in _RS_REDIRECTS
            and rs_rid not in _RS_RENDERED
            and "GET" in methods_by_rid.get(rs_rid, set())
            and p_ not in EXPECT_3XX
            and p_ not in EXEMPT
        }
        if bounced and _rs_session_is_narrowed(session):
            # A whole-suite verdict: a subset may request a route only signed out while the full suite
            # also requests it signed in.
            _say(
                session,
                f"luxarch route-smoke: not evaluated — {len(bounced)} GET route(s) saw only redirects, "
                "but this run selected a SUBSET of the suite. Run the full suite to certify.",
            )
        elif bounced:
            # Group by target. One route redirecting is business logic; a dozen routes redirecting to the
            # SAME page is a gate, and naming that page turns a list of failures into one diagnosis.
            targets: dict[str, int] = {}
            for _p, rs_obs in bounced.values():
                for _st, rs_loc in rs_obs:
                    targets[rs_loc] = targets.get(rs_loc, 0) + 1
            lines = sorted(
                f"GET  {p_}  -> "
                + ", ".join(
                    f"{st} -> {rs_loc or '(no Location)'}" for st, rs_loc in rs_obs
                )
                for p_, rs_obs in bounced.values()
            )
            shared = max(targets.items(), key=lambda kv: kv[1]) if targets else ("", 0)
            hint = ""
            if shared[1] >= 3:
                hint = (
                    f"\n{shared[1]} of them redirect to the SAME target ({shared[0]}). That is the shape "
                    "of an AUTHENTICATION bounce, not of business logic — the usual cause is a shared, "
                    "session-scoped client that some earlier test logged out and never signed back in. "
                    "Check whether a logout test leaves the fixture authenticated for the files that sort "
                    "after it."
                )
            session.exitstatus = 1
            raise SystemExit(
                f"luxarch route-smoke: {len(bounced)} GET route(s) NEVER returned a non-redirect to the "
                "suite. The request was recorded, so coverage looks satisfied — but a 3xx means the "
                "HANDLER did not run, so nothing in it was exercised and a deprecation or a broken "
                "template inside it ships latent. Request them in a state that renders, or list a route "
                "that redirects BY DESIGN in EXPECT_3XX with a reason:\n  "
                + "\n  ".join(lines)
                + hint
                + "\nSee luxarch --playbook route-smoke."
            )
        # Covered iff THAT route object was exercised (id match) — the two sides agree by construction. One
        # route object reached under N hostnames is ONE route to cover, so collapse on route identity (rid)
        # — else a Host()-composed app reports the same uncovered route once per host (the v8 false positive).
        # The INVERSE check, and it is the more dangerous direction. Subtracting EXEMPT from the
        # registered routes trusted the list without ever asking whether the exempted route EXISTS. A
        # repo carried `/metrics` in EXEMPT from onboarding, commented "prometheus scrape — no behaviour
        # to assert", and the route was never registered: `get_metrics()` had no caller and the registry
        # could never be scraped. That survived onboarding, a full guard burn-down, and
        # `fw.route_smoke_wired` reporting PASS throughout, and was found only by reading /metrics by
        # hand. The exemption did not merely fail to catch the gap — it is WHY nothing looked wrong: a
        # missing route with no exemption reads as untested or absent, while a missing route WITH one
        # reads as a deliberate, reviewed decision.
        #
        # A whole-suite verdict too, so a narrowed run does not give it: a test module may mount a route
        # for its own duration (a deliberate-500 router for the error handler), and a subset that skips
        # that module never registers it.
        # Mounts included on purpose: a mount IS a registered surface, so exempting one is legitimate.
        registered_paths = {rs_p for (_h, _m, rs_p, _rid) in entries}
        # `app.mount("/metrics", ...)` serves at `/metrics/`; a redirect from `/metrics` is the normal
        # shape, so accept either spelling in EXEMPT rather than making the trailing slash load-bearing.
        registered_paths |= {rs_p.rstrip("/") for rs_p in registered_paths}
        registered_paths |= {
            rs_p + "/" for rs_p in registered_paths if not rs_p.endswith("/")
        }
        # Every path list gets this, not just EXEMPT. The `/metrics` case was about EXEMPT, but EXPECT_5XX has
        # carried the identical hazard since it was added and nothing checked it: a path naming no
        # registered route reads as a reviewed decision while actually hiding the route's absence. Fixing
        # one instance of a class and leaving its siblings is how the same bug gets reported twice.
        stale = sorted(
            f"{name}: {path}"
            for name, paths in (
                ("EXEMPT", EXEMPT),
                ("EXPECT_5XX", EXPECT_5XX),
                ("EXPECT_3XX", EXPECT_3XX),
            )
            for path in paths - registered_paths
        )
        if stale and _rs_session_is_narrowed(session):
            _say(
                session,
                f"luxarch route-smoke: not evaluated — {len(stale)} exemption path(s) match no route "
                "registered by this run, which selected a SUBSET of the suite. Run the full suite to "
                "certify.",
            )
        elif stale:
            session.exitstatus = 1
            raise SystemExit(
                "luxarch route-smoke: "
                f"{len(stale)} exemption path(s) match no registered route — the entry is describing a "
                "route that does not exist, which HIDES its absence rather than documenting a decision. "
                "Remove the entry, or register the route:\n  "
                + "\n  ".join(stale)
                + "\nSee luxarch --playbook route-smoke."
            )
        missing_by_rid = {
            rs_rid: f"{rs_m:4} {rs_p}"
            for (rs_h, rs_m, rs_p, rs_rid) in entries
            if rs_rid not in _RS_HIT and rs_p not in EXEMPT and rs_m != "MOUNT"
        }
        missing = sorted(missing_by_rid.values())
        if missing and _rs_session_is_narrowed(session):
            _say(
                session,
                f"luxarch route-smoke: not evaluated — {len(missing)} route(s) unrequested, but this run "
                "selected a SUBSET of the suite so that count is meaningless. Run the full suite to certify.",
            )
            return
        if missing:
            session.exitstatus = 1
            raise SystemExit(
                "luxarch route-smoke: "
                f"{len(missing)} registered route(s) were NEVER requested by the suite — a deprecation "
                "in any of them ships latent (fine on the running pin, fatal on the next). Add a test "
                "that requests each, or EXEMPT it with a reason:\n  "
                + "\n  ".join(missing)
                + "\nSee luxarch --playbook route-smoke."
            )
        # Loud-fail net #6: a body of a page template that nothing rendered, or no way to tell.
        # A run over `-o testpaths=` is whole by its own lights, and one committed count cannot be the
        # truth of two selections: the run over the configured suite judges it.
        options = getattr(getattr(session, "config", None), "option", None)
        overrides = getattr(options, "override_ini", None) or []
        if _rs_session_is_narrowed(session) or any(
            str(o).startswith("testpaths=") for o in overrides
        ):
            # Not even worked out: a focused run costs what its tests cost.
            if _rs_collect_bodies(False):
                _say(
                    session,
                    "luxarch route-smoke: template bodies not evaluated — this run selected a SUBSET of "
                    "the suite, which need not render them all. Run the full suite to certify.",
                )
            return
        _rs_collect_bodies()
        _rs_merge_bodies()
        verdict = _rs_body_verdict()
        if verdict:
            session.exitstatus = 1
            raise SystemExit(verdict)

    return (
        pytest_runtest_logreport,
        pytest_testnodedown,
        _rs_session_is_narrowed,
        pytest_sessionfinish,
    )


(
    pytest_runtest_logreport,
    pytest_testnodedown,
    _rs_session_is_narrowed,
    pytest_sessionfinish,
) = _rs_pytest_hooks()
