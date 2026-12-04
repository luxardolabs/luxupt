"""The container's start: ``python -m app.web``, the web server in ONE process.

The fleet's canonical start for an app that logs through the emitted module (repo.logging_canonical,
``luxarch --playbook logging``): configure_logging() first, then ``uvicorn.run(...)`` with
``log_config=None``, so uvicorn never applies its own config over the fleet one, and no uvicorn
setting is read from the environment. One process on purpose: the login rate limit and the sign-in
throttle keep their counts in process memory (app/web/rate_limit.py).
"""

import logging
import os
import sys
from collections.abc import Mapping

import uvicorn

from app.core import config
from app.core.logging_config import configure_logging

logger = logging.getLogger(__name__)


def probe_port_mismatch(environ: Mapping[str, str], web_port: int) -> str | None:
    """Why the container's healthcheck would probe a port the app does not listen on, or None.

    The probe (scripts/healthcheck.py) asks $PORT, and the image sets PORT=8080 beside
    WEB_PORT=8080; a WEB_PORT changed without PORT leaves the container unhealthy forever.
    """
    port = environ.get("PORT", "").strip()
    if port and port != str(web_port):
        return (
            f"WEB_PORT is {web_port} but PORT, the port the container healthcheck probes, is "
            f"{port}: set PORT to {web_port} as well (compose.yml sets it from WEB_PORT)"
        )
    return None


def main() -> None:
    """Configure logging, then serve app.web.main:app on WEB_PORT."""
    configure_logging(
        service=config.SERVICE_NAME,
        version=config.BUILD_VERSION,
        levels=config.LOG_LEVELS,
    )
    mismatch = probe_port_mismatch(os.environ, config.WEB_PORT)
    if mismatch:
        logger.error("start_refused", extra={"reason": mismatch})
        sys.exit(mismatch)
    uvicorn.run(
        "app.web.main:app",
        host="0.0.0.0",
        port=config.WEB_PORT,
        workers=1,
        reload=False,
        log_config=None,
    )


if __name__ == "__main__":
    main()
