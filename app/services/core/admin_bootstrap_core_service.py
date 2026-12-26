# luxarch:admin-bootstrap asset v21 - DO NOT edit this marker line; it is how repo.emitted_assets_current knows your copy is current. Re-emit with `luxarch --emit admin-bootstrap`.
"""How the first admin comes to exist, and how a locked-out owner gets back in.

`luxarch --emit admin-bootstrap`. Drop this in at `app/services/core/admin_bootstrap_core_service.py`.
The standard it implements is `luxarch --doc FLEET-ADMIN-BOOTSTRAP-STANDARD`; read it first.

## The set (emit all of them; each carries its own marker)

| emit                         | lands at                                                   | layer  |
| ---------------------------- | ---------------------------------------------------------- | ------ |
| `admin-bootstrap`            | `app/services/core/admin_bootstrap_core_service.py` (this) | core   |
| `admin-bootstrap-crud`       | `app/crud/admin_bootstrap_crud.py`                         | crud   |
| `admin-bootstrap-view`       | `app/services/views/admin_bootstrap_view_service.py`       | view   |
| `admin-bootstrap-router`     | `app/web/routers/admin_bootstrap_router.py`                | router |
| `admin-bootstrap-cli`        | `app/cli.py`                                               | owner  |
| `admin-bootstrap-form`       | `app/templates/web/partials/admin_setup_form.html`         | markup |

Wiring, in code you own:

- the app's lifespan awaits `bootstrap_on_startup()` from `app.cli` (it owns its own transaction:
  list `app/cli.py` in `[allowlist].non_request_files`);
- the app includes `admin_bootstrap_router.router`;
- the server in front of the app's code knows the visitor: behind a proxy, pin its address and start uvicorn
  trusting exactly it (`--proxy-headers --forwarded-allow-ips=<the proxy's pinned address>`;
  FLEET-RATE-LIMIT-STANDARD §1.3), or the whole internet shares one sign-in schedule;
- the login handler signs in through `AdminBootstrapCoreService().sign_in(db, login, password,
  client=request.client.host if request.client else "",
  device=request.cookies.get(DEVICE_COOKIE_NAME))`, issues the session only on a returned user, and calls
  `set_device_cookie(response, user)` (this core's in a JSON router, `AdminBootstrapViewService`'s in a page)
  on the response it returns, as the handler of a password change does; then that user goes to the view's
  `login_destination(...)`, and the login page to `login_page_redirect(...)` while there are no users;
- the app's authentication redirects every request to `forced_change_redirect(...)` when it returns a
  path (v3), so a seeded or reset account reaches only the change form and logout.

The app's own policies are consulted (`password_policy_problem`, `app_login_problem`). What a policy, the
hasher (bcrypt past 72 bytes) or the app's users table refuses is a policy error: a rejected seed, or the
form again. Every password set ends the user's sessions (the crud's `_end_sessions`), on the row read
through `get_by_login_for_update`, locked until the caller's transaction ends. The setup token is discarded
once the transaction that created the admin commits, and wherever users are seen to exist (`setup_open`).

A test suite that joins its session to an outer transaction needs `join_transaction_mode=
"create_savepoint"` (the emitted test-db-bound's): `sign_in` always ends the read it began, which in
another mode ends the suite's own fixtures.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import importlib
import inspect
import ipaddress
import logging
import math
import os
import re
import secrets
import stat
import tempfile
import time
import unicodedata
from collections.abc import Coroutine
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal, Protocol

import anyio as _anyio
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

# isort: split
# --- EDIT THIS: the crud module and your password hashing (fleet homes shown).
from app.crud import admin_bootstrap_crud
from app.utils.password_hash import hash_password as get_password_hash
from app.utils.password_hash import needs_rehash, verify_password

logger = logging.getLogger(__name__)

# --- EDIT THIS: the shortest password the seed, /setup and a change accept. PCI DSS 4.0.1 8.3.6 asks 12.
# Where the password is the only factor, set 15: NIST SP 800-63B-4 §3.1.1.2, "passwords that are used
# as a single-factor authentication mechanism to be a minimum of 15 characters in length".
MIN_PASSWORD_LENGTH = 12


# --- EDIT THIS: the app's own password policy, after the length check: a message for a password it
# refuses, "" for one it accepts. Point it at the rules every later change of the account must meet,
# so the first admin (the most privileged account) cannot be created with a password they refuse.
# dropped-input: this app's whole policy is MIN_PASSWORD_LENGTH, checked before this runs and by (added 2026-10-30)
# every user form (users_view_service), so there is nothing further to judge the password by
async def password_policy_problem(db: AsyncSession, password: str) -> str:
    return ""


# --- EDIT THIS: the app's own rule for a new login, after the fleet's (`login_policy_problem`): a message,
# safe to show, for one your users table or your own forms refuse, "" for one they accept.
# dropped-input: this app's users table takes every login login_policy_problem accepts (added 2026-12-26)
def app_login_problem(login: str) -> str:
    return ""


# --- EDIT THIS: what a new account of your app gets besides its row (a default list, a workspace). It runs
# once, on the first admin's flushed row (seed or `/setup`), in the same transaction: never commit or roll
# back here. A raise undoes the admin: `/setup` fails, its token still working, and a seed stops startup.
# Work the admin can do without runs in `async with db.begin_nested()` (an error caught outside one
# undoes the admin too), its own `except` around that.
# dropped-input: a new account of this app has nothing besides its row (added 2026-12-26)
async def after_admin_created(
    db: AsyncSession, user: admin_bootstrap_crud.UserRow
) -> None:
    return None


# --- EDIT THIS: the lockout on a change's current-password check, so a stolen session cannot guess
# the password it would change. `current_password_attempt` counts one check BEFORE the password is
# compared and returns a message while the account is locked (the change is refused unchecked), ""
# to go on; `current_password_verified` runs once the current password matched. Both get the login
# the caller named and the account's stored hash: count per ACCOUNT, never per spelling of the
# login (a case-insensitive lookup reaches one row through many spellings). The default keeps its
# own count in this process (CHANGE_ATTEMPTS checks per CHANGE_WINDOW_SECONDS), keyed on the stored
# hash, so a recovery reset (a new hash) starts a fresh count. Point both at the counter your
# login's lockout keeps for that user, so the two share one threshold and every worker sees it.
# `current_password_attempt` runs BEFORE the change locks the user's row, and a wrong guess raises: a
# count written through `db` would go with the request's rollback and the account never lock. Count in a
# transaction of your own that commits here, or catch the refusal in the view, inside the request.
# `current_password_verified` runs AFTER the lock: clear the count through `db`, since a transaction of
# its own would wait on this one, which is waiting on it.
#
# Fleet choice: five checks, for someone who already holds the session; well under the 100
# consecutive failures NIST SP 800-63B-4 §3.2.2 allows.
CHANGE_ATTEMPTS = 5
# Fleet choice: the quarter of an hour those five are counted over; no source gives a figure.
CHANGE_WINDOW_SECONDS = 900.0


# --- EDIT THIS: the default change counter's store, this process's memory (account's stored hash ->
# monotonic times of its checks). Replace it with your shared store (the database, a cache).
_change_checks: dict[str, list[float]] = {}


# --- EDIT THIS: count one change check; a message while the account is locked, "" to go on.
# dropped-input: the count is kept per account, on its stored hash, never per login typed (added 2026-12-26)
async def current_password_attempt(db: AsyncSession, login: str, stored: str) -> str:
    now = time.monotonic()
    recent = [
        t for t in _change_checks.get(stored, []) if now - t < CHANGE_WINDOW_SECONDS
    ]
    if len(recent) >= CHANGE_ATTEMPTS:
        _change_checks[stored] = recent
        return (
            "Too many wrong current passwords. Wait up to "
            f"{CHANGE_WINDOW_SECONDS / 60:.0f} minutes and try again. If you are still "
            "locked out, someone else may be signed in as you. Resetting the password signs "
            "them out and ends the lockout. On the machine LuxUPT runs on: "
            "docker exec <container> python -m app.cli reset-password <username>"
        )
    _change_checks[stored] = [*recent, now]
    return ""


# --- EDIT THIS: the current password matched: clear the account's count.
# dropped-input: the count is kept per account, on its stored hash, never per login typed (added 2026-12-26)
async def current_password_verified(db: AsyncSession, login: str, stored: str) -> None:
    _change_checks.pop(stored, None)


# --- EDIT THIS: the sign-in throttle, its own counter, separate from the change's. The design, its budget
# and its sources are FLEET-ADMIN-BOOTSTRAP-STANDARD's ("The login signs in through the core asset").
# What an edit here must keep:
#   - Each attempt RESERVES a slot for its key before its password is checked: the first
#     SIGN_IN_FREE_ATTEMPTS in SIGN_IN_WINDOW_SECONDS go at once, each later one waits longer, doubling
#     up to SIGN_IN_MAX_DELAY_SECONDS. One whose slot would land further ahead than that is refused
#     unchecked and books nothing. One whose client goes away keeps its slot (`sign_in_released`).
#   - The key is the account's id and a digest of its stored hash (a recovery reset starts a new one),
#     the login as the crud's `login_key` reads it for an unknown login, or one shared bucket for a
#     login that cannot exist; then `|<client address>`, so a guesser fills only their own schedule.
#   - A login that passes `device=` also runs OWASP's device-cookie protocol. A client holding a cookie
#     this app signed for the account since its last password set has its own count, and skips the
#     per-address schedules while the account is the last that signed in on that browser. Every other client
#     of the account shares ONE count: its SIGN_IN_ACCOUNT_MAX_FAILURES-th failure refuses them all for
#     SIGN_IN_ACCOUNT_WINDOW_SECONDS. Only a failure counts, and a refused attempt moves nothing.
#   - While the account must change its password, one of the recovery shape is checked through that lockout.
#   - The right password clears its key, and the account's count, BEFORE the row is locked.
# The default store is this process's memory. To throttle across workers, point `sign_in_reserve`,
# `sign_in_released` and `sign_in_cleared` at a store they share, in a module of its own. `sign_in` commits
# what `sign_in_reserve` wrote through `db` before it waits, when the request had begun no transaction.
#
# A store every worker shares for the COUNTS: `--playbook admin-bootstrap`, "Counts in a shared store",
# first. It keeps each running attempt under its own name (`hold`) with the time it began, drops the ones
# older than SIGN_IN_HOLD_SECONDS in the atomic step that reserves, and ends only the hold it is given;
# one it never took, or has ended, is no error. Those three steps get no `db`: they run beside the request.
#
# Fleet choice: NIST SP 800-63B-4 §3.2.2 offers a wait that grows with the failures and gives no
# figures: five tries free, then 1 s doubling to 30 s.
SIGN_IN_FREE_ATTEMPTS = 5
# Fleet choice: how long an address's failed attempts are remembered; no source gives a figure.
SIGN_IN_WINDOW_SECONDS = 900.0
# Fleet choice: the first wait, as the free attempts above say.
SIGN_IN_DELAY_SECONDS = 1.0
# Fleet choice: the longest wait a browser is kept for; a proxy's usual 60 s timeout is twice it.
SIGN_IN_MAX_DELAY_SECONDS = 30.0
# Fleet choice: the memory the default store may take (a key is a few hundred bytes).
SIGN_IN_MAX_KEYS = 10_000
# NIST SP 800-63B-4 §3.2.2: "no more than 100" consecutive failed attempts on one account.
SIGN_IN_ACCOUNT_MAX_FAILURES = 100
# Fleet choice: a day. OWASP's device-cookie protocol names the period T and gives no figure.
SIGN_IN_ACCOUNT_WINDOW_SECONDS = 86_400.0
# The device cookie: its name (`__Host-`: Secure, path /, no Domain), and how long a browser stays
# trusted after its last sign-in.
# The port, as in the session cookie's name (app/web/auth.py): cookies ignore ports, and two sites on
# one host name would otherwise overwrite each other's.
DEVICE_COOKIE_NAME = (
    f"__Host-sign_in_device_{importlib.import_module('app.core.config').WEB_PORT}"
)
# Fleet choice: 90 days; OWASP's device-cookie protocol names no figure.
DEVICE_COOKIE_MAX_AGE_SECONDS = 90 * 86_400
# A recovery reset's temporary password: this prefix, then 20 URL-safe characters (120 random bits).
RECOVERY_PASSWORD_PREFIX = "recovery-"
_RECOVERY_SHAPE = re.compile(
    rf"{re.escape(RECOVERY_PASSWORD_PREFIX)}[A-Za-z0-9_-]{{20}}"
)


class _NoDevice(StrEnum):
    """`sign_in`'s `device` when the login passes none: a login that does not run the protocol."""

    NONE = "no-device"


_NO_DEVICE = _NoDevice.NONE


# Fleet choice: how many counts the logins that do not exist share; few enough to fit any store.
SIGN_IN_NOBODY_KEYS = 1024

# The longest an attempt may run (its wait, then its password check) and so the longest its hold
# counts: `sign_in` refuses one still running then, whatever its check would have answered.
# Fleet choice: 30 s for a password check that takes a tenth of one, on a loaded host.
SIGN_IN_HOLD_SECONDS = SIGN_IN_MAX_DELAY_SECONDS + 30.0
# How long a step that takes or ends a hold may take.
# Fleet choice: well over a store's own timeout, well under a server's shutdown grace.
SIGN_IN_STEP_SECONDS = 5.0


def _client_bucket(client: str) -> str:
    """The throttle's address part: an IPv6 address by its /48 (RIPE document 690: "/48 and /56 are the
    recommended prefix assignment sizes for end customers", so one customer holds a whole /48),
    any other address as given, and anything that is not an address (empty, a host with its port, a
    name) as one shared `-` bucket: text that changes per connection must never mint a fresh
    schedule for each guess."""
    try:
        addr = ipaddress.ip_address(client.strip())
    except ValueError:
        return "-"
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:  # ::ffff:a.b.c.d is the IPv4 client a.b.c.d
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network(f"{addr}/48", strict=False))
    return str(addr)


def _sign_in_gap(count: float) -> float:
    """How much later than the attempt numbered `count` the next one for its key may be checked."""
    over = count - SIGN_IN_FREE_ATTEMPTS
    if over <= 0:
        return 0.0
    # the doubling stops long before a float's range ends: `2.0 ** 1024` raises OverflowError
    gap: float = min(
        SIGN_IN_DELAY_SECONDS * 2.0 ** min(over - 1, 1000), SIGN_IN_MAX_DELAY_SECONDS
    )
    return gap


# --- EDIT THIS: the default sign-in store, this process's memory, oldest use first: key ->
# [attempts in the window, the next free slot, the last attempt] (monotonic times).
_sign_in_failures: dict[str, list[float]] = {}


# --- EDIT THIS: reserve this attempt's slot for `key` and return the seconds to wait for it; past
# SIGN_IN_MAX_DELAY_SECONDS ahead, book nothing and return the wait, which refuses the attempt.
async def sign_in_reserve(db: AsyncSession, key: str) -> float:
    now = time.monotonic()
    while (
        _sign_in_failures
    ):  # oldest first: drop the keys whose last attempt left the window
        oldest = next(iter(_sign_in_failures))
        if now - _sign_in_failures[oldest][2] < SIGN_IN_WINDOW_SECONDS:
            break
        del _sign_in_failures[oldest]
    count, next_free, _last = _sign_in_failures.pop(key, [0.0, now, now])
    slot = max(now, next_free)
    if slot - now > SIGN_IN_MAX_DELAY_SECONDS:
        # past the horizon: refused, and it books nothing, so guesses never queue the owner further
        _sign_in_failures[key] = [count, next_free, now]
        return slot - now
    count += 1
    _sign_in_failures[key] = [count, slot + _sign_in_gap(count), now]
    excess = len(_sign_in_failures) - SIGN_IN_MAX_KEYS
    if excess > 0:
        # the oldest of the larger half (past their free attempts, or inside them): no flood soon frees a
        # guessed key, and an account's stays no longer than anyone's
        free: list[str] = []
        spent: list[str] = []
        for k, booked in _sign_in_failures.items():
            if k != key:
                (free if booked[0] <= SIGN_IN_FREE_ATTEMPTS else spent).append(k)
        for k in (free if len(free) > len(spent) else spent)[:excess]:
            del _sign_in_failures[k]
    return slot - now


# --- EDIT THIS: an attempt for `key` gave up while it waited (its client went away). It keeps its slot:
# moving the key's next slot back let a reserved-and-abandoned decoy send the next guess through.
# dropped-input: this store's slot stays booked whoever gave it up, so no key is needed (added 2026-12-26)
async def sign_in_released(db: AsyncSession, key: str) -> None:
    return None


# --- EDIT THIS: `key` signed in: clear its count.
async def sign_in_cleared(db: AsyncSession, key: str) -> None:
    _sign_in_failures.pop(key, None)


# --- EDIT THIS: the default store of the device-cookie protocol's counts: this process's memory.
# Its keys are `account:<id>` (every untrusted client of one account), `device:<nonce>` (one trusted
# cookie) and `nobody:x<n>` (the logins that do not exist, SIGN_IN_NOBODY_KEYS of them in all, counted so
# their guesses cost the store what an account's do). Entries whose window and lockout have both ended,
# with no attempt running, are swept on each reservation. key -> [failures in the window, when the
# window began, when the lockout ends] (monotonic times).
_sign_in_counts: dict[str, list[float]] = {}


# --- EDIT THIS: the default store's running attempts: key -> the hold's name -> when it began. One
# older than SIGN_IN_HOLD_SECONDS is dropped: no attempt runs that long.
_sign_in_holds: dict[str, dict[str, float]] = {}


# --- EDIT THIS: the default store's entry for `key`, its ended window and its old holds dropped.
def _count_entry(key: str, now: float) -> list[float]:
    for k, running in list(_sign_in_holds.items()):
        for name in [
            n for n, began in running.items() if now - began >= SIGN_IN_HOLD_SECONDS
        ]:
            del running[name]
        if not running:
            del _sign_in_holds[k]
    for k in [
        k
        for k, (_n, began, until) in _sign_in_counts.items()
        if now - began >= SIGN_IN_ACCOUNT_WINDOW_SECONDS
        and until <= now
        and k not in _sign_in_holds
    ]:
        del _sign_in_counts[k]
    entry = _sign_in_counts.setdefault(key, [0.0, now, 0.0])
    if now - entry[1] >= SIGN_IN_ACCOUNT_WINDOW_SECONDS:  # a new window
        entry[0], entry[1] = 0.0, now
    return entry


# --- EDIT THIS: whether an attempt on `key` may be checked, holding it against the count, under the
# name `hold`, while it runs. While the key's lockout runs it is refused and changes nothing, so no
# attempt moves the lockout's end; so is one that, with the attempts already running, could take the
# failures past SIGN_IN_ACCOUNT_MAX_FAILURES.
async def sign_in_count_reserve(key: str, hold: str) -> bool:
    now = time.monotonic()
    entry = _count_entry(key, now)
    running = _sign_in_holds.get(key, {})
    if entry[2] > now or entry[0] + len(running) >= SIGN_IN_ACCOUNT_MAX_FAILURES:
        return False
    _sign_in_holds.setdefault(key, {})[hold] = now
    return True


# --- EDIT THIS: the attempt `hold` on `key` that `sign_in_count_reserve` let through failed (a wrong
# password, or its client went away before the answer): end its hold and count it, and the
# SIGN_IN_ACCOUNT_MAX_FAILURES-th failure of a window starts a lockout that ends
# SIGN_IN_ACCOUNT_WINDOW_SECONDS later.
async def sign_in_count_failed(key: str, hold: str) -> None:
    now = time.monotonic()
    entry = _count_entry(key, now)
    _sign_in_holds.get(key, {}).pop(hold, None)
    entry[0] += 1
    if entry[0] >= SIGN_IN_ACCOUNT_MAX_FAILURES:
        entry[2] = now + SIGN_IN_ACCOUNT_WINDOW_SECONDS


# --- EDIT THIS: the attempt `hold` on `key` that `sign_in_count_reserve` let through ended without a
# check (the per-address schedule refused it) or its password matched: it is no longer held.
async def sign_in_count_released(key: str, hold: str) -> None:
    _sign_in_holds.get(key, {}).pop(hold, None)


# --- EDIT THIS: the account signed in: clear `key`'s failures. A lockout that runs keeps running.
async def sign_in_count_cleared(db: AsyncSession, key: str) -> None:
    now = time.monotonic()
    entry = _count_entry(key, now)
    entry[0], entry[1] = 0.0, now


def sign_in_count_forgotten(user_id: int) -> None:
    """Drop an account's count and its lockout: an administrator just set its password, or the id is a
    new user's (SQLite gives a deleted user's out again) and the count is not theirs."""
    _sign_in_counts.pop(f"account:{user_id}", None)


async def _to_its_end(step: Coroutine[object, object, None]) -> None:
    """Run `step` to its end even when this task is cancelled, for SIGN_IN_STEP_SECONDS at most: as a task
    of its own, waited for behind a shield, since a cancelled anyio scope (Starlette's task groups) cancels
    every await its tasks make until they leave it. A cancellation that arrived meanwhile is raised once
    the step has ended; TimeoutError for a step that did not end."""
    loop = asyncio.get_running_loop()
    running = loop.create_task(step)
    cancelled: asyncio.CancelledError | None = None
    with _anyio.CancelScope(shield=True):
        # once for the step, and once for what it does when it is cancelled for taking too long
        for _ in range(2):
            stop = loop.time() + SIGN_IN_STEP_SECONDS
            while not running.done() and loop.time() < stop:
                try:
                    await asyncio.wait({running}, timeout=stop - loop.time())
                except asyncio.CancelledError as exc:
                    cancelled = cancelled or exc
            if running.done():
                break
            running.cancel()
    failed = running.exception() if running.done() and not running.cancelled() else None
    if cancelled is not None:
        if failed is not None:
            logger.warning("sign_in_count_step_failed", exc_info=failed)
        raise cancelled
    if failed is not None:
        raise failed
    if not running.done() or running.cancelled():
        raise TimeoutError("a sign-in count step did not end")


class _StoreError(Exception):
    """A step that takes or ends a hold failed, or did not end in SIGN_IN_STEP_SECONDS."""


@dataclass
class _Hold:
    """One attempt's hold on `key`'s count, ended at most once; no `key` for one nothing counts."""

    key: str | None
    name: str = field(default_factory=lambda: secrets.token_hex(16))
    held: bool = False
    answered: bool = False
    ended: bool = False

    async def take(self) -> bool:
        if self.key is None:
            return False
        # held from the first moment the store may have written it, whether or not its answer arrives
        self.held = True

        async def reserve(key: str) -> None:
            self.held = await sign_in_count_reserve(key, self.name)
            self.answered = True

        await self._step(reserve(self.key))
        return self.held

    async def end(self, *, failed: bool) -> None:
        if self.key is None or self.ended:
            return
        self.ended = True
        # one that took no hold ends it all the same: a lockout costs the store what a guess does
        counts = failed and self.answered and self.held
        await self._step(
            (sign_in_count_failed if counts else sign_in_count_released)(
                self.key, self.name
            )
        )

    @staticmethod
    async def _step(step: Coroutine[object, object, None]) -> None:
        try:
            await _to_its_end(step)
        except Exception as exc:
            raise _StoreError from exc


# --- EDIT THIS: the secret device cookies are signed under: the app's own `settings.SECRET_KEY`. An app
# whose secret setting has another name, or lives elsewhere, edits this one function to return it. Text
# shorter than 32 characters, or a missing setting, turns device cookies off and is logged.
def device_cookie_secret() -> str:
    # The session secret, set or kept in the data folder, at a length the key takes.
    return str(importlib.import_module("app.core.session_secret").device_secret())


# --- EDIT THIS: the name of this app, which the device cookies' key is bound to, so two apps that share a
# secret never accept each other's: `settings.APP_NAME` (or `app_name`), or edit this one function. Name
# the app, not its version or environment: every device cookie ends when the name changes. An app with
# a usable secret and no name does not start (`configuration_problem`).
def device_cookie_app() -> str:
    config = importlib.import_module("app.core.config")
    # Each site is an app of its own, though two may share a secret and number their users alike.
    return f"{config.SERVICE_NAME}:{config.WEB_PORT}"


def configuration_problem() -> str:
    """What is wrong with this file's EDIT THIS regions that a sign-in would otherwise meet first, ""
    when nothing is. Startup refuses on it: with no app name no browser is ever trusted, and a count step
    that takes other arguments fails, or silently never clears, for accounts that exist alone."""
    secret = device_cookie_secret()
    app = device_cookie_app()
    if isinstance(secret, str) and len(secret) >= 32 and not (app or "").strip():
        return (
            "device_cookie_app() is empty: declare settings.APP_NAME, or return your app's name "
            "there"
        )
    for takes, steps in (
        (
            ["key", "hold"],
            (sign_in_count_reserve, sign_in_count_failed, sign_in_count_released),
        ),
        (
            ["db", "key"],
            (
                sign_in_reserve,
                sign_in_released,
                sign_in_cleared,
                sign_in_count_cleared,
            ),
        ),
    ):
        for step in steps:
            if (
                not inspect.iscoroutinefunction(step)
                or list(inspect.signature(step).parameters) != takes
            ):
                return f"{step.__name__} is not `async def` taking exactly ({', '.join(takes)})"
    return ""


def _device_key() -> bytes | None:
    """The device cookies' signing key, for them and this app alone; None with no usable secret or name."""
    secret = device_cookie_secret()
    if not isinstance(secret, str) or len(secret) < 32:
        logger.warning(
            "sign_in_device_cookies_off",
            extra={"detail": "no secret of at least 32 characters"},
        )
        return None
    app = device_cookie_app()
    if not isinstance(app, str) or not app.strip():
        logger.warning(
            "sign_in_device_cookies_off",
            extra={"detail": "no app name (device_cookie_app)"},
        )
        return None
    return hmac.new(
        secret.encode("utf-8"),
        b"luxarch admin-bootstrap device-cookie v2|" + app.strip().encode("utf-8"),
        hashlib.sha256,
    ).digest()


def _device_signature(key: bytes, payload: str) -> str:
    return hmac.new(key, payload.encode("utf-8"), hashlib.sha256).hexdigest()


# The most accounts one browser stays trusted for, the newest kept.
# Fleet choice: a household's shared browser. Eight entries are about 1,200 bytes, of the 4,096 RFC 6265
# §6.1 asks a browser to keep for a cookie.
_DEVICE_ACCOUNTS = 8
_KEPT = "kept|"
_DEVICE_ENTRY = re.compile(
    r"([0-9a-f]{32})\.([A-Za-z0-9_-]{22,64})\.([0-9]{1,16})\.([0-9a-f]{64})"
)


def _device_owners(key: bytes, account_id: object) -> tuple[str, str]:
    """How a device cookie's entry names its account: an HMAC of its id, which tells a shared browser's
    other people nothing; and the plain digest a cookie signed by v20 or before carries until it expires."""
    account = str(account_id).encode()
    named = hmac.new(key, b"account|" + account, hashlib.sha256).hexdigest()[:32]
    return named, hashlib.sha256(account).hexdigest()[:32]


def _device_entries(
    key: bytes, device: str | None
) -> list[tuple[str, str, int, str, bool]]:
    """The entries of a device cookie, one per account that signed in on the browser, that this app
    signed less than DEVICE_COOKIE_MAX_AGE_SECONDS ago, newest first: (account, nonce, issue time in
    milliseconds, what is signed, whether it is the last sign-in's). One kept past another person's
    sign-in is signed again as kept, so cutting theirs off the cookie does not make it the last."""
    if not isinstance(device, str) or len(device) > 4096:
        return []
    found: list[tuple[str, str, int, str, bool]] = []
    for text in device.split("~")[:_DEVICE_ACCOUNTS]:
        entry = _DEVICE_ENTRY.fullmatch(text)
        if entry is None:
            continue
        who, nonce, issued, signature = entry.groups()
        signed = f"{who}.{nonce}.{issued}"
        last = hmac.compare_digest(signature, _device_signature(key, signed))
        kept = hmac.compare_digest(signature, _device_signature(key, _KEPT + signed))
        age = time.time() - int(issued) / 1000
        if (last or kept) and -300 <= age < DEVICE_COOKIE_MAX_AGE_SECONDS:
            found.append((who, nonce, int(issued), signed, last))
    return sorted(found, key=lambda e: e[2], reverse=True)


def _device_nonce(
    device: str | None, account_id: object, valid_after: object
) -> tuple[str, bool] | None:
    """The nonce of `device`'s entry for `account_id`, issued after `valid_after` (the last password
    set), and whether it is the last sign-in's; None without one, or for a cut-off this cannot read."""
    key = _device_key() if device else None
    if key is None:
        return None
    after = _cut_off_seconds(valid_after)
    if valid_after is not None and after is None:
        return None
    owners = _device_owners(key, account_id)
    for who, nonce, issued, _signed, last in _device_entries(key, device):
        if who in owners and (after is None or issued / 1000 > after):
            return nonce, last
    return None


def _cut_off_seconds(valid_after: object) -> float | None:
    """The crud's `devices_valid_after` as epoch seconds (a naive one is read as UTC), else None."""
    if not isinstance(valid_after, datetime):
        return None
    after = (
        valid_after.replace(tzinfo=UTC) if valid_after.tzinfo is None else valid_after
    )
    return after.timestamp()


# --- EDIT THIS: whether a stored hash was made at an older cost (or another algorithm) and should be
# replaced on the next successful sign-in: passlib's `pwd_context.needs_update(stored)`, argon2's
# `PasswordHasher().check_needs_rehash(stored)`. False never rehashes.
def password_needs_rehash(stored: str) -> bool:
    return needs_rehash(stored)


# --- EDIT THIS: where the one-time setup token lives while there are no users. Every worker in one
# container reads the same file, so whichever worker serves POST /setup knows the token in the log.
SETUP_TOKEN_FILE = Path(tempfile.gettempdir()) / "admin-setup-token"

# --- EDIT THIS: what a user signs in with, "email" or "username". It names the seed's login variable
# (INITIAL_ADMIN_EMAIL or INITIAL_ADMIN_USERNAME), the check a login must pass, and the setup form's
# field. v2: v1 hard-wired email, so an app whose users sign in by username could not adopt it unedited.
LOGIN_KIND = "username"

# The seed's inputs. The names are the standard's: one spelling fleet-wide.
SEED_LOGIN = f"INITIAL_ADMIN_{LOGIN_KIND.upper()}"
SEED_PASSWORD = "INITIAL_ADMIN_PASSWORD"
_LOGIN_SHAPE = {
    "email": re.compile(r"^[^@\s]+@[^@\s]+$"),
    "username": re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,63}$"),
}
# The longest address SMTP carries (RFC 5321): a longer login would overflow the user table's column.
_MAX_LOGIN = 254
# What shows as nothing and is in no control, format or separator category: the rest of Unicode's
# Default_Ignorable_Code_Point (DerivedCoreProperties.txt), and the blank Braille pattern.
_UNSEEN = re.compile(
    r"[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0\U000e0100-\U000e01ef]"
)


class BootstrapOutcome(StrEnum):
    USERS_EXIST = "users_exist"
    SEEDED = "seeded"
    SETUP = "setup"
    SEED_REJECTED = "seed_rejected"


@dataclass(frozen=True)
class BootstrapResult:
    """Which path startup took. `setup_token` is set only when `/setup` is open."""

    outcome: BootstrapOutcome
    detail: str
    setup_token: str | None = None


class SetupClosedError(Exception):
    """There is already a user: `/setup` does not exist."""


class SetupTokenError(Exception):
    """The submitted token is not the one in the server log."""


class PasswordPolicyError(ValueError):
    """A login or password the policy refuses. The message is safe to show."""


class UnknownUserError(LookupError):
    """No user signs in with that login."""


class CurrentPasswordError(ValueError):
    """The current password given for a change is wrong."""


class CurrentPasswordLockedError(CurrentPasswordError):
    """Too many wrong current passwords for this login: the change was refused unchecked. The
    message is safe to show."""


def _encodable(text: str) -> bool:
    """Whether UTF-8 can carry `text`: a lone surrogate is the one `str` it cannot. No column, hasher
    or stored token holds such text, so it is the wrong value of whatever field it was sent as."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _bindable(db: AsyncSession, login: str) -> bool:
    """Whether `login` can be looked up; any other is nobody's. UTF-8 can encode it, on PostgreSQL it
    holds no NUL (its driver binds neither), and the crud's `login_key` reads it."""
    if not _encodable(login):
        return False
    try:
        admin_bootstrap_crud.login_key(login)
    except ValueError:
        return False
    return "\x00" not in login or db.get_bind().dialect.name != "postgresql"


def _env_value(name: str) -> tuple[str, str]:
    """(value, problem) for `name` or `<name>_FILE`. Both set is refused rather than guessed."""
    direct = os.environ.get(name, "").strip()
    path = os.environ.get(f"{name}_FILE", "").strip()
    if direct and path:
        return "", f"{name} and {name}_FILE are both set; set one"
    if not path:
        return direct, ""
    try:
        # utf-8-sig: an editor's byte-order mark is not part of the login or password
        return Path(path).read_text(encoding="utf-8-sig").strip(), ""
    except OSError as exc:
        return "", f"{name}_FILE ({path}) cannot be read: {exc.strerror}"
    except UnicodeDecodeError:
        return "", f"{name}_FILE ({path}) is not UTF-8 text"


def login_policy_problem(login: str) -> str:
    """The login policy the seed and `/setup` hold a new login to: a message for one it refuses, "" for
    one it accepts. Public, so every other place the app creates or renames a login holds it to this one;
    an app that keeps older logins calls it for new and renamed ones only."""
    shape = _LOGIN_SHAPE.get(LOGIN_KIND)
    if shape is None:
        return f"LOGIN_KIND is {LOGIN_KIND!r}, not 'email' or 'username'"
    too_long = f"the login is longer than {_MAX_LOGIN} characters"
    if len(login) > _MAX_LOGIN:
        return too_long
    if not _encodable(login):
        return "the login holds a character UTF-8 cannot encode"
    if any(unicodedata.category(c) == "Cc" for c in login):
        return "the login holds a control character"
    if not shape.match(login):
        return (
            "the login is not an email address"
            if LOGIN_KIND == "email"
            else "the login is not a username (letters, digits, '.', '_' or '-', up to 64)"
        )
    try:  # the app's own regions, which may not read every login of the right shape
        stored = admin_bootstrap_crud.login_key(login)
        refused = app_login_problem(login)
    except ValueError:
        return "the login was refused by the app's own rule"
    # as the lookup compares it and an app may store it, too: folding case can lengthen it
    if len(stored) > _MAX_LOGIN:
        return too_long
    if _UNSEEN.search(login + stored) or any(
        unicodedata.category(c)[0] in "CZ" for c in login + stored
    ):
        return "the login holds a character that cannot be seen"
    return refused


async def _password_problem(db: AsyncSession, password: str) -> str:
    if not _encodable(password):
        return "the password holds a character UTF-8 cannot encode"
    if "\x00" in password:  # bcrypt's key repeats: `g\\0g` hashes the same as `g`
        return "the password holds a NUL character"
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"the password is shorter than {MIN_PASSWORD_LENGTH} characters"
    return await password_policy_problem(db, password)


async def _hash(password: str) -> str:
    """`_hash_blocking` on a worker thread: it takes tens of milliseconds every other request waits."""
    return await asyncio.to_thread(_hash_blocking, password)


async def _verified(password: str, stored: str) -> bool:
    """`_verified_blocking` on a worker thread, for the same reason as `_hash`."""
    return await asyncio.to_thread(_verified_blocking, password, stored)


def _hash_blocking(password: str) -> str:
    """The hash, or PasswordPolicyError when the hasher refuses the password (length, encoding)."""
    try:
        hashed: str = get_password_hash(password)
    except ValueError as exc:
        # a hasher that cannot load refuses every password: not only the user's input to blame
        refused = type(exc).__qualname__
        logger.warning("password_hash_refused", extra={"error": refused})
        raise PasswordPolicyError(
            f"the password was refused by the hasher: {exc}"
        ) from None
    return hashed


# A hash of no one's password, made at import by the current hasher: an unknown login is checked
# against it, so it costs what a wrong password costs, the first one in a process included.
_DECOY_HASH = get_password_hash(secrets.token_urlsafe(16))


def _verified_blocking(password: str, stored: str) -> bool:
    """Whether `password` is the one `stored` hashes. One the hasher refuses (bcrypt past 72 bytes) is
    not, and is logged: a hasher that cannot load must not read as users mistyping."""
    try:
        ok: bool = verify_password(password, stored)
    except ValueError as exc:
        refused = type(exc).__qualname__
        logger.warning("password_check_refused", extra={"error": refused})
        return False
    return ok


def _issue_token(path: Path) -> tuple[str, str]:
    """(the current setup token, ""), creating it if no worker has yet, or ("", why there is none).

    Written to a private temporary file and then hard-linked into place, so a second worker either
    links first or reads a complete token: never an empty file mid-write."""
    staged = path.with_name(f"{path.name}.{secrets.token_hex(8)}")
    try:
        fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as exc:
        return "", (
            f"the token file cannot be created in {path.parent} ({exc.strerror}): set "
            "SETUP_TOKEN_FILE to a file in a writable directory"
        )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(secrets.token_urlsafe(32))
        os.link(staged, path)
    except FileExistsError:
        # another worker's token, or a file this process did not write (one a local user planted):
        # never replaced, so no two workers can each log a token of their own
        pass
    except OSError as exc:
        return "", (
            f"the token file cannot be written into place ({exc.strerror}): set "
            "SETUP_TOKEN_FILE to a file on a writable filesystem with hard links"
        )
    finally:
        staged.unlink(missing_ok=True)
    # read back through the check `/setup` applies, so the log never shows a token it refuses
    return _token_at(path)


_NOT_OWN = (
    "the token file is not this process's own private file (a regular file it owns that no "
    "other user can read): remove it and restart"
)


def _token_at(path: Path) -> tuple[str, str]:
    """(the token in `path`, "") or ("", why it holds none). Trusted only as a regular file (not a
    link, a pipe or a directory) of this process's user, private to it. Opened without blocking."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        why = f"the token file cannot be opened ({exc.strerror})"
        return "", f"{why}: remove it and restart"
    try:
        st = os.fstat(fd)
        # POSIX: a platform without owners checks the type only
        euid = getattr(os, "geteuid", None)
        if not (
            stat.S_ISREG(st.st_mode)
            and (euid is None or (st.st_uid == euid() and not st.st_mode & 0o077))
        ):
            return "", _NOT_OWN
        data = os.read(fd, 4096)
    except OSError as exc:
        why = f"the token file cannot be read ({exc.strerror})"
        return "", f"{why}: remove it and restart"
    finally:
        os.close(fd)
    try:
        token = data.decode("utf-8").strip()
    except UnicodeDecodeError:
        token = ""
    if not token:
        return "", "the token file holds no token: remove it and restart"
    return token, ""


def _read_token(path: Path) -> str:
    """The token `/setup` accepts: the one in `path` when it is trusted (`_token_at`), else ""."""
    return _token_at(path)[0]


def _discard_token(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:  # a file another user owns in a sticky temp directory
        logger.warning(
            "admin_setup_token_not_discarded",
            extra={"path": str(path), "error": exc.strerror},
        )


def _discard_setup_token(_session: object) -> None:
    _discard_token(SETUP_TOKEN_FILE)


class CookieResponse(Protocol):
    """The one thing the core asks of a response: to carry a cookie (Starlette's `Response` does)."""

    def set_cookie(
        self,
        key: str,
        value: str,
        *,
        max_age: int,
        path: str,
        secure: bool,
        httponly: bool,
        samesite: Literal["lax"],
    ) -> None: ...


# For the audit trail, never the visitor: whether this request's last `sign_in` met the lockout,
refused_by_lockout: ContextVar[bool] = ContextVar("refused_by_lockout", default=False)
# and the id of the account its login names, None for none.
aimed_at: ContextVar[str | None] = ContextVar("aimed_at", default=None)
# The device cookie this request's browser sent, whose other accounts' entries a new one keeps.
_devices_held: ContextVar[str | None] = ContextVar("_devices_held", default=None)


class AdminBootstrapCoreService:
    """First boot, `/setup`, recovery and the forced change. Transport-agnostic: the view, the CLI
    and the startup hook all call these methods; none of them opens a transaction here."""

    # the device cookie's name and lifetime, as the web seam sets it
    device_cookie_name = DEVICE_COOKIE_NAME
    device_cookie_max_age = DEVICE_COOKIE_MAX_AGE_SECONDS

    async def bootstrap(self, db: AsyncSession) -> BootstrapResult:
        """Startup's one call: the first admin from the environment, only while the user table is empty.
        Never raises for a bad seed; RuntimeError for this file's own settings (`configuration_problem`)."""
        problem = configuration_problem()
        if problem:
            raise RuntimeError(f"admin bootstrap: {problem}")
        await admin_bootstrap_crud.lock_first_boot(db)
        if await admin_bootstrap_crud.count_users(db) > 0:
            await asyncio.to_thread(_discard_token, SETUP_TOKEN_FILE)
            return self._logged(
                BootstrapResult(
                    BootstrapOutcome.USERS_EXIST,
                    "users exist: the INITIAL_ADMIN_* seed is ignored and /setup is closed",
                )
            )
        login, login_problem = _env_value(SEED_LOGIN)
        password, password_problem = _env_value(SEED_PASSWORD)
        problem = login_problem or password_problem
        if not (login or password or problem):
            return await self._open_setup(
                BootstrapOutcome.SETUP, "no INITIAL_ADMIN_* seed is configured"
            )
        if not problem and not (login and password):
            problem = f"set both {SEED_LOGIN} and {SEED_PASSWORD}"
        problem = (
            problem
            or login_policy_problem(login)
            or await _password_problem(db, password)
        )
        user: admin_bootstrap_crud.UserRow | None = None
        if not problem:
            try:
                user = await self._add_admin(
                    db, login, await _hash(password), must_change_password=True
                )
            except PasswordPolicyError as exc:
                problem = str(exc)
        if user is None:
            return await self._open_setup(BootstrapOutcome.SEED_REJECTED, problem)
        account = await self._set_up(db, user)
        return self._logged(
            BootstrapResult(
                BootstrapOutcome.SEEDED,
                f"seeded the first admin (account {account}) from INITIAL_ADMIN_*; "
                "they must change the password at first sign-in",
            )
        )

    @staticmethod
    async def _add_admin(
        db: AsyncSession, login: str, password_hash: str, *, must_change_password: bool
    ) -> admin_bootstrap_crud.UserRow:
        """The first admin's row, or a policy error for one the app's users table refuses."""
        try:
            return await admin_bootstrap_crud.add_admin(
                db, login, password_hash, must_change_password=must_change_password
            )
        except admin_bootstrap_crud.RefusedRowError as exc:
            logger.warning(
                "admin_row_refused", extra={"error": exc.kind, "where": exc.where}
            )
            raise PasswordPolicyError(str(exc)) from None

    @staticmethod
    async def _set_up(db: AsyncSession, user: admin_bootstrap_crud.UserRow) -> str:
        """The app's own set-up of the first admin, whose id this returns. Its error is never one the
        view answers as a refused form, whose request would commit the admin without its set-up."""
        account = str(admin_bootstrap_crud.identity_of(user))
        given = db.sync_session.get_transaction()
        async with admin_bootstrap_crud.errors_caught(db) as said:
            try:
                await after_admin_created(db, user)
                await admin_bootstrap_crud.count_users(db)  # raises if aborted
            except Exception as exc:
                said.insert(0, admin_bootstrap_crud.raised_at(exc))
        if db.sync_session.get_transaction() is not given:
            raise RuntimeError(
                "after_admin_created ended the transaction it was given: an admin may be "
                "left without its set-up"
            )
        if said:  # by type and line: the error's text can hold the login
            raise RuntimeError(
                f"after_admin_created failed: no admin was made ({said[0]})"
            ) from None
        return account

    async def setup_open(self, db: AsyncSession) -> bool:
        """`/setup` exists only while there are zero users. Once users exist the one-time token is
        discarded here, so it cannot claim the install again if its users are later removed."""
        users: int = await admin_bootstrap_crud.count_users(db)
        if users:
            await asyncio.to_thread(_discard_token, SETUP_TOKEN_FILE)
        return users == 0

    async def create_first_admin(
        self, db: AsyncSession, token: str, login: str, password: str
    ) -> None:
        """Create the first admin through `/setup`. Re-checks under the first-boot lock, in the
        caller's transaction, that there is still no user, then checks the one-time token."""
        await admin_bootstrap_crud.lock_first_boot(db)
        if await admin_bootstrap_crud.count_users(db) > 0:
            await asyncio.to_thread(_discard_token, SETUP_TOKEN_FILE)
            raise SetupClosedError
        expected = await asyncio.to_thread(_read_token, SETUP_TOKEN_FILE)
        submitted = token.strip()
        if (
            not expected
            or not _encodable(submitted)
            or not hmac.compare_digest(submitted.encode(), expected.encode())
        ):
            # no submitted field: the token was refused, so the login names no one, and a setup
            # form's login field can hold a password typed into the wrong box
            logger.warning("admin_setup_token_refused")
            raise SetupTokenError
        problem = login_policy_problem(login) or await _password_problem(db, password)
        if problem:
            raise PasswordPolicyError(problem)
        # The admin chose this password, so no forced change follows.
        user = await self._add_admin(
            db, login, await _hash(password), must_change_password=False
        )
        account = await self._set_up(db, user)
        # The token goes only once the admin row has landed: a failed transaction leaves it working, and
        # a landed one leaves none to claim the install with should its users later be removed.
        event.listen(db.sync_session, "after_commit", _discard_setup_token, once=True)
        logger.info("admin_setup_completed", extra={"user_id": account})

    async def reset_password(self, db: AsyncSession, login: str) -> str:
        """Give `login` a random temporary password, returned once, that must be changed at the next
        sign-in: the recovery CLI's, and an admin's reset of another user. The row is locked from its read
        to the end of the caller's transaction, so a change running meanwhile cannot overwrite it."""
        user = (
            await admin_bootstrap_crud.get_by_login_for_update(db, login)
            if _bindable(db, login)
            else None
        )
        if user is None:
            raise UnknownUserError(login)
        # the recovery channel's proof: the sign-in throttle checks this shape through the untrusted
        # lockout while the change is due, so a flood cannot keep the owner from recovering
        temporary = RECOVERY_PASSWORD_PREFIX + secrets.token_urlsafe(15)
        await admin_bootstrap_crud.set_password(
            db,
            user,
            await _hash(temporary),
            must_change_password=True,
            devices_revoked_at=datetime.now(UTC),
        )
        account = str(admin_bootstrap_crud.identity_of(user))
        logger.warning("password_reset_to_temporary", extra={"user_id": account})
        return temporary

    async def change_password(
        self, db: AsyncSession, login: str, current_password: str, new_password: str
    ) -> object:
        """A user's own change: the current password is required, checked under the lockout
        (`current_password_attempt`: a stolen session cannot guess it), the new one must differ
        from it, and the forced change clears. Every session ends (the caller signs the user in again).
        A new password the policy or the hasher refuses is refused before the lockout counts, and nothing
        refuses after the current one is looked at, not even a new one that hashes the same (a bcrypt that
        truncates at 72 bytes): it would answer a stolen session's guess.

        No change route is emitted, so the caller's handler owes: the login from the session, never
        the form; `CurrentPasswordLockedError` caught before its parent `CurrentPasswordError`, whose
        own text is empty; `PasswordPolicyError`, whose text is safe to show; `UnknownUserError`, for a
        login that names no user; signing the user in again, and trusting this browser again with
        `set_device_cookie(response, user)` on the user this returns (the change revoked every device
        cookie of the account); and a refusal that does not undo a durable count (the lockout's EDIT
        THIS). `password_policy_problem` runs before the lockout: never compare this user's own history
        there, or it answers guesses unthrottled.

        The lockout counts first, on an unlocked read. Then the row is read again, locked to the end of
        the caller's transaction, and the current password compared with that committed hash."""
        user = (
            await admin_bootstrap_crud.get_by_login_unlocked_not_for_sign_in(db, login)
            if _bindable(db, login)
            else None
        )
        if user is None:
            raise UnknownUserError(login)
        problem = await _password_problem(db, new_password)
        if not problem and new_password == current_password:
            problem = "the new password is the current one"
        if problem:
            raise PasswordPolicyError(problem)
        new_hash = await _hash(new_password)
        stored = admin_bootstrap_crud.password_hash_of(user)
        # counted before the comparison, so a locked login is refused without one, and before the
        # row lock, so a count committed in a transaction of its own is not waiting on this one
        locked = await current_password_attempt(db, login, stored)
        if locked:
            account = str(admin_bootstrap_crud.identity_of(user))
            logger.warning("password_change_locked", extra={"user_id": account})
            raise CurrentPasswordLockedError(locked)
        # the row again, locked: no set can land between this comparison and this change's write
        user = await admin_bootstrap_crud.get_by_login_for_update(db, login)
        if user is None:
            raise UnknownUserError(login)
        committed = admin_bootstrap_crud.password_hash_of(user)
        if not _encodable(current_password) or not await _verified(
            current_password, committed
        ):
            raise CurrentPasswordError
        await admin_bootstrap_crud.set_password(
            db,
            user,
            new_hash,
            must_change_password=False,
            devices_revoked_at=datetime.now(UTC),
        )
        await current_password_verified(db, login, stored)
        return user

    def device_cookie(self, user: object) -> str | None:
        """A new device cookie for `user`, whom `sign_in` just returned (`set_device_cookie` sets it), or None
        when device cookies are off or `user` is no user row. It holds one entry per account that signed in
        on this browser, joined by `~`: this one's, then the newest the request's own cookie held
        (`hold_devices`), so a second person's sign-in keeps the first one's trust. An entry is
        "<account>.<nonce>.<issued>.<signature>": `_device_owners`, a random nonce, the issue time in
        milliseconds and an HMAC-SHA256 over them (OWASP: "LOGIN,NONCE,SIGNATURE")."""
        key = _device_key()
        if key is None or not isinstance(user, admin_bootstrap_crud.UserRow):
            return None
        owners = _device_owners(key, admin_bootstrap_crud.identity_of(user))
        issued = int(time.time() * 1000)
        after = _cut_off_seconds(admin_bootstrap_crud.devices_valid_after(user))
        if after is not None:
            # strictly after the account's last password set, in the cookie's milliseconds, as a
            # session is stamped after its cut-off: a cookie minted in the same millisecond as the set
            # (the change that just signed this browser in again) is not revoked by it
            issued = max(issued, math.floor(after * 1000) + 1)
        payload = f"{owners[0]}.{secrets.token_urlsafe(24)}.{issued}"
        others = [
            f"{signed}.{_device_signature(key, _KEPT + signed)}"
            for who, _, _, signed, _ in _device_entries(key, _devices_held.get())
            if who not in owners
        ]
        mine = f"{payload}.{_device_signature(key, payload)}"
        return "~".join([mine, *others[: _DEVICE_ACCOUNTS - 1]])

    @staticmethod
    def hold_devices(device: str | None) -> None:
        """Remember the request's DEVICE_COOKIE_NAME cookie, whose other accounts the next device cookie
        of this request keeps. `sign_in` does it with its `device`, and the view's
        `forced_change_redirect` for a password change; a change route behind neither calls it first."""
        _devices_held.set(device)

    def set_device_cookie(self, response: CookieResponse, user: object) -> None:
        """Set on `response` the device cookie for `user`, whom `sign_in` or `change_password` just
        returned. A login calls it on the response it RETURNS (FastAPI drops an injected `response`'s
        cookies when the route returns one of its own), and so does the handler that signs the user in
        again after a password change. None sets nothing, and so do device cookies that are off."""
        if user is not None and not isinstance(user, admin_bootstrap_crud.UserRow):
            raise TypeError("set_device_cookie takes the user row `sign_in` returned")
        cookie = self.device_cookie(user)
        if cookie:
            response.set_cookie(
                DEVICE_COOKIE_NAME,
                cookie,
                max_age=DEVICE_COOKIE_MAX_AGE_SECONDS,
                path="/",
                secure=True,
                httponly=True,
                samesite="lax",
            )

    async def sign_in(
        self,
        db: AsyncSession,
        login: str,
        password: str,
        *,
        client: str | None = None,
        device: str | None | _NoDevice = _NO_DEVICE,
    ) -> admin_bootstrap_crud.UserRow | None:
        """THE sign-in (FLEET-ADMIN-BOOTSTRAP-STANDARD): the user whose `login` and `password` match,
        or None. The login handler calls it before any other database work of the request, issues the
        session only on the user it returns, in the same transaction, and answers None with one generic
        failure, whatever the cause. It never raises for a refusal and never locks an account.

        The password is checked on an unlocked read, so a wrong one takes no lock. Only on a match is the
        row read again through `get_by_login_for_update`, locked to the end of the caller's transaction,
        and returned only if its stored hash is still the one that matched and the crud's `may_sign_in`
        passes. Every password set takes the same lock: one that landed after the check changed the hash,
        and one that comes later waits for this transaction and ends the session the caller issues here.

        Each attempt first reserves a slot in the sign-in throttle (its EDIT THIS) and waits for it, or
        is refused unchecked (None) when its schedule is full past the throttle's horizon. The schedule
        is the account's for `client`, the visitor's address: `request.client.host` on a server that
        trusts exactly its proxy's pinned address (FLEET-RATE-LIMIT-STANDARD §1.3). `device` is the
        request's DEVICE_COOKIE_NAME cookie (None when it sent none): passing it runs the device-cookie
        protocol. An unknown login and a locked account cost what a wrong password costs, against a
        decoy hash (`password_needs_rehash` keeps every stored hash at that cost; `--playbook
        admin-bootstrap` names the step for accounts that never sign in). An attempt still running after
        SIGN_IN_HOLD_SECONDS is refused. The read that finds the account ends before the attempt waits,
        which expires what the caller loaded on `db`: so this comes before its other database work."""
        self.hold_devices(None if isinstance(device, _NoDevice) else device)
        began = not db.in_transaction()
        typed = _encodable(password)
        bindable = _bindable(db, login) and len(login) <= _MAX_LOGIN
        user = (
            await admin_bootstrap_crud.get_by_login_unlocked_not_for_sign_in(db, login)
            if bindable
            else None
        )
        if user is None:
            stored = _DECOY_HASH
            key = (
                f"login:{admin_bootstrap_crud.login_key(login)}"
                if bindable
                else "login:<unreadable>"
            )
            digest = hashlib.sha256(key.encode()).digest()
            shared = f"nobody:x{int.from_bytes(digest[:4]) % SIGN_IN_NOBODY_KEYS}"
            user_id: object = None
        else:
            stored = admin_bootstrap_crud.password_hash_of(user)
            user_id = admin_bootstrap_crud.identity_of(user)
            shared = f"account:{user_id}"
            # the hash's digest, not its text: hashes of one scheme share a long prefix
            key = f"user:{user_id}:" + (
                hashlib.sha256(stored.encode()).hexdigest()[:16]
                if isinstance(stored, str) and stored
                else "none"
            )
        bucket = None if client is None else _client_bucket(client)
        if bucket is not None:
            key = f"{key}|{bucket}"
        aimed_at.set(None if user is None else str(user_id))
        # the protocol's count: one per trusted cookie, else `shared`: one for every untrusted client of the
        # account (by its id, so a new hash keeps it), or one the logins that do not exist share
        counted: str | None = None
        trusted = last = False
        if not isinstance(device, _NoDevice):
            # a login that does not exist takes the same steps, for an account no entry is for
            cut_off = user and admin_bootstrap_crud.devices_valid_after(user)
            entry = _device_nonce(device, user_id, cut_off)
            trusted = entry is not None
            counted = shared if entry is None else f"device:{entry[0]}"
            # any account but the last person's waits as an unknown login does: their guesses do not find it
            last = entry is not None and entry[1]
        # whatever ends the attempt from here on, a cancellation at any await too, ends its hold with it
        hold = _Hold(counted)
        matched = False
        change_due = user is not None and admin_bootstrap_crud.password_change_required(
            user
        )
        if began and db.in_transaction():
            # only the read above: free its connection before a wait for a store, a slot or the hasher
            await db.rollback()
        try:
            async with asyncio.timeout(SIGN_IN_HOLD_SECONDS) as limit:
                down = False
                try:
                    held = await hold.take()
                except _StoreError:
                    # refused at the cost of a login that does not exist, which it must not tell apart
                    logger.exception("sign_in_count_store_failed")
                    held, down = False, True
                recovering = (
                    counted is not None
                    and not held
                    and not trusted
                    and change_due
                    and typed
                    and _RECOVERY_SHAPE.fullmatch(password) is not None
                )
                locked_out = counted is not None and not (held or recovering or down)
                refused_by_lockout.set(locked_out and user is not None)
                # a locked account gets the wait and the check a login that does not exist gets
                shut = down or locked_out
                if locked_out and last:
                    # its cookie's own lockout: refused unchecked, booking no per-address slot
                    wait = SIGN_IN_MAX_DELAY_SECONDS + 1.0
                elif last:
                    wait = 0.0  # exempt from the per-address schedules
                else:
                    wait = await sign_in_reserve(db, key)
                    if began and db.in_transaction():
                        # a schedule kept in the database: its booking stays, its connection goes
                        await db.commit()
                if not await self._waited(db, key, wait):
                    await hold.end(failed=False)  # refused before its check
                    return None
                real = isinstance(stored, str) and bool(stored)
                right = await _verified(
                    password if typed else "",
                    stored if real and not shut else _DECOY_HASH,
                )
                matched = user is not None and typed and real and right and not shut
            if matched:
                # a store that fails now keeps no one out: the hold stops counting by its age
                await self._ended(hold, failed=False)
            else:
                # OWASP: register the failed attempt
                await hold.end(failed=True)
        except BaseException as exc:
            slow = isinstance(exc, TimeoutError) and limit.expired()
            # a guess the count holds, unless its password had matched, or it ran out of time before its
            # answer: that told the guesser nothing, and must not count the owner on a loaded host out
            await self._ended(hold, failed=not matched and not slow)
            if slow:
                logger.warning("sign_in_refused_slow")
                return None
            if isinstance(exc, _StoreError):
                # refused as a wrong password: raised, it would tell the logins that exist
                logger.exception("sign_in_count_store_failed")
                return None
            raise
        if not matched:
            return None
        # cleared BEFORE the lock: no EDIT THIS code runs between the locked re-read and the caller's
        # issue, where a commit would end it
        try:
            # a caller that had begun a transaction keeps it whatever a clear does in it
            async with (
                asyncio.timeout(SIGN_IN_STEP_SECONDS),
                db.begin_nested() if db.in_transaction() else contextlib.nullcontext(),
            ):
                await sign_in_cleared(db, key)
                if counted is not None:
                    await sign_in_count_cleared(db, shared)
                    if trusted:
                        await sign_in_count_cleared(db, counted)
        except Exception:
            # the counts keep their failures, and the right password still signs in
            logger.warning("sign_in_clear_failed", exc_info=True)
            if began and db.in_transaction():
                # a clear that failed in the database leaves the session unusable until this
                await db.rollback()
        locked = await admin_bootstrap_crud.get_by_login_for_update(db, login)
        if (
            locked is None
            or admin_bootstrap_crud.identity_of(locked) != user_id
            or admin_bootstrap_crud.password_hash_of(locked) != stored
            or not admin_bootstrap_crud.may_sign_in(locked)
        ):
            return None
        if password_needs_rehash(stored):
            await admin_bootstrap_crud.rehash(db, locked, await _hash(password))
        return locked

    async def _waited(self, db: AsyncSession, key: str, wait: float) -> bool:
        """Wait for the attempt's slot; False when its schedule is full past the horizon, and the
        attempt is refused unchecked, as a wrong password."""
        if wait > SIGN_IN_MAX_DELAY_SECONDS:
            logger.warning(
                "sign_in_refused_throttled", extra={"delay_seconds": round(wait, 3)}
            )
            return False
        if wait > 0:
            logger.warning("sign_in_throttled", extra={"delay_seconds": round(wait, 3)})
            try:
                await asyncio.sleep(wait)
            except asyncio.CancelledError:
                try:
                    async with asyncio.timeout(SIGN_IN_STEP_SECONDS):
                        await sign_in_released(db, key)  # the client went away
                except Exception:  # never in the cancellation's place
                    logger.warning("sign_in_release_failed", exc_info=True)
                raise
        return True

    @staticmethod
    async def _ended(hold: _Hold, *, failed: bool) -> None:
        """End the hold of an attempt that is already raising: a store that fails here is logged, never
        raised in its place, and the hold stops counting by its age."""
        try:
            await hold.end(failed=failed)
        except Exception:
            logger.warning("sign_in_count_step_failed", exc_info=True)

    async def needs_password_change(self, db: AsyncSession, login: str) -> bool:
        """True while `login` is on a seeded or reset password, and for one that cannot be looked up."""
        if not _bindable(db, login):
            return True
        user = await admin_bootstrap_crud.get_by_login_unlocked_not_for_sign_in(
            db, login
        )
        return user is not None and admin_bootstrap_crud.password_change_required(user)

    async def _open_setup(
        self, outcome: BootstrapOutcome, detail: str
    ) -> BootstrapResult:
        token, problem = await asyncio.to_thread(_issue_token, SETUP_TOKEN_FILE)
        if not token:
            logger.warning(
                "admin_setup_token_unavailable",
                extra={
                    "path": str(SETUP_TOKEN_FILE),
                    "detail": f"every /setup token is refused: {problem}",
                },
            )
            return self._logged(BootstrapResult(outcome, detail))
        return self._logged(BootstrapResult(outcome, detail, token))

    @staticmethod
    def _logged(result: BootstrapResult) -> BootstrapResult:
        """Startup logs which path ran. The token is logged ON PURPOSE: reading the server log is
        the proof of ownership that claims an exposed, empty instance."""
        if result.setup_token is None:
            logger.info(
                "admin_bootstrap",
                extra={"outcome": result.outcome.value, "detail": result.detail},
            )
        else:
            logger.warning(
                "admin_bootstrap",
                extra={
                    "outcome": result.outcome.value,
                    "detail": result.detail,
                    "setup": f"open /setup and enter the token {result.setup_token}",
                },
            )
        return result
