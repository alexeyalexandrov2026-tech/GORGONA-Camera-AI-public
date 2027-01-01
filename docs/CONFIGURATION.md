# Configuration

Two files, strictly separated:

| File | Contains | Committed? |
|---|---|---|
| `config\gorgona.yaml` | all ordinary settings | yes |
| `config\.env` | **secrets only** (passwords, tokens) | **never** (gitignored) |

Configuration is validated at startup; a mistake produces an actionable error and the app refuses to
run on an invalid config rather than half-working.

## Secrets — `config\.env`

```ini
CAMERA_USERNAME=
CAMERA_PASSWORD=...

# Per-camera override (camera id uppercased) beats the global value:
# CAMERA_BACKYARD_USERNAME=
# CAMERA_BACKYARD_PASSWORD=...

GORGONA_DASHBOARD_TOKEN=        # optional; protects the local dashboard/API
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
SMTP_HOST=
SMTP_PORT=587
SMTP_USERNAME=
SMTP_PASSWORD=
SMTP_FROM=
SMTP_TO=
WEBHOOK_URL=
```

Every value read here is registered with the log redactor, so it cannot appear in a log file, an API
response, or an event record.

Event descriptions use the local detector and closer-look analysis. No event still is sent to a
third-party vision API.

## Cameras

```yaml
cameras:
  - id: backyard            # stable identifier (used in URLs, env overrides, metrics)
    name: Backyard          # shown in the UI and alerts
    kind: hd_vendor         # hd_vendor | rtsp | mjpeg | snapshot | onvif | file | synthetic
    host: 192.0.2.10
    control_port: 6001      # hd_vendor only
    stream_port: 6002       # hd_vendor only
    channel: 0
    stream: sub             # sub = lower-res (ideal for AI); main = full quality
    target_fps: 12
    transport: tcp          # rtsp only
    hwaccel: auto           # auto | cuda | none  (ffmpeg decode)
    reconnect: { base_s: 1, factor: 2, max_s: 30, jitter: 1 }
    zones: []
```

Adding cameras needs **no code changes** — add another list entry. For an RTSP camera use
`kind: rtsp` with either `host` (a default URL is built) or an explicit `url`, which may template
`{user}`, `{password}`, `{host}` so the URL itself never holds a secret.

## Zones

Polygons in **normalized** coordinates (`0..1`), so they survive a resolution change.

```yaml
    zones:
      - name: Driveway
        kind: include        # include | exclude | ignore
        polygon: [[0.05,0.55],[0.60,0.55],[0.60,0.98],[0.05,0.98]]
        sensitivity: high
        person_alerts: true
        vehicle_alerts: true
      - name: Tree line      # wind-blown foliage: never analyse it
        kind: ignore
        polygon: [[0.30,0.10],[0.95,0.10],[0.95,0.45],[0.30,0.45]]
```

No zones = the whole frame is one include zone. `exclude`/`ignore` regions are subtracted from the
motion mask, so vegetation never even wakes the detector.

## AI

```yaml
ai:
  enabled: true
  model_path: models/yolov8n.onnx
  providers: [cuda, cpu]     # "cuda" resolves to the DirectML GPU provider on this build
  conf_threshold: 0.35
  iou_threshold: 0.45
  input_size: 640
  max_infer_fps: 4           # regular detector limit per camera
  adaptive_inference: true   # share measured detector throughput across active cameras
  burst_infer_fps: 8         # optional higher limit for motion or high-severity events
  motion_gated: true         # only run the network when something changed
  idle_infer_interval_s: 2.0 # …but sweep at least this often (catches a motionless person)
  classes_of_interest: [person, car, truck, bus, motorcycle, bicycle, dog, cat, bird,
                        backpack, handbag, suitcase]
```

## Motion & events

```yaml
motion:
  sensitivity: medium        # low | medium | high
  downscale_width: 320       # motion runs on a small frame — cheap
  min_area_frac: 0.0015
  warmup_frames: 30

events:
  confirm_frames: 3          # a track must be seen this many times before it can fire
  cooldown_s: 30             # per camera+type
  min_confidence: 0.5
  pre_event_s: 10            # rolling buffer kept before the trigger
  post_event_s: 10
  save_snapshot: true
  save_clip: true
  freeze_seconds: 6.0        # identical frames for this long ⇒ frozen stream
  black_frame_luma: 16.0     # darker than this for 5 s ⇒ black frame (a light going off is shorter)
  obstruction_frac: 0.6      # loss of edge detail vs baseline ⇒ lens covered
  obstruction_persist_s: 3.0
  offline_seconds: 12        # no frames for this long ⇒ offline + reconnect
```

### The trust layer for people

```yaml
events:
  person_proof: true             # a weak "person" must move and pass a closer look
  person_strong_confidence: 0.5  # at or above this a person counts without that proof...
  person_strong_frames: 1        # ...unless nothing moved in its box: then this many strong
                                 # detections in a row (the examiner measured 3: 25 -> 18 false
                                 # episodes, no real person lost)
```

```yaml
events:
  place_memory: false            # habituation: learn the places where a "person" stands still
                                 # again and again; there a human counts once it walks
```

With `place_memory` each camera remembers where human tracks ended without going anywhere
(`data/places/<camera>.json`). A place with five such sightings over at least an hour is known -
the mailbox, the plant at the driveway's edge, leaves at the garden camera - and a human there
counts only once its box has travelled half its height: whoever comes to the mailbox arrives from
elsewhere and is reported as before. A place not seen for a week is forgotten. On the examiner
(learning only from earlier episodes) it cut false episodes 18 -> 8 with no person lost.

```yaml
events:
  edge_strong_confidence: 0.7     # at the picture's left/right border, a person that has not
                                  # walked in counts only this clearly seen (None: off)
  inside_vehicle_confidence: null # the same inside a car's box, for a box much shorter than it
```

Foliage right at the lens, lit by the camera's infrared, is the garden's "person" at night: on
26 September leaves at the right border scored 0.35-0.54 and passed, some of them through the
closer look, which the leaves fool as well. At the border the closer look is therefore no proof,
and a person must be seen at `edge_strong_confidence` or walk in. On the examiner's 345 episodes,
0.7 cut false alarms from 9 to 7 and lost no real person, including one at the driveway's border
who scored 0.63 and walked in; 0.6 removed one false alarm. `inside_vehicle_confidence` (a bumper
corner, a headrest) is implemented but showed no gain on the labelled set, so it stays off.
Palms are kept only near a person (`pipeline/engine.py hands_on_bodies`); a face alone stays.

A still thing the detector usually scores 0.35 - a mailbox, a shadow, a plant - flashes past 0.5 for
one frame now and then; with `person_strong_frames: 3` such a flash waits for strength that holds,
while a strong person who moves is reported at once. Measure any change with `scripts/examiner.py`
(see [EXAMINER_RU.md](EXAMINER_RU.md)) before it goes live.

### Tuning false positives
Too many alerts → raise `conf_threshold`, raise `confirm_frames`, lower motion `sensitivity`, and put
trees/roads in an `ignore` zone. Too few → lower `conf_threshold` to ~0.25, set `sensitivity: high`,
lower `confirm_frames` to 2, and shorten `idle_infer_interval_s`.

## Storage

```yaml
storage:
  data_dir: data
  max_disk_gb: 15            # cap on the evidence directory
  min_free_gb: 5             # hard floor — recordings can never fill the drive
  clip_fps: 12
  jpeg_quality: 85
  cleanup_interval_s: 300
  retention: { info_days: 2, warning_days: 7, high_days: 30, critical_days: 60 }
```

When the cap or floor is hit, the oldest **lowest-severity** evidence is deleted first; critical
events are kept longest.

## Alerts

```yaml
alerts:
  enabled: true
  min_confidence: 0.5
  cooldown_s: 30
  quiet_hours: { enabled: false, start: "22:00", end: "07:00" }   # criticals still get through
  windows:  { enabled: true,  min_severity: high }
  telegram: { enabled: false, min_severity: high }
  email:    { enabled: false, min_severity: critical }
  webhook:  { enabled: false, min_severity: warning }
  sound:    { enabled: false, min_severity: high }       # alarm on this PC's speaker, no Internet
  delivery_ttl_h: 24          # an alert no channel accepted by then is marked failed
  enabled_event_types: [person_detected, vehicle_detected, object_appeared, object_removed,
                        scene_changed, camera_obstructed, camera_moved, camera_offline,
                        camera_online, stream_frozen, storage_low]
```

Severity defaults: person → **high**, vehicle → warning, animal → info, obstruction/offline/storage →
**critical**, frozen/camera-moved → high.

## Dashboard, watchdog, logging

```yaml
dashboard: { host: 127.0.0.1, port: 8765, mjpeg_fps: 60, mjpeg_quality: 70 }
watchdog:  { heartbeat_timeout_s: 30, restart_max: 5, restart_window_s: 60 }
logging:   { level: INFO, console: true, max_bytes: 10485760, backups: 10 }
```

Change `dashboard.host` away from `127.0.0.1` only if you understand the exposure — see
[SECURITY.md](SECURITY.md).

## Cloud feed and Cloudflare Tunnel (both off by default)

```yaml
cloud:
  enabled: false
  endpoint: https://gorgona-feed.<account>.workers.dev   # the Worker's HTTPS origin, no path
  token_file: secrets/cloud-node.token                     # made by `gorgona cloud-token`
  batch_size: 32          # events per request (1-100)
  interval_s: 5           # pause when the queue is empty
  request_timeout_s: 10
  max_backoff_s: 300      # longest wait after failures
  daily_request_limit: 3000  # persisted UTC-day cap; failed attempts count too
tunnel:
  enabled: false
  listen_port: 8766                  # loopback listener for cloudflared; never the dashboard port
  public_origin: https://cam.example.org
  run_connector: false               # run cloudflared as a child of the monitor
  relay_url: ""                      # wss://gorgona-relay.<account>.workers.dev/v1/relay/connect
```

`cloud` mirrors event **metadata** (camera, type, severity, times, detector labels, threat level)
to the Supabase feed through the Cloudflare Worker in `cloud/worker`. Pictures, clips, file
paths, plates, zone names and written descriptions never leave the PC this way. Every change of an
event is queued in the same SQLite transaction as the change and survives restarts and outages;
turning the feed on exports nothing by itself — `gorgona cloud-backfill` queues the stored history
when asked. `tunnel` serves the dashboard page, sign-in, push subscription, events and the owner's
controls to a named Cloudflare Tunnel; video and pictures stay on the LAN and the direct HTTPS
listener. `relay_url` adds a way in over port 443 for networks that block cloudflared's port 7844
(a VPN with a kill switch, a guest Wi-Fi): the relay Worker in `cloud/relay` falls back to a
WebSocket the PC keeps open, signed with the cloud node credential, and every request it carries
meets the same loopback listener and rules as the tunnel's. Setup, step by step:
[CLOUD_SETUP_RU.md](CLOUD_SETUP_RU.md).

The versioned node/Worker correction protocol, quotas, retries and release gate are described in
[GATEWAY_CLOUD_CONTRACT_RU.md](GATEWAY_CLOUD_CONTRACT_RU.md).

## Network and power sensor

```yaml
netsense:
  enabled: true
  sample_s: 10            # a full sample (Wi-Fi, power, every camera's delivery) this often
  ping_every_s: 2         # the recorder and the router are pinged this often
  internet_host: 1.1.1.1  # pinged for the "internet" line; nothing else is sent anywhere
  keep_days: 7            # per-minute history in data/logs/netsense-YYYYMMDD.jsonl
  weak_signal_pct: 35     # Windows' Wi-Fi quality below this counts as weak
  weak_link_mbps: 12
  battery_low_pct: 25
```

`netsense` (service/netsense.py) measures every link a picture travels - the PC's Wi-Fi, the
router, the recorder, each camera's actual frame rate, bitrate and longest silence - and the PC's
power. When a camera freezes or slows it names the link that failed, in plain words, on the camera
card and in System → "Сеть и питание": the PC asleep, its Wi-Fi gone or weak, the recorder not
answering, the recorder answering but sending no video, or (one camera only) that camera's own
wireless link to the recorder. Going on battery, a low battery, power coming back and a stretch
the PC slept through are sent on every alert channel as `system_notice` events. Probes use the
Windows APIs directly (ICMP, WLAN, routing table): no child processes, no administrator rights.
