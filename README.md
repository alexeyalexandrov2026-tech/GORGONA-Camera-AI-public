# Gorgona One Cherubim — 24/7 AI Camera Monitor

**Source preview · 1.1.0** · [Installation and recovery](docs/INSTALLATION.md) · [Первый запуск](docs/QUICKSTART.md)

This source snapshot excludes deployment settings, camera credentials, recordings, model weights and the Windows runtime. A signed client installer and field acceptance are still pending. Run the offline demonstration before connecting any equipment.

A local, self-healing surveillance-analysis platform for Windows. It ingests a camera stream, runs
GPU object detection only when something actually changes, confirms events over time (so wind, rain
and IR noise don't raise alarms), records before/during/after evidence, and notifies you — all on
your own machine. Camera ingestion and inference run locally. Optional remote viewing, alerts,
Drive archiving and approved correction uploads transfer different data. See the
[cloud setup guide](docs/CLOUD_SETUP_RU.md) before enabling them. The dashboard binds to
`127.0.0.1` by default.

---

## What it does

| Capability | Detail |
|---|---|
| **Ingest** | Proprietary HD (6001/6002), RTSP, MJPEG, HTTP snapshot, ONVIF, file, synthetic |
| **Detect** | YOLOv8n on ONNX Runtime — **DirectML GPU** (~23 ms on an RTX 3050), automatic CPU fallback |
| **Gate** | MOG2 motion pre-filter runs continuously; the neural net only runs on change (+ idle sweep) |
| **Suppress noise** | Zone include/exclude masks, temporal confirmation, per-track dedup, cooldowns |
| **Scene health** | Black frame, frozen stream, obstruction, camera-moved, offline/online |
| **Evidence** | Pre-event ring buffer → `before.jpg` / `detection.jpg` / `after.jpg` / `clip.mp4` / `event.json` |
| **Alert** | Windows toast, Telegram, email, webhook — severity-routed, quiet hours, isolated failures |
| **Survive** | Connection state machine, bounded exponential backoff, watchdog restart, retention/quota |
| **Observe** | Structured logs (8 categories, secret-redacting), metrics, health registry, live dashboard |

## Quick start for an installed Windows package

A Git checkout requires a separate Python environment, FFmpeg and model assets. See [source setup](docs/INSTALLATION.md#source-checkout-and-offline-demonstration).

```powershell
# 1. Configure the camera (secrets NEVER go in YAML)
notepad config\.env          # CAMERA_USERNAME / CAMERA_PASSWORD
notepad config\gorgona.yaml  # host, ports, zones, thresholds

# 2. Validate, then run
runtime\python.exe scripts\run_console.py validate
runtime\python.exe scripts\run_console.py run

# 3. Open the dashboard
runtime\python.exe scripts\run_console.py open-dashboard
```

Run it headless (no console, survives closing the terminal) and start it at every logon:

```powershell
runtime\pythonw.exe scripts\run_service.py     # background
runtime\python.exe scripts\run_console.py install-autostart
```

### Try it without a camera

```powershell
runtime\python.exe scripts\run_console.py --config config\gorgona.demo.yaml run
```

The demo renders a synthetic yard at `http://127.0.0.1:8766/` and writes to `data/demo`.
The checkout excludes the optional person/car PNG sprites and ONNX weights. Scripted crossings
and a detector test require those approved assets.

## CLI

```
gorgona run [--service]      start monitoring (--service = headless)
gorgona status               query a running instance
gorgona validate             load + validate configuration
gorgona probe-camera [id]    exercise the HD login/stream handshake against the real device
gorgona install-autostart | uninstall-autostart | autostart-status
```

## Layout

```
config/     gorgona.yaml (settings)   .env (secrets, gitignored)
src/gorgona
  camera/   CameraSource abstraction + adapters (hd/ = proprietary, isolated)
  ai/       ONNX detector, scene-health analyser
  pipeline/ motion, zones, tracker, events, recorder, engine (capture+analysis threads)
  storage/  SQLite event store, retention/quota
  alerting/ providers + dispatcher
  api/      FastAPI + dashboard SPA
  service/  supervisor (watchdog), autostart
  obs/      logging, metrics, health, system telemetry
data/       events/ (evidence), logs/, gorgona.db     ← never committed
models/     yolov8n.onnx, sprites/
```

## Documentation

- [ARCHITECTURE.md](docs/ARCHITECTURE.md) — layers, threading model, design decisions
- [INSTALLATION.md](docs/INSTALLATION.md) · [CONFIGURATION.md](docs/CONFIGURATION.md)
- [SECURITY.md](docs/SECURITY.md) · [TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md)

## Requirements

Windows 10/11 x64 · ffmpeg on PATH · ~700 MB for the bundled runtime · NVIDIA GPU optional
(DirectML also drives Intel/AMD; CPU fallback always available).

## Licence

GORGONA is released under **AGPL-3.0-only**; see [LICENSE](LICENSE).
The release process requires the corresponding source in `source/GORGONA-source.zip`,
with its commit and SHA-256 in `source/manifest.json`. The dashboard's **Source
(AGPL-3.0)** link downloads that archive, including for remote users.
No camera credentials, recordings, personal configuration or Git history are included.
Bundled dependencies retain their own licences; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
