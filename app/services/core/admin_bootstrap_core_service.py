# luxarch:admin-bootstrap asset v12 - DO NOT edit this marker line; it is how repo.emitted_assets_current knows your copy is current. Re-emit with `luxarch --emit admin-bootstrap`.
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

Wiring, four lines in code you own:

- the app's lifespan awaits `bootstrap_on_startup()` from `app.cli` (it owns its own transaction:
  list `app/cli.py` in `[allowlist].non_request_files`);
- the app includes `admin_bootstrap_router.router`;
- the login handler signs in through `AdminBootstrapCoreService().sign_in(db, login, password)` and
  issues the session only when it returns a user, then sends that user to
  `AdminBootstrapViewService().login_destination(...)`; the login page goes to
  `login_page_redirect(...)` while there are no users;
- the app's authentication redirects every request to `forced_change_redirect(...)` when it returns a
  path (v3), so a seeded or reset account reaches only the change form and logout.

The sign-in is `sign_in` (v11), and only it: the login handler calls it and issues the session only
on the user it returns, in the same request transaction. See its docstring.

## What runs, in order

1. **Startup.** Inside one transaction, under a lock: if the user table has ANY row, nothing is
   seeded, the setup token is discarded, and the log says so. Otherwise the seed runs if
   `INITIAL_ADMIN_EMAIL` (or `INITIAL_ADMIN_USERNAME`, per LOGIN_KIND) and `INITIAL_ADMIN_PASSWORD` (or `INITIAL_ADMIN_PASSWORD_FILE`, for Docker
   secrets) are set: the admin is created with `must_change_password` set. A missing, partial or
   rejected seed never stops startup. It logs why and opens `/setup` instead, with a one-time token
   printed in the log.
2. **`/setup`.** Exists only while there are zero users (404 afterwards). It re-checks that under
   the same lock, inside the transaction that creates the admin, and compares the submitted token
   in constant time. The route is rate-limited.
3. **Recovery.** `docker compose exec app python -m app.cli reset-password <login>` prints a random
   temporary password once and sets `must_change_password`. Shell access is the proof of ownership;
   there is no email dependency.
4. **Sign-in.** `login_destination` sends a user whose `must_change_password` is set to the change
   form before anything else, and the app's authentication calls `forced_change_redirect` on every
   request so that user reaches nothing else until they change it.

v3, from adopters' adversarial passes: the app's own password policy is consulted
(`password_policy_problem`), a change to the current password is refused, a password the hasher
refuses (bcrypt past 72 bytes) is a policy error on `/setup` and a change, not a 500, a login longer
than 254 characters is refused before it reaches a column, every password set ends the user's
sessions (the crud's `_end_sessions`; a user's own change signs them in again with a fresh cookie),
and `/setup` no longer deletes the token inside its transaction: a commit that failed left `/setup`
open with no token that worked. The token is discarded once the transaction that created the admin
commits, and wherever users are seen to exist (`setup_open`).
The forced change is enforced on every request by the view's `forced_change_redirect`, called from
the app's authentication, not only at the login redirect.

Text UTF-8 cannot encode (a lone surrogate) is refused as the wrong value of its field, never raised
as an encoding error. A client reaches one by naming a form charset (`charset=unicode_escape`), the
environment and the command line through bytes that are not UTF-8. A setup token holding one is a
wrong token (403, `admin_setup_token_refused`), a login or password holding one is a policy error,
a current password holding one is wrong, and a seed file that is not UTF-8 is a rejected seed. A
login the database's driver cannot bind (a lone surrogate; NUL on PostgreSQL, which SQLite
stores) signs in as nobody, and the forced-change check fails closed on it. A new login (the seed, `/setup`) holding any control character
(NUL, which PostgreSQL refuses in text, a newline) is a policy error, and a password the hasher refuses to CHECK
(bcrypt past 72 bytes) is a wrong current password or a refused new one, as one it refuses to hash
is. A seed file written with a byte-order mark seeds the login after it.

The setup token file is trusted only as this process's own private file: a regular file, not a
link, a pipe or a directory, owned by its user, unreadable by others. While one that is not (another
local user planted it in a shared temp directory before first boot) holds the path, `/setup`
refuses every token and the log says `admin_setup_token_unavailable`, with the path and what to
do: remove a file that is not this process's own, or move `SETUP_TOKEN_FILE` off a filesystem
without hard links.

Every password set (a recovery reset, a change) reads the user's row through the crud's
`get_by_login_for_update`, which locks it until the caller's transaction ends, so two sets never
interleave; hashing and checking a password run on a worker thread, off the event loop.

v5: a change's current-password check runs under a lockout (`current_password_attempt` before the
comparison, `current_password_verified` after a match; EDIT THIS points both at the login's own
counter). Without it, whoever held a stolen session cookie could guess the password without limit,
and the right guess both changed it and ended the owner's other sign-ins. A locked login raises
`CurrentPasswordLockedError`, a `CurrentPasswordError` whose message is safe to show.

v9: the login policy is public (`login_policy_problem`), so an app's own user forms hold a new or
renamed login to the policy the seed and `/setup` enforce.

v11: the sign-in is the asset's (`sign_in`). Each app wrote its own, and one that checked the password
on an unlocked read kept its session through a recovery reset. The crud's unlocked read is renamed
`get_by_login_unlocked_not_for_sign_in`, so no sign-in path is left to pick but this one.

What is deliberately absent: an environment password applied on every boot. Once a user exists the
database is authoritative. Re-applying the environment silently reverts the owner's own change.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import re
import secrets
import stat
import tempfile
import time
import unicodedata
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

# isort: split
# --- EDIT THIS: the crud module and your password hashing (fleet homes shown).
from app.crud import admin_bootstrap_crud
from app.utils.password_hash import hash_password as get_password_hash
from app.utils.password_hash import verify_password

logger = logging.getLogger(__name__)

# --- EDIT THIS: the shortest password the seed, /setup and a change accept.
MIN_PASSWORD_LENGTH = 12


# --- EDIT THIS: the app's own password policy, after the length check: a message for a password it
# refuses, "" for one it accepts. Point it at the rules every later change of the account must meet,
# so the first admin (the most privileged account) cannot be created with a password they refuse.
# dropped-input: this app's whole policy is MIN_PASSWORD_LENGTH, checked before this runs and by (added 2026-10-30)
# every user form (users_view_service), so there is nothing further to judge the password by
async def password_policy_problem(db: AsyncSession, password: str) -> str:
    return ""


# --- EDIT THIS: the lockout on a change's current-password check, so a stolen session cannot guess
# the password it would change. `current_password_attempt` counts one check BEFORE the password is
# compared and returns a message while the account is locked (the change is refused unchecked), ""
# to go on; `current_password_verified` runs once the current password matched. Both get the login
# the caller named and the account's stored hash: count per ACCOUNT, never per spelling of the
# login (a case-insensitive lookup reaches one row through many spellings). The default keeps its
# own count in this process (CHANGE_ATTEMPTS checks per CHANGE_WINDOW_SECONDS), keyed on the stored
# hash, so a recovery reset (a new hash) starts a fresh count. Point both at the counter your
# login's lockout keeps for that user, so the two share one threshold and every worker sees it.
# `current_password_attempt` runs BEFORE the change locks the user's row. A count written through
# `db` is in the request's transaction, and a wrong guess raises: if that reaches `get_db`, the
# rollback takes the count with it and the account never locks. So either count in a transaction of
# your own that commits here, as a login's lockout does to survive its own raised error, or catch
# the refusal in the view, inside the request, and test that it locks.
# `current_password_verified` runs AFTER the lock, while the change holds the row (and on SQLite the
# database's write lock): clear the count through `db`, in the request's transaction. A transaction
# of its own would wait on this one, which is waiting on it.
CHANGE_ATTEMPTS = 5
CHANGE_WINDOW_SECONDS = 900.0


# --- EDIT THIS: the default change counter's store, this process's memory (account's stored hash ->
# monotonic times of its checks). Replace it with your shared store (the database, a cache).
_change_checks: dict[str, list[float]] = {}


# --- EDIT THIS: count one change check; a message while the account is locked, "" to go on.
async def current_password_attempt(db: AsyncSession, login: str, stored: str) -> str:
    now = time.monotonic()
    recent = [
        t for t in _change_checks.get(stored, []) if now - t < CHANGE_WINDOW_SECONDS
    ]
    if len(recent) >= CHANGE_ATTEMPTS:
        _change_checks[stored] = recent
        return "too many wrong current passwords: try again later"
    _change_checks[stored] = [*recent, now]
    return ""


# --- EDIT THIS: the current password matched: clear the account's count.
async def current_password_verified(db: AsyncSession, login: str, stored: str) -> None:
    _change_checks.pop(stored, None)


# --- EDIT THIS: the sign-in throttle (v11), its own counter, separate from the change's: failed
# sign-ins never refuse a signed-in owner's change. It never locks an account. Each attempt RESERVES
# a slot for its key before its password is checked: the first SIGN_IN_FREE_ATTEMPTS in
# SIGN_IN_WINDOW_SECONDS go at once, and each one after waits SIGN_IN_DELAY_SECONDS more than the
# one before it (doubling, at most SIGN_IN_MAX_DELAY_SECONDS), and no attempt is ever scheduled more
# than SIGN_IN_MAX_DELAY_SECONDS ahead, so a burst of concurrent guesses gets
# no more checks than the same guesses sent one by one. The right password then still signs in, and
# a success clears the key. The key (`sign_in_reserve`'s `key`) is the account's id and the first
# characters of its stored hash's SHA-256 for a known login, the login as the crud's `login_key`
# reads it (as the lookup compares it) for an unknown one, and one
# shared bucket for a login too long for the login policy or one the database cannot bind: a recovery
# reset (a new hash) gives the account a new key in every process, the CLI's included. The default
# store is this process's memory, bounded (expired keys are swept on each reservation, and past
# SIGN_IN_MAX_KEYS the oldest go), and an attempt whose client goes away while it waits gives its
# slot back (`sign_in_released`); point `sign_in_reserve`, `sign_in_released` and `sign_in_cleared`
# at a store every worker shares (the database, a cache) to throttle across workers.
SIGN_IN_FREE_ATTEMPTS = 5
SIGN_IN_WINDOW_SECONDS = 900.0
SIGN_IN_DELAY_SECONDS = 1.0
SIGN_IN_MAX_DELAY_SECONDS = 30.0
SIGN_IN_MAX_KEYS = 10_000


def _sign_in_gap(count: float) -> float:
    """How much later than the attempt numbered `count` the next one for its key may be checked."""
    over = count - SIGN_IN_FREE_ATTEMPTS
    if over <= 0:
        return 0.0
    gap: float = min(
        SIGN_IN_DELAY_SECONDS * 2.0 ** (over - 1), SIGN_IN_MAX_DELAY_SECONDS
    )
    return gap


# --- EDIT THIS: the default sign-in store, this process's memory, oldest use first: key ->
# [attempts in the window, the next free slot, the last attempt] (monotonic times).
_sign_in_failures: dict[str, list[float]] = {}


# --- EDIT THIS: reserve this attempt's slot for `key` and return the seconds to wait for it.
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
    count += 1
    # never more than the cap ahead: guesses that hung up must not queue the owner behind them
    cap = now + SIGN_IN_MAX_DELAY_SECONDS
    slot = min(max(now, next_free), cap)
    _sign_in_failures[key] = [count, min(slot + _sign_in_gap(count), cap), now]
    while len(_sign_in_failures) > SIGN_IN_MAX_KEYS:
        del _sign_in_failures[next(iter(_sign_in_failures))]
    return slot - now


# --- EDIT THIS: an attempt for `key` gave up while it waited (its client went away): give its slot
# back, so it holds no later attempt up.
async def sign_in_released(db: AsyncSession, key: str) -> None:
    entry = _sign_in_failures.get(key)
    if entry is None:
        return
    now = time.monotonic()
    entry[1] = max(now, entry[1] - _sign_in_gap(int(entry[0])))
    entry[0] = max(entry[0] - 1, 0.0)


# --- EDIT THIS: `key` signed in: clear its count.
async def sign_in_cleared(db: AsyncSession, key: str) -> None:
    _sign_in_failures.pop(key, None)


# --- EDIT THIS: whether a stored hash was made at an older cost (or another algorithm) and should be
# replaced on the next successful sign-in: passlib's `pwd_context.needs_update(stored)`, argon2's
# `PasswordHasher().check_needs_rehash(stored)`. False never rehashes.
def password_needs_rehash(stored: str) -> bool:
    return False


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
# The longest address SMTP carries (RFC 5321): a longer login would overflow the user table's column
# inside the insert, and the failing statement's parameters (the hash among them) reach the log.
_MAX_LOGIN = 254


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


def _bindable(db: AsyncSession, text: str) -> bool:
    """Whether this database's driver can bind `text` as a query parameter: UTF-8 can encode it,
    and on PostgreSQL it holds no NUL (PostgreSQL refuses NUL in text; SQLite stores it). No row's
    login is anything else, so a login that cannot be bound is nobody's."""
    if not _encodable(text):
        return False
    return "\x00" not in text or db.get_bind().dialect.name != "postgresql"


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
    """The login policy the seed and `/setup` hold a new login to: a message for a login it refuses,
    "" for one it accepts. Public so that every other place the app creates or renames a login (an
    admin's user form, a sign-up) holds it to this one policy rather than a copy that drifts; an app
    that keeps logins stored before it adopted the policy calls it for new and renamed logins only."""
    shape = _LOGIN_SHAPE.get(LOGIN_KIND)
    if shape is None:
        return f"LOGIN_KIND is {LOGIN_KIND!r}, not 'email' or 'username'"
    if len(login) > _MAX_LOGIN:
        return f"the login is longer than {_MAX_LOGIN} characters"
    if not _encodable(login):
        return "the login holds a character UTF-8 cannot encode"
    if any(unicodedata.category(c) == "Cc" for c in login):
        return "the login holds a control character"
    if shape.match(login):
        return ""
    return (
        "the login is not an email address"
        if LOGIN_KIND == "email"
        else "the login is not a username (letters, digits, '.', '_' or '-', up to 64)"
    )


async def _password_problem(db: AsyncSession, password: str) -> str:
    if not _encodable(password):
        return "the password holds a character UTF-8 cannot encode"
    if "\x00" in password:  # bcrypt's key repeats: `g\\0g` hashes the same as `g`
        return "the password holds a NUL character"
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"the password is shorter than {MIN_PASSWORD_LENGTH} characters"
    return await password_policy_problem(db, password)


async def _hash(password: str) -> str:
    """`_hash_blocking` on a worker thread: a hash takes tens of milliseconds, and on the event loop
    every other request waits them out."""
    return await asyncio.to_thread(_hash_blocking, password)


async def _verified(password: str, stored: str) -> bool:
    """`_verified_blocking` on a worker thread, for the same reason as `_hash`."""
    return await asyncio.to_thread(_verified_blocking, password, stored)


def _hash_blocking(password: str) -> str:
    """The hash, or PasswordPolicyError when the hasher refuses the password (length, encoding)."""
    try:
        hashed: str = get_password_hash(password)
    except ValueError as exc:
        # Logged too: a hasher that cannot load refuses every password, and that must not read only
        # as the user's input.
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
    """Whether `password` is the one `stored` hashes. One the hasher refuses to check (bcrypt past
    72 bytes raises ValueError) is not: every stored hash came from a password it accepted. The
    refusal is logged, because a hasher that cannot load (a passlib backend that does not match
    its bcrypt) refuses every password, and that must not read as users mistyping."""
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
        # Another worker's token, or a file this process did not write (one another local user
        # planted in a shared temp directory would be a token they know): never replaced, so no
        # two workers can each log a token of their own.
        pass
    except OSError as exc:
        return "", (
            f"the token file cannot be written into place ({exc.strerror}): set "
            "SETUP_TOKEN_FILE to a file on a writable filesystem with hard links"
        )
    finally:
        staged.unlink(missing_ok=True)
    # Read back through the same check `/setup` applies, so the log never shows a token it refuses.
    return _token_at(path)


_NOT_OWN = (
    "the token file is not this process's own private file (a regular file it owns that no "
    "other user can read): remove it and restart"
)


def _token_at(path: Path) -> tuple[str, str]:
    """(the token in `path`, "") or ("", why it holds none). Trusted only as a regular file (not a
    link, a pipe or a directory) this process's user owns that no other user can read or write.
    Opened without blocking, so a pipe planted at the path cannot hang the caller."""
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


class AdminBootstrapCoreService:
    """First boot, `/setup`, recovery and the forced change. Transport-agnostic: the view, the CLI
    and the startup hook all call these methods; none of them opens a transaction here."""

    async def bootstrap(self, db: AsyncSession) -> BootstrapResult:
        """Startup's one call. Seeds the first admin from the environment only while the user table
        is empty, and otherwise says why not. Never raises for a bad seed."""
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
        password_hash = ""
        if not problem:
            try:
                password_hash = await _hash(password)
            except PasswordPolicyError as exc:
                problem = str(exc)
        if problem:
            return await self._open_setup(BootstrapOutcome.SEED_REJECTED, problem)
        await admin_bootstrap_crud.add_admin(
            db, login, password_hash, must_change_password=True
        )
        return self._logged(
            BootstrapResult(
                BootstrapOutcome.SEEDED,
                f"seeded the first admin {login} from INITIAL_ADMIN_*; "
                "they must change the password at first sign-in",
            )
        )

    async def setup_open(self, db: AsyncSession) -> bool:
        """`/setup` exists only while there are zero users. Once users exist the one-time token is
        discarded here, so a token from an earlier empty state cannot claim the install again if its
        users are later removed (`/setup` itself leaves it until its transaction has landed)."""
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
        await admin_bootstrap_crud.add_admin(
            db, login, await _hash(password), must_change_password=False
        )
        # The token goes only once the admin row has landed: a failed transaction leaves it working
        # (v2 deleted it first, so a retry got 403 until a restart), a landed one leaves no token from
        # this empty state to claim the install with should its users later be removed.
        event.listen(db.sync_session, "after_commit", _discard_setup_token, once=True)
        logger.info("admin_setup_completed", extra={"login": login})

    async def reset_password(self, db: AsyncSession, login: str) -> str:
        """Give `login` a random temporary password, returned once, that must be changed at the next
        sign-in. The recovery CLI calls this; so may an admin's reset-another-user route, with a
        login someone typed: one the driver cannot bind (a lone surrogate, NUL on PostgreSQL) is
        nobody, never a query that fails inside the driver. The user's row is locked from its read to
        the end of the caller's transaction, so a change running meanwhile cannot overwrite it."""
        user = (
            await admin_bootstrap_crud.get_by_login_for_update(db, login)
            if _bindable(db, login)
            else None
        )
        if user is None:
            raise UnknownUserError(login)
        temporary = secrets.token_urlsafe(15)
        await admin_bootstrap_crud.set_password(
            db, user, await _hash(temporary), must_change_password=True
        )
        logger.warning("password_reset_to_temporary", extra={"login": login})
        return temporary

    async def change_password(
        self, db: AsyncSession, login: str, current_password: str, new_password: str
    ) -> None:
        """A user's own change: the current password is required, checked under the lockout
        (`current_password_attempt`: a stolen session cannot guess it), the new one must differ
        from it, and the forced change clears. Every session ends (the caller signs the user in again).
        A new password the policy or the hasher refuses is refused before the lockout counts and
        before the current one is looked at, and nothing refuses after it: a stolen session cannot test
        a guess without changing the password. A new password that only hashes the same as the current
        one (a bcrypt that truncates at 72 bytes) is taken, a forced change included: refusing it would
        answer the guess. The count clears only once the write has worked.

        No change route is emitted, so the caller's handler owes: the login from the session, never
        the form; `CurrentPasswordLockedError` caught before its parent `CurrentPasswordError`, whose
        own text is empty, so the handler supplies the words; `PasswordPolicyError`, whose text is safe
        to show; signing the user in again; and a refusal that does not undo a durable count (the
        lockout's EDIT THIS). `password_policy_problem` runs before the lockout, so a policy comparing
        against this user's own history would answer guesses unthrottled: never compare it there.

        The lockout counts first, on an unlocked read of the row. Then the row is read again, locked
        to the end of the caller's transaction, and the current password is compared with that
        committed hash: a recovery reset or another change that landed meanwhile is seen, one that
        comes later waits, and nothing this change writes overwrites a set it never saw. A login
        the driver cannot bind (a lone surrogate, NUL on PostgreSQL), which no row holds, is nobody;
        every other login, NUL included where the database stores it, is looked up."""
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
            logger.warning("password_change_locked", extra={"login": login})
            raise CurrentPasswordLockedError(locked)
        # the row again, locked: the current password is compared with the hash that is committed
        # now, and no set can land between that comparison and this change's write
        user = await admin_bootstrap_crud.get_by_login_for_update(db, login)
        if user is None:
            raise UnknownUserError(login)
        committed = admin_bootstrap_crud.password_hash_of(user)
        if not _encodable(current_password) or not await _verified(
            current_password, committed
        ):
            raise CurrentPasswordError
        await admin_bootstrap_crud.set_password(
            db, user, new_hash, must_change_password=False
        )
        await current_password_verified(db, login, stored)

    async def sign_in(
        self, db: AsyncSession, login: str, password: str
    ) -> admin_bootstrap_crud.UserRow | None:
        """THE sign-in (FLEET-ADMIN-BOOTSTRAP-STANDARD): the user whose `login` and `password` match,
        or None. The login handler calls it before any other database work of the request and
        issues the session only on the user it returns, in the same request transaction, then sends
        that user to the view's `login_destination`. On None it answers one generic failure ("wrong
        login or password"), whatever the cause. It never raises for a refusal and never locks an
        account.

        The password is checked on an unlocked read: an unknown login or a wrong password takes no
        lock, so neither queues on a row nor holds the database's write lock. Only on a match is the
        row read again through `get_by_login_for_update`, locked to the end of the caller's
        transaction, and the user is returned only if its stored hash is still the one that matched
        and the crud's `may_sign_in` still passes (the user model's `is_active`). Every password set
        takes the same lock, so a recovery reset or a change that landed after the check changes the
        hash and the sign-in is refused, and one that arrives later waits for this transaction and
        its cut-off ends the session the caller issues here.

        Each attempt first reserves a slot in the sign-in throttle (its EDIT THIS) and waits for
        it; while it waits it holds no connection when it began the request's transaction itself
        (it ends that transaction, which holds only its own read). An unknown login is checked
        against a decoy hash made at import, by the current hasher, so it costs what a wrong
        password costs; the answer's timing is uniform once every stored hash is at the current
        scheme and cost (`password_needs_rehash` replaces an older one on each successful sign-in;
        `--playbook admin-bootstrap` names the step for accounts that never sign in)."""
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
            user_id: object = None
        else:
            stored = admin_bootstrap_crud.password_hash_of(user)
            user_id = admin_bootstrap_crud.identity_of(user)
            # the hash's digest, not its text: hashes of one scheme share a long prefix
            key = f"user:{user_id}:" + (
                hashlib.sha256(stored.encode()).hexdigest()[:16]
                if isinstance(stored, str) and stored
                else "none"
            )
        wait = await sign_in_reserve(db, key)
        if wait > 0:
            logger.warning("sign_in_throttled", extra={"delay_seconds": round(wait, 3)})
            if began and db.in_transaction():
                # this transaction holds only the read above: free its connection
                await db.rollback()
            try:
                await asyncio.sleep(wait)
            except asyncio.CancelledError:
                await sign_in_released(
                    db, key
                )  # the client went away: its slot goes back
                raise
        real = isinstance(stored, str) and bool(stored)
        matched = await _verified(
            password if typed else "", stored if real else _DECOY_HASH
        )
        if user is None or not typed or not real or not matched:
            return None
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
        await sign_in_cleared(db, key)
        return locked

    async def needs_password_change(self, db: AsyncSession, login: str) -> bool:
        """True while `login` is still on a seeded or reset password. A login the driver cannot
        bind (a lone surrogate, NUL on PostgreSQL) cannot be looked up, so the answer fails
        closed: the change form, not every page."""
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
