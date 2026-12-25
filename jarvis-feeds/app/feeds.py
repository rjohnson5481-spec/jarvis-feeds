#!/usr/bin/env python3
"""Jarvis Feeds Service — a Home Assistant add-on.

Fetch / transform / publish with no judgment in it (Rob's architecture rule:
"HA as the engine, Muse as the brain"). Three modules on independent
schedules:

  cameras  pull stills for the 8 Wyze Bridge cameras from HA's camera_proxy,
           rotate the crate cam, push stills + a manifest to Cloudflare R2
  house    push thermostat + garage temp/humidity states to R2
  weather  fetch NWS alerts / METARs / Open-Meteo raw payloads, push to R2

Health is reported back into HA as API-posted states after every camera
cycle (sensor.jarvis_feeds_status, sensor.jarvis_feeds_cameras). Those are
not registry entities — an HA restart clears them and this service re-posts
within one cycle, by design (PLAN.md §1).

Access notes:
  * Options come from /data/options.json, written by the Supervisor from the
    add-on configuration. Secrets live there and nowhere else.
  * HA Core is reached ONLY through the Supervisor proxy at
    http://supervisor/core/api with the Supervisor-injected SUPERVISOR_TOKEN
    (granted by `homeassistant_api: true` in config.yaml). This service never
    sees a user long-lived token — the Supervisor API refuses those anyway.
  * R2 is written through its S3-compatible endpoint with a bucket-scoped
    token. If the R2 options are still blank (pre-install-session), uploads
    are skipped with a warning and the pull side keeps running.
"""

import concurrent.futures
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Chicago")
HA_BASE = "http://supervisor/core/api"
OPTIONS_PATH = "/data/options.json"
USER_AGENT = "JarvisFeeds/0.1 (home assistant addon)"

# (feed key, HA entity). Stills land in R2 at cameras/<key>.jpg.
CAMERAS = [
    ("garage-cam", "camera.garage_cam_bridge"),
    ("garage-cam-2", "camera.garage_cam_2_bridge"),
    ("orions-room", "camera.orion_s_room_bridge"),
    ("malis-room", "camera.mali_s_room_bridge"),
    ("basement", "camera.basement_cam_bridge"),
    ("nuggz-cam", "camera.nuggz_cam_bridge"),
    ("back-yard", "camera.back_yard_cam_2_bridge"),
    # Created via the REST config flow on Dec 24, 2026, so it carries an
    # auto-derived entity id instead of a *_bridge name. It is mounted
    # sideways, so its stills are rotated 90 deg CCW before upload.
    ("nuggz-crate-cam", "camera.192_168_50_177_2"),
]
ROTATE_CCW_KEY = "nuggz-crate-cam"

HOUSE_ENTITIES = [
    "climate.thermostat",
    "sensor.garage_temp_temperature",
    "sensor.garage_humidity_humidity",
]
# Only these attributes cross to the feed; HA state objects carry far more.
HOUSE_ATTRIBUTE_WHITELIST = (
    "temperature",
    "current_temperature",
    "humidity",
    "friendly_name",
)

# Grand Forks, ND. Weather is packaged raw — interpretation is Muse's job.
LAT, LON = "47.9077", "-97.0935"
WEATHER_SOURCES = {
    "nws_alerts": f"https://api.weather.gov/alerts/active?point={LAT},{LON}",
    "metars": "https://aviationweather.gov/api/data/metar?ids=KGFK,KBJI,KRDR&format=json&hours=3",
    "open_meteo": (
        "https://api.open-meteo.com/v1/forecast"
        f"?latitude={LAT}&longitude={LON}"
        "&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max"
        "&temperature_unit=fahrenheit&timezone=America%2FChicago&forecast_days=10"
    ),
}

DEFAULT_OPTIONS = {
    "r2_account_id": "",
    "r2_access_key_id": "",
    "r2_secret_access_key": "",
    "r2_bucket": "jarvis-feeds",
    "camera_interval_day_seconds": 60,
    "camera_interval_night_seconds": 300,
    "day_window_start": "07:00",
    "day_window_end": "22:00",
    "house_interval_seconds": 300,
    "weather_interval_seconds": 900,
    "history_retention_seconds": 3600,
}

STOP = False


def _handle_signal(signum, _frame):
    # Python runs as PID 1 (run.sh execs it); without a handler installed,
    # SIGTERM would not be delivered at all and the Supervisor would have
    # to SIGKILL us after its timeout.
    global STOP
    log(f"received signal {signum}, shutting down")
    STOP = True


def log(message):
    stamp = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S %Z")
    print(f"[{stamp}] {message}", flush=True)


def now_iso():
    return datetime.now(TZ).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# Options and HTTP plumbing
# --------------------------------------------------------------------------

def load_options():
    options = dict(DEFAULT_OPTIONS)
    try:
        with open(OPTIONS_PATH, "r", encoding="utf-8") as fh:
            options.update(json.load(fh))
    except FileNotFoundError:
        log(f"no {OPTIONS_PATH} found, using built-in defaults")
    except (OSError, ValueError) as exc:
        log(f"could not read options ({exc}), using built-in defaults")
    return options


def http_request(method, url, headers=None, body=None, timeout=30):
    request = urllib.request.Request(url, data=body, method=method)
    request.add_header("User-Agent", USER_AGENT)
    for name, value in (headers or {}).items():
        request.add_header(name, value)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.status, response.read()


class HomeAssistant:
    """Thin client for the Supervisor-proxied HA Core API."""

    def __init__(self, token):
        self._headers = {"Authorization": f"Bearer {token}"}

    def get_bytes(self, path, timeout=30):
        _status, data = http_request("GET", HA_BASE + path, self._headers, timeout=timeout)
        return data

    def get_json(self, path, timeout=30):
        return json.loads(self.get_bytes(path, timeout=timeout).decode("utf-8"))

    def post_state(self, entity_id, state, attributes):
        body = json.dumps({"state": state, "attributes": attributes}).encode("utf-8")
        headers = dict(self._headers)
        headers["Content-Type"] = "application/json"
        http_request("POST", f"{HA_BASE}/states/{entity_id}", headers, body=body, timeout=15)


class R2Store:
    """S3-compatible writes to the one feed bucket. None-safe: when the R2
    options are blank the store is disabled and put() is a quiet no-op."""

    def __init__(self, options):
        self.bucket = options["r2_bucket"]
        self.enabled = all(
            options[key] for key in ("r2_account_id", "r2_access_key_id", "r2_secret_access_key")
        )
        self._client = None
        if self.enabled:
            import boto3  # imported lazily so a broken install can't kill the pull side

            self._client = boto3.client(
                "s3",
                endpoint_url=f"https://{options['r2_account_id']}.r2.cloudflarestorage.com",
                aws_access_key_id=options["r2_access_key_id"],
                aws_secret_access_key=options["r2_secret_access_key"],
                region_name="auto",  # R2 ignores regions but boto3 requires one
            )
            log(f"R2 uploads enabled for bucket {self.bucket}")
        else:
            log(
                "WARNING: R2 options are not filled in yet — uploads are DISABLED. "
                "The service will keep pulling; set the R2 options in the add-on "
                "configuration to start publishing."
            )

    def put(self, key, body, content_type):
        """Returns True only when the object actually landed in R2."""
        if not self.enabled:
            return False
        try:
            self._client.put_object(
                Bucket=self.bucket, Key=key, Body=body, ContentType=content_type
            )
            return True
        except Exception as exc:  # a feed outage must never crash the loop
            log(f"R2 put {key} failed: {exc}")
            return False

    def put_json(self, key, payload):
        return self.put(key, json.dumps(payload).encode("utf-8"), "application/json")

    def list_keys(self, prefix):
        """All keys under a prefix, following pagination. Returns [] when
        the store is disabled, and None when the listing itself failed —
        callers must treat None as 'unknown', never as 'empty'."""
        if not self.enabled:
            return []
        keys = []
        try:
            token = None
            while True:
                kwargs = {"Bucket": self.bucket, "Prefix": prefix}
                if token:
                    kwargs["ContinuationToken"] = token
                page = self._client.list_objects_v2(**kwargs)
                keys.extend(obj["Key"] for obj in page.get("Contents", []))
                if not page.get("IsTruncated"):
                    return keys
                token = page.get("NextContinuationToken")
        except Exception as exc:  # pruning must never crash the loop
            log(f"R2 list {prefix} failed: {exc}")
            return None

    def delete(self, key):
        """Returns True only when the object was actually deleted."""
        if not self.enabled:
            return False
        try:
            self._client.delete_object(Bucket=self.bucket, Key=key)
            return True
        except Exception as exc:
            log(f"R2 delete {key} failed: {exc}")
            return False


# --------------------------------------------------------------------------
# Camera module
# --------------------------------------------------------------------------

def rotate_ccw(jpeg_bytes):
    """Rotate a JPEG 90 degrees counterclockwise with ffmpeg.

    transpose=2 is ffmpeg's pure counter-clockwise rotation (0 would also
    flip). Uses temp files because ffmpeg cannot seek on a pipe input for
    every format; raises on failure so the caller can count it as a failed
    pull instead of silently publishing a sideways frame.
    """
    with tempfile.TemporaryDirectory(prefix="jarvis-feeds-") as tmp:
        src = os.path.join(tmp, "in.jpg")
        dst = os.path.join(tmp, "out.jpg")
        with open(src, "wb") as fh:
            fh.write(jpeg_bytes)
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", src, "-vf", "transpose=2", dst],
            check=True,
            timeout=30,
            capture_output=True,
        )
        with open(dst, "rb") as fh:
            return fh.read()


class CameraTracker:
    def __init__(self):
        self.state = {
            key: {"fail_streak": 0, "last_success": None, "bytes": 0} for key, _ in CAMERAS
        }
        # Retained history epochs per camera. Starts empty at boot even
        # though the bucket may already hold frames from a previous run:
        # the manifest's history reflects what this run has published and
        # pruned (each prune pass re-syncs it from the bucket listing),
        # which is acceptable for v1.
        self.history = {key: set() for key, _ in CAMERAS}

    def record_success(self, key, size):
        entry = self.state[key]
        entry["fail_streak"] = 0
        entry["last_success"] = now_iso()
        entry["bytes"] = size

    def record_failure(self, key):
        self.state[key]["fail_streak"] += 1

    def record_history(self, key, epoch):
        self.history[key].add(epoch)

    def set_history(self, key, epochs):
        """Replace a camera's retained-history set after a prune pass —
        the bucket listing is the ground truth, so this also drops any
        epochs the prune found already gone."""
        self.history[key] = set(epochs)

    def ok_count(self):
        return sum(1 for e in self.state.values() if e["fail_streak"] == 0)

    def manifest(self):
        return {
            "updated_at": now_iso(),
            "cameras": {
                key: {
                    "ok": entry["fail_streak"] == 0,
                    "fail_streak": entry["fail_streak"],
                    "last_success": entry["last_success"],
                    "bytes": entry["bytes"],
                    "history": sorted(self.history[key]),
                }
                for key, entry in self.state.items()
            },
        }


def _pull_camera(ha, store, key, entity_id):
    """One camera's pull, executed in a worker thread. Returns
    (size, history_epoch) on success — history_epoch is None when the
    archive copy did not land or R2 is disabled. Raises on a failed pull.
    Never touches the tracker: the main thread records outcomes as
    futures complete, so tracker state needs no locking. (The shared
    boto3 client is thread-safe for API calls.)"""
    data = ha.get_bytes(f"/camera_proxy/{entity_id}", timeout=30)
    # camera_proxy can return an error page with a 200 in odd states;
    # insist on a real JPEG before it counts as a still.
    if len(data) < 1000 or not data.startswith(b"\xff\xd8"):
        raise ValueError(f"response was not a JPEG ({len(data)} bytes)")
    if key == ROTATE_CCW_KEY:
        data = rotate_ccw(data)
    if not store.put(f"cameras/{key}.jpg", data, "image/jpeg"):
        if store.enabled:
            # put() already logged the underlying R2 error.
            raise RuntimeError("latest still did not land in R2")
        # R2 not configured yet: the pull worked, only the publish is
        # pending. Count it as a success so health stays honest.
        return len(data), None
    epoch = int(time.time())
    if store.put(f"cameras/{key}/history/{epoch}.jpg", data, "image/jpeg"):
        return len(data), epoch
    return len(data), None


def prune_history(store, tracker, options):
    """Rolling history window: delete archive frames older than the
    retention limit and sync each camera's manifest history to what the
    bucket actually holds. Housekeeping only — a failed listing skips
    that camera this pass, and nothing here is ever fatal."""
    if not store.enabled:
        return
    cutoff = int(time.time()) - int(options["history_retention_seconds"])
    for key, _entity_id in CAMERAS:
        prefix = f"cameras/{key}/history/"
        object_keys = store.list_keys(prefix)
        if object_keys is None:
            continue  # listing failed (already logged); try again next cycle
        retained = []
        for object_key in object_keys:
            filename = object_key[len(prefix):]
            stem = filename[:-4] if filename.endswith(".jpg") else ""
            if not stem.isdigit():
                continue  # not one of our archive frames; leave it alone
            epoch = int(stem)
            if epoch < cutoff:
                store.delete(object_key)
            else:
                retained.append(epoch)
        tracker.set_history(key, retained)


def run_camera_cycle(ha, store, tracker, options):
    # All cameras pull concurrently — a slow or dead camera no longer
    # serializes against the rest. Outcomes are recorded here in the
    # main thread as futures complete.
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(CAMERAS)) as pool:
        futures = {
            pool.submit(_pull_camera, ha, store, key, entity_id): key
            for key, entity_id in CAMERAS
        }
        for future in concurrent.futures.as_completed(futures):
            key = futures[future]
            try:
                size, history_epoch = future.result()
            except Exception as exc:
                tracker.record_failure(key)
                streak = tracker.state[key]["fail_streak"]
                log(f"camera {key} failed (streak {streak}): {exc}")
                continue
            tracker.record_success(key, size)
            if history_epoch is not None:
                tracker.record_history(key, history_epoch)
    prune_history(store, tracker, options)
    store.put_json("cameras/manifest.json", tracker.manifest())
    ok = tracker.ok_count()
    log(f"camera cycle done: {ok}/{len(CAMERAS)} ok")
    return ok


# --------------------------------------------------------------------------
# House module
# --------------------------------------------------------------------------

def run_house_cycle(ha, store):
    entities = {}
    for entity_id in HOUSE_ENTITIES:
        try:
            body = ha.get_json(f"/states/{entity_id}", timeout=15)
        except Exception as exc:
            log(f"house state {entity_id} unreadable: {exc}")
            continue
        attributes = body.get("attributes", {})
        entities[entity_id] = {
            "state": body.get("state"),
            "attributes": {
                name: attributes[name]
                for name in HOUSE_ATTRIBUTE_WHITELIST
                if name in attributes
            },
        }
    payload = {"fetched_at": now_iso(), "entities": entities}
    if store.put_json("house/house.json", payload):
        log(f"house pushed ({len(entities)} entities)")
        return payload["fetched_at"]
    return None


# --------------------------------------------------------------------------
# Weather module
# --------------------------------------------------------------------------

def fetch_json(url, timeout=30):
    _status, data = http_request("GET", url, timeout=timeout)
    return json.loads(data.decode("utf-8"))


def run_weather_cycle(store):
    # Raw payloads only, packaged as-is. A dead source is null, never fatal:
    # partial weather beats no weather, and Muse judges quality downstream.
    payload = {"fetched_at": now_iso()}
    for name, url in WEATHER_SOURCES.items():
        try:
            payload[name] = fetch_json(url)
        except Exception as exc:
            log(f"weather source {name} failed: {exc}")
            payload[name] = None
    if store.put_json("weather/weather.json", payload):
        log("weather pushed")
        return payload["fetched_at"]
    return None


# --------------------------------------------------------------------------
# Health reporting into HA
# --------------------------------------------------------------------------

def post_health(ha, tracker, last_cycle_iso, last_house_push, last_weather_push):
    """API-posted states. Failures here are logged and swallowed — health
    reporting must never take the feed down with it."""
    try:
        ha.post_state(
            "sensor.jarvis_feeds_status",
            last_cycle_iso,
            {
                "cameras_ok": tracker.ok_count(),
                "cameras_total": len(CAMERAS),
                "last_house_push": last_house_push,
                "last_weather_push": last_weather_push,
                "friendly_name": "Jarvis Feeds Status",
            },
        )
        ha.post_state(
            "sensor.jarvis_feeds_cameras",
            str(tracker.ok_count()),
            {
                **{
                    key: (
                        "ok"
                        if entry["fail_streak"] == 0
                        else f"failing:{entry['fail_streak']}"
                    )
                    for key, entry in tracker.state.items()
                },
                "friendly_name": "Jarvis Feeds Cameras",
            },
        )
    except Exception as exc:
        log(f"health post to HA failed: {exc}")


# --------------------------------------------------------------------------
# Scheduler
# --------------------------------------------------------------------------

def parse_hhmm(value):
    hours, minutes = value.split(":")
    return dtime(int(hours), int(minutes))


def in_day_window(options):
    start = parse_hhmm(options["day_window_start"])
    end = parse_hhmm(options["day_window_end"])
    return start <= datetime.now(TZ).time() < end


def camera_interval(options):
    if in_day_window(options):
        return int(options["camera_interval_day_seconds"])
    return int(options["camera_interval_night_seconds"])


def sleep_until(deadline):
    """Sleep in <=5s increments so a shutdown signal lands promptly."""
    while not STOP:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(5.0, remaining))


def main():
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    options = load_options()
    token = os.environ.get("SUPERVISOR_TOKEN", "")
    if not token:
        log("SUPERVISOR_TOKEN is not set — HA access is impossible, exiting")
        return 1
    ha = HomeAssistant(token)
    store = R2Store(options)
    tracker = CameraTracker()

    last_house_push = None
    last_weather_push = None
    next_due = {"cameras": 0.0, "house": 0.0, "weather": 0.0}
    log("Jarvis Feeds Service started")

    while not STOP:
        now = time.monotonic()
        ran_something = False

        # Each module's next run is scheduled from the cycle's START, so
        # the interval is the true period: a cycle that overruns its
        # interval simply starts the next one immediately.
        if now >= next_due["cameras"]:
            ran_something = True
            cycle_start = time.monotonic()
            try:
                run_camera_cycle(ha, store, tracker, options)
                post_health(ha, tracker, now_iso(), last_house_push, last_weather_push)
            except Exception as exc:
                log(f"camera cycle crashed: {exc}")
            next_due["cameras"] = cycle_start + camera_interval(options)

        if now >= next_due["house"]:
            ran_something = True
            cycle_start = time.monotonic()
            try:
                pushed_at = run_house_cycle(ha, store)
                if pushed_at:
                    last_house_push = pushed_at
            except Exception as exc:
                log(f"house cycle crashed: {exc}")
            next_due["house"] = cycle_start + int(options["house_interval_seconds"])

        if now >= next_due["weather"]:
            ran_something = True
            cycle_start = time.monotonic()
            try:
                pushed_at = run_weather_cycle(store)
                if pushed_at:
                    last_weather_push = pushed_at
            except Exception as exc:
                log(f"weather cycle crashed: {exc}")
            next_due["weather"] = cycle_start + int(options["weather_interval_seconds"])

        if not ran_something:
            sleep_until(min(next_due.values()))

    log("Jarvis Feeds Service stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
