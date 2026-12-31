# Architecture

## Layering

```
        Camera device (LAN only)
                │
   ┌────────────▼─────────────┐
   │ Camera adapters          │  hd/ (proprietary) · rtsp/mjpeg/file · snapshot · onvif · synthetic
   │  → CameraSource ABC      │  open() / read() -> Frame|None / close()
   ├──────────────────────────┤
   │ Ingest (capture thread)  │  state machine · backoff reconnect · staleness/offline detection
   ├──────────────────────────┤
   │ Analysis (analysis thr.) │  motion → [gated] detect → track → scene health → events
   ├──────────────────────────┤
   │ Event engine             │  temporal confirmation · zones · dedup/cooldown · severity
   ├──────────────────────────┤
   │ Persistence              │  Recorder (evidence) · EventStore (SQLite) · Retention
   ├──────────────────────────┤
   │ Application state / API  │  FastAPI · MJPEG · SSE hub · metrics/health
   ├──────────────────────────┤
   │ UI + Alerting            │  dashboard SPA · Windows/Telegram/email/webhook
   └──────────────────────────┘
```

The single rule that keeps the proprietary camera from contaminating the system: **everything above
the adapter layer depends only on `CameraSource` and `Frame`.** Adding a camera type means adding one
adapter and one line in `camera/registry.py`.

## Threading model

Per camera, exactly two long-lived threads, joined by a *latest-frame slot* (not a queue):

- **Capture thread** — `source.read()` → `recorder.on_frame()` (JPEG into the pre-event ring) →
  publish latest frame. Owns the connection state machine and reconnect loop.
- **Analysis thread** — samples the latest frame at up to `ai.max_infer_fps`, runs motion → gated
  detection → tracking → scene health → event engine, and produces the annotated JPEG the dashboard
  streams.

Why a latest-wins slot instead of a queue: video arrives faster than inference under load. A queue
would grow without bound or add latency; keeping only the newest frame gives **natural back-pressure**
— the analysis stage degrades in frame rate, never in memory. Recording still sees *every* frame
because the capture thread feeds the ring directly.

Shared, process-wide: one detector (guarded by a lock — inference is serialised, which is fine because
motion-gating keeps duty-cycle low), one alert dispatcher thread, one retention thread, one watchdog
thread, one uvicorn thread.

## Memory bounds

Every buffer is explicitly bounded:

| Buffer | Bound |
|---|---|
| Decoder output queue | `deque(maxlen=4)` — drops oldest |
| Latest-frame slot | exactly 1 frame |
| Pre-event ring | `(pre_event_s + 2) × fps` **JPEG-compressed** frames (tens of KB each) |
| Concurrent recordings | `_MAX_ACTIVE = 8` |
| Alert queue | `maxsize=200`, drops + counts overflow |
| SSE subscriber queue | `maxsize=100` |

## Failure model

`CameraState`: `STOPPED → CONNECTING → AUTHENTICATING → STREAMING ⇄ DEGRADED → RECONNECTING → …`
Illegal transitions raise rather than silently corrupting state.

- A read timeout is *not* an error: staleness is measured from **frame arrival**, and only after
  `events.offline_seconds` does the camera go DEGRADED → `camera_offline` event → reconnect.
- Reconnect uses bounded exponential backoff with full jitter — never a tight retry loop.
- The analysis thread catches per-frame exceptions and marks AI degraded; **video keeps flowing**.
- The watchdog restarts a pipeline whose threads died, rate-limited by `watchdog.restart_max` per
  `restart_window_s` to prevent restart storms.
- Alert provider failures are retried then isolated — they can never block or stop monitoring.
- Recording/finalisation failures are logged and swallowed; monitoring continues.

## Why these technologies

| Choice | Reason |
|---|---|
| **ONNX Runtime + DirectML** (not CUDA PyTorch) | The target disk had ~16 GB free; a CUDA+cuDNN+torch stack costs ~5 GB. DirectML drives the RTX 3050 through DX12 in a ~20 MB package, works on Intel/AMD too, and still gave ~23 ms/frame vs 68 ms on CPU. Torch is used **only** at build time to export the ONNX model, in a throwaway venv. |
| **ffmpeg subprocess** (not PyAV) | Already on the machine, battle-tested, handles RTSP/H.264 quirks, and isolates decoder crashes in a separate process. |
| **MJPEG pipe for the HD adapter** | The proprietary stream's resolution is unknown until the first keyframe; self-delimiting JPEG output removes the need to know frame dimensions up front. |
| **Threads, not asyncio, for the pipeline** | The work is blocking and CPU/IO bound (sockets, ffmpeg pipes, OpenCV, ONNX). asyncio is used only where it fits — the HTTP/SSE layer. Mixing models arbitrarily was explicitly avoided. |
| **SQLite (WAL)** | Single-machine deployment; crash-safe, no service to babysit, concurrent dashboard reads. |
| **Per-user logon task** (not a Windows service) | The operator account is non-elevated; a service would need admin. The task runs `pythonw` headless and survives closing every window. |

## Data flow of one event

```
motion detected ─┐
                 ├─► detector runs ─► track confirmed (hits ≥ confirm_frames)
idle sweep ──────┘                         │
                                           ▼
                         zone check · confidence · per-track dedup · cooldown
                                           │
                                           ▼
              Event ──► SQLite row ──► Recorder.trigger (before.jpg + detection.jpg NOW)
                    └─► AlertDispatcher (non-blocking) ──► providers
                    └─► SSE hub ──► dashboard timeline
                                           │
                        … post_event_s later: after.jpg + clip.mp4 + event.json
```

Evidence images are written **immediately** on confirmation so an alert can carry a thumbnail within
milliseconds; the clip is encoded afterwards on a worker thread.
