# LUXUPT-192

Tell users in the release notes: `/health` answers `degraded` (still 200) and the System page shows a warning once the database holds more than 1 GB while captures or activity are kept for ever, so a monitor that reads `status` may start to alert. Setting `CAPTURE_RETENTION_DAYS` and `ACTIVITY_RETENTION_DAYS` clears it. Nothing is removed by default, as before.
