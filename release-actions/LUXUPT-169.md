# LUXUPT-169: guard bump to luxarch 0.381.0 (b45683a, ff22e6e)

- **Prod cutover, once, before the first `make prod-deploy`.** Prod now deploys through luxarch's prod-deploy block (the committed compose.yml plus the env file Makefile.local names as `PROD_ENV_FILE`, sent as `.env`), no longer the hand-kept compose.yaml in `PROD_DIR`. On the prod node, in `PROD_DIR`, run `docker compose -f compose.yaml down` first: the old project holds the app's and nginx's container names. The block moves the stray compose.yaml aside itself.
- **Start and settings.** The container starts `python -m app.web`, one process. `UVICORN_WORKERS`, `UVICORN_RELOAD` and `UVICORN_HOST` are no longer read: remove them from any env file that sets them.
- **Healthcheck.** The container healthcheck probes `/health/ready`, which answers 503 while the database does not answer. A deployment whose `WEB_PORT` is not 8080 needs `PORT` set to the same value (compose.yml sets it from `WEB_PORT`); the start refuses, naming both, while they
  differ. `/health/ready` asks the database only, never Protect.
- **Storage folders.** compose.yml mounts `IMAGES_ROOT`, `THUMBNAILS_ROOT` and `VIDEOS_ROOT`
  (default: `images`, `thumbnails`, `videos` inside `DATA_ROOT`) and refuses to start while one is
  missing: create each, owned by uid 1000, before the upgrade (`make prod-init` makes prod's).
- **Migration.** Revision e8a3c5f17b20 adds `users.is_active` (every existing account active). Rolling back to 2026.11.0 needs `alembic downgrade d2f6a8c41e57` first.
