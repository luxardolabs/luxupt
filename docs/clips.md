# Clips

A clip is footage saved from Protect's recordings around a trigger: a doorbell, a button, a motion sensor.

LuxUPT needs a Protect username and password for this (Cameras, Fetch Settings), because Protect's API key cannot export recordings. The cameras must be recording in Protect.

## How a trigger works

- A trigger opens an event from 5 minutes before it to 5 minutes after it. Both are yours to set.
- Another trigger with the same `identifier`, while the event is recording, moves its end to 5 minutes after that trigger. Pressing a button three times gives one longer clip, not three.
- One video is at most 60 minutes long. If triggers keep coming, the event continues in a second video from the moment the first ends.
- A repeat trigger moves only the end, and only later: fewer minutes never shorten the event. `past_minutes` counts on the first one.
- A repeat trigger that names another camera adds it. One without `cameras` keeps the event's cameras.
- Once a key has saved more than 48 hours of footage in a day (overlapping clips each count), or has 10 hours waiting to be saved, new events are refused with a 409.
- About a minute after the event ends, LuxUPT saves one video per camera. A failed export is tried again for most of a day, so a Protect update or restart only delays it. One that still fails is shown as failed on the Clips page.

## How long clips are kept

A clip is deleted with its video 90 days after it ended, or as many as `CLIP_RETENTION_DAYS` says. An administrator changes that under **Clip Settings**, on the System page or at the foot of the Clips page. Set 0 to keep every clip until you delete it. If a shorter time deletes clips you have now, LuxUPT says how many and asks first.

## Create an API key

An administrator creates keys under System, API Keys. Give each system its own key, limited to the cameras it needs. The key is shown once. Revoking it stops it at once and cancels any event it still has recording.

Send it with every request:

```
Authorization: Bearer <key>
```

## Home Assistant

LuxUPT shows these steps with your own address and camera ids filled in, ready to copy: **System, API Keys, Set Up Home Assistant**.

1. **Create a key** and choose the cameras it may save. The simplest setup is one key for one camera: its automation then needs no camera id. A second camera with its own key also needs its own line in `secrets.yaml` and its own command.

1. **Store the key** in `secrets.yaml`:

   ```yaml
   luxupt_authorization: "Bearer <key>"
   ```

1. **Add the command** to `configuration.yaml`, then restart Home Assistant. If the file already has a `rest_command:` line, add only the part below it. If that line is `rest_command: !include rest_command.yaml`, paste into that file instead, without the first line and with two fewer spaces before each other line.

   ```yaml
   rest_command:
     save_clip:
       url: "https://<your LuxUPT address>/api/v1/clip-events"
       method: POST
       headers:
         authorization: !secret luxupt_authorization
         content-type: "application/json"
       payload: >
         {
           "identifier": "{{ identifier }}",
           "past_minutes": {{ past_minutes | default(5) }},
           "future_minutes": {{ future_minutes | default(5) }},
           "cameras": {{ cameras | default("all") | tojson }}
         }
   ```

   `rest_command` checks the server's certificate. Add `verify_ssl: false` under `method` only if LuxUPT uses a self-signed one.

1. **Add an automation.** Create one, choose **Edit in YAML** and paste this. Change the trigger to your own doorbell or sensor. If LuxUPT refuses the request or does not answer, you get a notification in Home Assistant. To get it on your phone, replace `persistent_notification.create` with your phone's action, such as `notify.mobile_app_your_phone`. Keep this part: otherwise a revoked key or a reached limit shows only in Home Assistant's log.

   ```yaml
   alias: Save a clip when the doorbell rings
   triggers:
     - trigger: state
       entity_id: binary_sensor.front_door_doorbell
       to: "on"
   actions:
     - action: rest_command.save_clip
       data:
         identifier: front-door
       response_variable: saved
       continue_on_error: true
     - if: "{{ saved is not defined or saved.status != 200 }}"
       then:
         - action: persistent_notification.create
           data:
             title: LuxUPT did not save a clip
             message: "{{ saved.content.message | default(saved.content) if saved is defined else 'LuxUPT did not answer' }}"
   ```

   `identifier` is your name for the event. Add `past_minutes` or `future_minutes` under it to change the 5 minutes.

1. **Choose cameras, if the key covers more than one.** Without `cameras`, every camera the key covers is saved. To save only some, add their ids under `identifier`:

   ```yaml
         cameras:
           - 65eb91b702d34c03e40316c2
   ```

   Every camera's id is on the API Keys page, and on the camera's own panel under Cameras.

1. **Try it.** Run the automation. The event shows on the Clips page at once, and its clip about a minute after the event ends.

### Test a key

```bash
curl -H "Authorization: Bearer <key>" https://<your LuxUPT address>/api/v1/clip-events
```

A key that works answers with `"data"`. The table under [API](#api) says what an error means. Add `-k` when LuxUPT uses a self-signed certificate.

## API

| Request                           | Body or query                                             | Does                                                                     |
| --------------------------------- | --------------------------------------------------------- | ------------------------------------------------------------------------ |
| `POST /api/v1/clip-events`        | `identifier`, `past_minutes`, `future_minutes`, `cameras` | Opens an event, or extends the one recording                             |
| `POST /api/v1/clip-events/cancel` | `identifier`                                              | Cancels the event that is recording; a video it already finished is kept |
| `GET /api/v1/clip-events`         | `identifier` (optional)                                   | This key's recent events, and how each clip went                         |

Only `identifier` is required. `cameras` is a list of camera ids, or `"all"` for every enabled camera the key covers. A key sees, extends and cancels only the events it opened.

A success is `{"data": ...}`. An error is `{"error": "<CODE>", "message": "..."}`:

| Status | Means                                                                              |
| ------ | ---------------------------------------------------------------------------------- |
| 400    | A camera does not exist, the key has no camera left, or the trigger covers no time |
| 401    | The key is missing, wrong or revoked                                               |
| 403    | The key does not cover one of those cameras                                        |
| 404    | Nothing is recording under that name to cancel                                     |
| 409    | The key is at its limit of events or footage                                       |
| 422    | A field is missing or out of range                                                 |
| 429    | Too many requests; try again in a minute                                           |
