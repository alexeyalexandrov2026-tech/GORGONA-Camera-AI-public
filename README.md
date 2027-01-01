# GORGONA Camera Monitor 1.2.12 for Windows x64

[Download the Windows installer](https://github.com/alexeyalexandrov2026-tech/GORGONA-Camera-AI-public/releases/download/v1.2.12/GORGONA-Setup-1.2.12.exe) · [Инструкция на русском](docs/QUICKSTART.md) · [Installation and recovery](docs/INSTALLATION.md) · [Release checksums](scripts/customer_release.json)

Download directly without a GitHub account. Check SHA-256 and the pinned self-signed publisher before running Setup. Windows may block the installer. Keep Windows protection enabled. Back up config and data before upgrading in place.

1. Open **GORGONA Dashboard → Cameras → Add camera**. Use ONVIF discovery or enter the local camera or recorder address and the correct channel. Check live video before saving.
2. Open **Alerts**, enable notifications and select event categories. Verify that an event appears and its recording plays on the PC.
3. Under **Phone**, choose whether to allow viewing all current and future cameras. Select **Connect phone**, scan the QR within five minutes and allow notifications. On iOS 16.4+ add the site to the Home Screen from Safari and open its icon first.
4. Match the six digits on both screens and confirm on the PC. Check for the test notification on the device. Use **Test** to retry or **Remove** to revoke access.
5. For remote viewing keep the PC awake and online. Open the viewer over mobile data. One camera at a time, up to 5 fps, up to eight authorized devices. Resume after 30 minutes. Select a camera in the list above the video.
6. To view events, alerts and MP4 event recordings up to 64 MiB, choose **Phone → Allow history** for that live viewer on the PC. This permission covers all current and future cameras and defaults to off. **Revoke history** keeps live view and Push. Open **Settings** on the phone to remember a camera or adjust video framing.

The installer includes the runtime, FFmpeg and models. The source checkout excludes those assets and all customer settings. Detection and recording run locally. Optional remote viewing, alerts, Drive archiving and approved correction uploads transfer different data. Review the [cloud setup guide](docs/CLOUD_SETUP_RU.md) before enabling them.

## What it does

| Capability | Detail |
|---|---|
| **Ingest** | Proprietary HD (6001/6002), RTSP, MJPEG, HTTP snapshot, ONVIF, file, synthetic |
| **Detect** | YOLO11s with YOLOv8n fallback on ONNX Runtime, DirectML and CPU |
| **Gate** | Optional motion gating. New installations allow up to 4 inferences per second in normal operation and up to 8 during activity, subject to camera rate and processing capacity |
| **Suppress noise** | Zone include/exclude masks, temporal confirmation, per-track dedup, cooldowns |
| **Scene health** | Black frame, frozen stream, obstruction, camera-moved, offline/online |
| **Evidence** | Pre-event ring buffer → `before.jpg` / `detection.jpg` / `after.jpg` / `clip.mp4` / `event.json` |
| **Alert** | Windows toast, Telegram, email, webhook — severity-routed, quiet hours, isolated failures |
| **Survive** | Connection state machine, bounded exponential backoff, watchdog restart, retention/quota |
| **Observe** | Structured logs (8 categories, secret-redacting), metrics, health registry, live dashboard |

## Advanced configuration and console commands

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

Windows 10/11 x64 · ffmpeg on PATH · NVIDIA GPU optional
(DirectML also drives Intel/AMD; CPU fallback always available).

## Licence

GORGONA is released under **AGPL-3.0-only**; see [LICENSE](LICENSE).
The release process requires the corresponding source in `source/GORGONA-source.zip`,
with its commit and SHA-256 in `source/manifest.json`. The dashboard's **Source
(AGPL-3.0)** link downloads that archive, including for remote users.
No camera credentials, recordings, personal configuration or Git history are included.
Bundled dependencies retain their own licences; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
