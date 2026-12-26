# Getting Started

This guide walks you through setting up LuxUPT from scratch.

## Prerequisites

- **Docker and Docker Compose** — LuxUPT runs as a Docker container
- **An HTTPS reverse proxy and certificate** — LuxUPT requires HTTPS, and you provide it. Login does not work over plain HTTP, because browsers drop the secure session cookie. See [HTTPS with Reverse Proxy](configuration.md#https-with-reverse-proxy)
- **UniFi Protect system** — Latest version recommended (tested with 6.2.88)
- **Camera encoding set to Standard** — UniFi Protect cameras must use **Standard** (H.264) encoding for RTSP streams to work. Enhanced (H.265) encoding does not provide compatible RTSP streams. Set this in UniFi Protect under each camera's Settings → Video → Encoding
- **API key** — Generated from your UniFi Protect system

## Getting Your API Key

LuxUPT connects to UniFi Protect through its REST API. You'll need to generate an API key:

1. Log in to your UniFi Protect web interface
1. Go to **Settings** (gear icon)
1. Navigate to **Control Plane** → **Integrations** → **Your API Keys**
1. Click **Generate API Key**
1. Give it a descriptive name (e.g., "LuxUPT Timelapse")
1. Copy the generated API key — you won't be able to see it again

Keep this key secure. Anyone with the key can access your camera feeds.

## Deployment

### Basic Setup

Create a `compose.yml` file:

```yaml
services:
  luxupt:
    image: ghcr.io/luxardolabs/luxupt:2026.12.8
    container_name: luxupt
    restart: always
    ports:
      - "8080:8080"
    volumes:
      - ./output:/app/luxupt/output
    environment:
      TZ: America/Chicago  # Your timezone — see the note below
      ALLOWED_HOSTS: luxupt.example.com,192.168.1.50  # How you reach it — see below
```

Pin a version rather than using `:latest`. `:latest` moves under you, so a restart can pick up a different build than the one you tested — and you have no way to say which version you are running when something goes wrong.

Start the container:

```bash
docker compose pull
docker compose stop luxupt
docker compose run --rm luxupt alembic -c app/alembic.ini upgrade head
docker compose up -d
```

The app never migrates its database itself: run the `alembic` line above before starting each new version. If you skip it, LuxUPT refuses to start and its log says so.

### What Each Setting Does

| Setting           | Purpose                                                                    |
| ----------------- | -------------------------------------------------------------------------- |
| `image`           | The LuxUPT Docker image from GHCR                                          |
| `container_name`  | Name for your container (used in commands like `docker logs luxupt`)       |
| `restart: always` | Automatically restart if the container stops or system reboots             |
| `ports`           | Maps port 8080 inside the container to your host                           |
| `volumes`         | Where images, videos, and the database are stored                          |
| `TZ`              | Your timezone — see below; it decides which day a capture belongs to       |
| `ALLOWED_HOSTS`   | The hostname(s) or IP address(es) you type in the browser, comma-separated |

### About `ALLOWED_HOSTS`

LuxUPT only answers requests addressed to a name you list, so nobody can point another name at it. List every way you reach it, without ports: a hostname, the machine's IP address, or both. It is required: without it LuxUPT refuses to start, and the container log says why. If the browser shows **"Invalid host header"**, the name you typed is not on the list. If signing in or saving a form shows **"Cross-site request refused"**, your proxy passes LuxUPT a different name from the one in your browser: add the browser's name to the list.

### About `TZ`

Set this to your actual local zone before you start capturing, and then leave it alone.

Times are always *stored* in UTC, so this does not affect the data — but it does decide **which calendar day** a capture belongs to. Images and videos are filed in dated folders, and "today's captures" and the Today / Yesterday labels follow the same boundary. Left at UTC while you are in US Central, everything captured after about 6pm is filed under the next day.

Changing it later does not move what is already on disk, so the archive keeps the boundary it was written with. (`DISPLAY_TIMEZONE` can override it for display if you ever need the two to differ — see [Configuration](configuration.md).)

### Volume Mount

The volume mount (`./output:/app/luxupt/output`) is critical. This is where LuxUPT stores:

- Captured images (ephemeral — deleted after timelapse compilation)
- Generated timelapse videos (archival — kept long-term)
- Thumbnail cache
- SQLite database

Make sure this directory:

- Has enough storage space for your needs
- Is backed up if you want to preserve your timelapses
- Has appropriate permissions for Docker to write

For advanced setups with mixed storage (e.g., NVMe + HDD on a NAS), each storage path can be configured independently via environment variables and mounted to separate volumes. See [Configuration — Tiered Storage](configuration.md#tiered-storage-nvme--hddnas) for details.

## First-Run Setup

Point your reverse proxy at port 8080. When you first access LuxUPT through it (for example `https://luxupt.example.com`), you'll go through a setup wizard.

### Step 1: Create Admin Account

If you haven't set `INITIAL_ADMIN_USERNAME` and `INITIAL_ADMIN_PASSWORD` in your compose file, you'll see the setup page. It asks for a one-time token, so that only someone who can read the container's log can create the first account:

1. Copy the token from the log (`docker logs luxupt`) and enter it
1. Enter your desired username
1. Enter a password (at least 12 characters)
1. Confirm the password
1. Click **Create Account**

You'll be redirected to the login page.

### Step 2: Log In

Enter the credentials you just created.

### Step 3: Configure API Connection

After login, you'll land on the **Cameras** page. Since no API connection is configured yet, you'll see a prompt to set it up:

1. Click **Capture Settings**
1. In the **API Connection** section:
   - **Base URL**: Your UniFi Protect API endpoint
     - Format: `https://[IP-or-hostname]/proxy/protect/integration/v1`
     - Example: `https://192.168.1.1/proxy/protect/integration/v1`
   - **API Key**: Paste the key you generated earlier
   - **Verify SSL**: Disable if using self-signed certificates (common for local UniFi installations)
1. Click **Save**

### Step 4: Camera Discovery

Once connected, LuxUPT automatically discovers all cameras from your UniFi Protect system. Within a few seconds, you should see camera cards appear on the dashboard.

LuxUPT will also test each camera to detect its capabilities:

- API snapshot resolution
- RTSP stream resolution
- Recommended capture method

### Step 5: Verify Capture

Capture is enabled by default. Once cameras are discovered and the API connection is configured, capturing begins automatically.

You'll see the statistics update as images are captured. If you want to adjust settings:

1. Click **Capture Settings**
1. Adjust **Capture Intervals** (e.g., 60 seconds, 180 seconds)
1. Click **Save**

### Step 6: Scheduler (Optional Adjustments)

The scheduler is enabled by default:

- **Run Time**: 1:00 AM
- **Cameras**: All cameras
- **Intervals**: 60 seconds

Tomorrow at 1 AM, LuxUPT will automatically create timelapse videos from the previous day's captures.

To adjust these defaults:

1. Go to **Timelapses** page
1. Click **Scheduler**
1. Change run time, cameras, or intervals as needed
1. Click **Save**

## Skipping the Setup Wizard

If you prefer to pre-configure credentials, add them to your compose file:

```yaml
environment:
  TZ: America/Chicago
  INITIAL_ADMIN_USERNAME: admin
  INITIAL_ADMIN_PASSWORD: your-secure-password
  UNIFI_PROTECT_API_KEY: your-api-key
  UNIFI_PROTECT_BASE_URL: https://your-protect-host/proxy/protect/integration/v1
  UNIFI_PROTECT_VERIFY_SSL: "false"
```

With these set, you can log in immediately and cameras will be discovered automatically. The account is created once, while there are no users, and you choose a new password at the first sign-in.

## Verifying It's Working

After setup, verify everything is working:

1. **Cameras page**: All your cameras should appear with "Connected" status
1. **Statistics**: The "Captures" count should increase every interval
1. **Recent Failures**: Should be empty or show only transient errors
1. **Images page**: Browse to see captured images appearing

If you see issues, check the [Troubleshooting Guide](troubleshooting.md).

______________________________________________________________________

## Documentation

- **Getting Started** (this page)
- [Web Interface Guide](web-interface.md) — Every page and panel explained
- [Configuration](configuration.md) — Environment variables, multi-site setup, storage
- [Troubleshooting](troubleshooting.md) — Common issues and solutions
