# Release steps

Going back to an earlier version: that version reads only `CLIP_RETENTION_DAYS`. Where Clip Settings holds 0 or more days than that variable, set the variable to match first, or the earlier version deletes the clips in between. Then run `alembic -c app/alembic.ini downgrade a4e7c2b91d35` with this version's image.
