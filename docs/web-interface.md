# Web Interface Guide

LuxUPT's web interface provides complete control over your timelapse system. This guide covers every page, panel, and setting.

## Navigation

The interface has four main pages, accessible from the top navigation bar:

- **Cameras** — Capture settings and camera management
- **Timelapses** — Video library and creation
- **Images** — Browse captured snapshots
- **System** — Status, configuration, and users

### Administrators and viewers

An account without **Administrator** turned on is read-only. It can browse cameras, images, timelapses and system status, download videos, and change its own password from the **Password** link in the top bar. Everything that changes something is for administrators: capture, camera and backup settings, creating or deleting timelapses, cancelling jobs, the scheduler, deleting images and cameras, and managing users. Those buttons don't appear for a read-only account.

______________________________________________________________________

## Cameras Page

Your main dashboard for managing cameras and capture settings.

### Statistics Section

Three cards at the top show system health at a glance:

| Stat         | Description                                                                      | Click Action                   |
| ------------ | -------------------------------------------------------------------------------- | ------------------------------ |
| **Captures** | Total successful image captures across all cameras and intervals                 | Opens Capture Statistics Panel |
| **Failed**   | Total failed capture attempts — high numbers indicate problems                   | —                              |
| **Cameras**  | Shows connected cameras (e.g., "8 connected" means 8 of your cameras are online) | —                              |

### Capture Statistics Panel

Click the "Captures" stat card to open detailed statistics.

**Filters:**

- **Camera**: View stats for a specific camera or all cameras
- **Interval**: Filter by capture interval
- **Period**: Last hour, 6 hours, 24 hours, or 7 days

**Charts and Metrics:**

- Success rate over time (line chart)
- Captures per camera (bar chart)
- Failure breakdown by error type
- Average capture time

**Moving through time:** the period is a window you can walk. Back and forward arrows step to the previous or next window of the same length, and a **Now** control jumps you back to the current one. Forward is disabled once you are at the present — so you can compare this afternoon against yesterday afternoon without changing the period.

### Recent Failures Section

A collapsible section showing the most recent capture failures. Helps diagnose problems quickly.

| Column     | Description                              |
| ---------- | ---------------------------------------- |
| **Time**   | When the failure occurred                |
| **Camera** | Which camera failed                      |
| **Int**    | Capture interval that failed             |
| **Error**  | Error message explaining what went wrong |

**Behavior:**

- Automatically expands when new failures occur
- Remembers your collapse preference between sessions
- Shows most recent failures first (up to 10)

**Common Errors:**

- "Connection timeout" — Camera or network is slow
- "Camera disconnected" — Camera went offline
- "Rate limited" — Too many requests, increase offset settings
- "Bad request" — Camera doesn't support requested quality

*Example: If you see repeated "rate limited" errors for the same camera, go to Capture Settings → Camera Distribution and increase Min Offset and Max Offset to spread captures further apart.*

### Camera Grid

Visual cards for each discovered camera, arranged in a responsive grid.

**Card Contents:**

- **Camera Name**: Display name from UniFi Protect
- **Status Dot**: Pulsing green while LuxUPT captures from the camera, still amber when capture is off or the camera is outside its capture times, red when the camera is disconnected
- **Thumbnail**: Most recent captured image (updates periodically)
- **Stats**: Success rate and capture count
- **Off until**: Shown outside the camera's [capture times](#capture-times), with the time capture starts again

Capture is off for a camera when **Camera Active** is off or none of its intervals is enabled, and for every camera when capture is turned off in Capture Settings. Cameras with **Camera Active** off are listed last.

**Card Actions:**

- **Preview** (eye button, administrators only): Shows what the camera sees right now. The picture is not saved and does not count as a capture, and it works while capture is off. Each account gets about 20 previews a minute. Where Protect's quick snapshot is small (under 720 lines), the preview takes a frame from the camera's video stream instead, which takes a few seconds.
- **Click card**: Opens Camera Settings Panel for that camera; a read-only account sees the camera's details instead
- **Click camera name**: Opens Camera Detail Page

**Auto-Refresh:** The camera grid refreshes automatically every 30 seconds to show updated thumbnails and status.

______________________________________________________________________

## Capture Settings Panel

Access via the **Capture Settings** button on the Cameras page. Configures global capture behavior. Only administrators see this panel, because it holds the UniFi Protect credentials.

### Capture Section

| Setting               | Description                                                                                                                                                                                                                                                      | Default |
| --------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------- |
| **Capture Enabled**   | Master switch for all image capture. Turn off to pause the entire system without losing settings.                                                                                                                                                                | On      |
| **High Quality**      | When enabled, requests 1080p+ resolution snapshots from cameras that support it. Some older cameras only support standard resolution.                                                                                                                            | On      |
| **Capture Intervals** | How often to capture images from each camera. Add multiple intervals (e.g., 60s and 180s) to create timelapses at different speeds. Shorter intervals = smoother video but more storage.                                                                         | 60s     |
| **Default Method**    | **Auto**: Let LuxUPT choose based on camera capabilities. **API Snapshot**: Fast, uses UniFi Protect's snapshot API. **RTSP Stream**: Captures a frame from the video stream using FFmpeg — use this for full resolution on cameras with limited API resolution. | Auto    |
| **RTSP Quality**      | When using RTSP capture: **High** = full resolution, **Medium** = 720p equivalent, **Low** = 480p equivalent. Higher quality uses more bandwidth and storage.                                                                                                    | High    |
| **RTSP Format**       | **PNG**: Lossless compression, larger files, best for timelapse quality. **JPEG**: Lossy compression, smaller files, may show artifacts in timelapses.                                                                                                           | PNG     |
| **PNG Compression**   | 0-9 scale. **0** = no compression (fastest, largest files). **6** = balanced. **9** = maximum compression (slowest, smallest files).                                                                                                                             | 6       |
| **RTSP Timeout**      | How long to wait for RTSP capture before giving up. Increase if you have slow network connections or cameras that take time to respond.                                                                                                                          | 15s     |

*Example: With intervals set to 60s and 300s, each camera captures every minute AND every 5 minutes. The 60s interval gives you smooth timelapses; the 300s interval uses less storage for longer-term archival.*

### API Connection Section

| Setting            | Description                                                                                                                                        | Default |
| ------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------- | ------- |
| **Base URL**       | Your UniFi Protect API endpoint. Format: `https://[IP-or-hostname]/proxy/protect/integration/v1`. Find your IP in the UniFi Protect web interface. | —       |
| **API Key**        | The API key you generated in UniFi Protect. Go to Control Plane → Integrations → Your API Keys to create one.                                      | —       |
| **Username**       | A local Protect user, not a Ubiquiti SSO account. Needed for clips and for timelapses made from recordings.                                        | —       |
| **Password**       | That user's password.                                                                                                                              | —       |
| **Verify SSL**     | Enable to validate SSL certificates. **Disable** if using self-signed certificates (common with local UniFi installations).                        | Off     |
| **Camera Refresh** | How often (in seconds) to check UniFi Protect for new, renamed or removed cameras. While a camera is disconnected it is checked every 15 seconds.  | 300s    |

A value set by an environment variable always wins, so its field is shown as set by the environment and cannot be edited here. To change it, change the variable and run `docker compose up -d`; to manage it here instead, remove the variable and do the same. The **Using ENV** badge means the Base URL and the API key both come from the environment.

A saved API key or password is never shown again. Leave the field blank to keep it, type a new value to replace it, or turn on **Remove saved API key** or **Remove saved password** to clear it.

*Example: If your UniFi Protect is at 192.168.1.1, the Base URL would be `https://192.168.1.1/proxy/protect/integration/v1`. If you get SSL errors, turn off Verify SSL — most local UniFi installations use self-signed certificates.*

### Camera Distribution Section

Camera distribution staggers captures across time so each camera fires at its own designated time slot within the interval. Cameras fire independently — a slow camera never blocks the next one from starting on time.

| Setting        | Description                                                                                                                                                 | Default |
| -------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------- | ------- |
| **Min Offset** | Seconds between each camera's capture start time. Each camera is assigned a consecutive slot (Camera 1 at offset 2s, Camera 2 at 4s, Camera 3 at 6s, etc.). | 2s      |
| **Max Offset** | Maximum offset value. Min Offset cannot be larger than this.                                                                                                | 15s     |

Distribution is always active when you have more than one camera. Each capture cycle fires as a background task, so the interval loop always runs on time even if individual cameras take longer than expected.

If the system falls behind (e.g., two full capture cycles are still running when a third would start), the third cycle is skipped and an error is logged to the activity feed.

*Example: With 7 cameras and 2s offset, cameras fire at 2s, 4s, 6s, 8s, 10s, 12s, 14s within each interval. Each camera runs independently — if the camera at 4s takes 10 seconds, the camera at 6s still fires at 6s.*

### Location Section

Latitude and longitude of the site, in degrees. North and east are positive. They are used only to work out sunrise and sunset for cameras set to **Sunrise to sunset**, on this server; nothing is sent anywhere. Two decimals (about a kilometre) are enough.

Leave both fields empty if no camera follows the sun. While one does, the location cannot be removed.

### Performance & Reliability Section

| Setting         | Description                                                                                                                                  | Default |
| --------------- | -------------------------------------------------------------------------------------------------------------------------------------------- | ------- |
| **Timeout**     | How long to wait for a single API request before giving up. Increase if you have slow network or cameras timing out.                         | 30s     |
| **Retries**     | Number of retry attempts when a capture fails. Each retry uses exponential backoff.                                                          | 3       |
| **Retry Delay** | Base delay (seconds) between retry attempts. Actual delay increases with each retry.                                                         | 2s      |
| **Rate Limit**  | UniFi Protect's API limit (typically 10 requests/second). Don't increase unless you know your system supports more.                          | 10      |
| **Buffer**      | Safety margin for rate limiting. **0.8** means use only 80% of the rate limit. Lower values are safer but may slow capture on large systems. | 0.8     |

*Example: With Rate Limit at 10 and Buffer at 0.8, LuxUPT limits itself to 8 requests/second, leaving headroom for other API activity. If you're seeing rate limit errors, try lowering Buffer to 0.6.*

______________________________________________________________________

## Camera Settings Panel

Administrators can click any camera card to configure individual camera settings. These override the global defaults for this specific camera.

### Camera Info Section

Displays read-only information about the camera from UniFi Protect:

| Field           | Description                                                                                        |
| --------------- | -------------------------------------------------------------------------------------------------- |
| **Status**      | Connected or Disconnected                                                                          |
| **Model**       | Camera model (e.g., G4-Pro, G3-Instant)                                                            |
| **MAC**         | Hardware MAC address                                                                               |
| **Video Mode**  | Current recording mode                                                                             |
| **HDR Type**    | HDR capability if supported                                                                        |
| **Full HD API** | Whether the camera supports high-resolution API snapshots                                          |
| **Features**    | Badges showing HDR, Mic, Speaker, and Smart Detection capabilities (Person, Vehicle, Animal, etc.) |

### Detected Capabilities Section

LuxUPT tests each camera to determine the actual resolution you'll get from each capture method.

| Field            | Description                                                                                                         |
| ---------------- | ------------------------------------------------------------------------------------------------------------------- |
| **API Snapshot** | Maximum resolution achieved via API. Cameras with limited API support may show low resolution here (e.g., 640x360). |
| **RTSP Stream**  | Maximum resolution achieved via RTSP (e.g., "2688x1512"). This is your camera's true resolution.                    |
| **Recommended**  | Which method LuxUPT recommends. Will recommend RTSP when API resolution is insufficient.                            |
| **Re-detect**    | Click to re-run capability detection. Useful after firmware updates or if initial detection failed.                 |

**Run detection on all your cameras** to see which ones have limited API resolution. If API shows a tiny resolution like 640x360 but RTSP shows 1920x1080 or higher, switch that camera to RTSP.

*Example: Your G5 Bullet shows API Snapshot at 640x360 but RTSP Stream at 2688x1512. The recommendation says "RTSP". Change Capture Method to "RTSP Stream" and you'll get full 4K resolution in your timelapses instead of thumbnail-quality images.*

### Capture Method

| Option           | When to Use                                                                                       |
| ---------------- | ------------------------------------------------------------------------------------------------- |
| **Auto**         | LuxUPT chooses based on detected capabilities. Recommended if you've run detection.               |
| **API Snapshot** | Force API capture. Use when API detection shows acceptable resolution (1080p+).                   |
| **RTSP Stream**  | Force RTSP capture. Use for cameras where API resolution is limited. Full resolution, but slower. |

### RTSP Quality

Only applies when using RTSP capture method.

| Option     | Description                                                                |
| ---------- | -------------------------------------------------------------------------- |
| **High**   | Full camera resolution. Best quality but largest files and most bandwidth. |
| **Medium** | Reduced resolution (~720p). Good balance of quality and size.              |
| **Low**    | Lowest resolution (~480p). Smallest files, fastest capture.                |

### Enabled Intervals

Select which capture intervals apply to this camera. Useful for:

- Excluding a camera from frequent captures (e.g., only capture every 5 minutes instead of every minute)
- Reducing storage for less important cameras
- Different capture strategies per camera

### Capture Times

The part of the day this camera is captured. Outside it no pictures are taken, so none are stored and UniFi Protect is not asked for any.

| Option                | Captures                                                                                                                                                                                                                                                        |
| --------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **All day**           | Around the clock. The default.                                                                                                                                                                                                                                  |
| **Between two times** | From the start time to the end time every day, in the time zone set by `TZ` or `DISPLAY_TIMEZONE`. An end before the start runs past midnight: 22:00 to 06:00 captures the night. The two times must be at least as far apart as the camera's longest interval. |
| **Sunrise to sunset** | Follows the seasons. Choose how many minutes before sunrise to start and after sunset to end (0 to 180, 30 by default). Needs the location in [Capture Settings](#location-section) first.                                                                      |

- When the clocks change, a time they skip counts as the moment they jump, and an end time that comes twice counts the second time. A short window around the skipped hour is shorter still that day, so it can pass without a picture.
- A capture window that runs past midnight is still filed by calendar day, so a night is split between two days' timelapses.
- Where the sun does not set in summer, **Sunrise to sunset** captures around the clock; where it does not rise in winter, it captures nothing until it does.
- Today's expected count on the camera card covers only the time inside the window.
- The preview button, clips, and timelapses made from UniFi Protect's recordings are not limited by capture times.

*Example: for a garden timelapse without black frames, choose Sunrise to sunset with 30 minutes on either side.*

### Camera Active

Master toggle for this camera. When disabled:

- No images are captured from this camera
- Camera remains in the database
- Existing images and timelapses are preserved
- Re-enable anytime to resume capture

### Danger Zone

| Action            | What Happens                                                                                                                                                                                                                                                 |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **Delete Camera** | Removes the camera from LuxUPT's database. Images and videos on disk are NOT deleted. If the camera is still in UniFi Protect, it is added again on the next camera refresh, with capture on. To stop capturing from it, turn off **Camera Active** instead. |

______________________________________________________________________

## Camera Detail Page

Click a camera's name to view detailed information:

- **Total captures**: Lifetime capture count for this camera
- **Today's captures**: Captures since midnight
- **Timelapse count**: Number of timelapse videos created
- **Latest capture**: Preview with timestamp
- **Model**: The camera's model, such as G5 Bullet
- **Quick actions**: Links to view images or timelapses for this camera

A camera's model is shown here, and its model, firmware version and (for administrators) IP address in the panel its card opens. UniFi Protect gives them only to a signed-in account, so they are left out while no Protect username and password are saved (**Capture Settings → API Connection**). They are read when the settings are saved and once an hour.

______________________________________________________________________

## Timelapses Page

Browse and manage timelapse videos. Two tabs: **Browser** for viewing videos and **Jobs** for monitoring creation progress.

### Browser Tab

#### Statistics Section

| Stat        | Description                          |
| ----------- | ------------------------------------ |
| **Videos**  | Total completed timelapse videos     |
| **Pending** | Jobs queued but not yet started      |
| **Failed**  | Jobs that encountered errors         |
| **Storage** | Total disk space used by video files |

#### Filters

| Filter       | Description                                     |
| ------------ | ----------------------------------------------- |
| **Camera**   | Show timelapses from a specific camera only     |
| **Date**     | Filter to timelapses from a specific date       |
| **Interval** | Filter by capture interval (e.g., 60s, 300s)    |
| **Status**   | Filter by status: Completed, Pending, or Failed |

Filters apply immediately when changed — no need to click a button.

*Example: To find all failed timelapse jobs from this week, filter by Status: Failed. Check the error messages to diagnose — common issues include not enough images or disk space.*

#### Timelapse Library

Video cards display:

- Camera name and date
- Capture interval used
- Video duration and file size
- Creation timestamp
- Status indicator (completed/pending/failed)

**Playing Videos:**

- Click any video card to open the lightbox player
- Video plays directly in browser (no download required)
- Use lightbox controls to navigate between videos
- Click outside or press Escape to close

**Deleting Videos:**

- Click the delete icon on a video card
- Confirm deletion in the popup
- Removes video file from disk and database record

______________________________________________________________________

## Create Timelapse Panel

Access via **Create Timelapse** button on the Timelapses page. Manually create a timelapse video on-demand.

### Step 1: Select Camera

Choose which camera's images to use.

### Step 2: One Day or a Range

- **One day** makes that day's own video. Pick the day from the list; only days with captures of the camera are in it.
- **A range of days** makes one video of every day from the first to the last, both included, from the images LuxUPT has already captured. It fetches nothing from Protect. The range starts out as all of the camera's days. Days without images are skipped.

### Step 3: Select Interval

Only the intervals the chosen days have captures at are listed. When there is just one, it is chosen for you.

### Step 4: Preview

The preview shows, before anything is made:

- **Images**: how many images the video will have
- **Est. Duration**: the length of the video at the scheduler's frame rate
- **Camera** and **Date**, or the first and last day
- What happens to the images: they are kept, or, when **Keep Source Images** is off in the Scheduler Panel, deleted once the video is finished

A range without images is refused.

### Step 5: Create

Click **Create Timelapse** to queue the job. The panel closes and you can:

- Switch to the Jobs tab to monitor progress
- Continue browsing — you'll see the new video when it completes

**Notes:**

- Creating uses the encoding settings from the Scheduler Panel (frame rate, CRF, preset)
- With **Recreate Existing** on, a day's existing video for the same camera and interval is replaced, but only by one made from all of its images. When some of them were deleted since, or it was made before LuxUPT kept that record (2026.12.7 and older), that video may be their only copy: it stays, and the new one is listed beside it. Delete the one you do not want
- A range's video is a file of its own and replaces nothing
- A range follows **Keep Source Images** exactly as a day does. With it off, the images of every day in the range are deleted after the video is checked and saved, and those days can then no longer get a video of their own
- An image captured in the last 2 minutes may still be being written, so it is left for the next video
- Large timelapses (thousands of images) may take several minutes to encode. Half a year at 60 seconds is about 260,000 images and takes hours: raise **Timeout** in the Scheduler Panel first if your machine encodes fewer than 18 images a second
- If the camera's capture method was changed within a range, its PNG and JPG images are joined at the size of the first image, for up to 7 changes

*Example: To create a timelapse of last Saturday's garden activity: select your garden camera, pick Saturday's date, choose the 60s interval. The preview shows 1,440 images spanning 6 AM to 8 PM — click Create Timelapse and check the Jobs tab for progress.*

______________________________________________________________________

## Historical Timelapse Panel

Access via **Historical** on the Timelapses page. Builds a timelapse for days you never had live capture running, by pulling frames from the recordings already stored on your NVR.

This is the panel to use when you want footage of something that already happened. Normal timelapse creation can only use images LuxUPT captured at the time; this one reads Protect's own recording stream, so the only limit is how far back your NVR still holds recordings.

**Requires a local Protect user.** Set `UNIFI_PROTECT_USERNAME` and `UNIFI_PROTECT_PASSWORD` — the API key alone cannot read recordings. See [Configuration](configuration.md). Without them this panel tells you what is missing rather than failing when you submit.

| Setting          | Description                                                                                      |
| ---------------- | ------------------------------------------------------------------------------------------------ |
| **Camera**       | Which camera to pull from. The available recording range is shown for the one you pick.          |
| **Date range**   | Start and end date. Presets cover the last 7 / 14 days or everything available.                  |
| **Daily window** | Optional start and end time, so you get (say) 08:00–18:00 each day instead of the full 24 hours. |
| **Interval**     | Seconds between frames — the same meaning as a live capture interval.                            |
| **Output**       | **Per day** gives one video per date. **Combined** gives a single video across the whole range.  |
| **Keep images**  | Whether the fetched frames are kept after the video is built.                                    |

The available range is shown in **your browser's** time zone, not the server's.

Fetching is rate-limited the same way live capture is, so a long range takes a while — it runs as a normal job and appears on the **Jobs** tab with progress. With **Keep images** off, a day that already has a video, which **Recreate Existing** in the Scheduler Panel says to leave alone, is not fetched again. A range ending too close to now is pulled back automatically, because Protect needs roughly a minute before a frame is in the recording stream.

## Scheduler Panel

Access via **Scheduler** button on the Timelapses page. Configures automatic daily timelapse creation. The scheduler runs once per day at the configured time.

### Schedule Section

| Setting                | Description                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    | Default  |
| ---------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------- |
| **Enable Scheduler**   | Master switch for automatic timelapse creation. When disabled, no automatic videos are created (you can still create them manually).                                                                                                                                                                                                                                                                                                                                                                           | On       |
| **Source**             | Where frames come from: **Captured** (images LuxUPT captured live) or **Recordings** (pulled from the NVR, as in the Historical panel). An option you have not configured is shown as unavailable with the reason.                                                                                                                                                                                                                                                                                             | Captured |
| **Run Time**           | What time of day the scheduler runs (24-hour format). Recommended: late night when system load is low.                                                                                                                                                                                                                                                                                                                                                                                                         | 01:00    |
| **Days Back**          | Which day to process. **1** = yesterday (most common), **2** = two days ago, etc. Using 1 ensures a full day of captures is available.                                                                                                                                                                                                                                                                                                                                                                         | 1        |
| **Concurrent**         | Number of videos to encode simultaneously. Higher values finish faster but use more CPU/RAM.                                                                                                                                                                                                                                                                                                                                                                                                                   | 2        |
| **Keep Source Images** | When enabled, images are preserved after video creation. When disabled, exactly the frames a video was built from are deleted after it is created, with their thumbnails, to save storage. Frames it did not use (another format, a folder from before a camera rename, or one captured during the encode) are kept. Each scheduled, on-demand or CLI job records this setting when it is created; a historical job uses its own **Keep images** choice and deletes only frames inside the windows it fetched. | On       |
| **Recreate Existing**  | When enabled, existing videos for the same camera/date/interval are overwritten while their source images are still there; a video whose images were deleted stays, and the new one is listed beside it. When disabled, existing videos are skipped. Disable if you want to skip dates that already have videos.                                                                                                                                                                                               | On       |

*Example: With Run Time at 01:00, Days Back at 1, and Concurrent at 2, LuxUPT creates yesterday's timelapses at 1 AM, encoding 2 videos at a time. A system with 8 cameras at one interval would create 8 videos, 2 at a time.*

#### Missed Nights

If LuxUPT is not running at the run time, is restarted before the videos are finished, or cannot reach Protect when it needs to, that night is made up:

- It is made as soon as LuxUPT can, the oldest missed night first. While Protect does not answer, it is tried again after 15 minutes, and with **Recordings** as the source less and less often, up to every 4 hours.
- A camera whose video fails is tried 4 times, 15 minutes apart, and then given up. The activity log says so.
- With **Recordings** as the source, a camera whose recordings Protect does not give is given up after 8 tries, over more than 15 hours, and only when a later night is waiting and another video has been made.
- With **Recordings** as the source, a fetch in which Protect failed on more than 1 frame in 10 makes no video and is tried again. The images it got stay on disk. A camera Protect has no recordings of is not tried again.
- Cancelling one of the night's jobs is final: that video is not made up.
- With **Captured** as the source, a missed night is made from the images that are still there, so it does not need Protect. A day without images gets no video.
- A video already finished for that night is left as it is.
- Only the last 31 nights are made up. Leaving the scheduler off over a run time gives up the nights not made by the time you turn it on again.

Each miss is written to the activity log.

### Cameras & Intervals Section

Control which timelapses are created:

| Setting       | Description                                                                                                                                                                       | Default     |
| ------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------- |
| **Cameras**   | Check cameras to include in automatic timelapse creation. Uncheck cameras you don't want daily videos for (e.g., low-priority cameras). Click "Select All" to quickly enable all. | All cameras |
| **Intervals** | Check which capture intervals to create videos for. If you capture at 60s and 180s, you can choose to only create videos for one interval to save processing time and storage.    | 60s         |

*Example: If you have 10 cameras but only want daily timelapses for your 3 front-facing cameras, uncheck the 7 indoor cameras. They still capture images, but the scheduler won't create videos for them automatically.*

### Video Encoding Section

These settings control FFmpeg video encoding. Changes affect all future timelapses.

| Setting           | Description                                                                                                                           | Default |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------- | ------- |
| **Frame Rate**    | Output video frames per second. Higher = smoother playback but shorter video duration.                                                | 30      |
| **Quality (CRF)** | Constant Rate Factor (0-51). **Lower = better quality, larger files**. 0 is lossless, 51 is worst.                                    | 23      |
| **Timeout**       | Maximum seconds to wait for encoding. Increase for very long timelapses (thousands of images).                                        | 14400   |
| **Pixel Format**  | Video color format. **yuv420p** is most compatible. **yuv444p** preserves more color but larger files. **rgb24** for maximum quality. | yuv420p |
| **Preset**        | Encoding speed vs compression tradeoff. Slower presets = smaller files but longer encoding time.                                      | medium  |

#### Encoding Presets Explained

| Preset    | Speed         | File Size      | When to Use                   |
| --------- | ------------- | -------------- | ----------------------------- |
| ultrafast | Fastest       | Largest        | Testing, previews             |
| superfast | Very fast     | Very large     | Quick processing needed       |
| veryfast  | Fast          | Large          | Balance toward speed          |
| faster    | Above average | Above average  | Slight speed preference       |
| fast      | Slightly fast | Slightly large | Minor speed preference        |
| medium    | Balanced      | Balanced       | **Recommended default**       |
| slow      | Slow          | Small          | Quality preference            |
| slower    | Very slow     | Very small     | High quality preference       |
| veryslow  | Slowest       | Smallest       | Maximum compression, archival |

#### CRF Quality Guide

| CRF Value | Quality           | Use Case                 |
| --------- | ----------------- | ------------------------ |
| 0         | Lossless          | Archival, editing source |
| 17-18     | Visually lossless | High quality viewing     |
| 19-23     | Excellent         | **Recommended range**    |
| 24-28     | Good              | Balance quality/size     |
| 29-35     | Fair              | Small file priority      |
| 36+       | Poor              | Not recommended          |

*Example: For a construction site timelapse you'll share publicly, use CRF 20 and preset "slow" for excellent quality. For internal review copies, CRF 28 and preset "fast" saves encoding time and storage.*

______________________________________________________________________

## Jobs Tab

Monitor timelapse creation jobs in real-time. The page auto-updates every 5 seconds.

### Statistics Section

Same statistics as Browser tab, but updates automatically to reflect job progress.

### Job Queue

Jobs are organized by status:

**Active Jobs:**

- Currently encoding videos
- Shows progress bar with percentage
- Displays camera name, date, and interval
- Progress updates in real-time

**Pending Jobs:**

- Queued and waiting to start
- Will begin when an active slot opens (based on "Concurrent" setting in Scheduler)
- Shows position in queue

**Recently Completed:**

- Finished jobs from the current session
- Shows success or failure status
- Failed jobs display error message
- A finished video that lacks images says so. A damaged file, an image still being written, and the JPGs of a day that also has PNGs are left out and kept. When an image is missing from the video for another reason, all of its source images are kept, whatever **Keep Source Images** says
- Successful jobs show file size and duration

**Cancelling and removing:**

- The trash button on an active or pending job cancels it. Click once to arm it (it turns red), and again within 3 seconds to confirm.
- A cancelled job keeps its source images and any video the day already had. Cancelling a job that has just finished changes nothing.
- On a finished job the same button removes it from the list. Its video stays in the Browser tab.

### Job States

| State           | Description                                                   |
| --------------- | ------------------------------------------------------------- |
| **Pending**     | Queued, waiting for available encoding slot                   |
| **In Progress** | Currently encoding — progress bar shows completion percentage |
| **Completed**   | Successfully finished — video is available in Browser         |
| **Failed**      | Encountered an error — check error message for details        |

**Common Failure Reasons:**

- Not enough images (need at least 2 images to create video)
- Disk full
- FFmpeg timeout (increase timeout in Scheduler settings)
- Images were deleted while the video was being made, for example by another job for the same day with **Keep Source Images** off. The images that are left are kept
- Images corrupted or unreadable

______________________________________________________________________

## Images Page

Browse and manage captured snapshots. Images are stored on disk and tracked in the database.

### Filters

| Filter       | Description                                                                                    |
| ------------ | ---------------------------------------------------------------------------------------------- |
| **Camera**   | Show images from a specific camera only, or "All Cameras" to see everything                    |
| **Date**     | Filter to a specific capture date — dates shown are those with available images                |
| **Interval** | Filter by capture interval (e.g., 60s, 180s) — useful when you capture at multiple frequencies |
| **Per Page** | How many images to show per page: 36, 72, or 108 — higher values load more thumbnails at once  |

Filters apply immediately when changed — no need to click a button.

*Example: To review yesterday's captures from your front door camera at 60s interval, select that camera, pick yesterday's date, select 60s, and browse through the thumbnails to verify capture quality.*

### Statistics Section

| Stat             | Description                                                        |
| ---------------- | ------------------------------------------------------------------ |
| **Total Images** | Number of images matching current filters (or total if no filters) |
| **Storage**      | Total disk space used by captured images                           |
| **Cameras**      | Number of cameras with captured images                             |
| **Dates**        | Number of unique dates with images                                 |
| **Intervals**    | Number of different capture intervals in use                       |

### Image Browser

- **Thumbnail Grid**: Responsive grid that adjusts to screen size. Thumbnails are generated automatically for fast loading.
- **Lightbox**: Click any image to open full-size in a lightbox overlay. Use arrow keys or on-screen buttons to navigate between images.
- **Full Resolution**: Click the link in lightbox to open the original full-resolution image in a new tab.
- **Pagination**: Navigate through large collections with page controls at the bottom.

______________________________________________________________________

## Delete Images Panel

Access via the red **Delete** button on the Images page. **Use with caution — deletions are permanent.**

### Step 1: Select Images

Use filters to narrow down which images to delete. Choose at least one: the panel won't delete everything at once.

| Filter       | Effect                                                           |
| ------------ | ---------------------------------------------------------------- |
| **Camera**   | Delete only from specific camera, or leave blank for all cameras |
| **Date**     | Delete only from specific date, or leave blank for all dates     |
| **Interval** | Delete only specific interval, or leave blank for all intervals  |

### Step 2: Preview

Before deletion, you'll see the total count and size of the images that will be deleted, broken down by camera, date and interval.

### Step 3: Confirm

Click the button twice to permanently delete. This action:

- Removes image files from disk
- Removes records from database
- Cannot be undone

If the images change after the preview, for example because capture is still running, nothing is deleted and you're asked to check again. To delete images from a date that's still being captured, stop capture first in Capture Settings.

What the last delete did stays on the panel while you choose the next filter. After each delete the filters go back to all, and no delete button is shown until you choose again.

**Common Use Cases:**

- Delete old images to reclaim storage (filter by old dates)
- Remove failed captures from a problematic camera
- Clean up a specific interval you no longer need

*Example: To free up space by deleting last month's images while keeping this month's, filter to dates from last month (one date at a time, or delete all from a specific camera). After verifying the preview shows the right images, confirm deletion.*

______________________________________________________________________

## System Page

System status and configuration overview. Two tabs: **Status** and **Users**.

### Status Tab

#### Statistics Section

Quick overview of system health:

| Stat          | Description                                        |
| ------------- | -------------------------------------------------- |
| **Cameras**   | Total cameras in the system                        |
| **Captures**  | Total images captured since installation           |
| **Disk Used** | Percentage of disk space used on the output volume |
| **Database**  | Size of the SQLite database file                   |

Above these, a warning appears once the database holds more than 1 GB while captures or activity are kept for ever. See [History](configuration.md#history).

#### System Status Section

Four cards showing detailed system information:

**Service Status Card:**

| Field                  | Description                                                          |
| ---------------------- | -------------------------------------------------------------------- |
| **Web Interface**      | Always enabled when you can see this page                            |
| **Image Capture**      | Whether automatic capture is running — shows "Enabled" or "Disabled" |
| **Timelapse Creation** | Whether the scheduler is enabled for automatic video creation        |
| **Capture Method**     | Current default capture method (API or RTSP)                         |
| **Fetch Intervals**    | Active capture intervals (e.g., "60, 180s")                          |
| **Rate Limit**         | Current API rate limit setting (requests per second)                 |

**Storage Card:**

| Field           | Description                                                                                                    |
| --------------- | -------------------------------------------------------------------------------------------------------------- |
| **Disk Space**  | Visual progress bar showing used vs total disk space — color changes from green to yellow to red as disk fills |
| **Images**      | Total size of all captured images on disk                                                                      |
| **Videos**      | Total size of all timelapse videos on disk                                                                     |
| **Output Path** | Filesystem path where data is stored (inside container)                                                        |

*Example: If disk usage shows 85% with 50GB of images and 5GB of videos, you're running low on space. Either enable "Delete images after video creation" in Scheduler settings, or use Delete Images to remove old captures.*

**Database Card:**

| Field             | Description                                                                                            |
| ----------------- | ------------------------------------------------------------------------------------------------------ |
| **Captures**      | Number of capture records in database (may differ from files on disk if files were deleted externally) |
| **Timelapses**    | Number of timelapse records in database                                                                |
| **Cameras**       | Number of cameras tracked in database                                                                  |
| **Database Size** | SQLite database file size                                                                              |

**Version Card:**

| Field            | Description                                      |
| ---------------- | ------------------------------------------------ |
| **Version**      | LuxUPT application version (e.g., 1.1.2)         |
| **Build Date**   | When this version was built                      |
| **Timezone**     | Configured timezone from TZ environment variable |
| **Platform**     | Operating system (typically Linux in Docker)     |
| **Python**       | Python version running the application           |
| **Architecture** | CPU architecture (amd64, arm64, etc.)            |

#### Backup Settings Section

Configure automatic database backups. Backups use SQLite's native hot-backup API and run safely while the application is active. Only administrators can change these settings, because a backup is a full copy of the database.

| Setting              | Description                                                       | Default       |
| -------------------- | ----------------------------------------------------------------- | ------------- |
| **Retention**        | Number of backups to keep. Set to 0 to disable automatic backups. | 0 (disabled)  |
| **Interval**         | Seconds between backups                                           | 3600 (1 hour) |
| **Backup Directory** | Subdirectory within the output volume for backup files            | `backups`     |

Backups are stored as `output/backups/timelapse_YYYYMMDD_HHMMSS.db`. Old backups beyond the retention count are automatically pruned. A changed setting counts within a minute. Turning backups off keeps the interval and the directory for the next time.

**Back Up Now**, at the top of the same panel, makes one backup right away, whether or not the schedule is on. The panel shows that it is running, then the file's name and size, or what went wrong. You can close the panel: the backup carries on. Only one backup runs at a time, so pressing the button while one is running, a scheduled one included, shows that one. With the schedule on, a backup made this way counts towards **Retention** like any other. With it off, nothing is pruned. Pruning only ever deletes files named like a backup, so a copy you renamed stays.

#### Activity Feed

There is a full **Activity** page in the navigation, in addition to the summary feed here. It opens on **Problems**, because that is usually why you are looking, and offers:

- a time range — last 24 hours, 7 days, 30 days, or everything
- a filter by kind of event
- grouping by day, with summary cards for the range
- paging, and the full message shown inline so it can be copied

The page and the feed show the same system events, including:

- **Capture failures** — Individual camera capture errors (timeouts, connection failures, retry exhaustion) are logged with camera name, interval, and error message
- **Timelapses** — Each job's start, and its completion or failure with the reason
- **Cycle skips** — If the capture system falls behind (previous cycles still running when a new one would start), an error is logged identifying the affected interval

Check the activity feed when diagnosing capture rate issues or investigating why a camera is missing images.

#### Configuration Section

Three cards showing current configuration (read-only view):

**API Settings Card:**

| Field              | Description                                              |
| ------------------ | -------------------------------------------------------- |
| **API URL**        | Configured UniFi Protect API endpoint (partially masked) |
| **SSL Verify**     | Whether SSL certificate verification is enabled          |
| **Capture Method** | Default capture method for new cameras                   |
| **High Quality**   | Whether high-quality snapshots are requested             |

**Rate Limiting Card:**

| Field                | Description                                        |
| -------------------- | -------------------------------------------------- |
| **Rate Limit**       | Maximum API requests per second                    |
| **Safety Buffer**    | Percentage of rate limit actually used (e.g., 80%) |
| **Concurrent Limit** | Maximum simultaneous capture requests              |
| **Max Retries**      | Retry attempts for failed captures                 |

**Timelapse Settings Card:**

| Field             | Description                                         |
| ----------------- | --------------------------------------------------- |
| **Frame Rate**    | Video output frames per second                      |
| **Quality (CRF)** | Video quality setting (lower = better)              |
| **Preset**        | FFmpeg encoding preset                              |
| **Intervals**     | Capture intervals configured for timelapse creation |

______________________________________________________________________

### Users Tab

Manage user accounts for web interface authentication.

#### User List

Shows all users with their username, creation date, and last login time.

#### Add User

Click **Add User** button to create a new account:

1. Enter username (must be unique)
1. Enter password (at least 12 characters)
1. Confirm password
1. Enter your own password, the one you sign in with
1. Click **Create User**

#### Edit User

Click the edit icon next to any user to modify:

- Change username
- Change another user's password. Your own password is changed at `/account/password`, which asks for the current one
- Make someone an administrator, or stop them being one
- Setting a password or making someone an administrator asks for your own password, so a borrowed or copied session can't give itself an account without it. A browser that has your password saved may fill it in, so lock a computer you share. Five wrong tries lock it for up to 15 minutes. See [Locked Out of the Password Change Page](troubleshooting.md#locked-out-of-the-password-change-page)
- Changes take effect immediately
- A form left open does not save over someone else's change: if the user was renamed, deleted, or made or unmade an administrator after you opened it, LuxUPT asks you to open it again

#### Delete User

Click the delete icon to remove a user:

- Requires confirmation
- Cannot delete the last remaining user (system requires at least one account)
- Deleted users are immediately logged out

**Notes:**

- Multiple users can be logged in simultaneously
- Signing out on one device signs that user out on all of them. Other users stay signed in

*Example: To give a colleague access to view timelapses, create a user account for them. They can log in from their own device and browse videos without affecting your session.*

______________________________________________________________________

## Login Page

Standard authentication page with:

- Username field
- Password field
- "Sign in" button

**Session Details:**

- Sessions last 7 days by default (configurable via `ACCESS_TOKEN_EXPIRE_MINUTES`)
- Login is rate-limited to prevent brute force attacks (5 attempts per minute by default)
- After successful login, you're redirected to the Cameras page

**Logout:** Click **Logout** in the top navigation bar. On a phone, it is in the menu. It signs you out on every device and browser you are signed in on, so a copied session stops working too.

______________________________________________________________________

## Clips Page

Footage saved around a trigger, newest first, with the events still recording above the list. Filter by camera or status. Play or download a saved clip; an administrator can also delete one, save one by hand with **Save a Clip**, or set [how long clips are kept](clips.md#how-long-clips-are-kept) with **Clip Settings**. A clip that could not be saved says why. See [Clips](clips.md) for triggers and Home Assistant.

### API Keys Tab

Under **System**, for administrators. Create one key for each system that saves clips, for all cameras or only the ones it needs, and copy it when it is shown: it is not shown again. **Revoke** stops a key at once. **Set Up Home Assistant**, on the same page, gives the settings to copy, with your address and each camera's id filled in.

______________________________________________________________________

## Documentation

- [Getting Started](getting-started.md) — Setup, first-run wizard, connecting to UniFi Protect
- **Web Interface Guide** (this page)
- [Configuration](configuration.md) — Environment variables, multi-site setup, storage
- [Troubleshooting](troubleshooting.md) — Common issues and solutions
