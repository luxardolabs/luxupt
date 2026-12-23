# Clips

A clip is footage saved from Protect's recordings around a trigger: a doorbell, a button, a motion sensor. LuxUPT takes the place of the separate UniFi Protect Event Manager.

LuxUPT needs a Protect username and password for this (Cameras, Fetch Settings), because Protect's API key cannot export recordings. The cameras must be recording in Protect.

## How a trigger works

- A trigger opens an event from 5 minutes before it to 5 minutes after it. Both are yours to set.
- Another trigger with the same `identifier`, while the event is recording, moves its end to 5 minutes after that trigger. Pressing a button three times gives one longer clip, not three.
- One video is at most 60 minutes long. If triggers keep coming, the event continues in a second video from the moment the first ends.
- A repeat trigger moves only the end. `past_minutes` counts on the first one.
- Once a key has saved more than 48 hours of footage in a day (overlapping clips each count), or has 10 hours waiting to be saved, new events are refused with a 409.
- About a minute after the event ends, LuxUPT saves one video per camera. A failed export is tried again for most of a day, so a Protect update or restart only delays it. One that still fails is shown as failed on the Clips page.

## Create an API key

An administrator creates keys under System, API Keys. Give each system its own key, limited to the cameras it needs. The key is shown once. Revoking it stops it at once and cancels any event it still has recording.

Send it with every request:

```
Authorization: Bearer <key>
```

## Home Assistant

Put the whole header value in `secrets.yaml`:

```yaml
luxupt_authorization: "Bearer <key>"
```

In `configuration.yaml`:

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

In an automation:

```yaml
actions:
  - action: rest_command.save_clip
    data:
      identifier: front-door
      cameras:
        - 65eb91b702d34c03e40316c2
```

`rest_command` checks the server's certificate. Set `verify_ssl: false` on it only when LuxUPT uses a self-signed one.

### Moving from UniFi Protect Event Manager

The request body is the same. Change the address and add the `authorization` header. `/start` is now `POST /api/v1/clip-events`, `/cancel` is `POST /api/v1/clip-events/cancel` and `/status` is `GET /api/v1/clip-events`. Three things behave differently:

- A repeat trigger without `cameras` keeps the event's cameras. It no longer switches to all of them.
- A repeat trigger that names another camera adds it. It never drops one.
- A repeat trigger with fewer minutes never shortens the event.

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
