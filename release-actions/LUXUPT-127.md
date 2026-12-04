# LUXUPT-127: per-camera capture counters dropped (924ecc8)

- **Migration.** Revision b7d24f0e9c61 drops `cameras.total_captures` and `cameras.failed_captures`.
  Nothing ever wrote them; every page counts captures from the captures table. Rolling back past
  this release needs `alembic downgrade e8a3c5f17b20` first (the downgrade restores both columns at 0).
