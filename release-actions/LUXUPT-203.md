# LUXUPT-203

Tell self-hosted users in the release notes: when updating from 2026.12.8 or earlier, stop LuxUPT before migrating the database, because that version still reads the column this release drops.

The change log's rollback starts, as every rollback over a migration does, with a downgrade by this release's image: to `c2e8f4a6b013` for 2026.12.9, to `e5c9b2d7a814` for 2026.12.8. It puts the column back with its default, 15.
