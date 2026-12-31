"""Top-level supervisor: constructs every subsystem, runs them, and self-heals.

Ownership graph:
    Supervisor
      ├── EventStore (sqlite)         ├── Recorder (evidence)
      ├── InferenceService (shared)   ├── AlertDispatcher (+ providers)
      ├── RetentionManager            ├── EventHub
      ├── CameraPipeline per camera   └── uvicorn API server (thread)

The monitoring engine runs entirely in background threads and does not depend on the API or any
UI being up. The watchdog restarts a pipeline whose worker threads have died (bounded restart
rate), so a crash in one camera never takes the system down.
"""

from __future__ import annotations

import contextlib
import hashlib
import shutil
import sys
import threading
import time
import traceback
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING, cast

import cv2
import uvicorn
from starlette.types import ASGIApp, Scope

from ..ai.detector import YoloOnnxDetector
from ..ai.enrich import Enricher
from ..ai.human_parts import HumanPartsDetector
from ..ai.human_parts_worker import HumanPartsWorker
from ..ai.inference import InferenceService
from ..ai.plates import PlateReader
from ..alerting.dispatcher import AlertDispatcher
from ..api.hub import EventHub
from ..api.server import create_app
from ..api.state import ApiState
from ..config.schema import AppConfig, CameraConfig
from ..core.clock import monotonic, wall_ms
from ..core.errors import GorgonaError, ModelLoadError
from ..core.types import Event, EventType, Severity
from ..obs.health import HEALTH, Status
from ..obs.logging import get_logger, setup_logging
from ..obs.metrics import METRICS
from ..obs.timeguard import ClockFinding, ClockGuard
from ..pipeline.engine import CameraPipeline
from ..pipeline.recorder import Recorder
from ..storage.backup import EventBackup
from ..storage.db import EventStore
from ..storage.delivery import canonical
from ..storage.google_drive import GoogleDriveArchive
from ..storage.paths import DataPaths
from ..storage.retention import RetentionManager

if TYPE_CHECKING:
    from .netsense import CameraReading

log = get_logger("SYSTEM", "gorgona.supervisor")

# When analysis has not run for this long, the process is a minute or so from being
# recovered from outside; write down which thread stopped moving while there is time.
STALL_REPORT_S = 45.0
STALL_REPORT_EVERY_S = 300.0

# Gap between opening one camera and the next, so a burst of simultaneous logins never hits the
# recorder. Small enough that a five-camera start is still under two seconds.
CAMERA_START_STAGGER_S = 0.4
# This run's "still alive" mark, what the next start compares its clock with (storage/node.py).
NODE_SEEN_EVERY_S = 30.0


def rules_version(config: AppConfig) -> str:
    """Which rules judged an event: a hash of every setting that decides what is reported."""
    rules = {"events": config.events.model_dump(mode="json"),
             "alerts": config.alerts.model_dump(mode="json"),
             "security": config.security.model_dump(mode="json"),
             "ai": config.ai.model_dump(mode="json"),
             "motion": config.motion.model_dump(mode="json"),
             "cameras": {c.id: {"role": c.role, "enabled": c.enabled,
                                "zones": [z.model_dump(mode="json") for z in c.zones]}
                         for c in config.cameras}}
    return "sha256:" + hashlib.sha256(canonical(rules).encode()).hexdigest()


def file_version(path: Path) -> str:
    """Which model judged an event: the SHA-256 of the file that was loaded."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


class Supervisor:
    def __init__(self, config: AppConfig) -> None:
        # Every camera already runs its own threads, so OpenCV's internal pool only adds
        # contention: with its default of one worker per core, five cameras' small image
        # operations fanned out across 12 threads each. Measured on this machine with the
        # real per-camera workload: 56% of a core with the pool, 32% without.
        cv2.setNumThreads(1)
        self._cfg = config
        self._root = config.root
        self.paths = DataPaths.create(self._root, config.storage.data_dir)
        setup_logging(
            self.paths.logs_dir,
            level=config.logging.level,
            console=config.logging.console,
            max_bytes=config.logging.max_bytes,
            backups=config.logging.backups,
        )
        # With the cloud feed on, every change of an event is queued for it in the same
        # transaction (storage/db.py); off, nothing is queued and no outbox exists.
        self._store = EventStore(self.paths.db_path, cloud_sync=config.cloud.enabled,
                                 delivery_context={"rules_version": rules_version(config)})
        self._backup: EventBackup | GoogleDriveArchive | None = None
        if config.storage.google_drive_token_file:
            token = Path(config.storage.google_drive_token_file)
            if not token.is_absolute():
                token = self._root / token
            self._backup = GoogleDriveArchive(
                self.paths.events_dir, self.paths.data_dir, token,
                config.storage.google_drive_buffer_gb,
                upload_enabled=config.storage.google_drive_upload_enabled,
                upload_existing=config.storage.google_drive_upload_existing)
        elif config.storage.backup_dir:
            self._backup = EventBackup(
                self.paths.events_dir, Path(config.storage.backup_dir),
                self._store, config.storage.min_free_gb, restart_dropbox=True,
                keep_local_h=config.storage.keep_local_h)
        self._hub = EventHub()
        drive_archive = self._backup if isinstance(self._backup, GoogleDriveArchive) else None
        def archive_has_space() -> bool:
            if drive_archive is not None and drive_archive.buffer_full:
                return False
            try:
                free = shutil.disk_usage(self.paths.data_dir).free
            except OSError as exc:
                log.warning("Cannot verify recording space (%s)", type(exc).__name__)
                return False
            return free > int(config.storage.min_free_gb * 1024**3)

        self._recorder = Recorder(
            config.events, config.storage, self.paths, self._store,
            can_record=archive_has_space)
        self._dispatcher = AlertDispatcher(config.alerts, self.paths.data_dir, store=self._store,
                                           dashboard_port=config.dashboard.port)
        self._detector = self._build_detector()
        self._human_parts = self._build_human_parts()
        self._enricher = self._build_enricher(config)
        from ..pipeline.threat import Baseline, ThreatAssessor
        from ..pipeline.visits import VisitTracker
        from .security import SecurityState

        self._visits = VisitTracker(config.events.visit_gap_s, config.events.visit_max_s)
        self._security = SecurityState(self.paths.data_dir / "security.json", config.security)
        strong = config.events.person_strong_confidence if config.events.person_proof else 0.0
        self._threats = ThreatAssessor(self._security, Baseline(self._store), self._store,
                                       strong=strong)
        from ..ai.briefing import BriefingScheduler

        self._briefing = BriefingScheduler(
            self._store, self._security, self._send_report, self.paths.data_dir / "briefing.json",
            health=lambda: HEALTH.snapshot()["components"])
        self._pipelines: dict[str, CameraPipeline] = {}
        self._retention = RetentionManager(
            config.storage,
            self.paths,
            self._store,
            on_low=self._on_storage_low,
            on_ok=self._on_storage_ok,
            before_cleanup=self._archive_pass if self._backup else None,
            can_remove=self._backup.can_remove if self._backup else None,
        )
        self._api_state = ApiState(
            config=config,
            paths=self.paths,
            store=self._store,
            hub=self._hub,
            detector_device=self._detector.device if self._detector else "disabled",
            detector_provider=self._detector.provider if self._detector else "none",
            detector=self._detector,
            security=self._security,
            # Hand the API the very notifier that does the sending, so a phone subscribing
            # through the dashboard is registered with the object that will alert it.
            webpush=getattr(self._dispatcher, "webpush", None),
        )
        if isinstance(self._backup, GoogleDriveArchive):
            self._api_state.drive_archive = self._backup
        self._server: uvicorn.Server | None = None
        self._server_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._watchdog_thread: threading.Thread | None = None
        self._restart_times: dict[str, deque[float]] = {}
        # Guards the camera set (`_pipelines`, `_api_state.pipelines`, `_cfg.cameras`,
        # `_restart_times`) against the watchdog and the dashboard mutating it at the same time.
        # Reentrant because add/update call `_start_pipeline` while already holding it.
        self._lock = threading.RLock()
        self._api_restart_lock = threading.Lock()
        self._shutdown_lock = threading.Lock()
        self._closed = False

    def _build_enricher(self, config: AppConfig) -> Enricher | None:
        """The closer look at an event: a full-resolution still, and plates read from it."""
        if not config.ai.closer_look:
            return None
        from ..camera.hd.still import capture_still

        plates = PlateReader() if config.ai.read_plates else None
        return Enricher(self.paths, self._store, config.storage, plates, still=capture_still,
                        detector=self._detector)

    def _load_model(self, path_text: str, *, role: str = "detector") -> YoloOnnxDetector:
        model_path = Path(path_text)
        if not model_path.is_absolute():
            model_path = self._root / model_path
        return YoloOnnxDetector(
            model_path,
            validate=lambda: self._check_registry(path_text, role=role),
            providers=self._cfg.ai.providers,
            conf=self._cfg.ai.conf_threshold,
            person_conf=self._cfg.ai.person_conf_threshold,
            iou=self._cfg.ai.iou_threshold,
            input_size=self._cfg.ai.input_size,
        )

    def _check_registry(self, path_text: str, *, role: str = "detector") -> None:
        """A model file that fails the registry is not loaded (the fallback may be)."""
        from ..ai.registry import ModelRegistry, RegistryError, Stage

        required = self._cfg.ai.registry_required
        try:
            registry = ModelRegistry(self._root)
        except (RegistryError, ValueError, OSError, TypeError) as exc:
            raise ModelLoadError(f"model registry unreadable: {type(exc).__name__}") from exc
        if not registry.exists and not required:
            return
        verdict = registry.verify(Path(path_text).as_posix(), required=True)
        if not verdict.ok:
            raise ModelLoadError("; ".join(verdict.reasons))
        if verdict.entry is None or verdict.entry.role != role:
            raise ModelLoadError(f"{path_text}: expected registered role {role}")
        elif verdict.entry.stage is not Stage.ACTIVE or not verdict.entry.approved_by.strip():
            raise ModelLoadError(f"{path_text}: monitoring requires human-approved ACTIVE model")
        else:
            log.info("model %s verified (%s, stage %s)", verdict.entry.id,
                     verdict.entry.sha256[:12], verdict.entry.stage.value)

    def _record_model(self, path_text: str) -> None:
        """Every event's envelope names the model file that judged it, by its hash."""
        store = getattr(self, "_store", None)  # absent in tests that build only the detector
        if store is None:
            return
        path = Path(path_text)
        if not path.is_absolute():
            path = self._root / path
        try:
            store.delivery.context["model_version"] = file_version(path)
        except OSError as exc:
            log.warning("model version unknown (%s)", type(exc).__name__)

    def _build_detector(self) -> InferenceService | None:
        """The shared detector: the configured model, else the fallback, batched when possible."""
        ai = self._cfg.ai
        if not ai.enabled:
            log.info("AI disabled by config")
            return None
        single: YoloOnnxDetector | None = None
        for path in dict.fromkeys(p for p in (ai.model_path, ai.fallback_model_path) if p):
            try:
                single = self._load_model(path)
                self._record_model(path)
                break
            except ModelLoadError as exc:
                log.error("model %s could not be loaded: %s", path, exc)
        if single is None:
            log.error("no model loaded; running WITHOUT object detection (motion + health only)")
            HEALTH.set("ai:detector", Status.DOWN, "no model could be loaded")
            return None
        batched: YoloOnnxDetector | None = None
        if ai.batch_model_path and path == ai.model_path:
            try:
                batched = self._load_model(ai.batch_model_path, role="detector-batch")
            except ModelLoadError as exc:
                log.warning("batch model not used (%s); frames run one at a time", exc)
        HEALTH.set("ai:detector", Status.OK, single.device)
        return InferenceService(single, batched)

    def _build_human_parts(self) -> HumanPartsWorker | None:
        if not self._cfg.ai.enabled or not self._cfg.ai.human_parts_enabled:
            return None
        try:
            detector = HumanPartsDetector(self._root / "models")
        except Exception as exc:
            HEALTH.set("ai:human_parts", Status.DEGRADED, str(exc))
            log.error("face/palm detection unavailable: %s", exc)
            return None
        HEALTH.set("ai:human_parts", Status.OK, "local YuNet + palm models (CPU)")
        return HumanPartsWorker(detector)

    # -- lifecycle ----------------------------------------------------------------------
    def start(self) -> None:
        log.info(
            "GORGONA starting: root=%s cameras=%d detector=%s",
            self._root,
            len(self._cfg.cameras),
            self._api_state.detector_device,
        )
        if self._stop.is_set():
            return
        # SingleInstance is held and no API, camera or cloud producer has started yet.
        # Each active row therefore belongs to a prior run, even after a fast restart.
        interrupted = self._store.close_interrupted(None)
        if interrupted:
            log.info("closed %d event(s) a restart had interrupted", interrupted)
        # Bind before opening cameras: a development copy must not silently duplicate all
        # NVR sessions when the installed dashboard already owns this port.
        self._start_api()
        deadline = monotonic() + 10
        while self._server and not self._server.started and monotonic() < deadline:
            if self._server_thread and not self._server_thread.is_alive():
                break
            if self._stop.wait(0.05):
                return
        if not self._server or not self._server.started:
            if self._server:
                self._server.should_exit = True
            self.stop()
            raise GorgonaError("Dashboard could not start; cameras were not opened")
        self._dispatcher.start()
        self._begin_boot()
        if self._cfg.remote.enabled:
            from .remote import RemoteAccess

            self._api_state.remote = RemoteAccess(
                self._cfg.remote, self.paths.data_dir, cast(ASGIApp, self._server.config.app),
                is_owner=self._remote_owner,
            )
            self._api_state.remote.start()
        if self._cfg.tunnel.enabled:
            from .tunnel import TunnelAccess, TunnelConnector

            tunnel = self._cfg.tunnel
            # cloudflared as a child of the monitor, when it is not a Windows service of its own.
            connector = (TunnelConnector(self._root / tunnel.cloudflared_path,
                                         self._root / tunnel.connector_config,
                                         self.paths.logs_dir / "cloudflared.log")
                         if tunnel.run_connector else None)
            relay = None
            if tunnel.relay_url:
                from ..cloud.sync import read_token
                from .relay import RelayClient

                token_file = self._cfg.cloud.token_file
                # The way in over port 443 when cloudflared cannot connect, signed with the
                # cloud node credential; its requests go to the same listener as the tunnel's.
                relay = RelayClient(tunnel.relay_url,
                                    lambda: read_token(self._root, token_file),
                                    tunnel.listen_port, tunnel.public_origin)
            # Its own loopback port for cloudflared: metadata and controls, never video.
            self._api_state.tunnel = TunnelAccess(
                tunnel, cast(ASGIApp, self._server.config.app),
                is_owner=self._remote_owner, connector=connector, relay=relay,
            )
            self._api_state.tunnel.start()
        if self._cfg.cloud.enabled:
            from ..cloud.sync import CloudSync

            self._api_state.cloud = CloudSync(self._store, self._cfg.cloud, self._root)
            self._api_state.cloud.start()
        if self._backup:
            self._backup.start()
        if self._enricher:
            self._enricher.start()
        self._retention.start()
        self._briefing.start()
        # Stagger the openings. Five cameras logging into one small NVR in the same instant is
        # what produced ~30 minutes of connect/drop churn after every restart: the device
        # refuses some of the burst, those retry, and the retries collide again. A fraction of
        # a second apart is enough to break that up and costs nothing at startup.
        for index, cam in enumerate(c for c in self._cfg.cameras if c.enabled):
            if self._stop.is_set() or (index and self._stop.wait(timeout=CAMERA_START_STAGGER_S)):
                return
            self._start_pipeline(cam.id)
        if self._cfg.netsense.enabled:
            from .netsense import NetworkSensor

            # Why a camera froze (the PC's Wi-Fi, the recorder, the camera's own link) and
            # whether the PC runs on battery - measured, and said in plain words.
            self._api_state.netsense = NetworkSensor(
                self._cfg.netsense, [c.host for c in self._cfg.cameras if c.enabled and c.host],
                self._net_cameras, self.paths.data_dir, notify=self._system_notice)
            self._api_state.netsense.start()
        self._watchdog_thread = threading.Thread(
            target=self._watchdog, name="watchdog", daemon=True
        )
        self._watchdog_thread.start()
        HEALTH.set("system", Status.OK, "running")

    def _net_cameras(self) -> dict[str, CameraReading]:
        from .netsense import CameraReading

        out: dict[str, CameraReading] = {}
        for camera_id, pipe in list(self._pipelines.items()):
            status = pipe.status
            live = pipe.live
            out[camera_id] = CameraReading(
                state=status.state,
                delivery=live.delivery() if live is not None and not live.closed else None,
                capture_fps=status.capture_fps, detail=status.detail or "")
        return out

    def _system_notice(self, title: str, text: str, severity: str) -> None:
        """A notice about the PC itself: in the event list and out on every channel."""
        event = Event(camera_id="system", camera_name="GORGONA", type=EventType.SYSTEM_NOTICE,
                      severity=Severity(severity), started_wall_ms=wall_ms(), status="closed",
                      metadata={"title": title, "text": text, "summary": title})
        try:
            self._store.insert(event, created_wall_ms=event.started_wall_ms)
        except Exception as exc:  # the notice still goes out, from memory (dispatcher)
            log.error("notice not stored (%s): %s", type(exc).__name__, title)
        self._send_report(event)

    # -- chronology (storage/node.py, obs/timeguard.py) --------------------------------------
    def _begin_boot(self) -> None:
        """This start in the security journal, with an unclean end before it or a clock set back."""
        if self._store.integrity != "ok":
            HEALTH.set("storage:events", Status.DOWN,
                       "database integrity check failed: " + self._store.integrity[:120])
        try:
            findings = self._store.node.begin(wall_ms())
        except Exception as exc:
            log.error("start not recorded in the security journal (%s)", type(exc).__name__)
            return
        if "unclean_shutdown" in findings:
            log.warning("the previous run ended without a clean stop (crash, kill or power loss)")
        if "sequence_reset" in findings:
            log.warning("event sequence was behind the stored events: %s",
                        findings["sequence_reset"])
        if "clock_rollback_ms" in findings:
            seconds = findings["clock_rollback_ms"] / 1000
            self._clock_alarm(f"The computer clock reads {seconds:.0f} s earlier "
                              "than when GORGONA last ran: it was set back.")

    def _clock_finding(self, finding: ClockFinding) -> None:
        delta_ms = int(finding.delta_s * 1000)
        with contextlib.suppress(Exception):
            self._store.node.record_clock(finding.kind, delta_ms)
        way = "back" if finding.kind == "rollback" else "forward"
        self._clock_alarm(f"The computer clock was set {way} by {abs(finding.delta_s):.0f} s. "
                          "Order events around this moment by their sequence numbers.")

    def _clock_alarm(self, text: str) -> None:
        log.warning("clock: %s", text)
        HEALTH.set("clock", Status.DEGRADED, text[:160])
        with contextlib.suppress(Exception):
            self._system_notice("Computer clock changed", text, "warning")

    def _rules_version(self) -> str:
        # Called when the decision is made, not at the next housekeeping interval.
        with self._lock:
            return rules_version(self._cfg)

    def _start_pipeline(self, camera_id: str) -> None:
        if self._stop.is_set():
            return
        cam = self._cfg.camera(camera_id)
        pipe = CameraPipeline(
            self._cfg,
            cam,
            self._detector,
            self._recorder,
            alert_sink=self._on_alert,
            event_publish=self._hub.publish,
            store=self._store,
            enricher=self._enricher,
            visits=self._visits,
            threats=self._threats,
            human_parts=self._human_parts,
            places_dir=self.paths.data_dir / "places",
            rules_version=self._rules_version,
        )
        with self._lock:
            if self._stop.is_set() or not any(c is cam for c in self._cfg.cameras):
                return
            pipe.start()
            self._pipelines[camera_id] = pipe
            self._api_state.pipelines[camera_id] = pipe

    # -- live camera management ----------------------------------------------------------
    # The dashboard changes the camera set while monitoring runs; a restart would blind every
    # other camera for as long as it takes to reconnect.
    def _refresh_network_hosts(self) -> None:
        if self._api_state.netsense:
            self._api_state.netsense.update_hosts(
                [c.host for c in self._cfg.cameras if c.enabled and c.host])

    def add_camera(self, cam: CameraConfig) -> None:
        with self._lock:
            if any(c.id == cam.id for c in self._cfg.cameras):
                raise KeyError(f"camera already configured: {cam.id}")
            self._cfg.cameras.append(cam)
            self._refresh_network_hosts()
            enabled = cam.enabled
        # `pipe.start()` only spawns threads; the connect happens inside the capture loop, so
        # this returns promptly even when the device is unreachable.
        if enabled:
            self._start_pipeline(cam.id)
        log.info("camera added: %s (%s)", cam.id, "started" if enabled else "disabled")

    def remove_camera(self, camera_id: str) -> None:
        with self._lock:
            pipe = self._pipelines.pop(camera_id, None)
            self._api_state.pipelines.pop(camera_id, None)
            self._restart_times.pop(camera_id, None)
            self._cfg.cameras[:] = [c for c in self._cfg.cameras if c.id != camera_id]
            self._refresh_network_hosts()
        # Deliberately outside the lock: stop() joins two workers at up to 6s each, and holding
        # the lock across that would stall the watchdog and every dashboard request.
        if pipe is not None:
            with contextlib.suppress(Exception):
                pipe.stop()
        HEALTH.remove(f"camera:{camera_id}")
        log.info("camera removed: %s", camera_id)

    def update_camera(self, cam: CameraConfig) -> None:
        """Replace one camera's settings, restarting only that pipeline."""
        self.remove_camera(cam.id)
        self.add_camera(cam)

    def _start_api(self) -> None:
        from ..config.writer import ensure_dashboard_token
        from .control import CameraController

        # Wired here rather than in __init__ so the controller always sees a fully built
        # supervisor, and so the API can never reach configuration by any other route.
        control = self._api_state.control or CameraController(self)
        self._api_state.control = control
        # The write endpoints are only a boundary if a token exists, and the shipped
        # .env.example leaves it blank. Mint one on first start so a fresh install is closed
        # by default rather than open by default.
        ensure_dashboard_token(control.env_path)
        app = create_app(self._api_state)
        cfg = uvicorn.Config(
            app,
            host="0.0.0.0" if self._cfg.dashboard.lan_enabled else "127.0.0.1",
            port=self._cfg.dashboard.port,
            log_level="warning",
            access_log=False,
            timeout_graceful_shutdown=2,
        )
        self._server = uvicorn.Server(cfg)
        self._server_thread = threading.Thread(target=self._server.run, name="api", daemon=True)
        self._server_thread.start()
        log.info("dashboard at http://%s:%d", self._cfg.dashboard.host, self._cfg.dashboard.port)

    def restart_api(self) -> None:
        """Rebind only HTTP after its settings response has reached the browser."""

        def restart() -> None:
            with self._api_restart_lock:
                if self._stop.wait(1):
                    return
                if self._server:
                    self._server.should_exit = True
                if self._server_thread:
                    self._server_thread.join(timeout=8)
                    if self._server_thread.is_alive():
                        HEALTH.set("dashboard", Status.DOWN, "HTTP restart did not complete")
                        return
                if not self._stop.is_set():
                    self._start_api()

        threading.Thread(target=restart, name="http-rebind", daemon=True).start()

    def _remote_owner(self, scope: Scope) -> bool:
        """Is this internet request from the owner's own phone? Read from its session cookie."""
        from starlette.requests import Request

        auth = self._api_state.auth
        return bool(auth is not None and auth.is_owner(Request(scope)))

    def restart_alerts(self) -> None:
        """Apply changed alert settings now; alerts in flight go to whichever dispatcher is set."""
        from ..alerting.dispatcher import rebuild_dispatcher

        new = rebuild_dispatcher(self._dispatcher, self._cfg.alerts, self.paths.data_dir)
        self._dispatcher = new
        # Phones subscribe through the API; the new dispatcher must be the one that sees them.
        self._api_state.webpush = getattr(new, "webpush", None)

    def _send_report(self, event: Event) -> None:
        """The morning report: to the event feed like any event, and out on every channel."""
        self._dispatcher.send_report(event)
        with contextlib.suppress(Exception):
            self._hub.publish(event.to_dict())

    def _on_alert(self, event: Event, snapshot: bytes | None) -> None:
        self._dispatcher.dispatch(event, snapshot)

    # These run on the retention thread while the dashboard may be adding or removing cameras,
    # so snapshot the values rather than iterating the live dict.
    def _on_storage_low(self, free_gb: float) -> None:
        for pipe in list(self._pipelines.values()):
            if pipe._engine is not None:  # engine created lazily after first frame
                pipe._engine.storage_low(free_gb)

    def _on_storage_ok(self) -> None:
        for pipe in list(self._pipelines.values()):
            if pipe._engine is not None:
                pipe._engine.storage_ok()

    def _report_stall(self, age: float) -> None:
        """Write each interesting thread's stack to the log, worst offender first."""
        stuck = [(cid, monotonic() - p.analysis_heartbeat)
                 for cid, p in list(self._pipelines.items())]
        stuck.sort(key=lambda item: item[1], reverse=True)
        log.error("analysis has not run for %.0fs (%s); dumping threads", age,
                  ", ".join(f"{cid} {idle:.0f}s" for cid, idle in stuck[:3]))
        names = {t.ident: t.name for t in threading.enumerate()}
        for ident, frame in sys._current_frames().items():
            name = names.get(ident, str(ident))
            if name.startswith(("ana-", "cap-", "event-enrich", "watchdog", "MainThread")):
                where = "".join(traceback.format_stack(frame, limit=8))
                log.error("thread %s:\n%s", name, where)

    def _archive_pass(self) -> bool:
        """Copy what is new to the archive; report whether the archive itself is healthy."""
        assert self._backup is not None
        self._backup.run_once()
        return self._backup.last_pass_ok

    # -- watchdog -----------------------------------------------------------------------
    def _watchdog(self) -> None:
        last_wall, last_tick = time.time(), monotonic()
        reported = 0.0
        clock = ClockGuard()
        clock.check()  # the first reading is the baseline
        seen_at = monotonic()
        while not self._stop.wait(timeout=5.0):
            from .guardian import write_heartbeat

            finding = clock.check()
            if finding is not None:
                self._clock_finding(finding)
            if monotonic() - seen_at >= NODE_SEEN_EVERY_S:
                seen_at = monotonic()
                with contextlib.suppress(Exception):
                    self._store.node.seen(wall_ms())
                    # Settings edited on the dashboard change the rules; the envelope follows.
                    self._store.delivery.context["rules_version"] = rules_version(self._cfg)

            # A laptop that slept shows a wall clock far ahead of the monotonic one. Say so:
            # every camera looks stalled on waking, and the recovery that follows is expected.
            wall, tick = time.time(), monotonic()
            slept = (wall - last_wall) - (tick - last_tick)
            if slept > 60:
                log.warning("the computer was asleep for about %.0f minutes; reconnecting",
                            slept / 60)
            last_wall, last_tick = wall, tick

            age = max((monotonic() - p.analysis_heartbeat
                       for p in list(self._pipelines.values())), default=0.0)
            # The recovery that follows a stall leaves no trace of its cause: the process is
            # killed from outside. Name the thread that stopped moving while it still can.
            if age > STALL_REPORT_S and monotonic() - reported > STALL_REPORT_EVERY_S:
                reported = monotonic()
                self._report_stall(age)
            if (self._server_thread and not self._server_thread.is_alive()
                    and not self._api_restart_lock.locked()):
                age = max(age, self._cfg.watchdog.heartbeat_timeout_s + 1.0)
            try:
                write_heartbeat(self.paths.data_dir, age)
            except OSError as exc:
                log.error("cannot write recovery heartbeat: %s", exc)
            HEALTH.heartbeat("system")
            METRICS.gauge("uptime_s", monotonic() - self._api_state.started_monotonic)
            for cid, pipe in list(self._pipelines.items()):
                cap = pipe._cap_thread
                ana = pipe._ana_thread
                dead = (cap is not None and not cap.is_alive()) or (
                    ana is not None and not ana.is_alive()
                )
                if not dead or self._stop.is_set():
                    continue
                with self._lock:
                    # The camera may have been deleted or replaced between the snapshot above
                    # and now; restarting it here would resurrect a pipeline the operator just
                    # removed.
                    if self._pipelines.get(cid) is not pipe:
                        continue
                    may_restart = self._may_restart(cid)
                if may_restart:
                    log.error("watchdog: pipeline %s has a dead worker; restarting", cid)
                    with contextlib.suppress(Exception):
                        pipe.stop()
                    with self._lock:
                        if self._pipelines.get(cid) is pipe:
                            self._start_pipeline(cid)
                else:
                    HEALTH.set(f"camera:{cid}", Status.DOWN, "restart storm — paused")

    def _may_restart(self, cid: str) -> bool:
        window = self._cfg.watchdog.restart_window_s
        now = monotonic()
        times = self._restart_times.setdefault(cid, deque())
        while times and now - times[0] > window:
            times.popleft()
        if len(times) >= self._cfg.watchdog.restart_max:
            return False
        times.append(now)
        return True

    # -- shutdown -----------------------------------------------------------------------
    def request_stop(self) -> None:
        """Signal handlers request shutdown; only the owner thread tears down workers."""
        self._stop.set()

    def stop(self) -> None:
        self.request_stop()
        with self._shutdown_lock:
            if self._closed:
                return
            self._shutdown()
            self._closed = True

    def _shutdown(self) -> None:
        log.info("GORGONA stopping…")
        if self._watchdog_thread and self._watchdog_thread is not threading.current_thread():
            self._watchdog_thread.join()
        # A rebind may have already passed its stop check. Join the current
        # server only after the rebind has either finished or been cancelled.
        with self._api_restart_lock:
            if self._server is not None:
                self._server.should_exit = True
            if self._server_thread is not None:
                self._server_thread.join(timeout=5)
        with self._lock:
            pipelines = list(self._pipelines.values())
        for pipe in pipelines:
            with contextlib.suppress(Exception):
                pipe.stop()
        self._recorder.flush_all()
        self._retention.stop()
        self._briefing.stop()
        if self._backup:
            self._backup.stop()
        if self._enricher:
            self._enricher.stop()
        if self._human_parts:
            self._human_parts.stop()
        if self._detector is not None:
            self._detector.stop()
        self._dispatcher.stop()
        if self._api_state.remote:
            self._api_state.remote.stop()
        if self._api_state.netsense:
            self._api_state.netsense.stop()
        if self._api_state.tunnel:
            self._api_state.tunnel.stop()
        if self._api_state.cloud:
            self._api_state.cloud.stop()  # before the store closes: it reads the outbox
        with contextlib.suppress(Exception):
            self._store.node.end(wall_ms())  # a clean stop, for the next start to see
        self._store.close()
        HEALTH.set("system", Status.DOWN, "stopped")
        log.info("GORGONA stopped")

    def wait(self) -> None:
        from .lifecycle import requested

        try:
            while not self._stop.is_set():
                if requested(self._root, self.paths.data_dir):
                    return
                self._stop.wait(timeout=1.0)
        except KeyboardInterrupt:
            pass
