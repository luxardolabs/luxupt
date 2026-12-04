#!/bin/sh
# LuxUPT start: the web server in ONE process, exec'd so it is PID 1 and docker stop's SIGTERM
# reaches it (repo.entrypoint_execs, FLEET-BUILD-DEPLOY-STANDARD "Exec form"). `python -m app.web`
# configures the fleet logging module, then runs uvicorn with log_config=None and no setting read
# from the environment (repo.logging_canonical). Port: WEB_PORT. Level: LOG_LEVEL.
#
# One process on purpose: the login rate limit's store is per-process memory (app/web/rate_limit.py),
# and there is no hot reload: a stack runs the image's own code. CLI modes run beside it:
# docker exec <container> python -m app.main <mode>

set -e

exec python -m app.web
