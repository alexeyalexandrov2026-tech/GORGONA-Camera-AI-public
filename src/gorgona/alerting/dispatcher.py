"""Alert dispatcher: routing, gating, and resilient delivery.

The pipeline calls :meth:`dispatch` (cheap, non-blocking) which applies gating (global enable,
event-type allow-list, min confidence, quiet hours, per-type cooldown, one alert per kind of thing
in a visit) and enqueues the payload. A worker thread delivers to each enabled provider whose
``min_severity`` is met, with bounded retry. A provider failure is isolated and logged — monitoring
never blocks or stops on a bad notifier.

With an EventStore the queue is durable (storage/delivery.py). When that queue itself cannot be
written - the disk is full, the database locked or damaged - the alert is not lost: it goes out
from memory through the older in-process path, the ``alert:durability`` health line turns DOWN,
and ``alerts_emergency_total`` counts it. Such an alert does not survive a restart, and may be
sent twice if the database comes back with its intent still pending (at least once, never none).
"""

from __future__ import annotations

import json
import queue
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from ..config.schema import AlertsConfig, ChannelToggle
from ..core.backoff import ExponentialBackoff
from ..core.clock import monotonic, wall_ms
from ..core.types import Event, EventType, Severity
from ..obs.health import HEALTH, Status
from ..obs.logging import get_logger
from ..obs.metrics import METRICS
from ..pipeline.visits import visit_kind
from ..storage.db import EventStore
from .base import AlertPayload, Notifier, PermanentDeliveryError
from .codec import decode_event, decode_payload
from .email_webhook import EmailNotifier, WebhookNotifier
from .sound import SoundNotifier
from .telegram import TelegramNotifier
from .windows import WindowsNotifier

log = get_logger("ALERT", "gorgona.alert.dispatch")

_LEVELS = ("none", "low", "medium", "high", "critical")  # pipeline/threat.py


def _rank(level: object) -> int:
    return _LEVELS.index(level) if level in _LEVELS else 0

_TYPE_HUMAN = {
    "person_detected": "Person detected",
    "vehicle_detected": "Vehicle detected",
    "animal_detected": "Animal detected",
    "loitering": "Lingering",
    "running": "Running",
    "vehicle_stopped": "Vehicle stopped",
    "person_down": "Person down",
    "crouching": "Crouching by a car",
    "object_appeared": "New object",
    "object_removed": "Object removed",
    "scene_changed": "Scene changed",
    "camera_moved": "Camera moved",
    "camera_obstructed": "Camera obstructed",
    "stream_frozen": "Frozen video",
    "black_frame": "Black frame",
    "camera_offline": "Camera OFFLINE",
    "camera_online": "Camera restored",
    "storage_low": "Storage low",
    "decoder_failure": "Decoder failure",
    "system_recovered": "Recovered",
    "system_notice": "GORGONA",
}


@dataclass(slots=True)
class _Routed:
    notifier: Notifier
    toggle: ChannelToggle


class AlertDispatcher:
    def __init__(self, cfg: AlertsConfig, data_dir: str | Path | None = None,
                 *, store: EventStore | None = None, dashboard_port: int = 8765) -> None:
        self._dashboard_port = dashboard_port
        self._cfg = cfg
        self._store = store
        self._delivery_workers: list[threading.Thread] = []
        self._routes: list[_Routed] = [
            _Routed(WindowsNotifier(cfg.windows.enabled, dashboard_port=dashboard_port),
                    cfg.windows),
            _Routed(TelegramNotifier(cfg.telegram.enabled), cfg.telegram),
            _Routed(EmailNotifier(cfg.email.enabled), cfg.email),
            _Routed(WebhookNotifier(cfg.webhook.enabled), cfg.webhook),
            _Routed(SoundNotifier(cfg.sound.enabled), cfg.sound),
        ]
        self._degraded = False  # the durable queue failed and alerts went out from memory

        # Web Push carries its own gate: it only sends where a phone has actually subscribed,
        # so an always-on toggle here means "deliver to whoever paired", not "notify everyone".
        from .webpush import WebPushNotifier

        push_toggle = ChannelToggle(enabled=True)
        self.webpush: WebPushNotifier | None = None
        if data_dir:
            self.webpush = WebPushNotifier(data_dir)
            self._routes.append(_Routed(self.webpush, push_toggle))
        else:
            self.webpush = None
        self._q: queue.Queue[AlertPayload] = queue.Queue(maxsize=200)

        self._cooldowns: dict[str, float] = {}
        # (visit, kind) already alerted: when, and at what threat level. Somebody crossing three
        # cameras is one alert; the same somebody reaching the pool at night is another.
        self._visit_alerts: dict[tuple[str, str], tuple[float, int]] = {}
        # Cameras dispatch from their own threads; two seeing one person at once both ask.
        self._gate = threading.Lock()
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None
        for r in self._routes:
            if r.toggle.enabled:
                name = f"alert:{r.notifier.name}"
                HEALTH.register(name, stale_after=float("inf"))
                # Start enabled channels at OK rather than the registry's default UNKNOWN.
                # A channel only proves itself when it actually sends something, which may be
                # hours away on a quiet night; until then UNKNOWN outranks OK in the aggregate
                # and the dashboard would report overall health as "unknown" while every
                # camera is streaming perfectly. A real send failure still flips it to
                # DEGRADED, which is the signal that matters.
                HEALTH.set(name, Status.OK, "configured")

    def start(self) -> None:
        if self._store is not None:
            for route in self._routes:
                worker = threading.Thread(target=self._route_loop, args=(route,),
                                          name=f"delivery-{route.notifier.name}", daemon=True)
                self._delivery_workers.append(worker)
                worker.start()
        self._worker = threading.Thread(target=self._run, name="alert-dispatch", daemon=True)
        self._worker.start()
        # PowerShell takes a second or two; start-up does not wait for it.
        threading.Thread(target=self._probe_channels, name="alert-probe", daemon=True).start()

    def _probe_channels(self) -> None:
        """Ask the channels that can tell whether they would work, before any alert is due."""
        for r in self._routes:
            probe = getattr(r.notifier, "probe", None)
            if not r.toggle.enabled or probe is None:
                continue
            try:
                problem = probe()
            except Exception as exc:  # asking must never cost a channel
                log.debug("probe of %s failed: %s", r.notifier.name, exc)
                continue
            if problem:
                HEALTH.set(f"alert:{r.notifier.name}", Status.DEGRADED, problem)
        if self.webpush is not None:
            self.webpush.report_health()

    def channel_names(self) -> set[str]:
        """Health names of the channels switched on - the ones this dispatcher reports on."""
        return {f"alert:{r.notifier.name}" for r in self._routes if r.toggle.enabled}

    def stop(self) -> None:
        self._stop.set()
        if self._worker is not None:
            self._worker.join(timeout=5)
        for worker in self._delivery_workers:
            worker.join(timeout=1)

    def send_report(self, event: Event) -> None:
        """The morning report (ai/briefing.py): past every gate, to every channel that is on.

        It is asked for, once a day - no cooldown, quiet hours or threat level applies.
        """
        if not self._cfg.enabled:
            return
        meta = event.metadata
        payload = AlertPayload(event=event, snapshot_jpeg=None, title=str(meta.get("title", "")),
                               body=str(meta.get("text", "")))
        if self._store is not None:
            try:
                self._persist(payload, report=True)
                return
            except Exception as exc:
                self._queue_failed(exc)
        try:
            self._q.put_nowait(payload)
        except queue.Full:
            METRICS.inc("alerts_dropped_total")
            log.warning("alert queue full; morning report dropped")

    # -- gating + enqueue ---------------------------------------------------------------
    def dispatch(self, event: Event, snapshot: bytes | None) -> None:
        reason = self._exclusion(event)
        if self._store is not None:
            try:
                self._persist(self._build_payload(event, snapshot), reason=reason)
                return
            except Exception as exc:
                self._queue_failed(exc)  # then from memory, below
        if reason:
            return
        with self._gate:
            self._enqueue(event, snapshot)

    def _queue_failed(self, exc: Exception) -> None:
        """The durable queue refused an alert: say so loudly; the caller sends from memory."""
        METRICS.inc("alerts_emergency_total")
        HEALTH.set("alert:durability", Status.DOWN,
                   f"alert queue unavailable ({type(exc).__name__}); sending from memory")
        log.error("durable alert queue unavailable (%s); sending from memory",
                  type(exc).__name__)
        self._degraded = True

    def _queue_works(self) -> None:
        if self._degraded:
            self._degraded = False
            HEALTH.set("alert:durability", Status.OK, "alert queue writable again")
            log.info("durable alert queue writable again")

    def _exclusion(self, event: Event) -> str:
        if not self._cfg.enabled:
            return 'disabled'
        if event.type.value not in self._cfg.enabled_event_types:
            return 'event_type'
        if (
            event.confidence
            and event.confidence < self._cfg.min_confidence
            and event.type.value in ("person_detected", "vehicle_detected", "animal_detected")
        ):
            return 'confidence'
        threat = event.metadata.get("threat")
        # Weighed by pipeline/threat.py: below the owner's level it is recorded, not sent; in
        # mode "off" nothing is sent at all.
        if isinstance(threat, dict) and (
            threat.get("muted") or _rank(threat.get("level")) < _rank(self._cfg.min_threat)
        ):
            return 'threat'
        if self._in_quiet_hours() and event.severity.rank < Severity.CRITICAL.rank:
            return 'quiet_hours'
        return ''

    def _persist(self, payload: AlertPayload, *, reason: str = '', report: bool = False) -> None:
        assert self._store is not None
        event = payload.event
        targets: list[tuple[str, str]] = []
        for route in self._routes:
            if not route.toggle.enabled:
                continue
            if not route.notifier.enabled():
                # Switched on but not set up (no SMTP server, no bot token): a delivery there
                # could only be retried until it expired. 26 September: three for email.
                continue
            if report and not getattr(route.notifier, 'reports', True):
                continue  # no alarm sounds for the morning report
            if not report and event.severity.rank < Severity(route.toggle.min_severity).rank:
                continue
            if route.notifier.name == 'webpush' and self.webpush is not None:
                targets.extend(('webpush', target) for target in self.webpush.delivery_targets())
            else:
                targets.append((route.notifier.name, 'configured'))
        threat = event.metadata.get('threat')
        level = _rank(threat.get('level')) if isinstance(threat, dict) else 0
        visit = self._visit_key(event)
        # Some system producers dispatch directly. Camera events already have an intent;
        # insert only when absent, preserving concurrent recorder/assessment updates.
        if self._store.get(event.event_id) is None:
            self._store.insert(event, created_wall_ms=wall_ms())
        self._store.delivery.decide(
            event.event_id, {'schema_version': 1, 'event': event.to_dict(),
                            'title': payload.title, 'body': payload.body},
            payload.snapshot_jpeg, targets, reason=reason,
            cooldown_key='' if report else f'cooldown:{event.camera_id}:{event.type.value}',
            cooldown_ms=0 if report else int(self._cfg.cooldown_s * 1000),
            visit_key=f'visit:{visit[0]}:{visit[1]}' if visit and not report else '', level=level,
            ttl_ms=int(self._cfg.delivery_ttl_h * 3_600_000))
        self._queue_works()

    def _recover(self) -> None:
        assert self._store is not None
        # Give the live enrichment path its normal bounded wait. Recovery never reads a
        # persisted evidence filename; the core event suffices when no snapshot is retained.
        for intent in self._store.delivery.pending(wall_ms() - 60_000):
            try:
                value = json.loads(intent['payload'])
                current = self._store.get(intent['event_id'])
                if current and isinstance(value, dict):
                    value.update({k: current[k] for k in value if k in current})
                event = decode_event(value)
            except (ValueError, TypeError, KeyError):
                self._store.delivery.quarantine_intent(intent['event_id'])
                continue
            if event.type in (EventType.DAILY_REPORT, EventType.SYSTEM_NOTICE):
                self.send_report(event)
            else:
                self.dispatch(event, None)
            METRICS.inc('alerts_recovered_total')
        for name, value in self._store.delivery.stats().items():
            METRICS.gauge('alert_delivery_' + name, value)

    def _route_loop(self, route: _Routed) -> None:
        while not self._stop.is_set():
            try:
                if not self._deliver_pending(route):
                    self._stop.wait(0.5)
            except Exception as exc:
                # The SQLite record/lease remains recoverable, including failed ACK writes.
                self._degraded = True
                HEALTH.set('alert:durability', Status.DEGRADED, type(exc).__name__)
                self._stop.wait(1)

    def _deliver_pending(self, route: _Routed) -> bool:
        assert self._store is not None
        if not self._cfg.enabled:
            return False
        journal = self._store.delivery
        row = journal.claim(route.notifier.name)
        if row is None:
            return False
        outcome, error, category = 'provider_accepted', '', ''
        try:
            payload = decode_payload(row['payload'], row['snapshot'])
        except (ValueError, TypeError, KeyError):
            outcome, error = 'quarantined', 'invalid_payload'
        else:
            if not route.toggle.enabled:
                outcome, error = 'cancelled', 'channel_disabled'
            elif not route.notifier.enabled():
                outcome, error = 'queued', 'channel_unavailable'
            else:
                try:
                    if route.notifier.name == 'webpush' and self.webpush is not None:
                        if not self.webpush.send_to(payload, row['destination']):
                            outcome, error = 'cancelled', 'subscription_removed'
                    else:
                        route.notifier.send(payload)
                except PermanentDeliveryError:
                    outcome, error, category = 'failed', 'provider_refused', 'permanent'
                except Exception as exc:
                    outcome, error = 'queued', type(exc).__name__
        committed = journal.finish(row['delivery_id'], row['lease'], outcome, error=error,
                                   category=category)
        if committed:
            METRICS.inc(f'alerts_{outcome}_{route.notifier.name}_total')
            HEALTH.set(f'alert:{route.notifier.name}',
                       Status.OK if outcome == 'provider_accepted' else Status.DEGRADED,
                       error or outcome)
        return True

    def _enqueue(self, event: Event, snapshot: bytes | None) -> None:
        visit = self._visit_key(event)
        threat = event.metadata.get("threat")
        level = _rank(threat.get("level")) if isinstance(threat, dict) else 0
        earlier = self._visit_alerts.get(visit) if visit is not None else None
        if earlier is not None and level <= earlier[1]:
            return  # this visit already told the owner about this kind of thing, as seriously
        escalation = earlier is not None  # the visit got worse: that is news, cooldown or not
        key = f"{event.camera_id}:{event.type.value}"
        now = monotonic()
        if not escalation and now - self._cooldowns.get(key, -1e9) < self._cfg.cooldown_s:
            return
        self._cooldowns[key] = now
        payload = self._build_payload(event, snapshot)
        try:
            self._q.put_nowait(payload)
        except queue.Full:
            METRICS.inc("alerts_dropped_total")
            log.warning("alert queue full; dropped %s", event.type.value)
            return
        if visit is not None:
            # Only an alert actually sent speaks for its visit: one that quiet hours or a
            # threshold held back must not silence the next event of the same visit.
            self._visit_alerts = {k: v for k, v in self._visit_alerts.items()
                                  if now - v[0] < 3600}
            self._visit_alerts[visit] = (now, level)

    @staticmethod
    def _visit_key(event: Event) -> tuple[str, str] | None:
        kind = visit_kind(event)
        return (event.visit_id, kind) if event.visit_id and kind else None

    def _build_payload(self, event: Event, snapshot: bytes | None) -> AlertPayload:
        human = _TYPE_HUMAN.get(event.type.value, event.type.value)
        title = f"{event.severity.value.upper()} — {human}"
        ts = time.strftime("%H:%M:%S", time.localtime(event.started_wall_ms / 1000.0))
        lines = [f"Camera: {event.camera_name}", f"Time: {ts}"]
        summary = str(event.metadata.get("ai_summary")
                      or event.metadata.get("summary") or "")
        if summary:
            lines.insert(0, summary)  # first line: what was actually seen
        threat = event.metadata.get("threat")
        if isinstance(threat, dict) and threat.get("level"):
            # "HIGH threat — Person detected · Backyard (pool)", then why, in plain words.
            title = f"{str(threat['level']).upper()} threat — {human} · {event.camera_name}"
            reasons = " · ".join(str(r) for r in threat.get("reasons") or [])
            if reasons:
                lines.insert(0, reasons)
        trail = list(dict.fromkeys(str(c) for c in event.metadata.get("visit_trail") or []))
        if len(trail) > 1:
            lines.append("Route: " + " → ".join(trail))
        if event.zone:
            lines.append(f"Zone: {event.zone}")
        if event.confidence:
            lines.append(f"Confidence: {event.confidence * 100:.0f}%")
        if event.object_class:
            lines.append(f"Class: {event.object_class}")
        if event.track_id is not None:
            lines.append(f"Track: #{event.track_id}")
        return AlertPayload(event=event, snapshot_jpeg=snapshot, title=title, body="\n".join(lines))

    def _in_quiet_hours(self) -> bool:
        qh = self._cfg.quiet_hours
        if not qh.enabled:
            return False
        now = time.strftime("%H:%M", time.localtime())
        if qh.start <= qh.end:
            return qh.start <= now < qh.end
        return now >= qh.start or now < qh.end  # wraps midnight

    # -- delivery -----------------------------------------------------------------------
    def _run(self) -> None:
        while not self._stop.is_set():
            if not self._cfg.enabled:
                HEALTH.set("alert:durability", Status.DEGRADED, "alerts paused by owner")
                self._stop.wait(1)
                continue
            if self._store is not None:
                self._drain_memory()  # alerts the durable queue could not take, first
                try:
                    self._recover()
                    if self._degraded:
                        self._store.delivery.check_writable()
                        self._queue_works()
                    HEALTH.set("alert:durability", Status.OK, "alert queue available")
                except Exception as exc:
                    self._degraded = True
                    HEALTH.set('alert:durability', Status.DEGRADED, type(exc).__name__)
                self._stop.wait(1)
                continue
            try:
                payload = self._q.get(timeout=0.5)
            except queue.Empty:
                continue
            self._deliver(payload)

    def _drain_memory(self) -> None:
        while not self._stop.is_set():
            try:
                payload = self._q.get_nowait()
            except queue.Empty:
                return
            self._deliver(payload)

    def _deliver(self, payload: AlertPayload) -> None:
        if not self._cfg.enabled:
            return
        sev = payload.event.severity
        # The morning report and the PC's own notices (on battery, asleep): every channel,
        # whatever its level - except the alarm sound.
        report = payload.event.type in (EventType.DAILY_REPORT, EventType.SYSTEM_NOTICE)
        for route in self._routes:
            if not route.toggle.enabled or not route.notifier.enabled():
                continue
            if report and not getattr(route.notifier, 'reports', True):
                continue
            if not report and sev.rank < Severity(route.toggle.min_severity).rank:
                continue
            self._send_with_retry(route, payload)

    def _send_with_retry(self, route: _Routed, payload: AlertPayload) -> None:
        backoff = ExponentialBackoff(base=0.5, factor=2.0, maximum=5.0, jitter=0.3)
        name = route.notifier.name
        for attempt in range(3):
            if self._stop.is_set():
                return
            try:
                route.notifier.send(payload)
                METRICS.inc(f"alerts_sent_{name}_total")
                HEALTH.set(f"alert:{name}", Status.OK, "")
                return
            except Exception as exc:
                if attempt == 2:
                    METRICS.inc(f"alerts_failed_{name}_total")
                    HEALTH.set(f"alert:{name}", Status.DEGRADED, type(exc).__name__)
                    log.warning("alert provider '%s' failed after retries: %s",
                                name, type(exc).__name__)
                    return
                time.sleep(backoff.next_delay())


def rebuild_dispatcher(old: AlertDispatcher, cfg: AlertsConfig,
                       data_dir: str | Path | None) -> AlertDispatcher:
    """A new dispatcher for changed settings, started, and the old one stopped.

    Every notifier reads its switch and its credentials once, when it is made, so settings can
    only take effect in a new one. The health lines are reconciled rather than reset: a channel
    switched off stops reporting, and a fault already known - "Windows notifications disabled" -
    stays on show instead of reading "configured" again until the next alert fails.
    """
    before = {c["name"]: c for c in HEALTH.snapshot()["components"]
              if str(c["name"]).startswith("alert:")}
    new = AlertDispatcher(cfg, data_dir, store=old._store, dashboard_port=old._dashboard_port)
    new.start()
    old.stop()
    live = new.channel_names()
    for name, component in before.items():
        if name not in live:
            HEALTH.remove(name)
        elif component["status"] in (Status.DEGRADED.value, Status.DOWN.value):
            HEALTH.set(name, Status(component["status"]), str(component.get("detail") or ""))
    return new
