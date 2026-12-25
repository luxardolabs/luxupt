"""Inbound request rate limiting — slowapi, the fleet's sanctioned limiter.

`luxarch --doc FLEET-RATE-LIMIT-STANDARD` is the spec; the four decisions it leaves to the repo:

* **It refuses.** A limit that is hit raises ``RateLimitExceeded``, which the emitted exception
  handler turns into a 429 with ``Retry-After`` (§1.1), as app/web/error_pages.py renders it.
* **State is per-process memory, on purpose** (§1.2). luxupt runs ONE uvicorn process
  (entrypoint.sh starts no workers) and has no Redis, so a
  process-local store is the shared state. Raising the worker count multiplies every limit by
  it: move the store to Redis first (``storage_uri``).
* **The key is the real client** (§1.3). The app is ``expose``-only behind nginx, which
  resolves the client with ``real_ip`` and forwards it as ``X-Real-IP``. That header is what we
  trust; the FIRST ``X-Forwarded-For`` entry is not, because nginx appends to whatever the
  client sent, so a client can choose it and get a fresh bucket per request.
* **Store-unavailable posture** (§1.5): memory cannot be unavailable, so there is no fail-open
  or fail-closed branch to declare. A Redis store would make this a request limiter that fails
  OPEN.
"""

from fastapi import Request
from limits import parse
from slowapi import Limiter

from app.core import config

# Login: a credential route cannot key on the authenticated identity (the credential is what
# is being verified), so it is per-route plus per-IP (§3). Every attempt counts, success or not.
LOGIN_RATE = (
    f"{config.WEB_LOGIN_RATE_LIMIT} per {config.WEB_LOGIN_RATE_WINDOW_SECONDS} seconds"
)


def client_ip(request: Request) -> str:
    """The client address nginx resolved, or the socket peer when proxy headers are off."""
    if config.WEB_TRUST_PROXY_HEADERS:
        real_ip = request.headers.get("X-Real-IP")
        if real_ip:
            return real_ip.strip()
    return request.client.host if request.client else "unknown"


# Counted per limited function, not per path: the API key check serves several routes, and a count
# per path would give each its own budget of guesses.
limiter = Limiter(key_func=client_ip, key_style="endpoint")


# A preview asks the Protect console for a picture, out of the same allowance capture uses.
PREVIEWS_PER_MINUTE = 20
_PREVIEW_RATE = parse(f"{PREVIEWS_PER_MINUTE}/minute")


def preview_allowed(username: str) -> bool:
    """Count one camera preview for this account. False when it has had its share.

    Counted here, not by @limiter.limit: a refusal is shown in the preview window, and the
    handler's 429 is a line of text for a form.
    """
    return limiter.limiter.hit(_PREVIEW_RATE, "preview", username)
