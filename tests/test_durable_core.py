"""P0 durable security core: every failure boundary an accepted event or alert can meet.

Crash before, inside and after the event transaction; before and after the provider call; a
restart in the middle of a retry; a busy or full database; an alert nobody accepts; a refusal; a
clock set back; a process killed outright; a backup restored. No network, no GPU; seconds.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from gorgona.alerting import email_webhook
from gorgona.alerting.base import PermanentDeliveryError
from gorgona.alerting.dispatcher import AlertDispatcher, _Routed
from gorgona.alerting.sound import PATTERN, REPEATS, SoundNotifier
from gorgona.alerting.webpush import push_headers
from gorgona.config.schema import AlertsConfig, ChannelToggle
from gorgona.core.clock import wall_ms
from gorgona.core.types import Event, EventType, Severity
from gorgona.obs.health import HEALTH
from gorgona.obs.timeguard import ClockGuard
from gorgona.pipeline.engine import CameraPipeline
from gorgona.storage.db import EventStore
from gorgona.storage.delivery import LEASE_MS

ROOT = Path(__file__).resolve().parents[1]


def event(started_ms: int = 1, severity: Severity = Severity.HIGH) -> Event:
    return Event('camera', 'Camera', EventType.PERSON_DETECTED, severity, started_ms,
                 confidence=0.9)


class Provider:
    name = 'test'

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.error: Exception | None = None

    def enabled(self) -> bool:
        return True

    def send(self, payload: Any) -> None:
        if self.error is not None:
            raise self.error
        self.sent.append(payload.event.event_id)


def dispatcher(store: EventStore, *routes: _Routed) -> AlertDispatcher:
    d = AlertDispatcher(AlertsConfig(cooldown_s=0, windows=ChannelToggle(enabled=False)),
                        store=store)
    d._routes = list(routes)
    return d


def routed(provider: Any, severity: str = 'warning') -> _Routed:
    return _Routed(provider, ChannelToggle(enabled=True, min_severity=severity))  # type: ignore[arg-type]


def health(name: str) -> dict[str, Any]:
    return next(c for c in HEALTH.snapshot()['components'] if c['name'] == name)


def journal(store: EventStore) -> list[str]:
    rows = store._conn.execute('SELECT kind FROM security_journal ORDER BY sequence')
    return [r[0] for r in rows]


def delivery(store: EventStore) -> sqlite3.Row:
    return store._conn.execute('SELECT * FROM alert_deliveries').fetchone()


# -- 1. crash before the transaction: the event is not stored, the alarm still sounds ----------
def test_a_store_that_cannot_write_still_alerts_from_memory(store: EventStore,
                                                            monkeypatch) -> None:
    provider = Provider()
    d = dispatcher(store, routed(provider))

    def full(*args: Any, **kwargs: Any) -> None:
        raise sqlite3.OperationalError('database or disk is full')

    monkeypatch.setattr(store.delivery, 'decide', full)
    ev = event()
    d.dispatch(ev, None)
    d._drain_memory()
    assert provider.sent == [ev.event_id], "sent from memory, not lost"
    assert health('alert:durability')['status'] == 'down'
    monkeypatch.undo()
    later = event()
    d.dispatch(later, None)
    assert d._deliver_pending(d._routes[0])
    assert provider.sent == [ev.event_id, later.event_id]
    assert health('alert:durability')['status'] == 'ok', "back to the durable queue"


def test_the_camera_keeps_an_event_it_cannot_store(store: EventStore) -> None:
    class Broken:
        def insert(self, *args: Any, **kwargs: Any) -> None:
            raise sqlite3.OperationalError('database or disk is full')

    camera = SimpleNamespace(_store=Broken(), _cam=SimpleNamespace(id='yard'),
                             _store_failing=False)
    ev = event()
    assert CameraPipeline._accept(camera, ev) is False  # type: ignore[arg-type]
    assert health('storage:events')['status'] == 'down'
    camera._store = store
    assert CameraPipeline._accept(camera, ev) is True  # type: ignore[arg-type]
    assert health('storage:events')['status'] == 'ok'
    assert store.get(ev.event_id) is not None


# -- 2. crash inside the transaction: neither the event, its intent nor its number stays --------
def test_a_failed_transaction_leaves_nothing_and_uses_no_number(store: EventStore,
                                                                monkeypatch) -> None:
    first = event()
    store.insert(first, 1)

    def fail(*args: Any, **kwargs: Any) -> None:
        raise sqlite3.OperationalError('disk I/O error')

    monkeypatch.setattr(store.delivery, 'accept_locked', fail)
    lost = event()
    with pytest.raises(sqlite3.OperationalError):
        store.insert(lost, 2)
    monkeypatch.undo()
    assert store.get(lost.event_id) is None
    assert store._conn.execute('SELECT count(*) FROM alert_intents').fetchone()[0] == 1
    second = event()
    store.insert(second, 3)
    assert store.get(second.event_id)['sequence'] == 2, "the rolled-back number is reused"


# -- 3. crash after COMMIT, before dispatch: recovered after a minute --------------------------
def test_an_event_stored_but_never_dispatched_is_recovered(tmp_path: Path) -> None:
    path = tmp_path / 'events.db'
    first = EventStore(path)
    ev = event()
    first.insert(ev, created_wall_ms=0)  # stored long ago, then the process died
    first._conn.close()
    second = EventStore(path)
    provider = Provider()
    d = dispatcher(second, routed(provider))
    d._recover()
    assert d._deliver_pending(d._routes[0])
    assert provider.sent == [ev.event_id]
    second.delivery.verify()
    second.close()


# -- 4. crash before the provider call: sent once, when the lease runs out ----------------------
def test_a_crash_before_sending_sends_once_after_the_lease(store: EventStore) -> None:
    ev = event()
    store.insert(ev, 1)
    provider = Provider()
    d = dispatcher(store, routed(provider))
    d.dispatch(ev, None)
    now = wall_ms()
    claimed = store.delivery.claim('test', now_ms=now)
    assert claimed is not None  # ...and the worker died here, holding the lease
    assert store.delivery.claim('test', now_ms=now + LEASE_MS - 1) is None
    again = store.delivery.claim('test', now_ms=now + LEASE_MS)
    assert again is not None and again['attempts'] == 2
    assert store.delivery.finish(again['delivery_id'], again['lease'], 'provider_accepted')
    assert journal(store).count('alert.attempt') == 2


# -- 5. crash after the provider accepted: at least once, and the phone replaces the copy -------
def test_a_crash_after_acceptance_resends_the_same_topic(store: EventStore) -> None:
    ev = event()
    store.insert(ev, 1)
    provider = Provider()
    d = dispatcher(store, routed(provider))
    d.dispatch(ev, None)
    now = wall_ms()
    first = store.delivery.claim('test', now_ms=now)
    assert first is not None
    provider.send(SimpleNamespace(event=ev))  # accepted by the provider, then the crash
    second = store.delivery.claim('test', now_ms=now + LEASE_MS)
    assert second is not None
    provider.send(SimpleNamespace(event=ev))
    assert store.delivery.finish(second['delivery_id'], second['lease'], 'provider_accepted')
    assert not store.delivery.finish(first['delivery_id'], first['lease'], 'provider_accepted')
    assert provider.sent == [ev.event_id, ev.event_id], "duplicated, never lost"
    payload = SimpleNamespace(event=ev)
    assert push_headers(payload)['Topic'] == push_headers(payload)['Topic']  # type: ignore[arg-type]
    assert len(push_headers(payload)['Topic']) <= 32  # type: ignore[arg-type]


# -- 6. restart during a retry: the backoff, with jitter, survives it ----------------------------
def test_a_retry_survives_a_restart(tmp_path: Path) -> None:
    path = tmp_path / 'events.db'
    store = EventStore(path)
    store.delivery._jitter = lambda: 0.5
    ev = event()
    store.insert(ev, 1)
    d = dispatcher(store, routed(Provider()))
    d.dispatch(ev, None)
    now = wall_ms()  # well within the alert's day
    row = store.delivery.claim('test', now_ms=now)
    assert row is not None
    assert store.delivery.finish(row['delivery_id'], row['lease'], 'queued', error='OSError',
                                 now_ms=now)
    assert delivery(store)['due_ms'] == now + 1000, "2 s after attempt 1, halved by jitter"
    assert delivery(store)['failure_category'] == 'retryable'
    store.close()
    store = EventStore(path)
    assert store.delivery.claim('test', now_ms=now + 999) is None
    assert store.delivery.claim('test', now_ms=now + 1000) is not None
    store.close()


# -- 7. a busy database is waited out; a full one is survived (see 1) -----------------------------
def test_a_busy_database_is_waited_for_then_written(tmp_path: Path) -> None:
    path = tmp_path / 'events.db'
    store = EventStore(path, busy_timeout_s=0.2)
    assert store._conn.execute('PRAGMA busy_timeout').fetchone()[0] == 200
    other = sqlite3.connect(path)
    other.execute('BEGIN IMMEDIATE')  # another process holds the write lock
    ev = event()
    with pytest.raises(sqlite3.OperationalError):
        store.insert(ev, 1)
    other.rollback()
    other.close()
    store.insert(ev, 1)
    assert store.get(ev.event_id) is not None
    store.close()


def test_a_failed_acknowledgement_leaves_the_delivery_recoverable(store: EventStore,
                                                                   monkeypatch) -> None:
    provider = Provider()
    d = dispatcher(store, routed(provider))
    ev = event()
    d.dispatch(ev, None)

    def full(*args: Any, **kwargs: Any) -> bool:
        raise sqlite3.OperationalError('database or disk is full')

    monkeypatch.setattr(store.delivery, 'finish', full)
    with pytest.raises(sqlite3.OperationalError):
        d._deliver_pending(d._routes[0])  # _route_loop catches this and carries on
    monkeypatch.undo()
    assert delivery(store)['state'] == 'sending'
    assert store.delivery.claim('test', now_ms=wall_ms() + LEASE_MS) is not None


# -- 9. nobody accepts it: failed at its expiry; a refusal fails at once ------------------------
def test_an_alert_nobody_accepts_fails_at_its_expiry(store: EventStore) -> None:
    ev = event()
    store.insert(ev, 1)
    assert store.delivery.decide(ev.event_id, {'schema_version': 1}, b'jpeg',
                                 [('test', 'configured')], ttl_ms=1000)
    now = wall_ms()
    row = store.delivery.claim('test', now_ms=now)
    assert row is not None
    assert store.delivery.finish(row['delivery_id'], row['lease'], 'queued', now_ms=now + 1000)
    final = delivery(store)
    assert final['state'] == 'failed' and final['failure_category'] == 'expired'
    assert final['snapshot'] is None
    assert 'alert.failed' in journal(store)


def test_a_permanent_refusal_fails_at_once(store: EventStore) -> None:
    provider = Provider()
    provider.error = PermanentDeliveryError('telegram HTTP 401')
    d = dispatcher(store, routed(provider))
    d.dispatch(event(), b'jpeg')
    assert d._deliver_pending(d._routes[0])
    final = delivery(store)
    assert (final['state'], final['failure_category'], final['attempts']) == ('failed',
                                                                              'permanent', 1)
    assert final['snapshot'] is None
    assert not d._deliver_pending(d._routes[0]), "never retried"


@pytest.mark.parametrize(('status', 'permanent'), [(404, True), (401, True), (429, False),
                                                   (503, False)])
def test_a_webhook_refusal_is_told_from_a_hiccup(monkeypatch, status: int,
                                                 permanent: bool) -> None:
    monkeypatch.setenv('WEBHOOK_URL', 'https://hooks.example/abc')
    monkeypatch.setattr(email_webhook.requests, 'post',
                        lambda *a, **k: SimpleNamespace(status_code=status))
    hook = email_webhook.WebhookNotifier(enabled=True)
    with pytest.raises(RuntimeError) as raised:
        hook.send(SimpleNamespace(title='t', body='b', event=event()))  # type: ignore[arg-type]
    assert isinstance(raised.value, PermanentDeliveryError) is permanent


# -- 10. chronology: numbered in order when the clock is not; boots and clock changes journaled --
def test_events_are_numbered_in_order_even_when_the_clock_goes_back(store: EventStore) -> None:
    store.delivery.context['rules_version'] = 'sha256:rules'
    times = [3_000, 2_000, 1_000]  # the wall clock went back twice
    events = [event(t) for t in times]
    for ev in events:
        store.insert(ev, ev.started_wall_ms)
    rows = [store.get(ev.event_id) for ev in events]
    assert [r['sequence'] for r in rows] == [1, 2, 3]
    assert {r['boot_id'] for r in rows} == {store.node.boot_id}
    assert rows[0]['schema_version'] == 1 and rows[0]['rules_version'] == 'sha256:rules'
    assert rows[0]['node_id'] == store.delivery.context['node_id']
    store.insert(events[0], 9_999)  # an update keeps the number it was given
    assert store.get(events[0].event_id)['sequence'] == 1


def test_a_start_after_a_crash_and_a_clock_set_back_is_journaled(tmp_path: Path) -> None:
    path = tmp_path / 'events.db'
    first = EventStore(path)
    assert first.node.begin(1_000_000) == {'boot_id': first.node.boot_id}
    first.node.seen(1_060_000)
    first._conn.close()  # killed: no clean stop
    second = EventStore(path)
    findings = second.node.begin(1_000_000)  # a minute before the last run was seen
    assert findings['unclean_shutdown'] == first.node.boot_id
    assert findings['clock_rollback_ms'] == 60_000
    second.node.end(1_100_000)
    second.close()
    third = EventStore(path)
    assert set(third.node.begin(1_200_000)) == {'boot_id'}, "a clean stop before it"
    kinds = journal(third)
    assert kinds.count('node.boot') == 3 and 'node.unclean_shutdown' in kinds
    assert 'clock.rollback' in kinds and 'node.stop' in kinds
    third.delivery.verify()
    third.close()


def test_the_clock_guard_tells_a_set_clock_from_sleep() -> None:
    wall, ref = [1000.0], [50.0]
    guard = ClockGuard(wall=lambda: wall[0], reference=lambda: ref[0], includes_sleep=True)
    assert guard.check() is None
    wall[0] += 3600
    ref[0] += 3600  # slept an hour: both clocks moved
    assert guard.check() is None
    wall[0] -= 55
    ref[0] += 5  # set back by a minute
    finding = guard.check()
    assert finding is not None and finding.kind == 'rollback' and finding.delta_s == -60
    wall[0] += 605
    ref[0] += 5
    finding = guard.check()
    assert finding is not None and finding.kind == 'jump' and finding.delta_s == 600
    blind = ClockGuard(wall=lambda: wall[0], reference=lambda: ref[0], includes_sleep=False)
    blind.check()
    wall[0] += 600
    assert blind.check() is None, "without a sleep-counting clock a jump looks like sleep"


# -- 11. a killed process: everything it committed is there, and delivered -----------------------
def test_a_killed_process_loses_no_accepted_event(tmp_path: Path) -> None:
    path = tmp_path / 'events.db'
    script = textwrap.dedent(f"""
        import os, sys
        sys.path.insert(0, {str(ROOT / 'src')!r})
        from gorgona.core.types import Event, EventType, Severity
        from gorgona.storage.db import EventStore
        store = EventStore(__import__('pathlib').Path({str(path)!r}))
        ev = Event('camera', 'Camera', EventType.PERSON_DETECTED, Severity.HIGH, 1)
        store.insert(ev, 0)
        print(ev.event_id, flush=True)
        os._exit(9)
    """)
    done = subprocess.run([sys.executable, '-c', script], capture_output=True, text=True,
                          timeout=60)
    assert done.returncode == 9, done.stderr
    event_id = done.stdout.strip()
    store = EventStore(path)
    assert store.get(event_id) is not None
    provider = Provider()
    d = dispatcher(store, routed(provider))
    d._recover()
    assert d._deliver_pending(d._routes[0])
    assert provider.sent == [event_id]
    store.delivery.verify()
    store.close()


# -- 13. a backup restores to a working store -----------------------------------------------------
def test_a_backup_restores_to_a_working_store(tmp_path: Path) -> None:
    store = EventStore(tmp_path / 'events.db')
    d = dispatcher(store, routed(Provider()))
    for _ in range(3):
        d.dispatch(event(), None)
    report = store.backup_to(tmp_path / 'backup' / 'copy.db')
    assert report['integrity'] == 'ok' and report['events'] == 3
    restored = EventStore(tmp_path / 'backup' / 'copy.db')
    assert restored.total_count() == 3
    assert restored.delivery.verify() == store.delivery.verify()
    assert restored.integrity == 'ok'
    restored.close()
    store.close()


# -- retention: only finished rows go, and the journal says so ------------------------------------
def test_retention_forgets_only_finished_rows(store: EventStore) -> None:
    d = dispatcher(store, routed(Provider()))
    done, waiting = event(), event()
    d.dispatch(done, None)
    assert d._deliver_pending(d._routes[0])
    d.dispatch(waiting, None)
    removed = store.delivery.prune(10**15)
    assert removed == {'deliveries': 1, 'intents': 1}
    states = [r[0] for r in store._conn.execute('SELECT state FROM alert_deliveries')]
    assert states == ['queued'], "an alert still on its way is never forgotten"
    assert 'retention' in journal(store)
    store.delivery.verify()


def test_a_channel_switched_on_but_not_set_up_gets_no_deliveries(store: EventStore) -> None:
    class Unconfigured(Provider):
        name = 'email'

        def enabled(self) -> bool:
            return False  # no SMTP server or recipient in config/.env

    provider = Provider()
    d = dispatcher(store, routed(Unconfigured()), routed(provider))
    d.dispatch(event(), None)
    channels = [r[0] for r in store._conn.execute('SELECT channel FROM alert_deliveries')]
    assert channels == ['test']


# -- G11: the alarm on the PC itself ---------------------------------------------------------------
def test_the_alarm_sounds_for_alerts_and_not_for_the_morning_report(store: EventStore) -> None:
    tones: list[tuple[int, int]] = []
    sound = SoundNotifier(enabled=True, beep=lambda f, ms: tones.append((f, ms)))
    d = dispatcher(store, routed(sound, 'high'))
    report = Event('system', 'GORGONA', EventType.DAILY_REPORT, Severity.INFO, 1,
                   metadata={'title': 'Night report', 'text': 'Quiet night'})
    d.send_report(report)
    assert delivery(store) is None, "the report makes no sound"
    d.dispatch(event(severity=Severity.WARNING), None)
    assert delivery(store) is None, "below high: silent"
    d.dispatch(event(severity=Severity.HIGH), None)
    assert d._deliver_pending(d._routes[0])
    assert tones == PATTERN * REPEATS[Severity.HIGH]
    assert json.loads(delivery(store)['payload'])['event']['severity'] == 'high'


def test_the_alarm_is_off_unless_switched_on() -> None:
    silent: Any = lambda frequency, ms: None  # noqa: E731
    assert not SoundNotifier(enabled=False, beep=silent).enabled()
    assert SoundNotifier(enabled=True, beep=silent).enabled()


def test_master_switch_pauses_existing_job(store):
    ev = event()
    store.insert(ev, 1)
    provider = Provider()
    d = dispatcher(store, routed(provider))
    d.dispatch(ev, None)
    d._cfg.enabled = False
    assert not d._deliver_pending(d._routes[0])
    assert not provider.sent
    d._cfg.enabled = True
    assert d._deliver_pending(d._routes[0])
    assert provider.sent == [ev.event_id]
