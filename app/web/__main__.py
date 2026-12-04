"""The container's start: ``python -m app.web``, the web server in ONE process.

The fleet's canonical start for an app that logs through the emitted module (repo.logging_canonical,
``luxarch --playbook logging``): configure_logging() first, then ``uvicorn.run(...)`` with
``log_config=None``, so uvicorn never applies its own config over the fleet one, and no uvicorn
setting is read from the environment. One process on purpose: the login rate limit and the sign-in
throttle keep their counts in process memory (app/web/rate_limit.py).
"""

import uvicorn

from app.core import config
from app.core.logging_config import configure_logging


def main() -> None:
    """Configure logging, then serve app.web.main:app on WEB_PORT."""
    configure_logging(
        service=config.SERVICE_NAME,
        version=config.BUILD_VERSION,
        levels=config.LOG_LEVELS,
    )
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
