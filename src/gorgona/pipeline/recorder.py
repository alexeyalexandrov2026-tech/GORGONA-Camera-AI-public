"""Event recorder: encoded originals plus a small browser-compatible preview.

Sampled frames are JPEG-encoded (at clip resolution) and pushed into a per-camera ring sized to
``pre_event_s``. On an event we immediately persist ``before``/``detection`` images (so an alert
can carry a thumbnail within milliseconds), then keep appending frames for ``post_event_s`` and
finally encode the clip with ffmpeg **off the hot path** (worker thread). Memory is bounded because
the ring stores compressed JPEGs (~tens of KB), not raw frames, and the active-recording count is
capped.
"""

from __future__ import annotations

import json
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import cast

import cv2

from ..camera.base import VideoPacket
from ..config.schema import EventsConfig, StorageConfig
from ..core.clock import WindowRate
from ..core.types import BBox, BGRImage, Detection, Event, Frame
from ..obs.logging import get_logger
from ..obs.metrics import METRICS
from ..storage.db import EventStore
from ..storage.paths import DataPaths
from .draw import annotate, encode_jpeg
from .ffmpeg_encode import encode_clip
from .original import Original, PacketRing

log = get_logger("STORAGE", "gorgona.recorder")

_MAX_ACTIVE = 8


@dataclass(slots=True)
class _RingItem:
    jpeg: bytes
    wall_ms: int
    monotonic_ts: float


@dataclass(slots=True)
class _ActiveRecording:
    event: Event
    event_dir: Path
    timer: threading.Timer | None = None
    frames: list[_RingItem] = field(default_factory=list)
    original: Original | None = None


class Recorder:
    def __init__(
        self,
        cfg_events: EventsConfig,
        cfg_storage: StorageConfig,
        paths: DataPaths,
        store: EventStore,
        clip_width: int = 640,
        can_record: Callable[[], bool] | None = None,
    ) -> None:
        self._ev = cfg_events
        self._st = cfg_storage
        self._paths = paths
        self._store = store
        self._clip_width = clip_width
        self._can_record = can_record
        self._rings: dict[str, deque[_RingItem]] = {}
        self._active: list[_ActiveRecording] = []
        self._lock = threading.Condition()
        self._reserved = 0
        self._flushing = False
        self._encoded: dict[str, PacketRing] = {}
        self._jpeg_rates: dict[str, WindowRate] = {}

    def packet_sink(self, camera_id: str) -> Callable[[VideoPacket], None]:
        ring = PacketRing(self._ev.pre_event_s)
        with self._lock:
            self._encoded[camera_id] = ring

        def push(packet: VideoPacket) -> None:
            with self._lock:
                if self._encoded.get(camera_id) is ring:
                    if packet.data:
                        ring.push(packet)
                    else:
                        ring.disconnect()
                        self._encoded.pop(camera_id)
        return push

    def disconnect(self, camera_id: str) -> None:
        with self._lock:
            ring = self._encoded.pop(camera_id, None)
            if ring:
                ring.disconnect()
            self._jpeg_rates.pop(camera_id, None)
            self._rings.pop(camera_id, None)

    def rates(self, camera_id: str) -> tuple[float | None, float]:
        with self._lock:
            ring = self._encoded.get(camera_id)
            source = round(ring.rate.value, 1) if ring else None
            if not self.is_recording(camera_id):
                return source, 0.0
            if ring and source is not None:
                rates = (c.accepted.value for c in ring.clips if not c.error)
                return source, round(max(rates, default=0.0), 1)
            rate = self._jpeg_rates.get(camera_id)
            return None, round(rate.value, 1) if rate else 0.0

    def _detach(self, camera_id: str, original: Original | None) -> None:
        ring = self._encoded.get(camera_id)
        if ring and original is not None and original in ring.clips:
            ring.clips.remove(original)

    def _ring(self, camera_id: str, fps: float) -> deque[_RingItem]:
        r = self._rings.get(camera_id)
        if r is None:
            maxlen = max(1, int((self._ev.pre_event_s + 2) * max(1.0, fps)))
            r = deque(maxlen=maxlen)
            self._rings[camera_id] = r
        return r

    def _downscale(self, image: BGRImage) -> BGRImage:
        h, w = image.shape[:2]
        if w <= self._clip_width:
            return image
        nh = int(h * self._clip_width / w)
        return cast(
            BGRImage, cv2.resize(image, (self._clip_width, nh), interpolation=cv2.INTER_AREA)
        )

    def is_recording(self, camera_id: str) -> bool:
        """True only while an event clip for this camera is collecting frames."""
        with self._lock:
            return any(rec.event.camera_id == camera_id for rec in self._active)

    def on_frame(self, frame: Frame, fps: float) -> None:
        if not (self._ev.save_clip or self._ev.save_snapshot):
            return
        item = _RingItem(
            jpeg=encode_jpeg(self._downscale(frame.image), self._st.jpeg_quality),
            wall_ms=frame.wall_ms,
            monotonic_ts=frame.monotonic_ts,
        )
        with self._lock:
            self._ring(frame.camera_id, fps).append(item)
            if frame.camera_id not in self._jpeg_rates:
                self._jpeg_rates[frame.camera_id] = WindowRate()
            self._jpeg_rates[frame.camera_id].tick()
            for rec in self._active:
                if rec.event.camera_id == frame.camera_id:
                    rec.frames.append(item)

    def trigger(self, event: Event, frame: Frame, detections: list[Detection], fps: float) -> None:
        """Reserve the slot before I/O. Every path must close or hand off the event."""
        if not (self._ev.save_snapshot or self._ev.save_clip):
            self.close_without_clip(event, "media_disabled")
            return
        try:
            allowed = self._can_record is None or self._can_record()
        except Exception as exc:
            log.error("storage check failed (%s)", type(exc).__name__)
            allowed = False
        if not allowed:
            log.error("storage unavailable; evidence skipped for %s", event.event_id[:8])
            METRICS.inc("evidence_dropped_storage_total")
            self.close_without_clip(event, "storage_unavailable")
            return
        with self._lock:
            accepted = not self._flushing and self._reserved < _MAX_ACTIVE
            if accepted:
                self._reserved += 1
                frames = list(self._ring(event.camera_id, fps))
                ring = self._encoded.get(event.camera_id)
                original = ring.start() if self._ev.save_clip and ring else None
        if not accepted:
            log.warning("recorder unavailable; skipping media for %s", event.event_id)
            METRICS.inc("evidence_dropped_capacity_total")
            self.close_without_clip(event, "capacity_or_shutdown")
            return
        handed_off = False
        try:
            directory = self._paths.event_dir(event.event_id, event.started_wall_ms)
            if self._ev.save_snapshot:
                self._snapshots(event, directory, frame, detections, frames)
            if self._ev.save_clip:
                rec = _ActiveRecording(event, directory, frames=frames, original=original)
                # One timer per reserved slot: even a disconnected camera will close its clip.
                timer = threading.Timer(max(0.05, self._ev.post_event_s), self._finish, (rec,))
                timer.daemon = True
                rec.timer = timer
                with self._lock:
                    self._active.append(rec)
                    try:
                        timer.start()
                    except RuntimeError:
                        self._active.remove(rec)
                        raise
                    handed_off = True
                    self._lock.notify_all()
            else:
                reason = "clip_disabled" if event.snapshot_path else "snapshot_failed"
                self._close(event, directory, reason)
            METRICS.inc("events_recorded_total")
        except Exception as exc:
            log.error("could not record %s (%s)", event.event_id, type(exc).__name__)
            if not handed_off:
                self.close_without_clip(event, "recording_failed")
        finally:
            if not handed_off:
                with self._lock:
                    self._detach(event.camera_id, original)
                self._release()

    def _snapshots(self, event: Event, directory: Path, frame: Frame,
                   detections: list[Detection], frames: list[_RingItem]) -> None:
        params = [cv2.IMWRITE_JPEG_QUALITY, self._st.jpeg_quality]
        try:
            if frames and frames[0].jpeg:
                before = directory / "before.jpg"
                before.write_bytes(frames[0].jpeg)
                event.before_path = str(before)
            if not cv2.imwrite(str(directory / "detection_raw.jpg"), frame.image, params):
                log.error("failed to save unannotated image for %s", event.event_id)
            scaled = self._downscale(frame.image)
            sx, sy = scaled.shape[1] / frame.width, scaled.shape[0] / frame.height
            boxes = [replace(d, bbox=BBox(d.bbox.x1 * sx, d.bbox.y1 * sy,
                                          d.bbox.x2 * sx, d.bbox.y2 * sy)) for d in detections]
            marked = annotate(scaled, detections=boxes,
                              banner=f"{event.type.value.upper()} {event.confidence * 100:.0f}%")
            path = directory / "detection.jpg"
            if cv2.imwrite(str(path), marked, params):
                event.snapshot_path = str(path)
            else:
                log.error("failed to save detection image for %s", event.event_id)
        except (cv2.error, OSError) as exc:
            log.error("cannot save snapshots for %s (%s)", event.event_id, type(exc).__name__)
        if self._ev.save_clip:
            try:
                self._store.update_paths(event.event_id, before=event.before_path,
                                         snapshot=event.snapshot_path)
            except Exception as exc:
                log.error("paths not stored for %s (%s)", event.event_id, type(exc).__name__)

    def close_without_clip(self, event: Event, reason: str = "no_frame") -> None:
        self._close(event, None, reason)

    def _close(self, event: Event, directory: Path | None, reason: str) -> None:
        event.metadata["recording_reason"] = reason
        event.status = "closed"
        event.ended_wall_ms = max(event.started_wall_ms, event.ended_wall_ms or 0)
        if directory is not None:
            try:
                manifest = directory / "event.json"
                temporary = manifest.with_suffix(".tmp")
                temporary.write_text(json.dumps(event.to_dict(), indent=2), encoding="utf-8")
                temporary.replace(manifest)
            except (OSError, TypeError, ValueError) as exc:
                log.error("event manifest failed for %s (%s)", event.event_id, type(exc).__name__)
        try:
            self._store.update_paths(event.event_id, clip=event.clip_path, after=event.after_path,
                                     before=event.before_path, snapshot=event.snapshot_path,
                                     ended_wall_ms=event.ended_wall_ms, status="closed",
                                     recording_reason=reason, **(
                                         {"original": event.metadata["original"]}
                                         if "original" in event.metadata else {}))
        except Exception as exc:
            log.error("event closure not stored for %s (%s)", event.event_id, type(exc).__name__)
            METRICS.inc("event_close_failures_total")

    def _release(self) -> None:
        with self._lock:
            self._reserved -= 1
            self._lock.notify_all()

    def _finish(self, rec: _ActiveRecording) -> None:
        with self._lock:
            if rec not in self._active:
                return
            self._active.remove(rec)
            self._detach(rec.event.camera_id, rec.original)
        try:
            if rec.original is not None:
                info = rec.original.save(rec.event_dir)
                rec.event.metadata["original"] = info
                if info["status"] != "saved":
                    METRICS.inc("original_recording_failures_total")
                    log.warning("Original unavailable (%s)", info["status"])
                rec.original = None
            if rec.frames:
                rec.event.ended_wall_ms = rec.frames[-1].wall_ms
                if self._ev.save_snapshot and rec.frames[-1].jpeg:
                    after = rec.event_dir / "after.jpg"
                    try:
                        after.write_bytes(rec.frames[-1].jpeg)
                        rec.event.after_path = str(after)
                    except OSError as exc:
                        log.error("failed to save final frame (%s)", type(exc).__name__)
                fps = float(self._st.clip_fps)
                elapsed = rec.frames[-1].monotonic_ts - rec.frames[0].monotonic_ts
                if elapsed > 0 and len(rec.frames) > 1:
                    # Frames are timestamped at capture; a configured nominal FPS may
                    # speed up slow cameras or slow down faster ones.
                    measured = (len(rec.frames) - 1) / elapsed
                    if 0.001 <= measured <= 240.0:
                        fps = measured
                path = rec.event_dir / "clip.mp4"
                if (encode_clip([f.jpeg for f in rec.frames], path, fps)
                        and path.is_file() and path.stat().st_size):
                    rec.event.clip_path = str(path)
        except Exception as exc:
            log.error("finalize failed for %s (%s)", rec.event.event_id, type(exc).__name__)
        finally:
            try:
                if (not rec.event.clip_path
                        and (rec.event.metadata.get("original") or {}).get("status") == "saved"):
                    rec.event.clip_path = str(rec.event_dir / "original.mp4")
                reason = "recorded" if rec.event.clip_path else (
                    "encoding_failed" if rec.frames else "no_frames")
                self._close(rec.event, rec.event_dir, reason)
            finally:
                self._release()

    def flush_all(self) -> None:
        """Wait for encoders in flight, including triggers still writing the first photo."""
        with self._lock:
            self._lock.wait_for(lambda: not self._flushing)
            self._flushing = True
        try:
            while True:
                with self._lock:
                    if not self._reserved:
                        return
                    if not self._active:
                        self._lock.wait()
                        continue
                    rec = self._active[0]
                    if rec.timer is not None:
                        rec.timer.cancel()
                self._finish(rec)
        finally:
            with self._lock:
                self._flushing = False
                self._lock.notify_all()
