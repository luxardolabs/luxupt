# LUXUPT-188

Migration `c9e2f7a4b6d1` corrects timelapses stored under an earlier video folder, so the video folder's disk must be mounted when `alembic upgrade head` runs. Afterwards the migration's log line says how many were corrected (28 on our production database). A warning instead means some were left; it names the commands that look again.
