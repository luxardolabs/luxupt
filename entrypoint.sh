#!/bin/sh
# LuxUPT start, exec'd so the process is PID 1 and docker stop's SIGTERM reaches it
# (repo.entrypoint_execs, FLEET-BUILD-DEPLOY-STANDARD "Exec form").
#
# With arguments it runs them: the deploy's migration (`compose run <service> alembic -c
# app/alembic.ini upgrade head`), a CLI mode (`python -m app.main <mode>`). With none it starts the
# web server, ONE process: `python -m app.web` configures the fleet logging module, then runs uvicorn
# with log_config=None and no setting read from the environment (repo.logging_canonical). One process
# on purpose: the login rate limit's store is per-process memory (app/web/rate_limit.py), and there
# is no hot reload: a stack runs the image's own code.

set -e

if [ "$#" -gt 0 ]; then
    exec "$@"
fi
exec python -m app.web
