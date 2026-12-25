# LUXUPT-174

Migration `a7c1e5d92b48` drops `cameras.last_capture_at`, which was never filled. Every earlier version still names that column, so rolling back past this release needs `alembic -c app/alembic.ini downgrade b6e3a9d05f72` (or further, to the older version's own revision) from this release's image before the older one starts. If this release's own upgrade was cut off, run `alembic -c app/alembic.ini upgrade head` again until it succeeds, and only then the downgrade: a downgrade from a cut-off upgrade reports success and leaves the column missing.
