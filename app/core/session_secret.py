"""The secret sessions and device cookies are signed under.

WEB_SESSION_SECRET when it is set. Otherwise one made on the first start and kept beside the
database, so an install that sets none keeps its sessions across a restart and, more to the point,
its device cookies: without them a stranger's wrong guesses can lock the owner out of the browser
they sign in from.
"""

import hashlib
import logging
import os
import secrets
from pathlib import Path

from app.core import config

logger = logging.getLogger(__name__)

KEPT_IN = "session_secret"
# What the device cookies' key asks for (the admin bootstrap's `_device_key`).
_FULL_LENGTH = 32
# For a data folder that cannot be written: one secret for the life of the process.
_unsaved: list[str] = []


def _folder() -> Path:
    """The database's folder, as app/db/database.py resolves it."""
    return Path(os.getenv("DATABASE_DIR") or os.getenv("OUTPUT_DIR") or "output")


def _kept() -> str:
    """The secret kept in the data folder, made on the first call."""
    path = _folder() / KEPT_IN
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            found = path.read_text().strip()
            if len(found) >= _FULL_LENGTH:
                return found
            # Cut short by a crash or a full disk: unusable, so it is replaced.
            fd = os.open(path, os.O_WRONLY | os.O_TRUNC)
        made = secrets.token_urlsafe(_FULL_LENGTH)
        with os.fdopen(fd, "w") as f:
            f.write(made)
        return made
    except OSError:
        if not _unsaved:
            logger.warning(
                "session_secret_not_saved",
                extra={"path": str(path)},
                exc_info=True,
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
