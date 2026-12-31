"""Tests for :mod:`gorgona.alerting.dispatcher` (gating, routing, resilient delivery).

Nothing ever leaves the machine: every dispatcher under test has its ``_routes`` replaced by
fake notifiers, so the real Windows/Telegram/Email/Webhook providers are never used. Delivery
is driven by calling ``_deliver`` directly; one test exercises the worker thread with a short
bounded poll.
"""

from __future__ import annotations

import queue
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from gorgona.alerting.base import AlertPayload
from gorgona.alerting.dispatcher import AlertDispatcher, _Routed
from gorgona.config.schema import AlertsConfig, ChannelToggle, QuietHours
from gorgona.core.clock import wall_ms
from gorgona.core.types import Event, EventType, Severity
from gorgona.obs.health import HEALTH
from gorgona.obs.metrics import METRICS

# --------------------------------------------------------------------------------------
# Fakes & helpers
# --------------------------------------------------------------------------------------


class FakeNotifier:
    """Stands in for a real provider: records sends, optionally always fails."""

    def __init__(self, name: str = "fake", enabled: bool = True, fail: bool = False) -> None:
        self.name = name
        self._enabled = enabled
        self.fail = fail
        self.attempts = 0
        self.sent: list[AlertPayload] = []

    def enabled(self) -> bool:
        return self._enabled

    def send(self, payload: AlertPayload) -> None:
        self.attempts += 1
        if self.fail:
            raise RuntimeError("provider exploded")
        self.sent.append(payload)


def make_event(
    event_type: EventType = EventType.PERSON_DETECTED,
    severity: Severity = Severity.HIGH,
    confidence: float = 0.9,
    camera_id: str = "cam1",
) -> Event:
    return Event(
        camera_id=camera_id,
        camera_name="Cam One",
        type=event_type,
        severity=severity,
        started_wall_ms=wall_ms(),
        confidence=confidence,
        object_class="person",
        track_id=7,
        zone="Driveway",
    )


def make_dispatcher(notifiers: list[tuple[FakeNotifier, ChannelToggle]] | None = None,
                    **cfg_kwargs: object) -> AlertDispatcher:
    """Build a dispatcher whose routes are only the given fakes (no real providers)."""
    cfg_kwargs.setdefault("windows", ChannelToggle(enabled=False))
    cfg = AlertsConfig(**cfg_kwargs)  # type: ignore[arg-type]
    disp = AlertDispatcher(cfg)
    routes = notifiers if notifiers is not None else [(FakeNotifier(), ChannelToggle(enabled=True))]
    disp._routes = [_Routed(notifier=n, toggle=t) for n, t in routes]  # type: ignore[arg-type]
    return disp


def drain(disp: AlertDispatcher) -> list[AlertPayload]:
    out: list[AlertPayload] = []
    while True:
        try:
            out.append(disp._q.get_nowait())
        except queue.Empty:
            return out


def quiet_window_now() -> QuietHours:
    """A quiet-hours window that certainly contains the current wall-clock minute."""
    t = datetime.now()
    return QuietHours(enabled=True,
                      start=(t - timedelta(minutes=2)).strftime("%H:%M"),
                      end=(t + timedelta(minutes=2)).strftime("%H:%M"))


def quiet_window_elsewhere() -> QuietHours:
    """A quiet-hours window that certainly does NOT contain the current minute."""
    t = datetime.now()
    return QuietHours(enabled=True,
                      start=(t + timedelta(hours=3)).strftime("%H:%M"),
                      end=(t + timedelta(hours=5)).strftime("%H:%M"))


@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Replace the dispatcher module's ``time`` with a shim whose ``sleep`` only records."""
    slept: list[float] = []
    shim = SimpleNamespace(sleep=slept.append, strftime=time.strftime, localtime=time.localtime)
    monkeypatch.setattr("gorgona.alerting.dispatcher.time", shim)
    return slept


# --------------------------------------------------------------------------------------
# Gating: global enable / event-type allow-list
# --------------------------------------------------------------------------------------


def test_dispatch_is_a_noop_when_alerts_disabled() -> None:
    disp = make_dispatcher(enabled=False)
    disp.dispatch(make_event(), None)
    assert drain(disp) == []


def test_dispatch_enqueues_an_allowed_event() -> None:
    disp = make_dispatcher()
    disp.dispatch(make_event(), None)
    assert len(drain(disp)) == 1


def test_event_type_outside_allow_list_is_dropped() -> None:
    disp = make_dispatcher(enabled_event_types=["camera_offline"])
    disp.dispatch(make_event(EventType.PERSON_DETECTED), None)
    assert drain(disp) == []


def test_event_type_inside_allow_list_passes() -> None:
    disp = make_dispatcher(enabled_event_types=["person_detected"])
    disp.dispatch(make_event(EventType.PERSON_DETECTED), None)
    assert len(drain(disp)) == 1


def test_motion_started_is_not_alertable_by_default() -> None:
    disp = make_dispatcher()
    disp.dispatch(make_event(EventType.MOTION_STARTED, severity=Severity.INFO), None)
    assert drain(disp) == []


# --------------------------------------------------------------------------------------
# Gating: min_confidence
# --------------------------------------------------------------------------------------


def test_person_event_below_min_confidence_is_dropped() -> None:
    disp = make_dispatcher(min_confidence=0.7)
    disp.dispatch(make_event(EventType.PERSON_DETECTED, confidence=0.4), None)
    assert drain(disp) == []


def test_person_event_at_min_confidence_passes() -> None:
    disp = make_dispatcher(min_confidence=0.7)
    disp.dispatch(make_event(EventType.PERSON_DETECTED, confidence=0.7), None)
    assert len(drain(disp)) == 1


def test_vehicle_event_below_min_confidence_is_dropped() -> None:
    disp = make_dispatcher(min_confidence=0.8)
    disp.dispatch(make_event(EventType.VEHICLE_DETECTED, confidence=0.5), None)
    assert drain(disp) == []


def test_camera_offline_without_confidence_is_not_confidence_gated() -> None:
    disp = make_dispatcher(min_confidence=0.9)
    disp.dispatch(
        make_event(EventType.CAMERA_OFFLINE, severity=Severity.CRITICAL, confidence=0.0), None)
    assert len(drain(disp)) == 1


def test_scene_changed_low_confidence_is_not_confidence_gated() -> None:
    """min_confidence only guards the person/vehicle/animal classes."""
    disp = make_dispatcher(min_confidence=0.9)
    disp.dispatch(
        make_event(EventType.SCENE_CHANGED, severity=Severity.WARNING, confidence=0.1), None)
    assert len(drain(disp)) == 1


# --------------------------------------------------------------------------------------
# Gating: cooldown
# --------------------------------------------------------------------------------------


def test_cooldown_suppresses_repeat_of_same_camera_and_type() -> None:
    disp = make_dispatcher(cooldown_s=30.0)
    disp.dispatch(make_event(camera_id="cam1"), None)
    disp.dispatch(make_event(camera_id="cam1"), None)
    assert len(drain(disp)) == 1


def test_cooldown_is_keyed_per_camera() -> None:
    disp = make_dispatcher(cooldown_s=30.0)
    disp.dispatch(make_event(camera_id="cam1"), None)
    disp.dispatch(make_event(camera_id="cam2"), None)
    assert len(drain(disp)) == 2


def test_cooldown_is_keyed_per_event_type() -> None:
    disp = make_dispatcher(cooldown_s=30.0)
    disp.dispatch(make_event(EventType.PERSON_DETECTED, camera_id="cam1"), None)
    disp.dispatch(
        make_event(EventType.CAMERA_OFFLINE, severity=Severity.CRITICAL,
                   confidence=0.0, camera_id="cam1"), None)
    assert len(drain(disp)) == 2


def test_zero_cooldown_allows_back_to_back_repeats() -> None:
    disp = make_dispatcher(cooldown_s=0.0)
    for _ in range(3):
        disp.dispatch(make_event(camera_id="cam1"), None)
    assert len(drain(disp)) == 3


# --------------------------------------------------------------------------------------
# Gating: quiet hours
# --------------------------------------------------------------------------------------


def test_quiet_hours_suppress_non_critical_events() -> None:
    disp = make_dispatcher(quiet_hours=quiet_window_now())
    disp.dispatch(make_event(severity=Severity.HIGH), None)
    assert drain(disp) == []


def test_quiet_hours_allow_critical_events() -> None:
    disp = make_dispatcher(quiet_hours=quiet_window_now())
    disp.dispatch(
        make_event(EventType.CAMERA_OFFLINE, severity=Severity.CRITICAL, confidence=0.0), None)
    assert len(drain(disp)) == 1


def test_non_critical_passes_outside_the_quiet_window() -> None:
    disp = make_dispatcher(quiet_hours=quiet_window_elsewhere())
    disp.dispatch(make_event(severity=Severity.HIGH), None)
    assert len(drain(disp)) == 1


def test_non_critical_passes_when_quiet_hours_are_disabled() -> None:
    disp = make_dispatcher(quiet_hours=QuietHours(enabled=False))
    disp.dispatch(make_event(severity=Severity.WARNING), None)
    assert len(drain(disp)) == 1


# --------------------------------------------------------------------------------------
# Payload shaping
# --------------------------------------------------------------------------------------


def test_payload_carries_event_snapshot_and_human_readable_text() -> None:
    disp = make_dispatcher()
    event = make_event()
    disp.dispatch(event, b"jpeg-bytes")
    (payload,) = drain(disp)
    assert payload.event is event
    assert payload.snapshot_jpeg == b"jpeg-bytes"
    assert payload.title == "HIGH — Person detected"
    assert "Camera: Cam One" in payload.body
    assert "Zone: Driveway" in payload.body
    assert "Confidence: 90%" in payload.body
    assert "Track: #7" in payload.body


def test_payload_title_falls_back_to_raw_type_for_unmapped_types() -> None:
    disp = make_dispatcher(enabled_event_types=["object_detected"])
    disp.dispatch(make_event(EventType.OBJECT_DETECTED, severity=Severity.INFO), None)
    (payload,) = drain(disp)
    assert payload.title == "INFO — object_detected"


# --------------------------------------------------------------------------------------
# Routing by channel min_severity / enablement
# --------------------------------------------------------------------------------------


def test_delivery_respects_each_channels_min_severity() -> None:
    low = FakeNotifier(name="low_channel")
    high = FakeNotifier(name="high_channel")
    disp = make_dispatcher([
        (low, ChannelToggle(enabled=True, min_severity="info")),
        (high, ChannelToggle(enabled=True, min_severity="critical")),
    ])
    disp.dispatch(make_event(severity=Severity.WARNING), None)
    (payload,) = drain(disp)
    disp._deliver(payload)
    assert len(low.sent) == 1
    assert high.sent == []


def test_critical_event_reaches_every_channel() -> None:
    low = FakeNotifier(name="low_channel2")
    high = FakeNotifier(name="high_channel2")
    disp = make_dispatcher([
        (low, ChannelToggle(enabled=True, min_severity="info")),
        (high, ChannelToggle(enabled=True, min_severity="critical")),
    ])
    disp._deliver(disp._build_payload(make_event(severity=Severity.CRITICAL), None))
    assert len(low.sent) == 1
    assert len(high.sent) == 1


def test_disabled_channel_toggle_is_skipped() -> None:
    off = FakeNotifier(name="toggled_off")
    disp = make_dispatcher([(off, ChannelToggle(enabled=False, min_severity="info"))])
    disp._deliver(disp._build_payload(make_event(severity=Severity.CRITICAL), None))
    assert off.attempts == 0


def test_notifier_reporting_itself_disabled_is_skipped() -> None:
    unconfigured = FakeNotifier(name="unconfigured", enabled=False)
    disp = make_dispatcher([(unconfigured, ChannelToggle(enabled=True, min_severity="info"))])
    disp._deliver(disp._build_payload(make_event(severity=Severity.CRITICAL), None))
    assert unconfigured.attempts == 0


# --------------------------------------------------------------------------------------
# Resilient delivery: retry, isolation, health & metrics
# --------------------------------------------------------------------------------------


def test_failing_notifier_is_retried_three_times_and_never_raises(no_sleep: list[float]) -> None:
    bad = FakeNotifier(name="always_bad", fail=True)
    disp = make_dispatcher([(bad, ChannelToggle(enabled=True, min_severity="info"))])
    disp._deliver(disp._build_payload(make_event(), None))  # must not raise
    assert bad.attempts == 3
    assert len(no_sleep) == 2  # backoff between attempts, not after the last one


def test_failing_notifier_is_isolated_from_a_healthy_one(no_sleep: list[float]) -> None:
    bad = FakeNotifier(name="isolated_bad", fail=True)
    good = FakeNotifier(name="isolated_good")
    disp = make_dispatcher([
        (bad, ChannelToggle(enabled=True, min_severity="info")),
        (good, ChannelToggle(enabled=True, min_severity="info")),
    ])
    disp._deliver(disp._build_payload(make_event(), None))
    assert bad.attempts == 3
    assert len(good.sent) == 1


def test_failure_counts_a_metric_and_marks_the_channel_degraded(no_sleep: list[float]) -> None:
    bad = FakeNotifier(name="health_bad", fail=True)
    disp = make_dispatcher([(bad, ChannelToggle(enabled=True, min_severity="info"))])
    before = METRICS.get("alerts_failed_health_bad_total")
    disp._deliver(disp._build_payload(make_event(), None))
    assert METRICS.get("alerts_failed_health_bad_total") == before + 1
    components = {c["name"]: c for c in HEALTH.snapshot()["components"]}
    assert components["alert:health_bad"]["status"] == "degraded"
    assert "RuntimeError" in components["alert:health_bad"]["detail"]


def test_success_counts_a_metric_and_marks_the_channel_ok() -> None:
    good = FakeNotifier(name="health_good")
    disp = make_dispatcher([(good, ChannelToggle(enabled=True, min_severity="info"))])
    before = METRICS.get("alerts_sent_health_good_total")
    disp._deliver(disp._build_payload(make_event(), None))
    assert METRICS.get("alerts_sent_health_good_total") == before + 1
    components = {c["name"]: c for c in HEALTH.snapshot()["components"]}
    assert components["alert:health_good"]["status"] == "ok"


def test_recovery_after_a_failure_stops_retrying(no_sleep: list[float]) -> None:
    flaky = FakeNotifier(name="flaky")

    original_send = flaky.send

    def send(payload: AlertPayload) -> None:
        if flaky.attempts == 0:
            flaky.attempts += 1
            raise RuntimeError("first call fails")
        original_send(payload)

    flaky.send = send  # type: ignore[method-assign]
    disp = make_dispatcher([(flaky, ChannelToggle(enabled=True, min_severity="info"))])
    disp._deliver(disp._build_payload(make_event(), None))
    assert flaky.attempts == 2
    assert len(flaky.sent) == 1
    assert len(no_sleep) == 1


# --------------------------------------------------------------------------------------
# Queue overflow
# --------------------------------------------------------------------------------------


def test_queue_overflow_drops_and_counts_instead_of_blocking() -> None:
    disp = make_dispatcher(cooldown_s=0.0)
    capacity = disp._q.maxsize
    before = METRICS.get("alerts_dropped_total")
    for i in range(capacity + 5):
        disp.dispatch(make_event(camera_id=f"cam{i}"), None)
    assert disp._q.qsize() == capacity
    assert METRICS.get("alerts_dropped_total") == before + 5
    drain(disp)


# --------------------------------------------------------------------------------------
# Worker thread
# --------------------------------------------------------------------------------------


def test_worker_thread_delivers_a_dispatched_event() -> None:
    good = FakeNotifier(name="worker_channel")
    disp = make_dispatcher([(good, ChannelToggle(enabled=True, min_severity="info"))])
    disp.start()
    try:
        disp.dispatch(make_event(severity=Severity.CRITICAL), None)
        deadline = time.monotonic() + 1.5
        while not good.sent and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        disp.stop()
    assert len(good.sent) == 1
    assert good.sent[0].title == "CRITICAL — Person detected"


def test_stop_joins_the_worker_thread() -> None:
    disp = make_dispatcher()
    disp.start()
    disp.stop()
    assert disp._worker is not None
    assert not disp._worker.is_alive()


def test_enabled_channel_starts_healthy_not_unknown() -> None:
    """A quiet night must not read as "unknown" health.

    A channel only reported OK once it had actually sent something, so on a fresh start the
    aggregate health stayed UNKNOWN - which outranks OK - and the dashboard implied a fault
    while every camera was streaming.
    """
    from gorgona.config.schema import AlertsConfig, ChannelToggle
    from gorgona.obs.health import HEALTH, Status

    cfg = AlertsConfig(enabled=True, windows=ChannelToggle(enabled=True))
    AlertDispatcher(cfg)

    snap = {c["name"]: c["status"] for c in HEALTH.snapshot()["components"]}
    assert snap.get("alert:windows") == Status.OK.value
