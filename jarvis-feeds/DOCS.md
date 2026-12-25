# Jarvis Feeds Service

Moves the Jarvis One fetch tier off agent-run jobs and into Home Assistant
("HA as the engine, Muse as the brain"). It does three dumb jobs on timers
and exercises no judgment:

- **Cameras** — pulls stills for the 8 Wyze Bridge cameras through HA'
   `camera_proxy`, rotates the Nuggz Crate Cam 90° counterclockwise (it is
     mounted sideways), and uploads each still plus a `manifest.json` health
     manifest to Cloudflare R2.
   - **House** — uploads the thermostat and garage temperature/humidity states.
    - **Weather** — fetches NWS alerts (Grand Forks), METARs (KGFK, KBJI, KRDR),
       and the Open-Meteo 10-day forecast, and uploads the raw payloads untouched.
       Interpretation stays with Muse.

     After every camera cycle it also posts its own health back into HA as
  `sensor.jarvis_feeds_status` and `sensor.jarvis_feeds_cameras`, so a dead
  feed is visible in HA itself. Jarvis reads the bucket through an
  authenticated Cloudflare Worker gate (see `worker/` in this repository) —
  nothing in the bucket is publicly reachable.

  ## Configuration

  | Option | Default | Meaning |
  |---|---|---|
  | `r2_account_id` | _(blank)_ | Cloudflare account ID for the R2 endpoint |
  | `r2_access_key_id` | _(blank)_ | R2 API token access key ID |
  | `r2_secret_access_key` | _(blank)_ | R2 API token secret access key |
  | `r2_bucket` | `jarvis-feeds` | Feed bucket name |
  | `camera_interval_day_seconds` | `60` | Camera cadence inside the day window |
  | `camera_interval_night_seconds` | `300` | Camera cadence outside the day window |
  | `day_window_start` | `07:00` | Day window start (America/Chicago) |
  | `day_window_end` | `22:00` | Day window end (America/Chicago) |
  | `house_interval_seconds` | `300` | House-state cadence |
  | `weather_interval_seconds` | `900` | Weather cadence |

  With the R2 options blank the add-on still runs and pulls — it just skips
  uploads and logs a warning — so it can be installed before the Cloudflare
  side exists.

  ## The R2 token must be bucket-scoped

  Create the R2 API token in the Cloudflare dashboard with **Object Read &
  Write permission on the `jarvis-feeds` bucket only**. That scoping is the
  point of the design: the credential stored in this add-on's options can
  touch the feed bucket and nothing else in the account. Never paste an
  account-wide Cloudflare API key or a global API token here, and never put
  the token in this repository.
  
