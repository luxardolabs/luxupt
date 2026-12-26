# Configuration

Most LuxUPT settings are configured through the web UI. The compose file only needs basic settings to get started. This guide covers all configuration options for advanced setups.

## Basic Configuration

The minimal compose file:

```yaml
services:
  luxupt:
    image: ghcr.io/luxardolabs/luxupt:latest
    container_name: luxupt
    restart: always
    ports:
      - "8080:8080"
    volumes:
      - ./output:/app/luxupt/output
    environment:
      TZ: America/Chicago
```

| Setting      | Required | Description                                              |
| ------------ | -------- | -------------------------------------------------------- |
| `TZ`         | Yes      | Your timezone (e.g., `America/Chicago`, `Europe/London`) |
| Volume mount | Yes      | Where images, videos, and database are stored            |

## Full Configuration Example

```yaml
services:
  luxupt:
    image: ghcr.io/luxardolabs/luxupt:latest
    container_name: luxupt
    restart: always
    ports:
      - "8080:8080"
    volumes:
      - ./output:/app/luxupt/output
    environment:
      TZ: America/Chicago
      ALLOWED_HOSTS: luxupt.example.com  # The name you type in the browser

      # The first administrator (skips the setup page)
      INITIAL_ADMIN_USERNAME: admin
      INITIAL_ADMIN_PASSWORD: your-secure-password

      # UniFi Protect connection
      UNIFI_PROTECT_API_KEY: your-api-key
      UNIFI_PROTECT_BASE_URL: https://192.168.1.1/proxy/protect/integration/v1
      UNIFI_PROTECT_VERIFY_SSL: "false"
```

______________________________________________________________________

## Environment Variables Reference

### Authentication

| Variable                        | Description                                                                         | Default          |
| ------------------------------- | ----------------------------------------------------------------------------------- | ---------------- |
| `INITIAL_ADMIN_USERNAME`        | The first administrator, created once while there are no users                      | —                |
| `INITIAL_ADMIN_PASSWORD`        | Their first password, changed at the first sign-in                                  | —                |
| `WEB_SESSION_SECRET`            | Signs sessions and trusted browsers. Unset, one is made and kept in the data folder | Generated        |
| `ACCESS_TOKEN_EXPIRE_MINUTES`   | Session duration in minutes                                                         | `10080` (7 days) |
| `WEB_LOGIN_RATE_LIMIT`          | Maximum login attempts before rate limiting                                         | `5`              |
| `WEB_LOGIN_RATE_WINDOW_SECONDS` | Rate limit window in seconds                                                        | `60`             |

### UniFi Protect Connection

| Variable                   | Description                                                                   | Default |
| -------------------------- | ----------------------------------------------------------------------------- | ------- |
| `UNIFI_PROTECT_BASE_URL`   | API endpoint (e.g., `https://192.168.1.1/proxy/protect/integration/v1`)       | —       |
| `UNIFI_PROTECT_API_KEY`    | Your generated API key                                                        | —       |
| `UNIFI_PROTECT_VERIFY_SSL` | Verify SSL certificates (`true` or `false`)                                   | `false` |
| `UNIFI_PROTECT_USERNAME`   | Local Protect user, needed for clips, historical timelapses and camera models | —       |
| `UNIFI_PROTECT_PASSWORD`   | That user's password                                                          | —       |

The API key covers live capture. [Clips](clips.md) and **historical timelapses** (built from the recordings already on your NVR) read Protect's recordings, which the integration API key cannot reach, so they also need `UNIFI_PROTECT_USERNAME` and `UNIFI_PROTECT_PASSWORD`.

That must be a **local Protect user**, not a Ubiquiti SSO account. Create one in the Protect UI with view access to the cameras you want; SSO credentials will not authenticate here.

A value set here always wins over one saved in the app: **Capture Settings** shows it as set by the environment and offers no field for it. To manage a value in the app, remove its variable and run `docker compose up -d` (a plain restart keeps the old values).

### A Password or Key Containing `$`

Docker Compose reads `$` as the start of a variable name, so `pa$word` reaches LuxUPT as `pa`. How to write it depends on where it is:

| Where                              | Write it as                                 |
| ---------------------------------- | ------------------------------------------- |
| `environment:` in the compose file | `pa$$word` (quotes do not help)             |
| A file named by `env_file:`        | `'pa$word'` in single quotes, or `pa$$word` |

Leave them unset if you only use live capture — the Scheduler will simply show the recordings-based source as unavailable, and tell you which setting is missing.

### Time zone

| Variable           | Description                                    | Default            |
| ------------------ | ---------------------------------------------- | ------------------ |
| `TZ`               | Container time zone — what logs and the UI use | `UTC`              |
| `DISPLAY_TIMEZONE` | Overrides `TZ` for display and day boundaries  | falls back to `TZ` |

Every timestamp is **stored** as UTC. These two settings control only how a time is *shown* and, more importantly, **which calendar day something belongs to**.

That second part is not cosmetic. Images and videos are filed in folders by date, and "today's captures" and the Today / Yesterday labels are worked out the same way. A camera's fixed capture times are read in this zone too. If this is set to UTC while you are in, say, US Central, everything captured after about 6pm gets filed under the next day. Set it to your actual local zone and leave it there — if you change it after capturing, the archive already on disk keeps the old boundary.

### Storage Paths

| Variable               | Description                            | Default              |
| ---------------------- | -------------------------------------- | -------------------- |
| `IMAGE_OUTPUT_PATH`    | Where captured images are stored       | `output/images`      |
| `VIDEO_OUTPUT_PATH`    | Where timelapse videos are stored      | `output/videos`      |
| `THUMBNAIL_CACHE_PATH` | Where thumbnail cache is stored        | `output/thumbnails`  |
| `CLIP_OUTPUT_PATH`     | Where saved clips are stored           | `output/clips`       |
| `DATABASE_DIR`         | Directory for the SQLite database file | Same as `OUTPUT_DIR` |

### Clips

If you mount each folder separately ([tiered storage](#tiered-storage-nvme--hddnas)) and are upgrading from a version without clips, add a mount for clips and set `CLIP_OUTPUT_PATH` first. Without one, clips are lost when the container is recreated. To move the clip folder later, stop the container, move the files, then change the setting.

| Variable                      | Description                                                                                        | Default |
| ----------------------------- | -------------------------------------------------------------------------------------------------- | ------- |
| `CLIP_RETENTION_DAYS`         | Days a clip is kept; `0` keeps every clip. Used until you save **Clip Settings** on the Clips page | `90`    |
| `CLIP_MAX_MINUTES`            | Longest one event may grow, repeat triggers included (at most 60)                                  | `60`    |
| `CLIP_DEFAULT_PAST_MINUTES`   | Minutes saved before a trigger that does not say                                                   | `5`     |
| `CLIP_DEFAULT_FUTURE_MINUTES` | Minutes saved after a trigger that does not say                                                    | `5`     |
| `CLIP_MAX_OPEN_EVENTS`        | Events one API key may have recording at once                                                      | `10`    |
| `CLIP_MAX_WAITING_MINUTES`    | Minutes of footage one key may have waiting to be saved                                            | `600`   |
| `CLIP_MAX_DAILY_MINUTES`      | Minutes of footage one key may save in 24 hours                                                    | `2880`  |
| `CLIP_MAX_ATTEMPTS`           | Tries, over most of a day, before a clip is marked failed                                          | `8`     |
| `CLIP_EXPORT_TIMEOUT_SECONDS` | Longest one download from Protect may take                                                         | `900`   |
| `API_KEY_RATE_LIMIT`          | API requests per minute with one key, and refused ones per address                                 | `60`    |

### History

LuxUPT keeps every capture and activity log entry unless you set an age. Removal runs once a day in small steps, so capturing carries on meanwhile.

| Variable                  | Description                                                                            | Default |
| ------------------------- | -------------------------------------------------------------------------------------- | ------- |
| `CAPTURE_RETENTION_DAYS`  | Days a capture is kept, with its image and thumbnails; `0` keeps all, `7` is the least | `0`     |
| `ACTIVITY_RETENTION_DAYS` | Days an activity log entry is kept; `0` keeps all, `7` is the least                    | `0`     |

While either is `0` and the database holds more than 1 GB, the System page shows a warning and `/health` is `degraded`. Setting both clears it. It is only a warning: nothing is removed.

Timelapse videos and clips are never removed by these settings. An image the nightly timelapse still needs is kept past its age. A timelapse can only be made from images that are still there, so keep captures for as long as you may want to remake one. To clear a large history now, see [Removing Old History](#removing-old-history).

### Web Server

| Variable                  | Description                                                                                                                                                                                                                   | Default            |
| ------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------ |
| `WEB_PORT`                | Port for the web interface                                                                                                                                                                                                    | `8080`             |
| `WEB_CORS_ORIGINS`        | Allowed CORS origins (comma-separated)                                                                                                                                                                                        | —                  |
| `WEB_TRUST_PROXY_HEADERS` | Trust X-Forwarded-\* headers from reverse proxy                                                                                                                                                                               | `true`             |
| `ALLOWED_HOSTS`           | Required. Comma list of the names you reach it by, without ports; any other gets a 400. Unset, empty or `*`, the app refuses to start                                                                                         | —                  |
| `PUBLIC_PORTS`            | Comma list of the ports people open LuxUPT on. Needed only when that is another port than these and signing in shows "Cross-site request refused": any browser over plain HTTP, or an old one (Safari before 16.4) over HTTPS | 443 and `WEB_PORT` |

### Logging

| Variable            | Description                                                                     | Default |
| ------------------- | ------------------------------------------------------------------------------- | ------- |
| `LOG_LEVEL`         | Log verbosity: `DEBUG`, `INFO`, `WARNING`, `ERROR`                              | `INFO`  |
| `LOG_FORMAT`        | Log format: `json` or `text`                                                    | `json`  |
| `LOG_MODULE_LEVELS` | JSON object of per-logger levels, e.g. `{"app.workers.fetch_service": "DEBUG"}` | `{}`    |

Renamed from `LOGGING_LEVEL` / `LOGGING_FORMAT` / `LOGGING_MODULE_LEVELS` when the app moved to the fleet logging module. Each JSON line carries the envelope (`timestamp`, `level`, `logger`, `message`, `service`, `version`, …) at the top level and every caller field under `attributes`, so query a field as `attributes.<key>`.

### Performance

| Variable                   | Description                                          | Default |
| -------------------------- | ---------------------------------------------------- | ------- |
| `DATABASE_TIMEOUT`         | Database connection timeout in seconds               | `30`    |
| `DATABASE_BUSY_TIMEOUT`    | SQLite busy timeout in milliseconds                  | `30000` |
| `THUMBNAIL_WORKERS`        | Parallel workers for thumbnail generation            | `4`     |
| `SETTINGS_RELOAD_INTERVAL` | How often to reload settings from database (seconds) | `15`    |

### Pagination

| Variable             | Description                   | Default |
| -------------------- | ----------------------------- | ------- |
| `DEFAULT_PAGE_SIZE`  | Default items per page        | `100`   |
| `MAX_PAGE_SIZE`      | Maximum items per page        | `1000`  |
| `RECENT_ITEMS_LIMIT` | Items shown in "recent" lists | `10`    |

______________________________________________________________________

## Multiple UniFi Protect Systems

If you have more than one UniFi Protect system (e.g., home and office), run separate LuxUPT containers for each:

```yaml
services:
  luxupt-home:
    image: ghcr.io/luxardolabs/luxupt:latest
    container_name: luxupt-home
    restart: always
    ports:
      - "8081:8081"
    volumes:
      - ./output-home:/app/luxupt/output
    environment:
      TZ: America/Chicago
      ALLOWED_HOSTS: luxupt.example.com
      PORT: "8081"
      WEB_PORT: "8081"
      INITIAL_ADMIN_USERNAME: admin
      INITIAL_ADMIN_PASSWORD: your-home-password
      UNIFI_PROTECT_API_KEY: home-api-key
      UNIFI_PROTECT_BASE_URL: https://192.168.1.1/proxy/protect/integration/v1
      UNIFI_PROTECT_VERIFY_SSL: "false"

  luxupt-office:
    image: ghcr.io/luxardolabs/luxupt:latest
    container_name: luxupt-office
    restart: always
    ports:
      - "8082:8082"
    volumes:
      - ./output-office:/app/luxupt/output
    environment:
      TZ: America/Chicago
      ALLOWED_HOSTS: luxupt.example.com
      PORT: "8082"
      WEB_PORT: "8082"
      INITIAL_ADMIN_USERNAME: admin
      INITIAL_ADMIN_PASSWORD: your-office-password
      UNIFI_PROTECT_API_KEY: office-api-key
      UNIFI_PROTECT_BASE_URL: https://10.0.0.1/proxy/protect/integration/v1
      UNIFI_PROTECT_VERIFY_SSL: "false"
```

Each instance needs:

- Different container name
- Different port mapping
- Different output directory (volume mount)
- Its own API credentials
- **Different `WEB_PORT` value, with `PORT` set to the same number** — The session and trusted-browser cookies include the port number, so each instance must have a unique port to prevent login conflicts when accessing multiple instances from the same browser

______________________________________________________________________

## HTTPS with Reverse Proxy

LuxUPT requires HTTPS, and you provide it: run it behind your own reverse proxy and certificate. Any reverse proxy works (Nginx, Traefik, Caddy, etc.); the examples below are starting points.

### Proxy Header Support

LuxUPT automatically detects HTTPS when running behind a proxy by reading standard headers:

| Header              | Purpose                               |
| ------------------- | ------------------------------------- |
| `X-Forwarded-Proto` | Detects if original request was HTTPS |
| `X-Forwarded-For`   | Gets real client IP                   |
| `X-Real-IP`         | Alternative for client IP             |

LuxUPT believes these headers by default, so only your proxy should be able to reach its port. When the proxy runs on the same machine, publish the port to that machine only: `"127.0.0.1:8080:8080"`. If clients connect to LuxUPT directly, set `WEB_TRUST_PROXY_HEADERS: "false"`, or anyone can send a false address and avoid the sign-in limit.

The sign-in slows down each address that guesses wrong. For that it needs each visitor's own address, so tell LuxUPT which proxy to believe. With the proxy on the same machine as LuxUPT, give the container network a fixed range, publish the port to that machine only, and name the network's gateway, which is the address your proxy arrives from:

```yaml
services:
  luxupt:
    ports:
      - "127.0.0.1:8080:8080"
    environment:
      FORWARDED_ALLOW_IPS: "172.30.88.1"

networks:
  default:
    ipam:
      config:
        - subnet: 172.30.88.0/24
          gateway: 172.30.88.1
```

Without it every visitor looks like one address, and a stranger's wrong guesses slow down your sign-in from a new browser. A browser you have signed in from before is not affected.

This is for a proxy running on the machine itself. A proxy in a container arrives from its own address instead: put it on a network it shares with LuxUPT, give it a fixed `ipv4_address` there, name that address in `FORWARDED_ALLOW_IPS`, and publish no port for LuxUPT.

### Cookie Security

Session cookies are always issued with `Secure`, `HttpOnly`, and `SameSite=Lax`. Browsers drop a `Secure` cookie on a plain HTTP connection, so login does not work there.

### Nginx Configuration

```nginx
server {
    listen 443 ssl http2;
    server_name timelapse.example.com;

    ssl_certificate /path/to/cert.pem;
    ssl_certificate_key /path/to/key.pem;

    location / {
        proxy_pass http://localhost:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;

        # WebSocket support (for real-time updates)
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
    }
}
```

### Traefik Configuration

```yaml
# docker-compose with Traefik labels
services:
  luxupt:
    image: ghcr.io/luxardolabs/luxupt:latest
    container_name: luxupt
    restart: always
    volumes:
      - ./output:/app/luxupt/output
    environment:
      TZ: America/Chicago
    labels:
      - "traefik.enable=true"
      - "traefik.http.routers.luxupt.rule=Host(`timelapse.example.com`)"
      - "traefik.http.routers.luxupt.entrypoints=websecure"
      - "traefik.http.routers.luxupt.tls.certresolver=letsencrypt"
      - "traefik.http.services.luxupt.loadbalancer.server.port=8080"
```

### Caddy Configuration

```
timelapse.example.com {
    reverse_proxy localhost:8080
}
```

Caddy automatically provisions SSL certificates via Let's Encrypt.

______________________________________________________________________

## Storage Structure

LuxUPT organizes files in a predictable structure:

```
output/
├── images/                ← captured snapshots (write-heavy, ephemeral)
│   └── {camera_name}/
│       └── {interval}s/
│           └── YYYY/MM/DD/
│               └── {camera_name}_{timestamp}.jpg
├── videos/                ← compiled timelapse videos (write-once, archival)
│   └── YYYY/MM/
│       └── {camera_name}/
│           └── {interval}s/
│               └── {camera_name}_YYYYMMDD_{interval}s.mp4
├── thumbnails/            ← cached thumbnails for web UI (ephemeral)
│   └── {cached thumbnail files}
├── backups/
│   └── timelapse_YYYYMMDD_HHMMSS.db
└── timelapse.db
```

### Example

For a camera named "Front Yard" capturing at 60-second intervals:

```
output/
├── images/
│   └── Front_Yard/
│       └── 60s/
│           └── 2025/01/26/
│               ├── Front_Yard_20250126_080000.jpg
│               ├── Front_Yard_20250126_080100.jpg
│               └── ...
├── videos/
│   └── 2025/01/
│       └── Front_Yard/
│           └── 60s/
│               └── Front_Yard_20250125_60s.mp4
└── timelapse.db
```

### Storage Considerations

- **Images**: Accumulate quickly. A single camera at 60-second intervals captures 1,440 images per day. Images are ephemeral — they are deleted after timelapse compilation.
- **Videos**: Much smaller. A day's timelapse is typically 10-50 MB depending on quality settings. Videos are archival and kept long-term.
- **Thumbnails**: Cached versions of images for the web UI. Regenerated as needed.
- **Database**: Contains metadata only, not image data. It grows with every capture, so set how long [history](#history) is kept if you capture often.

Plan storage accordingly. Use the scheduler's "Keep Source Images" setting to automatically delete images after video creation if storage is limited.

### Tiered Storage (NVMe + HDD/NAS)

By default, all data lives in a single `output/` directory. This is the simplest setup and works well when all storage is on the same disk or NAS volume.

For higher-performance setups — especially NAS devices with both NVMe and HDD storage — you can split data across storage tiers by setting each path to a separate container mount point using environment variables:

```
NVMe (fast, ephemeral)              HDD/NAS (bulk, archival)
┌─────────────────────┐             ┌──────────────────────────┐
│ /app/luxupt/images  │──FFmpeg──→  │ /app/luxupt/videos       │
│ /app/luxupt/thumbs  │             │                          │
│ /app/luxupt/data    │             │ (long-term storage)      │
└─────────────────────┘             └──────────────────────────┘
     write-heavy                         write-once, read-many
     deleted daily                       kept indefinitely
```

**Why this helps:**

| Data           | I/O Pattern                                                                          | Best Storage                                               |
| -------------- | ------------------------------------------------------------------------------------ | ---------------------------------------------------------- |
| **Images**     | High-volume writes (hundreds of GB/day with many cameras), deleted after compilation | NVMe — fast scratch space, reduces wear on archival drives |
| **Thumbnails** | Random reads for web UI, burst writes on generation                                  | NVMe — faster page loads                                   |
| **Videos**     | Large sequential writes (once), sequential reads (streaming)                         | HDD/NAS — capacity matters more than speed                 |
| **Database**   | Small random reads/writes with fsync                                                 | NVMe — lower latency for web UI responsiveness             |

**Single mount (default — all data on one disk):**

```yaml
services:
  luxupt:
    image: ghcr.io/luxardolabs/luxupt:latest
    container_name: luxupt
    restart: always
    ports:
      - "8080:8080"
    volumes:
      - ./output:/app/luxupt/output
    environment:
      TZ: America/Chicago
```

**Tiered storage (NVMe scratch + HDD/NAS archive):**

Each storage path is configured via environment variables and mapped to its own volume mount:

```yaml
services:
  luxupt:
    image: ghcr.io/luxardolabs/luxupt:latest
    container_name: luxupt
    restart: always
    ports:
      - "8080:8080"
    volumes:
      # Database on NVMe
      - /mnt/nvme/luxupt/data:/app/luxupt/data
      # Backups on HDD/NAS (without this mount they are lost with the container)
      - /mnt/nas/luxupt/output:/app/luxupt/output
      # Capture scratch on NVMe (high-volume writes, deleted daily)
      - /mnt/nvme/luxupt/images:/app/luxupt/images
      # Thumbnail cache on NVMe (random reads for web UI)
      - /mnt/nvme/luxupt/thumbnails:/app/luxupt/thumbnails
      # Archival videos on HDD/NAS (large files, kept long-term)
      - /mnt/nas/luxupt/videos:/app/luxupt/videos
      # Saved clips on HDD/NAS
      - /mnt/nas/luxupt/clips:/app/luxupt/clips
    environment:
      TZ: America/Chicago
      DATABASE_DIR: "/app/luxupt/data"
      IMAGE_OUTPUT_PATH: "/app/luxupt/images"
      VIDEO_OUTPUT_PATH: "/app/luxupt/videos"
      THUMBNAIL_CACHE_PATH: "/app/luxupt/thumbnails"
      CLIP_OUTPUT_PATH: "/app/luxupt/clips"
```

Each path is independently configurable — mount each to whatever storage tier makes sense for your hardware.

**Setup steps:**

1. Create the directories on each storage tier:

   ```bash
   # NVMe storage
   mkdir -p /mnt/nvme/luxupt/data
   mkdir -p /mnt/nvme/luxupt/images
   mkdir -p /mnt/nvme/luxupt/thumbnails

   # HDD/NAS storage
   mkdir -p /mnt/nas/luxupt/output
   mkdir -p /mnt/nas/luxupt/videos
   mkdir -p /mnt/nas/luxupt/clips
   ```

1. Set ownership to uid 1000 (the container runs as `appuser` with uid 1000):

   ```bash
   chown -R 1000:1000 /mnt/nvme/luxupt
   chown -R 1000:1000 /mnt/nas/luxupt
   ```

1. Update your compose file with the volume mounts and environment variables (as shown above) and start the container.

**NAS-specific notes:**

- **NAS with NVMe slots** (Ugreen DXP, Synology with M.2 slots, etc.): Use the NVMe for images, thumbnails, and database. Use the HDD pool for videos.
- **ZFS users**: If your NAS has a ZFS SLOG (ZIL on NVMe), synchronous NFS write latency is already improved. Tiered storage still helps by reducing write volume on spinning disks.
- **NVMe sizing**: Images are ephemeral (deleted after compilation), so NVMe capacity only needs to hold 1-2 days of captures. A 256GB-1TB NVMe is sufficient for most setups.

______________________________________________________________________

## CLI Commands

For advanced users, LuxUPT supports command-line modes for testing and manual operation:

```bash
# Test camera connectivity: one snapshot of each camera, nothing kept. Exits 1 if any fails
docker exec luxupt python -m app.main test

# Create timelapses immediately (all cameras, yesterday)
docker exec luxupt python -m app.main create

# Run image capture only (no scheduler)
docker exec luxupt python -m app.main fetch

# Run video creation only (no capture). It waits while the web app runs, which makes them itself
docker exec luxupt python -m app.main timelapse

# Remove captures and activity log entries from before a date (see Removing Old History)
docker exec luxupt python -m app.main prune --before 2026-06-01

# Store the local Protect login. It asks for the password, so nothing keeps it (-it is needed)
docker exec -it luxupt python -m app.main set-protect-creds --username admin
```

To put a backup back, see [Restoring a Backup](#restoring-a-backup).

These are useful for:

- Testing the camera connection before enabling automatic operation
- Running one-off timelapse creation
- Debugging connectivity issues

______________________________________________________________________

## Database Management

### Upgrading

Run these commands for every new version, in this order:

```bash
docker compose pull
docker compose stop luxupt
docker compose run --rm luxupt alembic -c app/alembic.ini upgrade head
docker compose up -d
```

LuxUPT is down while the `alembic` line runs. That is seconds for most installs, but an upgrade that reworks a large table takes longer: 2026.12.4 took 8 and a half minutes on a 1.3 GB database on hard drives. Let it finish.

The app never migrates its database itself. If you skip the `alembic` line, LuxUPT refuses to start and its log names the command to run.

`luxupt` is the service's name in the compose file. With [more than one instance](#multiple-unifi-protect-systems), each has its own database, so migrate each one, before its first start too:

```bash
docker compose pull
docker compose stop luxupt-home luxupt-office
docker compose run --rm luxupt-home alembic -c app/alembic.ini upgrade head
docker compose run --rm luxupt-office alembic -c app/alembic.ini upgrade head
docker compose up -d
```

LuxUPT uses SQLite for metadata storage. The database file is at `output/timelapse.db`.

### Automatic Backups

LuxUPT includes a built-in database backup system that runs automatically. Configure it from the web UI under **System → Backup Settings**.

| Setting              | Description                                                       | Default       |
| -------------------- | ----------------------------------------------------------------- | ------------- |
| **Retention**        | Number of backups to keep. Set to 0 to disable automatic backups. | 0 (disabled)  |
| **Interval**         | Seconds between backups                                           | 3600 (1 hour) |
| **Backup Directory** | Subdirectory within the output volume for backup files            | `backups`     |

Backups use SQLite's native hot-backup API — they run safely while the application is active with no downtime required. Old backups are automatically pruned based on the retention count. A changed setting counts within a minute, also while a backup is being made.

Backup files are stored as `output/backups/timelapse_YYYYMMDD_HHMMSS.db`.

While a backup is being written it is called `timelapse.partial`, so a file named `timelapse_….db` is always complete. A backup is a full copy of the database, with the password hashes and the UniFi Protect credentials in it: keep it where only you can read it.

### Manual Backup

An administrator can make one from the web UI: **System → Backup Settings → Back Up Now**. It works with automatic backups off too. The panel shows the file's name and size when it is done.

From a shell:

```bash
# No need to stop the container — SQLite hot backup is safe
docker exec luxupt python3 -c "
import os, sqlite3
path = os.path.join(os.getenv('DATABASE_DIR') or os.getenv('OUTPUT_DIR') or 'output', 'timelapse.db')
src = sqlite3.connect(f'file:{path}?mode=rw', uri=True)
dst = sqlite3.connect(path + '.backup')
src.backup(dst)
dst.close()
src.close()
print('Backup complete:', path + '.backup', os.path.getsize(path + '.backup'), 'bytes')
"
```

### Restoring a Backup

LuxUPT has to be stopped, and `restore` refuses while it runs. Put your backup's file name in the second line:

```bash
docker compose stop luxupt &&
  docker compose run --rm luxupt python -m app.main restore --backup output/backups/timelapse_20260601_030000.db &&
  docker compose run --rm luxupt alembic -c app/alembic.ini upgrade head &&
  docker compose up -d
```

The backup is checked and copied before anything is replaced, so when it is damaged or the disk is full, your database stays as it was and `docker compose up -d` starts LuxUPT again. The database it replaces is kept beside it, as `timelapse_replaced_….db`. To undo the restore, run the same commands with that file. Delete it once you no longer need it: it holds the same credentials as any backup.

Everything the database holds is then as it was when the backup was made:

- Images and videos made since stay on the disk, but LuxUPT does not list them. What was deleted since is listed and does not open.
- LuxUPT does not know the images captured since, so the nights since the backup get no timelapse from them. For a day that has none, use **Historical** on the Timelapses page, as long as UniFi Protect still has the recordings.
- How many backups and how many days of clips are kept, and **Keep Source Images**, stay as they are set now. Every other setting is the backup's.
- A timelapse that was waiting or being made at the time shows as failed.
- Users, passwords and API keys are the old ones too. A user you deleted or a key you revoked since is back, so remove it again.
- A sign-in that was ended since then works again until it expires, 7 days after it was made. Changing that user's password ends it.

### Removing Old History

A large history makes the database bigger and slower to back up. This removes everything from before a date: captures with their image files and thumbnails, and activity log entries. Timelapse videos, clips and jobs stay.

1. **Back up the database** ([Manual Backup](#manual-backup)). Image files are not in that backup, and removing them cannot be undone.

1. **See what would go.** This removes nothing:

   ```bash
   docker exec -it luxupt python -m app.main prune --before 2026-06-01
   ```

1. **Remove it:**

   ```bash
   docker exec -it luxupt python -m app.main prune --before 2026-06-01 --apply yes
   ```

Add `--only captures` or `--only activities` to remove just one of them. LuxUPT can keep running: while it has the database in use, the removal waits and tries again, and the log line on your terminal says so. It stops only after 30 minutes without a gap. Ctrl-C stops the command, but only with the `-it` shown here: without it, or when the terminal is closed, the removal carries on in the container. However it was stopped, run it again to finish. It refuses while a timelapse from before that date is waiting or being made, and when the image folder is empty, which means its disk is not mounted.

**A large history on hard drives** goes faster with LuxUPT stopped. One install removed 936,000 captures and 777,000 activity log entries in 46 minutes that way. Nothing is captured meanwhile:

```bash
docker compose stop luxupt
docker compose run --rm luxupt python -m app.main prune --before 2026-06-01 --apply yes
docker compose up -d
```

The date's own day is kept, and today is the latest date it takes. To keep the history short from then on, set `CAPTURE_RETENTION_DAYS` and `ACTIVITY_RETENTION_DAYS` ([History](#history)).

### Database Location

By default, the database is at `/app/luxupt/output/timelapse.db` inside the container. If you set `DATABASE_DIR`, it will be at `{DATABASE_DIR}/timelapse.db` instead (e.g., `/app/luxupt/data/timelapse.db`).

To run SQL commands:

```bash
# Default location
docker exec luxupt python3 -c "
import sqlite3
conn = sqlite3.connect('/app/luxupt/output/timelapse.db')
cursor = conn.cursor()
cursor.execute('SELECT COUNT(*) FROM captures')
print(f'Total captures: {cursor.fetchone()[0]}')
conn.close()
"

# If using DATABASE_DIR
docker exec luxupt python3 -c "
import sqlite3
conn = sqlite3.connect('/app/luxupt/data/timelapse.db')
cursor = conn.cursor()
cursor.execute('SELECT COUNT(*) FROM captures')
print(f'Total captures: {cursor.fetchone()[0]}')
conn.close()
"
```

______________________________________________________________________

## Health Checks

The Docker image includes a health check. You can verify the container is healthy:

```bash
docker inspect --format='{{.State.Health.Status}}' luxupt
```

For orchestration tools, the health endpoint is available at `/health`. It answers 503 when `status` is `unhealthy`. A `degraded` status still answers 200, so a monitor should read `status` too. Four of its checks need a word:

- `camera_manager`: how many cameras LuxUPT knows (`cameras_total`) and how many were connected when it last looked them up (`cameras_connected`). The health check itself never asks UniFi Protect, so it answers at once when the console is down, with the last known numbers.
- `services`: which background services are running. One that stops on its own is started again after a minute.
- `nightly_timelapse`: degraded when a night's timelapse is more than an hour late and not being made, with the number of nights in `nights_missed`.
- `database_size`: degraded when the database holds more than 1 GB and captures or activity are kept for ever. Set both ages under [History](#history) to clear it.

______________________________________________________________________

## Documentation

- [Getting Started](getting-started.md) — Setup, first-run wizard, connecting to UniFi Protect
- [Web Interface Guide](web-interface.md) — Every page and panel explained
- **Configuration** (this page)
- [Clips](clips.md) — Save footage around a trigger, API keys, Home Assistant
- [Troubleshooting](troubleshooting.md) — Common issues and solutions
