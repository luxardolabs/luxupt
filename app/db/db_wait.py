# luxarch:db-wait asset v3 - DO NOT edit this marker line; it is how repo.emitted_assets_current knows your copy is current. Re-emit with `luxarch --emit db-wait`.
"""How the app waits on its database: once at startup, and on every readiness probe.

Emitted by ``luxarch --emit db-wait``. Drop it in at ``app/db/db_wait.py``; the standard
is ``luxarch --doc FLEET-BUILD-DEPLOY-STANDARD`` "The app waits for its database",
enforced by ``fw.lifespan_waits_for_database``. Edit only the EDIT THIS settings below.

Both ping through the app's session factory (``async_session_maker``, the one ``get_db`` opens
its sessions from), never a connection of their own: a ping is a session's connection, so it runs
wherever the app's sessions run, the test-db-bound plugin's rolled-back test transaction included.
Pass a factory bound to the app's engine: one the app binds on first use is passed as its
accessor's call (``database_ready(get_session_maker())``).

Startup: the first statement of the lifespan (only logging before it), before anything else runs.

    from app.db.database import async_session_maker
    from app.db.db_wait import wait_for_database

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await wait_for_database(async_session_maker)
        ...  # migrations, seeds, caches: the database answers by now
        yield

Readiness: the route the container's healthcheck probes.

    from app.db.db_wait import database_ready

    @router.get("/ready", name="health.ready")
    async def readiness() -> HealthStatus:
        ready = await database_ready(async_session_maker)
        if not ready.ok:
            logger.warning("readiness: %s", ready.reason)
            raise HTTPException(status_code=503, detail=ready.detail)
        return HealthStatus(status="ok", commit=settings.build_commit)

What each part is for:

- **The session factory, not the engine** (v2). v1 pinged through ``engine.connect()``: a connection
  no session holds. Under the test-db-bound plugin every connection but the test's own is refused
  and fails the run, so a suite that requested the readiness route failed whole. A session's
  connection is the one the app's own code uses, in production and in the test's transaction.
  Each ping is a session in a transaction of its own (``session.begin()``), so a factory built
  with ``autobegin=False`` pings too. An engine (v1's call) still works, through a session factory
  db-wait builds over it, but the rules red it: under test-db-bound its session is not the test's.
  A factory bound to no engine yet is a readiness ``error`` and a failed start, each naming the fix.

- **One deadline, every try bounded at ``min(per_try, remaining)``.** A database that
  accepts and never answers fails the start at the deadline instead of hanging it
  forever (the container never exits, so its restart policy never fires). A per-try
  bound well above a slow connect lets a slow but alive database start: a bound of 5 s
  never started against 6 s connects, since each try is cut and the next starts over.
- **Each try runs as a task, abandoned when its bound passes.** A cancelled SQLAlchemy
  asyncpg connection waits for its shielded close (asyncpg's ``close(timeout=2)``, and
  longer when the cancel request dials a silent server). ``asyncio.timeout`` and
  ``asyncio.wait_for`` wait for that cancellation, so the start failed up to 2 s past
  its deadline and a stalled readiness ping took 30 s against a 2 s probe. Here the
  wait returns at the bound, and the abandoned task finishes its close on its own.
- **Every try's and ping's outcome is read when it ends** (v3), whatever its caller is doing then.
  A request cancelled in the one loop turn between its ping failing and its resuming (a probe client
  that went away, a lifespan cancelled at shutdown) still leaves the error read, so asyncio logs no
  ``Task exception was never retrieved`` when the next probe replaces the ping.
- **What is retried:** a refused or reset connection, a DNS failure and a timeout
  (``OSError``), a connection failure with no SQLSTATE, and the server's
  ``57P01``/``57P02``/``57P03`` (shutting down, crashed, starting up), ``53300`` (too
  many connections) and class ``08`` (connection exception). Anything else, such as a
  wrong password (``28P01``) or a missing database (``3D000``), raises at once:
  waiting will not fix it. (psycopg reports a refused login with no SQLSTATE, so under
  psycopg a wrong password is retried until the deadline; asyncpg carries it.)
- **Past the deadline it raises ``DatabaseWaitError``.** Raised in a lifespan, uvicorn
  logs "Application startup failed. Exiting." and the process exits 3
  (``STARTUP_FAILURE``), whatever was raised inside; ``sys.exit(1)`` there never reaches
  the process. The container's restart policy starts it again.
- **The log names the attempt, the time left, the error's class, SQLSTATE and message,**
  with the password masked; never the URL.
- **``database_ready`` tells a busy pool from a database that did not answer.** A probe
  that starts while every pooled connection is in use and is still waiting for one at
  its bound is ``pool_busy``: the database was never asked. One that got its connection,
  or was opening a new one, and heard nothing is ``no_answer``. While an abandoned ping
  is still closing, the next probe answers from it at once rather than stacking a
  second hung request on the pool; probes that overlap a ping still within its bound
  share that ping and its answer.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from dataclasses import dataclass
from typing import Any, Literal, cast

from sqlalchemy import literal, select
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, async_sessionmaker
from sqlalchemy.pool import QueuePool

logger = logging.getLogger(__name__)

# --- EDIT THIS: the settings this app chooses. The deadline stays at or under the deploy's
# wait (`DEV_WAIT_TIMEOUT`, 120 s) and inside the healthcheck's `start_period` plus its
# retries; the per-try bound stays well above the slowest connect measured; the readiness
# timeout stays under the healthcheck probe's own 2 s.
DEADLINE_SECONDS = 120.0
INTERVAL_SECONDS = 2.0
PER_TRY_SECONDS = 20.0
READY_TIMEOUT_SECONDS = 1.5

# shutting down, crashed, starting up, too many connections; class 08 is matched apart
_RETRY_SQLSTATES = frozenset({"57P01", "57P02", "57P03", "53300"})
_MESSAGE_CHARS = 300

# Abandoned tries and pings, held until they finish so the loop keeps them alive.
_ABANDONED: set[asyncio.Task[None]] = set()


class DatabaseWaitError(RuntimeError):
    """The database did not answer within the startup deadline, or refused the app."""


@dataclass(frozen=True)
class Readiness:
    """One readiness probe's answer. ``detail`` is safe to return to the caller;
    ``reason`` is for the log."""

    ok: bool
    state: Literal["ready", "pool_busy", "no_answer", "error"]
    detail: str
    reason: str
    seconds: float


@dataclass
class _Ping:
    task: asyncio.Task[None]
    started: float
    pool_was_full: bool
    phase: list[str]
    abandoned: bool = False


_PINGS: dict[int, _Ping] = {}


def _forget(task: asyncio.Task[None]) -> None:
    _ABANDONED.discard(task)
    if not task.cancelled():
        task.exception()  # retrieved, so asyncio never logs it as unretrieved


def _start(coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
    """Run ``coro`` as a task whose outcome is read when it ends, so a caller cancelled
    before it reads the outcome leaves no exception unretrieved."""
    task: asyncio.Task[None] = asyncio.ensure_future(coro)
    task.add_done_callback(_forget)
    return task


def _abandon(task: asyncio.Task[None]) -> None:
    """Cancel the task and stop waiting for it: its cancellation (a shielded close)
    finishes in the background, held in ``_ABANDONED`` until it does."""
    task.cancel()
    _ABANDONED.add(task)


async def _bounded(
    coro: Coroutine[Any, Any, None], seconds: float
) -> tuple[asyncio.Task[None], bool]:
    """Run ``coro`` as a task for at most ``seconds``. Returns the task and whether it
    finished; one that did not is cancelled and abandoned, never awaited."""
    task = _start(coro)
    try:
        await asyncio.wait({task}, timeout=max(seconds, 0.0))
    finally:
        if not task.done():
            _abandon(task)
    return task, task.done() and not task.cancelled()


def _chain(exc: BaseException) -> list[BaseException]:
    """The exception, its driver error and everything it was raised from."""
    out: list[BaseException] = []
    todo: list[BaseException] = [exc]
    while todo:
        e = todo.pop()
        if any(e is seen for seen in out):
            continue
        out.append(e)
        for nxt in (getattr(e, "orig", None), e.__cause__, e.__context__):
            if isinstance(nxt, BaseException):
                todo.append(nxt)
    return out


def _sqlstate(exc: BaseException) -> str | None:
    for e in _chain(exc):
        code = getattr(e, "sqlstate", None) or getattr(e, "pgcode", None)
        if isinstance(code, str) and len(code) == 5:
            return code
    return None


def _retryable(exc: BaseException) -> bool:
    code = _sqlstate(exc)
    if code is not None:
        return code in _RETRY_SQLSTATES or code.startswith("08")
    # No SQLSTATE: the server never answered the login (refused, reset, DNS, timeout)
    return True


def _describe(exc: BaseException, engine: AsyncEngine) -> str:
    """The error's class, SQLSTATE and first message line, password masked."""
    chain = _chain(exc)
    root = chain[-1]
    code = _sqlstate(exc)
    message = next((str(e) for e in reversed(chain) if str(e)), "")
    first = message.strip().splitlines()[0] if message.strip() else ""
    password = engine.url.password
    if password:
        first = first.replace(str(password), "***")
    text = type(root).__name__ + (f" {code}" if code else "")
    return f"{text}: {first[:_MESSAGE_CHARS]}" if first else text


# The factory db-wait builds over an engine it is handed (v1's call): one per engine, so its pings
# are shared as a factory's are.
_ENGINE_FACTORIES: dict[int, async_sessionmaker[Any]] = {}

Target = async_sessionmaker[Any] | AsyncEngine


def _resolve(target: Target) -> tuple[async_sessionmaker[Any], AsyncEngine] | str:
    """The session factory to ping through and the engine behind it, or why there is none: a
    factory bound to no engine yet (bound on first use, or unbound again by a shutdown). An
    engine (v1's call) gets a session factory of its own over it."""
    if isinstance(target, AsyncEngine):
        made = _ENGINE_FACTORIES.get(id(target))
        if made is None or made.kw.get("bind") is not target:
            made = _ENGINE_FACTORIES[id(target)] = async_sessionmaker(target)
        return made, target
    kw = getattr(target, "kw", None)
    bind = kw.get("bind") if isinstance(kw, dict) else None
    if isinstance(bind, AsyncConnection):
        return target, bind.engine
    if bind is not None and hasattr(bind, "sync_engine"):
        return target, cast("AsyncEngine", bind)
    return (
        f"the session factory handed to db-wait ({type(target).__name__}) is bound to no "
        "engine: pass the app's bound factory, or call the accessor that binds it at the call "
        "(`database_ready(get_session_maker())`)"
    )


async def _ping(
    sessions: async_sessionmaker[Any], phase: list[str] | None = None
) -> None:
    # its own transaction, begun explicitly: a factory with autobegin=False pings too
    async with sessions() as session, session.begin():
        conn = await session.connection()
        if phase is not None:
            phase[0] = "statement"
        await conn.execute(select(literal(1)))


async def wait_for_database(
    target: Target,
    *,
    deadline: float = DEADLINE_SECONDS,
    interval: float = INTERVAL_SECONDS,
    per_try: float = PER_TRY_SECONDS,
) -> None:
    """Return once the database answers ``SELECT 1``; raise ``DatabaseWaitError`` when
    it has not within ``deadline`` seconds, or refuses the app outright. Each try gets
    ``min(per_try, remaining)`` seconds and tries are ``interval`` seconds apart."""
    resolved = _resolve(target)
    if isinstance(resolved, str):
        logger.error("database wait cannot start: %s", resolved)
        raise DatabaseWaitError(resolved)
    sessions, engine = resolved
    loop = asyncio.get_running_loop()
    end = loop.time() + deadline
    url = engine.url
    attempt = 0
    last = "no try ran"
    while (remaining := end - loop.time()) > 0:
        attempt += 1
        bound = min(per_try, remaining)
        task, finished = await _bounded(_ping(sessions), bound)
        error = task.exception() if finished else None
        if finished and error is None:
            logger.info(
                "database answered",
                extra={
                    "db_host": url.host,
                    "db_port": url.port,
                    "db_name": url.database,
                    "db_wait_attempts": attempt,
                },
            )
            return
        if error is not None and not _retryable(error):
            reason = _describe(error, engine)
            logger.error(
                "database refused the app: %s",
                reason,
                extra={
                    "db_host": url.host,
                    "db_port": url.port,
                    "db_name": url.database,
                    "attempt": attempt,
                },
            )
            msg = f"the database refused the app ({reason}); waiting will not fix it"
            raise DatabaseWaitError(msg) from error
        last = (
            _describe(error, engine)
            if error is not None
            else f"no answer within {bound:.1f}s"
        )
        left = max(0.0, end - loop.time())
        logger.warning(
            "database not ready (attempt %d): %s; %.1fs of %.0fs left",
            attempt,
            last,
            left,
            deadline,
            extra={"db_host": url.host, "db_port": url.port, "db_name": url.database},
        )
        if left <= 0:
            break
        await asyncio.sleep(min(interval, left))
    msg = (
        f"the database did not answer within {deadline:.0f}s "
        f"({attempt} attempts; last: {last})"
    )
    logger.error(
        msg,
        extra={"db_host": url.host, "db_port": url.port, "db_name": url.database},
    )
    raise DatabaseWaitError(msg)


def _pool_full(engine: AsyncEngine) -> bool:
    """Every connection the pool may hold is checked out: a checkout waits."""
    pool = engine.sync_engine.pool
    if not isinstance(pool, QueuePool) or pool._max_overflow < 0:
        return False
    return pool.checkedin() == 0 and pool.overflow() >= pool._max_overflow


def _stuck(ping: _Ping, seconds: float, now: float) -> Readiness:
    waited = now - ping.started
    if ping.phase[0] == "connect" and ping.pool_was_full:
        return Readiness(
            False,
            "pool_busy",
            "Database pool busy",
            f"no free connection in the pool after {waited:.1f}s; the database itself "
            "was not asked",
            seconds,
        )
    asked = "SELECT 1" if ping.phase[0] == "statement" else "the connection"
    return Readiness(
        False,
        "no_answer",
        "Database did not answer",
        f"the database did not answer {asked} after {waited:.1f}s",
        seconds,
    )


async def database_ready(
    target: Target, *, timeout: float = READY_TIMEOUT_SECONDS
) -> Readiness:
    """Ping the database through a session of the app's factory within ``timeout``
    seconds, never longer, and say why when it is not ready."""
    resolved = _resolve(target)
    if isinstance(resolved, str):
        return Readiness(False, "error", "Database unavailable", resolved, 0.0)
    sessions, engine = resolved
    loop = asyncio.get_running_loop()
    now = loop.time()
    ping = _PINGS.get(id(sessions))
    if ping is not None and not ping.task.done() and ping.abandoned:
        return _stuck(
            ping, 0.0, now
        )  # an abandoned ping still closing: no second request
    if ping is None or ping.task.done():
        phase = ["connect"]
        ping = _Ping(
            _start(_ping(sessions, phase)),
            now,
            _pool_full(engine),
            phase,
        )
        _PINGS[id(sessions)] = ping
    # else a concurrent probe's ping is in flight: share it, within this probe's own timeout
    try:
        await asyncio.wait({ping.task}, timeout=max(timeout, 0.0))
    finally:
        if not ping.task.done() and not ping.abandoned:
            ping.abandoned = True
            _abandon(ping.task)
    took = loop.time() - now
    if not ping.task.done() or ping.task.cancelled():
        return _stuck(ping, took, loop.time())
    error = ping.task.exception()
    if error is None:
        return Readiness(True, "ready", "ok", "the database answered", took)
    if isinstance(error, PoolTimeoutError):
        return Readiness(
            False,
            "pool_busy",
            "Database pool busy",
            f"the pool's own checkout timeout passed: {_describe(error, engine)}",
            took,
        )
    return Readiness(
        False, "error", "Database unavailable", _describe(error, engine), took
    )
