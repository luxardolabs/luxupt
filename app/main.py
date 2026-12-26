# app/main.py

"""CLI entry point for LuxUPT.

The web server is `python -m app.web` (the container's start, entrypoint.sh).

This module provides CLI commands for testing and maintenance (run as a module, so `app.*`
imports resolve; an unknown command exits 2):
    python -m app.main test              - Test camera connectivity (exits 1 when it fails)
    python -m app.main create            - Create time-lapses now
    python -m app.main fetch             - Run fetch service only
    python -m app.main timelapse         - Run timelapse service only
    python -m app.main web               - Run the web server
    python -m app.main set-protect-creds - Store Protect credentials
    python -m app.main prune             - Remove old captures and activity log entries
    python -m app.main restore           - Put a backup in the database's place
    python -m app.main help              - Show help
"""

import asyncio
import logging
import sys

from app.cli.commands import handle_cli_command, show_help
from app.core import config
from app.core.logging_config import configure_logging

logger = logging.getLogger(__name__)


async def main() -> None:
    """CLI entry point."""
    configure_logging(
        service=config.SERVICE_NAME,
        version=config.BUILD_VERSION,
        levels=config.LOG_LEVELS,
    )

    # Must have a command
    if len(sys.argv) < 2:
        show_help()
        logger.info("For normal operation, run the web server: python -m app.web")
        return

    command = sys.argv[1].lower()
    if not await handle_cli_command(command):
        # An unknown mode is an error: exit non-zero, never 0 as if it had run.
        sys.exit(2)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Interrupted by user")
    except Exception as e:
        logger.exception("Unexpected error", extra={"error_type": type(e).__name__})
        sys.exit(1)
