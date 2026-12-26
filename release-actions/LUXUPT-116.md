# LUXUPT-116

Tell users in the release notes: `/health` never waits for Protect. With no camera known and Protect unreachable, it answers `degraded` with status 200 (it was `unhealthy` with 503). A monitor that alerted on that 503 should look at the `status` field.
