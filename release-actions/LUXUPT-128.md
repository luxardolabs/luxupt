# LUXUPT-128

Tell users in the release notes: an install set up from the tiered storage example (`DATABASE_DIR` set, and no mount at `/app/luxupt/output`) writes its backups inside the container, where they are lost when it is recreated. Copy them out before upgrading (`docker cp luxupt:/app/luxupt/output/backups .`), then mount a folder at `/app/luxupt/output`.
