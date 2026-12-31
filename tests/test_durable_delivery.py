"""Crash/restart, trust boundaries and recovery of accepted local alerts. No network/GPU."""

import json
import sqlite3
import uuid
from pathlib import Path

import pytest

from gorgona.alerting.dispatcher import AlertDispatcher, _Routed
from gorgona.config.schema import AlertsConfig, ChannelToggle
from gorgona.core.clock import wall_ms
from gorgona.core.types import Event, EventType, Severity
from gorgona.storage.db import EventStore


def event() -> Event:
    return Event('camera', 'Camera', EventType.PERSON_DETECTED, Severity.HIGH,
                 1, confidence=0.9)


class Provider:
    name = 'test'

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.fail = False

    def enabled(self) -> bool:
        return True

    def send(self, payload) -> None:
        if self.fail:
            raise OSError('must not persist secret URL https://example.invalid/secret')
        self.sent.append(payload.event.event_id)


def dispatcher(store: EventStore, provider: Provider) -> AlertDispatcher:
    result = AlertDispatcher(AlertsConfig(cooldown_s=0, windows=ChannelToggle(enabled=False)),
                             store=store)
    result._routes = [_Routed(provider, ChannelToggle(enabled=True))]
    return result


def test_acceptance_and_intent_are_one_transaction(tmp_path: Path, monkeypatch) -> None:
    store = EventStore(tmp_path / 'events.db', cloud_sync=True)
    ev = event()
    original = store.delivery.append_locked

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError('full')

    monkeypatch.setattr(store.delivery, 'append_locked', fail)
    with pytest.raises(sqlite3.OperationalError):
        store.insert(ev, 1)
    assert store.get(ev.event_id) is None
    assert store.delivery.pending(100) == []
    assert store._conn.execute('SELECT count(*) FROM cloud_outbox').fetchone()[0] == 0
    monkeypatch.setattr(store.delivery, 'append_locked', original)
    store.insert(ev, 1)
    assert len(store.delivery.pending(100)) == 1
    assert store._conn.execute('PRAGMA synchronous').fetchone()[0] == 2
    store.close()


def test_alert_decision_has_stable_provenance_without_private_description(tmp_path: Path) -> None:
    store = EventStore(tmp_path / 'events.db',
                       delivery_context={'model_version': 'model-v1',
                                         'rules_version': 'rules-v1'})
    try:
        ev = event()
        ev.metadata = {'evidence_sha256': 'a' * 64, 'summary': 'private description'}
        store.insert(ev, 1)
        dispatcher(store, Provider()).dispatch(ev, None)
        row = store._conn.execute(
            "SELECT payload FROM security_journal WHERE kind = 'alert.decision'"
        ).fetchone()
        assert row is not None
        recorded = json.loads(row[0])
        assert recorded['decision_id'] == str(uuid.uuid5(
            uuid.NAMESPACE_URL, f'gorgona:decision:{ev.event_id}:alert'))
        assert recorded['event_id'] == ev.event_id
        assert recorded['confidence'] == 0.9
        assert recorded['evidence_sha256'] == 'a' * 64
        assert recorded['model_version'] == 'model-v1'
        assert recorded['rules_version'] == 'rules-v1'
        assert 'private description' not in row[0]
    finally:
        store.close()


def test_recovery_between_recording_and_dispatch(tmp_path: Path) -> None:
    path = tmp_path / 'events.db'
    first = EventStore(path)
    ev = event()
    first.insert(ev, 1)
    first.close()
    second = EventStore(path)
    provider = Provider()
    d = dispatcher(second, provider)
    d._recover()
    assert d._deliver_pending(d._routes[0])
    assert provider.sent == [ev.event_id]
    assert second.delivery.stats()['provider_accepted'] == 1
    assert not d._deliver_pending(d._routes[0])
    second.close()


def test_per_channel_retry_and_sanitized_failure(store: EventStore) -> None:
    provider = Provider()
    d = dispatcher(store, provider)
    ev = event()
    store.insert(ev, 1)
    d.dispatch(ev, b'picture')
    provider.fail = True
    assert d._deliver_pending(d._routes[0])
    row = store._conn.execute('SELECT * FROM alert_deliveries').fetchone()
    assert row['state'] == 'queued' and row['error'] == 'OSError'
    assert row['snapshot'] == b'picture'
    assert 'secret' not in str(dict(row))
    provider.fail = False
    with store._conn:
        store._conn.execute('UPDATE alert_deliveries SET due_ms = 0')
    assert d._deliver_pending(d._routes[0])
    assert store.delivery.stats()['provider_accepted'] == 1
    assert store._conn.execute('SELECT snapshot FROM alert_deliveries').fetchone()[0] is None


def test_lease_excludes_second_worker_and_stale_ack(store: EventStore) -> None:
    ev = event()
    store.insert(ev, 1)
    d = dispatcher(store, Provider())
    d.dispatch(ev, None)
    now = wall_ms()
    a = store.delivery.claim('test', now_ms=now)
    assert a is not None
    assert store.delivery.claim('test', now_ms=now + 1) is None
    b = store.delivery.claim('test', now_ms=now + 120_001)
    assert b is not None
    assert not store.delivery.finish(a['delivery_id'], a['lease'], 'provider_accepted')
    assert store.delivery.finish(b['delivery_id'], b['lease'], 'provider_accepted')


def test_dedup_survives_restart_and_retention(tmp_path: Path) -> None:
    path = tmp_path / 'events.db'
    store = EventStore(path)
    ev = event()
    provider = Provider()
    d = dispatcher(store, provider)
    d.dispatch(ev, b'evidence')
    store.delete_event(ev.event_id)
    store.close()
    store = EventStore(path)
    d = dispatcher(store, provider)
    d.dispatch(ev, b'evidence')
    assert d._deliver_pending(d._routes[0])
    assert not d._deliver_pending(d._routes[0])
    assert provider.sent == [ev.event_id]
    store.close()


def test_malformed_message_is_quarantined_and_next_delivers(store: EventStore) -> None:
    d = dispatcher(store, Provider())
    d.dispatch(event(), None)
    with store._conn:
        store._conn.execute("UPDATE alert_deliveries SET payload = 'not json'")
    assert d._deliver_pending(d._routes[0])
    assert store.delivery.stats()['quarantined'] == 1
    d.dispatch(event(), None)
    assert d._deliver_pending(d._routes[0])
    assert store.delivery.stats()['provider_accepted'] == 1


@pytest.mark.parametrize('attack', ['change', 'delete', 'reorder', 'truncate'])
def test_journal_tampering(store: EventStore, attack: str) -> None:
    d = dispatcher(store, Provider())
    d.dispatch(event(), None)
    checkpoint = store.delivery.verify()
    with store._conn:
        if attack == 'change':
            store._conn.execute("UPDATE security_journal SET payload = '{}' WHERE sequence = 1")
        elif attack == 'delete':
            store._conn.execute('DELETE FROM security_journal WHERE sequence = 1')
        elif attack == 'reorder':
            store._conn.execute('UPDATE security_journal SET sequence = sequence + 100')
        else:
            store._conn.execute('DELETE FROM security_journal WHERE sequence = ?',
                                 (checkpoint['sequence'],))
    with pytest.raises(ValueError):
        store.delivery.verify(checkpoint)


def test_unknown_schema_never_reaches_provider(store: EventStore) -> None:
    provider = Provider()
    d = dispatcher(store, provider)
    d.dispatch(event(), None)
    with store._conn:
        store._conn.execute('UPDATE alert_deliveries SET payload = ?',
                             (json.dumps({'schema_version': 999}),))
    d._deliver_pending(d._routes[0])
    assert provider.sent == []
    assert store.delivery.stats()['quarantined'] == 1


def test_queue_recovers_only_after_successful_write_probe(store, monkeypatch) -> None:
    from gorgona.alerting import dispatcher as module

    d = dispatcher(store, Provider())
    d._degraded = True
    states = []
    monkeypatch.setattr(module.HEALTH, "set", lambda name, status, *args: states.append(status))
    monkeypatch.setattr(d._stop, "wait", lambda seconds: d._stop.set())

    def no_space():
        raise sqlite3.OperationalError("disk full")

    with monkeypatch.context() as m:
        m.setattr(store.delivery, "check_writable", no_space)
        d._run()
    assert d._degraded and states[-1] == module.Status.DEGRADED
    d._stop.clear()
    d._run()
    assert not d._degraded and states[-1] == module.Status.OK


def test_queued_alert_is_paused_until_owner_reenables(store) -> None:
    provider = Provider()
    d = dispatcher(store, provider)
    ev = event()
    store.insert(ev, 1)
    d._recover()
    d._cfg.enabled = False
    assert not d._deliver_pending(d._routes[0])
    assert not provider.sent
    d._cfg.enabled = True
    assert d._deliver_pending(d._routes[0])
    assert provider.sent == [ev.event_id]
