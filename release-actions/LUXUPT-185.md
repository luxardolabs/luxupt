# Release steps

Back up the database, stop the app, run `alembic -c app/alembic.ini upgrade head`, then start: this migration counts every stored capture and drops eleven indexes, so on a database of a gigabyte on spinning disks allow several minutes (11 seconds for 1.16 million captures on a fast disk).

To go back to an earlier version afterwards, run `alembic -c app/alembic.ini downgrade c5a1e7d93b48` with this version's image first.

Heads-up for the notes: history is kept for ever unless `CAPTURE_RETENTION_DAYS` or `ACTIVITY_RETENTION_DAYS` is set, and `python -m app.main prune` removes old history once.
