"""The secret sessions and device cookies are signed under.

WEB_SESSION_SECRET when it is set. Otherwise one made on the first start and kept beside the
database, so an install that sets none keeps its sessions across a restart and, more to the point,
its device cookies: without them a stranger's wrong guesses can lock the owner out of the browser
they sign in from.
"""

import hashlib
import logging
import os
import re
import secrets
import tempfile
from contextlib import suppress
from pathlib import Path

from app.core import config

logger = logging.getLogger(__name__)

KEPT_IN = "session_secret"
# What the device cookies' key asks for (the admin bootstrap's `_device_key`).
_FULL_LENGTH = 32
_WHOLE = re.compile(rf"[A-Za-z0-9_-]{{{_FULL_LENGTH},}}")
# For a data folder that cannot be written: one secret for the life of the process.
_unsaved: list[str] = []


def _folder() -> Path:
    """The database's folder, as app/db/database.py resolves it."""
    return Path(os.getenv("DATABASE_DIR") or os.getenv("OUTPUT_DIR") or "output")


def _usable(path: Path) -> str | None:
    """The secret in the file, or None when it holds none: cut short, zero-filled, not text."""
    found = path.read_bytes().decode("ascii", "replace").strip()
    return found if _WHOLE.fullmatch(found) else None


def _write(path: Path, *, replace: bool) -> None:
    """Put a new secret at `path` whole, for its owner alone; without `replace`, only if none is."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{KEPT_IN}.")  # 0600
    try:
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_urlsafe(_FULL_LENGTH))
            f.flush()
            os.fsync(f.fileno())
        if replace:
            os.replace(name, path)
        else:
            # A link never overwrites: of two first starts, one makes the secret and both read it.
            with suppress(FileExistsError):
                os.link(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _kept() -> str:
    """The secret kept in the data folder, made on the first call."""
    path = _folder() / KEPT_IN
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            _write(path, replace=False)
        if (found := _usable(path)) is None:
            _write(path, replace=True)
            found = _usable(path)
        if found is not None:
            return found
        reason: OSError | None = None
    except OSError as exc:
        reason = exc
    if not _unsaved:
        logger.warning(
            "session_secret_not_saved", extra={"path": str(path)}, exc_info=reason
        )
        _unsaved.append(secrets.token_urlsafe(_FULL_LENGTH))
    return _unsaved[0]


def session_secret() -> str:
    """The secret sessions are signed under."""
    return config.WEB_SESSION_SECRET or _kept()


def device_secret() -> str:
    """The secret device cookies are signed under, always long enough for their key.

    A short WEB_SESSION_SECRET is stretched rather than refused: it is no weaker than the sessions
    already signed under it.
    """
    secret = session_secret()
    if len(secret) >= _FULL_LENGTH:
        return secret
    return hashlib.sha256(f"luxupt device cookies:{secret}".encode()).hexdigest()
