"""Per-camera pipeline: capture thread + analysis thread, decoupled by a latest-frame slot.

    capture:   source.read -> recorder.on_frame (pre-event ring) -> latest slot -> capture_fps
    analysis:  sample latest (<= max_infer_fps) -> motion -> [gated] detect -> track
               -> scene health -> events -> annotated frame + metrics

Capture and inference run at independent rates (spec §21): display/recording sees every frame,
the detector samples. The connection state machine + bounded exponential backoff give resilient
24/7 reconnect; staleness/offline is detected from frame arrival, not just socket state.
"""

from __future__ import annotations

import contextlib
import hashlib
import queue
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..ai.describe import Description, describe
from ..ai.enrich import ALERT_WAIT_S, Enricher, Job
from ..ai.human_parts_worker import HumanPartsWorker
from ..ai.inference import InferenceService
from ..ai.scene import SceneAnalyzer
from ..ai.verify import moment_crop, moment_look
from ..camera.registry import build_source
from ..config.schema import AppConfig, CameraConfig
from ..core.backoff import ExponentialBackoff
from ..core.clock import Stopwatch, WindowRate, monotonic, wall_ms
from ..core.errors import CameraAuthError, CameraError
from ..core.state import CameraState, StateMachine
from ..core.types import BBox, Detection, Event, Frame
from ..live.hd import OnDemandLive
from ..live.hub import LiveStream
from ..obs.health import HEALTH, Status
from ..obs.logging import get_logger
from ..obs.metrics import METRICS
from .draw import annotate, encode_jpeg
from .events import EventEngine, SuppressionRule
from .motion import MotionDetector
from .places import PlaceMemory
from .recorder import Recorder
from .threat import ASSESSED, SEVERITY_FOR_LEVEL, ThreatAssessor
from .tracker import IOUTracker
from .visits import VisitTracker
from .zones import ZoneSet

if TYPE_CHECKING:
    from ..ai.detector import ObjectDetector
    from ..ai.inference import Execution
    from ..camera.base import CameraSource
    from ..storage.db import EventStore

log = get_logger("SYSTEM", "gorgona.engine")

# How long a stream must survive before its camera counts as healthy again. Shorter than this
# and the reconnect delay keeps growing, so a flapping device is backed off instead of hammered.
STABLE_STREAM_S = 60.0

OVERLAY_MAX_AGE_S = 2.0  # detection boxes older than this are not drawn over the live video

AlertSink = Callable[[Event, bytes | None], None]
EventPublish = Callable[[dict[str, Any]], None]

HAND_REACH = 0.35  # a palm counts within this many of a person's heights around their box


def hands_on_bodies(parts: list[Detection], bodies: list[BBox]) -> list[Detection]:
    """Palms only where there is a person to own them; faces always.

    The palm model finds "hands" in car bumpers and fence posts (26 September: "hand 83%" on the
    driveway's silver car). A hand never makes an event by itself, but it was drawn on the live
    view and listed with the event. A face alone is kept: somebody looking over a fence may show
    the detector no body at all.
    """
    def owned(hand: BBox) -> bool:
        cx, cy = hand.center
        for body in bodies:
            reach = HAND_REACH * body.height
            if (body.x1 - reach <= cx <= body.x2 + reach
                    and body.y1 - reach <= cy <= body.y2 + reach):
                return True
        return False

    return [d for d in parts if d.label != "hand" or owned(d.bbox)]


@dataclass(slots=True)
class CameraStatus:
    camera_id: str
    name: str
    state: str = "stopped"
    transport: str = "-"
    codec: str = "-"
    resolution: str = "-"
    capture_fps: float = 0.0
    source_fps: float = 0.0
    nominal_fps: float | None = None
    encoder_limit_fps: float | None = None
    max_fps: float | None = None
    recording_fps: float = 0.0
    inference_budget_fps: float = 0.0
    inference_fps: float = 0.0
    inference_ms: float = 0.0
    frames: int = 0
    recording: bool = False
    dropped: int = 0
    reconnects: int = 0
    last_frame_age: float = 1e9
    last_event_wall_ms: int | None = None
    ai_active: bool = False
    detail: str = ""


class CameraPipeline:
    def __init__(
        self,
        app: AppConfig,
        cam: CameraConfig,
        detector: ObjectDetector | None,  # shared by every camera: ai/inference.py
        recorder: Recorder,
        alert_sink: AlertSink | None = None,
        event_publish: EventPublish | None = None,
        store: EventStore | None = None,
        enricher: Enricher | None = None,
        visits: VisitTracker | None = None,
        threats: ThreatAssessor | None = None,
        human_parts: HumanPartsWorker | None = None,
        places_dir: Path | None = None,
        rules_version: Callable[[], str] | None = None,
    ) -> None:
        self._app = app
        self._rules_version = rules_version
        self._cam = cam
        self._detector = detector
        self._inference_frame: tuple[int, float, Execution] | None = None
        self._recorder = recorder
        self._alert_sink = alert_sink
        self._publish = event_publish
        self._store = store
        self._enricher = enricher
        self._visits = visits
        self._threats = threats
        self._human_parts = human_parts
        self._last_parts = 0.0
        self._part_detections: list[Detection] = []
        self._parts_at = 0.0
        self._body_tracks: list[Any] = []
        self._part_tracks: list[Any] = []
        self._last_slow_analysis = 0.0
        self._notifications: queue.Queue[tuple[Event, threading.Event, float]] = queue.Queue(
            maxsize=32)
        self._notify_thread: threading.Thread | None = None
        self._notify_lock = threading.Lock()

        self._sm = StateMachine(on_change=self._on_state)
        self._stop = threading.Event()
        self.analysis_heartbeat = monotonic()
        self._cap_thread: threading.Thread | None = None
        self._ana_thread: threading.Thread | None = None
        self._latest: Frame | None = None
        self._latest_lock = threading.Lock()
        self._latest_jpeg: bytes | None = None
        self._latest_jpeg_seq = 0
        self._jpeg_at = 0.0
        self._last_detections: list[Detection] = []
        self._last_tracks: list[Any] = []
        self._overlay_at = 0.0
        self._preview_thread: threading.Thread | None = None
        # The recorder's own video, for browsers that can play it (see gorgona.live).
        self.live: LiveStream | None = LiveStream(cam.id) if cam.kind == "hd_vendor" else None
        # Full resolution, opened only while somebody watches it.
        self.live_hd: OnDemandLive | None = OnDemandLive(cam) if cam.kind == "hd_vendor" else None
        self._cap_fps = WindowRate()
        self._inf_fps = WindowRate()
        self._preview_ready = threading.Event()
        self._motion_until = self._threat_until = 0.0
        self._status = CameraStatus(camera_id=cam.id, name=cam.name)
        self._backoff = ExponentialBackoff(
            base=cam.reconnect.base_s,
            factor=cam.reconnect.factor,
            maximum=cam.reconnect.max_s,
            jitter=cam.reconnect.jitter,
        )
        # analysis components (zones built lazily once frame size is known)
        self._motion = MotionDetector(app.motion)
        self._tracker = IOUTracker(min_hits=min(app.events.confirm_frames,
                                               app.events.person_confirm_frames or
                                               app.events.confirm_frames))
        self._part_tracker = IOUTracker(max_misses=3, min_hits=app.events.person_confirm_frames
                                        or app.events.confirm_frames)
        self._scene = SceneAnalyzer(app.events)
        # Set by the capture thread on each (re)connect; the analysis thread, which owns the
        # scene analyzer, resets it before the next frame.
        self._scene_reset = threading.Event()
        self._view_start = 0.0
        self._source_lock = threading.Lock()
        self._source: CameraSource | None = None
        self._stream_detail = ""
        self._zones: ZoneSet | None = None
        # Where "people" stood still again and again, learned for this camera (habituation).
        self._places = (PlaceMemory(places_dir / f"{cam.id}.json")
                        if places_dir is not None and app.events.place_memory else None)
        self._engine: EventEngine | None = EventEngine(
            cam, app.events, ZoneSet([], 1, 1), self._on_event,
            suppressions=self._load_suppressions(store, cam.id),
            loiter_s=(lambda: threats.loiter_s) if threats else (lambda: app.security.loiter_s),
            stopped_s=(lambda: threats.stopped_s) if threats else (lambda: app.security.stopped_s),
            closer_look=self._closer_look,
            places=self._places,
        )
        self._last_infer = 0.0
        self._store_failing = False  # the last event could not be stored (see _accept)
        self._health_name = f"camera:{cam.id}"
        HEALTH.register(self._health_name, stale_after=app.events.offline_seconds + 5)

    # -- lifecycle ----------------------------------------------------------------------
    def start(self) -> None:
        self._stop.clear()
        self._notify_thread = threading.Thread(target=self._notification_loop,
                                               name=f"notify-{self._cam.id}", daemon=True)
        self._notify_thread.start()
        if self.live is not None and self.live.closed:
            self.live = LiveStream(self._cam.id)
        if self.live_hd is not None and self.live_hd.closed:
            self.live_hd = OnDemandLive(self._cam)
        self._cap_thread = threading.Thread(
            target=self._capture_loop, name=f"cap-{self._cam.id}", daemon=True
        )
        self._ana_thread = threading.Thread(
            target=self._analysis_loop, name=f"ana-{self._cam.id}", daemon=True
        )
        self._cap_thread.start()
        self._ana_thread.start()
        self._preview_thread = threading.Thread(
            target=self._preview_loop, name=f"prv-{self._cam.id}", daemon=True
        )
        self._preview_thread.start()
        log.info("pipeline started for %s (%s)", self._cam.id, self._cam.kind)

    def stop(self) -> None:
        with self._notify_lock:
            self._stop.set()
        self._release_source()
        if self.live is not None:
            self.live.close()
        if self.live_hd is not None:
            self.live_hd.close()
        for th in (self._cap_thread, self._ana_thread, self._preview_thread, self._notify_thread):
            if th is not None:
                th.join(timeout=6)
        with contextlib.suppress(ValueError):
            self._sm.transition(CameraState.STOPPED)
        if self._places is not None:
            self._places.save()

    # -- capture ------------------------------------------------------------------------
    def _release_source(self) -> None:
        with self._source_lock:
            source, self._source = self._source, None
            if source is not None:
                try:
                    source.close()
                except Exception:
                    log.exception("[%s] source close failed", self._cam.id)

    def _capture_loop(self) -> None:
        while not self._stop.is_set():
            source = None
            stream_started: float | None = None
            try:
                self._sm.transition(CameraState.CONNECTING)
                source = build_source(self._cam, root=self._app.root)
                with self._source_lock:
                    self._source = source
                if self._stop.is_set():
                    break
                if self.live is not None:
                    source.attach_live(self.live)
                if self._cam.kind == "hd_vendor":
                    self._sm.transition(CameraState.AUTHENTICATING)
                if (self._app.events.save_clip and isinstance(self._recorder, Recorder)
                        and self._cam.kind in {"hd_vendor", "rtsp", "rtmp", "srt", "file",
                                               "onvif", "snapshot", "mjpeg"}):
                    source.packet_sink = self._recorder.packet_sink(self._cam.id)
                source.open()
                if (isinstance(self._recorder, Recorder)
                        and getattr(source, "packet_sink", None) is None):
                    self._recorder.disconnect(self._cam.id)
                if self._stop.is_set():
                    # A concurrent stop may have interrupted open before all resources existed.
                    source.close()
                    break
                info = source.info
                self._status.nominal_fps = info.extra.get("fps") or None
                self._status.max_fps = info.extra.get("max_fps")
                self._status.encoder_limit_fps = info.extra.get("encoder_limit_fps")
                missing = info.extra.get("missing_sprites") or []
                self._stream_detail = ("Demo missing sprites: " + ", ".join(missing)
                                       if missing else "")
                self._status.transport = info.transport
                self._status.codec = info.codec
                if info.width:
                    self._status.resolution = f"{info.width}x{info.height}"
                self._sm.transition(CameraState.STREAMING)
                with self._latest_lock:
                    self._latest = None
                    self._latest_jpeg = None
                    self._scene_reset.set()
                # The backoff is reset only once the stream has proved itself (see below).
                # Resetting here would be wrong: connecting almost always succeeds, and the
                # failure we actually suffer happens seconds later while streaming. A camera
                # that connects and then dies every ten seconds would retry forever at full
                # speed, which is exactly the storm observed on 15 September (7740 attempts,
                # six hours of it overnight).
                stream_started = monotonic()
                self._run_stream(source)
            except CameraAuthError as exc:
                self._status.detail = "authentication failed — check credentials"
                log.error("[%s] auth failed: %s", self._cam.id, exc)
                self._to_offline(str(exc))
            except CameraError as exc:
                if self._stop.is_set():
                    break
                self._status.detail = str(exc)[:120]
                log.warning("[%s] stream error: %s", self._cam.id, exc)
                METRICS.inc("decode_errors_total")
                self._to_offline(str(exc))
                self._reset_backoff_if_stream_held(stream_started)
            except Exception as exc:  # unexpected — keep the worker alive
                if self._stop.is_set():
                    break
                log.exception("[%s] capture crashed: %s", self._cam.id, exc)
                self._to_offline(f"internal: {exc}")
                self._reset_backoff_if_stream_held(stream_started)
            finally:
                self._release_source()
                if isinstance(self._recorder, Recorder):
                    self._recorder.disconnect(self._cam.id)
            if not self._stop.is_set():
                self._sleep_backoff()

    def _run_stream(self, source: CameraSource) -> None:
        last_frame_t = monotonic()
        offline_marked = False
        fps = max(1.0, self._cam.target_fps)
        # Bound CPU work for the small browser-compatible clip. Encoded packets are
        # already in the native ring regardless of how often we sample decoded frames.
        record_interval = 1.0 / fps
        last_record_t = 0.0
        while not self._stop.is_set():
            frame = source.read()
            now = monotonic()
            if frame is None:
                age = now - last_frame_t
                self._status.last_frame_age = age
                if age > self._app.events.offline_seconds:
                    if not offline_marked:
                        offline_marked = True
                        self._sm.transition(CameraState.DEGRADED)
                        if self._engine:
                            self._engine.mark_offline(self._latest)
                        HEALTH.set(self._health_name, Status.DOWN, "no frames")
                    raise CameraError(f"no frames for {age:.1f}s — reconnecting")
                continue
            # got a frame
            if self._engine:
                self._engine.mark_online(frame)
            offline_marked = False
            last_frame_t = now
            self._status.detail = self._stream_detail
            self._status.frames += 1
            self._status.last_frame_age = 0.0
            METRICS.inc("frames_received_total")
            self._cap_fps.tick(now)
            self._status.capture_fps = round(self._cap_fps.value, 1)
            METRICS.observe_labeled("capture_fps", self._cam.id, self._status.capture_fps)
            if self._sm.state is CameraState.DEGRADED:
                self._sm.transition(CameraState.STREAMING)
            HEALTH.set(self._health_name, Status.OK, "streaming")
            # Sample the compatibility clip only. Original packets bypass this path.
            if now - last_record_t >= record_interval:
                last_record_t = now
                recording = Stopwatch()
                self._recorder.on_frame(frame, fps)
                METRICS.observe_labeled("recording_frame_ms", self._cam.id,
                                        recording.elapsed_ms())
            with self._latest_lock:
                self._latest = frame
            self._preview_ready.set()

    def _to_offline(self, detail: str) -> None:
        HEALTH.set(self._health_name, Status.DOWN, detail[:120])
        self._status.ai_active = False
        if self._engine is not None:
            self._engine.mark_offline(self._latest)
        with contextlib.suppress(ValueError):
            self._sm.transition(CameraState.RECONNECTING)
        self._status.detail = detail[:120]

    def _reset_backoff_if_stream_held(self, stream_started: float | None) -> None:
        """Treat a stream that ran for a while as a genuine success.

        A camera that connects and then dies within seconds is not healthy, so its next retry
        must wait longer than the last. Only a stream that survived ``STABLE_STREAM_S`` earns a
        clean slate; anything shorter lets the delay keep growing towards ``max_s``.
        """
        if stream_started is not None and monotonic() - stream_started >= STABLE_STREAM_S:
            self._backoff.reset()

    def _sleep_backoff(self) -> None:
        if self._stop.is_set():
            return
        delay = self._backoff.next_delay()
        self._status.reconnects += 1
        METRICS.inc("reconnect_total")
        self._stop.wait(timeout=delay)

    # -- analysis -----------------------------------------------------------------------
    def _analysis_loop(self) -> None:
        min_interval = 1.0 / self._app.ai.max_infer_fps
        # Motion and scene analysis run on every frame they are given, so they must be given
        # no more than target_fps - whatever rate the source happens to deliver. Without this a
        # 30 fps camera costs four times the work of the 8 fps it was configured for.
        analysis_interval = 1.0 / max(1.0, self._cam.target_fps)
        last_seq = -1
        last_analysis = 0.0
        last_error_log = float("-inf")
        while not self._stop.is_set():
            self.analysis_heartbeat = monotonic()
            self._stop.wait(timeout=0.01)
            if monotonic() - last_analysis < analysis_interval:
                continue
            with self._latest_lock:
                frame = self._latest
            if frame is None or (frame.seq == last_seq and not self._scene_reset.is_set()):
                continue
            last_seq = frame.seq
            last_analysis = monotonic()
            try:
                self._analyze(frame, min_interval)
            except Exception as exc:
                if monotonic() - last_error_log >= 30:
                    last_error_log = monotonic()
                    log.exception("[%s] analysis error: %s", self._cam.id, exc)
                self._status.ai_active = False
                self._status.inference_fps = 0.0
                HEALTH.set(f"ai:{self._cam.id}", Status.DEGRADED,
                           f"Analysis failed ({type(exc).__name__}); see logs")

    def _ensure_scene_components(self, frame: Frame) -> None:
        if (self._zones is None or self._scene_reset.is_set()
                or (frame.width, frame.height) != (self._zones.width, self._zones.height)):
            self._scene_reset.clear()
            self._scene.reset()
            self._motion = MotionDetector(self._app.motion)
            self._tracker.reset()
            self._part_tracker.reset()
            self._body_tracks.clear()
            self._part_tracks.clear()
            self._part_detections.clear()
            self._parts_at = self._last_parts = self._last_infer = 0.0
            self._inference_frame = None
            self._view_start = frame.monotonic_ts
            self._status.resolution = f"{frame.width}x{frame.height}"
            with self._latest_lock:
                self._last_detections = []
                self._last_tracks = []
                self._overlay_at = 0.0
            assert self._engine is not None
            self._engine.reset_view()
            self._zones = ZoneSet(self._cam.zones, frame.width, frame.height)
            assert self._engine is not None
            self._engine.set_zones(self._zones)

    def _interval(self, now: float, moving: bool, minimum: float) -> float:
        ai = self._app.ai
        service = self._detector
        if not ai.adaptive_inference or not isinstance(service, InferenceService):
            return minimum
        if moving:
            self._motion_until = now + 2
        priority = 4 if now < self._threat_until else 2 if now < self._motion_until else 1
        limit = min(1 / minimum, self._cam.target_fps)
        if priority > 1 and ai.burst_infer_fps:
            limit = min(self._cam.target_fps, max(limit, min(limit * priority, ai.burst_infer_fps)))
        if priority == 1 and ai.motion_gated and ai.idle_infer_interval_s:
            limit = min(limit, 1 / ai.idle_infer_interval_s)
        fps = service.budget.allocate(self._cam.id, now, limit, priority,
                                      service.model_ms, service.wait_ms)
        self._status.inference_budget_fps = round(fps, 2)
        return 1 / fps

    def _analyze(self, frame: Frame, min_interval: float) -> None:
        self._ensure_scene_components(frame)
        assert self._zones is not None and self._engine is not None
        now = monotonic()
        work = Stopwatch()
        motion = self._motion.process(frame.image, self._zones.allowed_mask)
        motion_ms = work.elapsed_ms()
        METRICS.observe_labeled("motion_ms", self._cam.id, motion_ms)
        signals = self._scene.update(frame.image)
        scene_ms = work.elapsed_ms() - motion_ms
        METRICS.observe_labeled("scene_ms", self._cam.id, scene_ms)
        self._engine.process_scene(
            frame,
            frozen=signals.is_frozen,
            black=signals.is_black,
            obstructed=signals.is_obstructed,
            moved=signals.camera_moved,
        )
        if self._app.motion.enabled and not (signals.is_black or signals.is_obstructed):
            self._engine.process_motion(frame, motion.regions)
        # The proof a weak human needs (events.py, trust layer); an obstructed or black picture
        # moves nothing.
        self._engine.note_motion(
            [] if signals.is_black or signals.is_obstructed else motion.regions)

        detections: list[Detection] = []
        min_interval = self._interval(now, motion.active and not (
            signals.is_black or signals.is_obstructed), min_interval)
        run_ai = (
            self._detector is not None
            and self._app.ai.enabled
            and (
                (self._app.ai.motion_gated and motion.active)
                or now < max(self._motion_until, self._threat_until)
                or (not self._app.ai.motion_gated)
                or (now - self._last_infer >= self._app.ai.idle_infer_interval_s)
            )
        )
        inferred = False
        if run_ai and (now - self._last_infer) >= min_interval and self._detector is not None:
            self._last_infer = now
            sw = Stopwatch()
            detections = self._detector.detect(frame.image)
            executions = getattr(self._detector, "last_executions", ())
            if executions:
                self._inference_frame = (frame.seq, frame.monotonic_ts, executions[0])
            inferred = True
            ms = sw.elapsed_ms()  # what this camera waited: the model and the queue before it
            self._inf_fps.tick(now)
            self._status.inference_fps = round(self._inf_fps.value, 1)
            self._status.inference_ms = round(ms, 1)
            self._status.ai_active = True
            METRICS.observe_labeled("inference_fps", self._cam.id, self._status.inference_fps)
            METRICS.observe_labeled("inference_ms", self._cam.id, ms)
            METRICS.inc("inferences_total")
            # keep only classes of interest
            coi = set(self._app.ai.classes_of_interest)
            detections = [d for d in detections if d.label in coi]
            if (self._human_parts is not None
                    and now - self._last_parts >= self._app.ai.human_parts_interval_s):
                self._last_parts = now
                self._human_parts.submit(self._cam.id, frame, detections)

        # Skipped inference is not evidence that previously detected objects disappeared.
        if inferred:
            tracks = self._tracker.update(detections)
            self._body_tracks = tracks
            self._engine.process_tracks(tracks + [replace(t, misses=1) for t in self._part_tracks],
                                        detections, frame)
        detail = self._human_parts.take(self._cam.id) if self._human_parts else None
        if detail is not None:
            detail_frame, parts = detail
            parts = hands_on_bodies(parts, [t.bbox for t in self._body_tracks
                                            if t.label == "person"])
            # Preserve the actual evidence frame; never attach old detections to a new picture.
            if (now - detail_frame.monotonic_ts <= 3
                    and detail_frame.monotonic_ts >= self._view_start
                    and (detail_frame.width, detail_frame.height) == (frame.width, frame.height)):
                self._part_detections, self._parts_at = parts, detail_frame.monotonic_ts
                self._part_tracks = self._part_tracker.update(parts)
                for track in self._part_tracks:
                    track.track_id = -abs(track.track_id)  # separate ID space from body tracks
                self._engine.process_tracks(
                    self._part_tracks + [replace(t, misses=1) for t in self._body_tracks],
                    parts, detail_frame)
            else:
                HEALTH.set("ai:human_parts", Status.DEGRADED, "detail scan is more than 3s behind")
        if inferred:
            with self._latest_lock:
                fresh_parts = self._part_detections if now - self._parts_at < 2 else []
                self._last_detections = detections + fresh_parts
                self._last_tracks = list(self._tracker.active)
                self._overlay_at = now
        if inferred:
            HEALTH.set(f"ai:{self._cam.id}", Status.OK, "detection active")
        else:
            HEALTH.heartbeat(f"ai:{self._cam.id}")
        if work.elapsed() > 0.5 and now - self._last_slow_analysis > 30:
            self._last_slow_analysis = now
            log.warning("[%s] slow analysis: total %.0fms motion %.0fms scene %.0fms AI %.0fms",
                        self._cam.id, work.elapsed_ms(), motion_ms, scene_ms,
                        self._status.inference_ms)


    def _preview_loop(self) -> None:
        last_seq = -1
        while not self._stop.is_set():
            self._preview_ready.wait(timeout=0.04)
            self._preview_ready.clear()
            with self._latest_lock:
                frame = self._latest
                detections = self._last_detections
                tracks = self._last_tracks
                if monotonic() - self._overlay_at > OVERLAY_MAX_AGE_S:
                    detections, tracks = [], []
            if frame is None or frame.seq == last_seq:
                continue
            last_seq = frame.seq

            # With nothing to draw, the decoder's own JPEG is already the picture: send it as is.
            # Re-encoding every frame of five cameras was a large share of the worker's time,
            # and the name, fps and state shown in the old banner are on the dashboard card.
            if frame.jpeg is not None and not detections and not tracks:
                with self._latest_lock:
                    self._latest_jpeg = frame.jpeg
                    self._latest_jpeg_seq = frame.seq
                    self._jpeg_at = frame.monotonic_ts
                continue
            banner = (
                f"{self._cam.name}  {self._status.capture_fps:.0f}fps  "
                f"AI {self._status.inference_ms:.0f}ms  {self._sm.state.value}"
            )
            try:
                annotated = annotate(
                    frame.image, detections=detections, tracks=tracks, banner=banner
                )
                jpeg = encode_jpeg(annotated, self._app.dashboard.mjpeg_quality)
                with self._latest_lock:
                    self._latest_jpeg = jpeg
                    self._latest_jpeg_seq = frame.seq
                    self._jpeg_at = frame.monotonic_ts
            except Exception as exc:
                log.warning("[%s] preview error: %s", self._cam.id, exc)

    # -- event sink ---------------------------------------------------------------------
    # -- places the owner marked as false alarms ----------------------------------------
    @staticmethod
    def _load_suppressions(store: EventStore | None, camera_id: str) -> list[SuppressionRule]:
        if store is None:
            return []
        try:
            return [SuppressionRule.from_row(r) for r in store.list_suppression_rules(camera_id)]
        except Exception as exc:  # a bad row must not stop the camera
            log.warning("[%s] false-alarm places not loaded: %s", camera_id, exc)
            return []

    def add_suppression(self, rule: SuppressionRule) -> None:
        if self._engine is not None:
            self._engine.add_suppression(rule)

    def remove_suppression(self, rule_id: str) -> None:
        if self._engine is not None:
            self._engine.remove_suppression(rule_id)

    def latest_frame_size(self) -> tuple[int, int] | None:
        with self._latest_lock:
            frame = self._latest
        return (frame.width, frame.height) if frame is not None else None

    def _closer_look(self, frame: Frame, box: BBox) -> float:
        """A weak person looked at closely (events.py, trust layer): the frame around the box,
        shown to the detector at full size. Without a detector, movement is the proof."""
        detector = self._detector
        if detector is None:
            return 1.0
        crop, expected = moment_crop(frame.image, box)
        detect_many = getattr(detector, "detect_many", None)
        if detect_many is None:
            def detect_many(images):  # type: ignore[no-untyped-def]
                return [detector.detect(image) for image in images]
        return moment_look(detect_many, crop, expected, "person").confidence

    def _assess(self, ev: Event) -> None:
        """The threat level and its reasons: into the event, its severity, and its visit."""
        assert self._threats is not None
        try:
            earlier = self._visits.sightings(ev.visit_id) if self._visits else []
            threat, sighting = self._threats.assess(ev, self._cam, earlier)
        except Exception as exc:  # an assessment failure must not cost the alert
            log.warning("[%s] threat assessment failed: %s", self._cam.id, exc)
            return
        ev.metadata["threat"] = threat.to_metadata()
        if earlier:  # the way the visit came, for the alert: "Route: Driveway → Backyard (pool)"
            ev.metadata["visit_trail"] = [s.camera_name for s in earlier] + [self._cam.name]
        ev.severity = SEVERITY_FOR_LEVEL[threat.level]
        if ev.severity.rank >= 2:
            self._threat_until = monotonic() + 8
        if self._visits is not None:
            try:
                self._visits.record(ev.visit_id, sighting)
            except Exception as exc:
                log.warning("[%s] visit history unavailable (%s)", self._cam.id, type(exc).__name__)
        if self._store is not None:
            try:
                self._store.update_assessment(ev.event_id, ev.severity.value, threat.level,
                                              ev.metadata)
            except Exception as exc:
                self._store_failing = True
                METRICS.inc("assessment_store_failures_total")
                HEALTH.set("storage:events", Status.DOWN, "assessment not stored")
                log.error("[%s] assessment not stored (%s); delivering from memory",
                          self._cam.id, type(exc).__name__)
        log.info("[%s] %s: threat %s (%d) - %s", self._cam.id, ev.type.value, threat.level,
                 threat.score, "; ".join(threat.reasons))

    def _on_event(self, ev: Event, frame: Frame | None, detections: list[Detection]) -> None:
        if ev.severity.rank >= 2 and frame is not None:
            self._threat_until = monotonic() + 8
        self._status.last_event_wall_ms = ev.started_wall_ms
        if self._rules_version is not None:
            try:
                ev.metadata["rules_version"] = self._rules_version()
            except Exception as exc:
                log.error("[%s] rule version unavailable (%s)", self._cam.id, type(exc).__name__)
                ev.metadata["rules_version"] = "unknown"
        METRICS.inc("events_total")
        fps = max(1.0, self._cam.target_fps)
        use_frame = frame if frame is not None else self._latest
        identity = self._inference_frame
        if (identity and use_frame and identity[:2] == (use_frame.seq, use_frame.monotonic_ts)):
            executor = identity[2]
            ev.metadata.update(model_version=executor.version, model_file=executor.filename,
                               model_provider=executor.provider, inference_mode=executor.mode)
        if use_frame is not None:
            evidence = use_frame.jpeg if use_frame.jpeg is not None else use_frame.image.tobytes()
            ev.metadata["evidence_sha256"] = hashlib.sha256(evidence).hexdigest()
            ev.metadata["evidence_format"] = "jpeg" if use_frame.jpeg is not None else "bgr"
        if ev.bbox is not None and use_frame is not None:
            # What the box is measured against - a false-alarm mark needs it later.
            ev.metadata.setdefault("frame_size", [use_frame.width, use_frame.height])
        if self._visits is not None:
            try:
                self._visits.assign(ev)  # before it is stored, alerted or published
            except Exception as exc:
                log.warning("[%s] visit assignment failed (%s)", self._cam.id, type(exc).__name__)
        # Details for the alert and the event list; a failure here must not lose the event.
        described = Description()
        if use_frame is not None and detections and self._app.ai.describe_objects:
            try:
                described = describe(use_frame.image, detections, tracks=self._body_tracks)
                ev.metadata.update(described.to_metadata())
            except Exception as exc:
                log.warning("[%s] could not describe the event: %s", self._cam.id, exc)
        self._accept(ev)
        allow_snapshot = False
        try:
            if use_frame is None:
                self._recorder.close_without_clip(ev)
            else:
                self._recorder.trigger(ev, use_frame, detections, fps)
                allow_snapshot = self._app.events.save_snapshot and bool(ev.snapshot_path)
        except Exception as exc:
            log.error("recorder unavailable (%s)", type(exc).__name__)
            try:
                self._recorder.close_without_clip(ev, "recording_failed")
            except Exception:
                METRICS.inc("event_close_failures_total")
        # A 1080p still (and any plate on it) is worth the alert waiting a moment.
        if self._enricher is not None and use_frame is not None and described.objects:
            try:
                moment = moment_crop(use_frame.image, ev.bbox) if ev.bbox is not None else None
                job = Job(event=ev, camera=self._cam, description=described,
                          frame_size=(use_frame.width, use_frame.height), moment=moment,
                          save_snapshot=allow_snapshot)
                deadline = monotonic() + ALERT_WAIT_S
                ready = self._enricher.submit(job)
                with self._notify_lock:
                    if (not self._stop.is_set() and self._notify_thread is not None
                            and self._notify_thread.is_alive()):
                        self._notifications.put_nowait((ev, ready, deadline))
                        return
            except queue.Full:
                log.warning("[%s] notification backlog: sending without waiting", self._cam.id)
            except Exception as exc:
                log.warning("[%s] enrichment failed (%s), sending original event",
                            self._cam.id, type(exc).__name__)
        self._finish_event(ev)

    def _accept(self, ev: Event) -> bool:
        """Store the event and its alert intent in one transaction; never lose it if that fails.

        A full disk or a damaged database must not silence the alarm: the event then goes on to
        the recorder and the alert path from memory (alerting/dispatcher.py sends it without the
        durable queue), the ``storage:events`` health line turns DOWN, and the failure is
        counted. Before 26 September the exception ended the event here - no clip, no alert.
        """
        if self._store is None:
            return False
        try:
            self._store.insert(ev, created_wall_ms=wall_ms())
        except Exception as exc:
            METRICS.inc("events_store_failures_total")
            HEALTH.set("storage:events", Status.DOWN,
                       f"events not stored ({type(exc).__name__}); alerting from memory")
            log.error("[%s] event %s could not be stored (%s); alerting from memory",
                      self._cam.id, ev.event_id[:8], type(exc).__name__)
            self._store_failing = True
            return False
        if self._store_failing:
            self._store_failing = False
            HEALTH.set("storage:events", Status.OK, "events stored again")
        return True

    def _notification_loop(self) -> None:
        # Waiting for the NVR still must never stop analysing the next person at the gate.
        # Queue entries contain no frames; capacity is bounded and a full queue sends immediately.
        while not self._stop.is_set() or not self._notifications.empty():
            try:
                ev, ready, deadline = self._notifications.get(timeout=0.2)
            except queue.Empty:
                continue
            if not self._stop.is_set():
                ready.wait(max(0.0, deadline - monotonic()))
            try:
                self._finish_event(ev)
            except Exception as exc:
                log.error("[%s] event delivery failed: %s", self._cam.id, exc)

    def _finish_event(self, ev: Event) -> None:
        # Weighed once the closer look is in: a household car's plate is read by now.
        if self._threats is not None and ev.type in ASSESSED:
            try:
                self._assess(ev)
            except Exception as exc:
                log.error("assessment unavailable (%s), delivering event", type(exc).__name__)
        snapshot = None
        if ev.snapshot_path:
            try:
                from pathlib import Path

                snapshot = Path(ev.snapshot_path).read_bytes()
            except OSError:
                snapshot = None
        if self._alert_sink is not None:
            try:
                self._alert_sink(ev, snapshot)
                METRICS.observe_labeled("event_to_alert_dispatch_ms", self._cam.id,
                                        max(0.0, wall_ms() - ev.started_wall_ms))
            except Exception as exc:
                log.error("alert sink failed: %s", exc)
        if self._publish is not None:
            with contextlib.suppress(Exception):
                self._publish(ev.to_dict())

    # -- accessors ----------------------------------------------------------------------
    def _on_state(self, frm: CameraState, to: CameraState) -> None:
        self._status.state = to.value
        log.info("[%s] state %s -> %s", self._cam.id, frm.value, to.value)

    @property
    def status(self) -> CameraStatus:
        with self._latest_lock:
            latest = self._latest
        age = max(0.0, monotonic() - latest.monotonic_ts) if latest is not None else 1e9
        status = replace(self._status, state=self._sm.state.value, last_frame_age=age,
                         recording=self._recorder.is_recording(self._cam.id))
        status.source_fps = status.capture_fps
        if isinstance(self._recorder, Recorder):
            source, status.recording_fps = self._recorder.rates(self._cam.id)
            if source is not None:
                status.source_fps = source
        if status.ai_active:
            status.inference_fps = round(self._inf_fps.value, 1)
        if age > self._app.events.offline_seconds:
            status.capture_fps = 0.0
            status.source_fps = 0.0
            status.inference_fps = 0.0
            status.ai_active = False
        return status

    def latest_jpeg(self) -> bytes | None:
        return self._latest_jpeg

    def overlay(self) -> dict[str, Any]:
        """What the live video should have drawn over it, in the frame's pixel coordinates.

        The picture feed burns these boxes into its JPEGs; the video cannot, so the dashboard
        draws them itself. Results older than ``OVERLAY_MAX_AGE_S`` are left out: the detector
        only runs while something moves, and a box must not outlive what it marked.
        """
        with self._latest_lock:
            frame = self._latest
            detections = self._last_detections
            tracks = self._last_tracks
            fresh = monotonic() - self._overlay_at <= OVERLAY_MAX_AGE_S
        if frame is None:
            return {"width": 0, "height": 0, "boxes": []}
        boxes: list[dict[str, Any]] = []
        if fresh:
            for d in detections:
                b = d.bbox
                boxes.append({"label": d.label, "text": f"{d.label} {d.confidence * 100:.0f}%",
                              "box": [round(b.x1), round(b.y1), round(b.x2), round(b.y2)]})
            for t in tracks:
                if getattr(t, "confirmed", False):
                    b = t.bbox
                    boxes.append({"label": t.label, "text": f"{t.label} #{t.track_id}",
                                  "box": [round(b.x1), round(b.y1), round(b.x2), round(b.y2)]})
        return {"width": frame.width, "height": frame.height, "boxes": boxes}

    def fresh_jpeg(self, max_age: float) -> bytes | None:
        """Check the encoded image itself, even when input keeps arriving."""
        with self._latest_lock:
            return self._latest_jpeg if monotonic() - self._jpeg_at <= max_age else None

    def latest_jpeg_with_seq(self) -> tuple[bytes | None, int]:
        """The live-view image and the frame number it shows, read together."""
        with self._latest_lock:
            return self._latest_jpeg, self._latest_jpeg_seq
