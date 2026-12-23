# Release steps

1. **Before tagging:** save one real clip from a Protect console with this code, then play it. The suite runs against a stand-in for Protect's export, so this is the first proof of the real one. The owner approves it first.
1. **On each site that saves clips:** set a Protect username and password under Cameras, Fetch Settings (an API key cannot export recordings), and set `CLIP_OUTPUT_PATH` in the env file when clips belong on another disk. They are kept 90 days unless `CLIP_RETENTION_DAYS` says otherwise.
1. **After the deploy:** create one API key per system, limited to its cameras. Point one trigger at `/api/v1/clip-events` as docs/clips.md shows, beside the old event manager, and compare the two clips. Move the other triggers after that, then stop the old container.
1. **In the change log:** clips and API keys are new, and LuxUPT now has its first JSON API, `/api/v1`.
