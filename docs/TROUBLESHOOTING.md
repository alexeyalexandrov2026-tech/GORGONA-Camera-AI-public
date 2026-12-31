# Troubleshooting

Logs: `data\logs\gorgona.log` (rotating, 10 MB × 10). Categories: `SYSTEM CAMERA STREAM AI EVENT
ALERT STORAGE WATCHDOG`. Start here:

```powershell
Get-Content data\logs\gorgona.log -Tail 80 -Wait
runtime\python.exe -m gorgona status
```

---

### Camera stuck in `reconnecting`, log says *“missing credentials”*
`config\.env` has no `CAMERA_PASSWORD`. Fill it in and restart. Verify with:
```powershell
runtime\python.exe -m gorgona validate       # shows creds=yes/NO per camera
runtime\python.exe -m gorgona probe-camera backyard
```

### `probe-camera` says *“login handshake failed”*
Check the configured device type, channel, network connection and the account in the
vendor app. Follow the supported device setup procedure. Record only the error category
and time when requesting support. Keep credentials and recordings private.

### A camera freezes or its picture stutters

Open System → "Сеть и питание" (or read the line under the camera's picture). It names the link:

| It says | What it means | What helps |
|---|---|---|
| Слабый сигнал камеры до регистратора | The recorder answers and the other cameras stream: this camera's own wireless link is weak | Move the recorder's antenna or add a repeater nearer the camera; a PoE cable ends it |
| Слабый Wi-Fi этого ПК | Pings to the recorder get lost, several cameras suffer | Bring the PC nearer the router or use a cable |
| Регистратор не отвечает по сети | No ping reply from the recorder | Check its power and network cable |
| Регистратор на связи, но не отдаёт видео | Every camera stops at once while the recorder answers | The recorder is busy or rebooting; wait, or restart it |
| ПК спал / ПК перешёл на батарею | The laptop slept (often: its charger came off and the battery ran out) | Check the charger; the notice comes on every alert channel |

Frame rate and picture quality themselves are set in the recorder's menu (each camera's encode
settings); wireless cameras lower both on their own when their signal is weak.

### Camera unreachable at all
```powershell
Test-NetConnection 192.0.2.10 -Port 6001
curl http://192.0.2.10/command_port.ini     # should print command_port=6001
```
If the control port moved, update `control_port` in `gorgona.yaml` to match that file.

### Dashboard "unreachable" from PowerShell but the app is running
`Invoke-WebRequest` honours the **system proxy**, which can break loopback. Use:
```powershell
curl.exe --noproxy "*" http://127.0.0.1:8765/api/status
```
Confirm the port is actually bound: `Get-NetTCPConnection -LocalPort 8765 -State Listen`.

### Dashboard loads but video is black
The MJPEG stream needs a frame first — wait a few seconds. Confirm frames are flowing:
```powershell
curl.exe --noproxy "*" --max-time 2 -o mj.bin http://127.0.0.1:8765/api/stream/<camera_id>
```
A non-trivial file size means the server side is fine (reload the page). If the camera state is not
`streaming`, fix the connection first.

### `ffmpeg not found on PATH`
Install it (`scoop install ffmpeg`) and confirm both `ffmpeg` and `ffprobe` resolve. The app shells
out to them for decode and clip encoding.

### AI shows CPU instead of GPU
```powershell
runtime\python.exe -c "import onnxruntime;print(onnxruntime.get_available_providers())"
```
`DmlExecutionProvider` must be listed — if not, the wrong ORT package is installed:
```powershell
runtime\python.exe -m pip uninstall -y onnxruntime onnxruntime-gpu
runtime\python.exe -m pip install onnxruntime-directml==1.20.1
```
CPU fallback is automatic and correct — just ~3× slower (≈68 ms vs ≈23 ms per frame).

### Model fails to load
The app logs the error and keeps running with **motion + health detection only** (degraded, not
dead). Check `models\yolov8n.onnx` exists and `ai.model_path` points at it.

### Too many alerts
Raise `ai.conf_threshold` and `events.confirm_frames`, lower `motion.sensitivity`, and add an
`ignore` zone over trees/road. See [CONFIGURATION.md](CONFIGURATION.md) → *Tuning false positives*.

### No alerts at all
Check in order: `alerts.enabled`, the event type is in `enabled_event_types`, the channel is enabled
**and** its `min_severity` is not above the event's severity, quiet hours, and `cooldown_s`. Windows
toasts require the Focus-assist/notification settings to allow them.

### Disk filling up
Inspect free space and backup status first. Keep the last copy of each event until the
archive is verified. A full buffer or insufficient space can pause new media. The system
can retain event metadata without a video. With `events.save_clip: false`, snapshots follow
`events.save_snapshot`. Check the Storage tab after the next cleanup interval.

### Autostart didn't start it
```powershell
runtime\python.exe -m gorgona autostart-status
schtasks /Query /TN "GORGONA Camera Monitor" /FO LIST
```
The task triggers **at logon** — it will not run before someone signs in. Test it immediately with
`schtasks /Run /TN "GORGONA Camera Monitor"`.

### High CPU
Lower `ai.max_infer_fps` and `target_fps`, keep `motion_gated: true`, use the camera's **sub**
stream, and raise `idle_infer_interval_s`. Motion detection is deliberately cheap (320 px wide); the
network is the expensive part, so keep its duty cycle low.

### Suspected memory leak
```powershell
runtime\python.exe scripts\soak.py --minutes 60
```
Prints RSS/thread/GPU-memory trends per hour and a verdict. Every buffer in the system is explicitly
bounded (see [ARCHITECTURE.md](ARCHITECTURE.md) → *Memory bounds*).
