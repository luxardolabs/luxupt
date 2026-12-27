# LUXUPT-203

Tell self-hosted users in the release notes: when updating from 2026.12.8 or earlier, stop LuxUPT before migrating the database, because that version still reads the column this release drops.

The change log's rollback: 2026.12.9 runs on this release's database as it is, and logs that a newer version migrated it. For 2026.12.8, stop LuxUPT, then downgrade to `e5c9b2d7a814` with this release's image, which puts the column back with its default, 15, or the Min Offset where that is higher. If this release's migration was cut off, run its `upgrade head` to the end before the downgrade.
