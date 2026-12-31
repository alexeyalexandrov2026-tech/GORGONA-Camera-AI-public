"""Transactional notification intents, per-destination delivery, and a hash-linked journal.

The EventStore owns the connection and lock. No network calls or filesystem paths from a
message are executed here. A provider ACK means acceptance, never that a human saw an alert.

A delivery is retried until it is accepted, refused for good (``failed``: the provider said no
in a way retrying cannot fix, or the alert outlived ``ttl_ms``), cancelled (channel switched off,
phone unsubscribed) or quarantined (a payload that does not decode). Retries back off
exponentially with jitter, so channels that failed together do not retry in lockstep. Delivery
is at least once: a crash after the provider accepted but before the result was written sends
the alert again when the lease runs out, and the phone replaces rather than repeats it (web push
``Topic`` and notification ``tag`` are the event id). Terminal rows are kept ``RETENTION_MS``.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import sqlite3
import threading
import uuid
from collections.abc import Callable
from typing import Any

from ..core.clock import wall_ms

DEFAULT_TTL_MS = 24 * 3_600_000  # an alert still undelivered after a day is given up, loudly
MAX_ATTEMPTS = 300  # a bound for rows without an expiry (written before expiries existed)
RETENTION_MS = 90 * 86_400_000
LEASE_MS = 120_000
TERMINAL = ('provider_accepted', 'failed', 'cancelled', 'quarantined')
OUTCOMES = ('provider_accepted', 'queued', 'failed', 'quarantined', 'cancelled')
_ADDED_COLUMNS = {'last_attempt_ms': 'INTEGER', 'failure_category': "TEXT NOT NULL DEFAULT ''",
                  'expires_ms': 'INTEGER'}

SCHEMA = """
CREATE TABLE IF NOT EXISTS security_identity (
 singleton INTEGER PRIMARY KEY CHECK(singleton = 1), node_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS security_journal (
 sequence INTEGER PRIMARY KEY AUTOINCREMENT,
 kind TEXT NOT NULL, recorded_ms INTEGER NOT NULL, payload TEXT NOT NULL,
 previous_hash TEXT NOT NULL, hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alert_intents (
 event_id TEXT PRIMARY KEY, payload TEXT NOT NULL, created_ms INTEGER NOT NULL,
 state TEXT NOT NULL DEFAULT 'pending', reason TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_alert_intents ON alert_intents(state, created_ms);
CREATE TABLE IF NOT EXISTS alert_deliveries (
 delivery_id TEXT PRIMARY KEY, event_id TEXT NOT NULL, channel TEXT NOT NULL,
 destination TEXT NOT NULL, payload TEXT NOT NULL, snapshot BLOB,
 state TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
 due_ms INTEGER NOT NULL, lease TEXT, error TEXT NOT NULL DEFAULT '',
 accepted_ms INTEGER, confirmed_ms INTEGER,
 last_attempt_ms INTEGER, failure_category TEXT NOT NULL DEFAULT '', expires_ms INTEGER,
 UNIQUE(event_id, channel, destination)
);
CREATE INDEX IF NOT EXISTS idx_alert_due ON alert_deliveries(state, due_ms);
CREATE TABLE IF NOT EXISTS alert_gates (
 gate_key TEXT PRIMARY KEY, accepted_ms INTEGER NOT NULL, level INTEGER NOT NULL
);
"""


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':'),
                      allow_nan=False)


class DeliveryJournal:
    def __init__(self, conn: sqlite3.Connection, lock: Any, *,
                 context: dict[str, str] | None = None,
                 jitter: Callable[[], float] = lambda: random.uniform(0.5, 1.0)) -> None:
        self.conn = conn
        self.lock: threading.Lock = lock
        self._jitter = jitter
        with self.lock, self.conn:
            self.conn.execute('INSERT OR IGNORE INTO security_identity VALUES (1, ?)',
                              (uuid.uuid4().hex,))
            node = self.conn.execute('SELECT node_id FROM security_identity').fetchone()[0]
            # Databases made before these columns existed get them added; nothing is rewritten.
            columns = {r[1] for r in self.conn.execute('PRAGMA table_info(alert_deliveries)')}
            for name, kind in _ADDED_COLUMNS.items():
                if name not in columns:
                    self.conn.execute(f'ALTER TABLE alert_deliveries ADD COLUMN {name} {kind}')
        self.context = {'site_id': 'local-unenrolled', 'node_id': node,
                        'rules_version': 'unversioned', 'model_version': 'unverified',
                        **(context or {})}

    def append_locked(self, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Caller holds the EventStore lock and transaction."""
        last = self.conn.execute(
            "SELECT sequence, hash FROM security_journal ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        sequence, previous = (last[0] + 1, last[1]) if last else (1, '0' * 64)
        recorded = wall_ms()
        raw = canonical({'sequence': sequence, **payload})
        material = canonical([sequence, kind, recorded, raw, previous])
        digest = hashlib.sha256(material.encode()).hexdigest()
        self.conn.execute("INSERT INTO security_journal VALUES (?, ?, ?, ?, ?, ?)",
                          (sequence, kind, recorded, raw, previous, digest))
        return {"sequence": sequence, "hash": digest}

    def accept_locked(self, event: dict[str, Any], created_ms: int,
                      envelope: dict[str, Any] | None = None) -> None:
        """Caller holds the lock and the event's transaction. ``envelope``: its sequence etc."""
        state, reason = 'pending', ''
        try:
            raw = canonical(event)
        except ValueError:
            # Keep diagnostic evidence of malformed producer data; never pass it to a notifier.
            raw, state, reason = json.dumps(event), 'quarantined', 'invalid_payload'
        cursor = self.conn.execute(
            "INSERT OR IGNORE INTO alert_intents(event_id, payload, created_ms, state, reason) "
            "VALUES (?, ?, ?, ?, ?)", (event['event_id'], raw, created_ms, state, reason))
        if cursor.rowcount:
            self.append_locked('event.accepted', {
                'schema_version': 1, **self.context, **(envelope or {}),
                'event_id': event['event_id'],
                'camera_id': event['camera_id'], 'observed_ms': event['started_wall_ms'],
                'type': event['type'], 'severity': event['severity'],
                'evidence': {k: event.get(k) for k in
                             ('snapshot_path', 'clip_path', 'before_path', 'after_path')},
            })

    def pending(self, before_ms: int, limit: int = 32) -> list[dict[str, Any]]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(
                "SELECT * FROM alert_intents WHERE state = 'pending' AND created_ms <= ? "
                "ORDER BY created_ms LIMIT ?", (before_ms, limit))]

    def decide(self, event_id: str, payload: dict[str, Any], snapshot: bytes | None,
               targets: list[tuple[str, str]], *, reason: str = '',
               cooldown_key: str = '', cooldown_ms: int = 0,
               visit_key: str = '', level: int = 0, ttl_ms: int = DEFAULT_TTL_MS) -> bool:
        """Commit routing and deduplication together. An exception leaves the intent pending."""
        now = wall_ms()
        raw = canonical(payload)
        with self.lock, self.conn:
            intent = self.conn.execute("SELECT state FROM alert_intents WHERE event_id = ?",
                                       (event_id,)).fetchone()
            if intent is None or intent[0] != 'pending':
                return False
            if len(raw.encode()) > 256_000 or (snapshot and len(snapshot) > 8_000_000):
                reason = 'payload_limit'
            visit = self.conn.execute(
                "SELECT accepted_ms, level FROM alert_gates WHERE gate_key = ?",
                (visit_key,)).fetchone() if visit_key else None
            recent_visit = visit is not None and now - visit[0] < 3_600_000
            escalation = visit is not None and recent_visit and level > visit[1]
            if not reason and recent_visit and not escalation:
                reason = 'visit_deduplicated'
            gate = self.conn.execute("SELECT accepted_ms FROM alert_gates WHERE gate_key = ?",
                                     (cooldown_key,)).fetchone() if cooldown_key else None
            if not reason and gate and not escalation and now - gate[0] < cooldown_ms:
                reason = 'cooldown'
            # Backpressure never discards an accepted intent. It stays pending for later.
            count = self.conn.execute(
                "SELECT count(*) FROM alert_deliveries WHERE state IN ('queued', 'sending')"
            ).fetchone()[0]
            if not reason and count + len(targets) > 10_000:
                return False
            queued = bool(targets) and not reason
            state = 'quarantined' if reason == 'payload_limit' else 'decided'
            self.conn.execute("UPDATE alert_intents SET state = ?, reason = ? WHERE event_id = ?",
                              (state, reason or ('queued' if targets else 'no_targets'), event_id))
            if queued:
                self.conn.execute('DELETE FROM alert_gates WHERE accepted_ms < ?',
                                  (now - max(3_600_000, cooldown_ms),))
                for channel, destination in targets:
                    self.conn.execute(
                        "INSERT INTO alert_deliveries(delivery_id, event_id, channel, destination, "
                        "payload, snapshot, due_ms, expires_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (uuid.uuid4().hex, event_id, channel, destination, raw, snapshot, now,
                         now + ttl_ms))
                for key in (cooldown_key, visit_key):
                    if key:
                        self.conn.execute("INSERT OR REPLACE INTO alert_gates VALUES (?, ?, ?)",
                                          (key, now, level))
            original = payload.get('event')
            original = original if isinstance(original, dict) else {}
            metadata = original.get('metadata')
            metadata = metadata if isinstance(metadata, dict) else {}
            digest = metadata.get('evidence_sha256')
            digest = digest if (isinstance(digest, str) and len(digest) == 64
                                and all(char in '0123456789abcdef' for char in digest)) else None
            confidence = original.get('confidence')
            confidence = (float(confidence) if isinstance(confidence, int | float)
                          and not isinstance(confidence, bool) and math.isfinite(confidence)
                          else None)
            self.append_locked('alert.decision', {
                'decision_id': str(uuid.uuid5(uuid.NAMESPACE_URL,
                                              f'gorgona:decision:{event_id}:alert')),
                'event_id': event_id, 'queued': queued,
                'reason': reason or 'no_targets' if not queued else 'queued',
                'targets': len(targets), 'level': level, 'confidence': confidence,
                'evidence_sha256': digest,
                'model_version': metadata.get('model_version') or self.context['model_version'],
                'rules_version': metadata.get('rules_version') or self.context['rules_version'],
            })
            return queued

    def check_writable(self) -> None:
        """Probe after a queue error, without adding a synthetic alert."""
        with self.lock, self.conn:
            self.conn.execute("UPDATE alert_deliveries SET state=state WHERE 0")

    def claim(self, channel: str, *, now_ms: int | None = None) -> dict[str, Any] | None:
        now = wall_ms() if now_ms is None else now_ms
        with self.lock, self.conn:
            # BEGIN IMMEDIATE also serializes claims from other connections/processes.
            self.conn.execute('BEGIN IMMEDIATE')
            expired = self.conn.execute(
                "UPDATE alert_deliveries SET state='failed', lease=NULL, snapshot=NULL, "
                "failure_category='expired', error='ttl_elapsed' WHERE channel=? "
                "AND expires_ms <= ? AND (state='queued' OR (state='sending' AND due_ms <= ?)) "
                "RETURNING delivery_id", (channel, now, now)).fetchall()
            for entry in expired:
                self.append_locked('alert.failed', {'delivery_id': entry['delivery_id'],
                                                    'category': 'expired', 'error': 'ttl_elapsed'})
            row = self.conn.execute(
                "SELECT * FROM alert_deliveries WHERE channel = ? "
                "AND state IN ('queued','sending') "
                "AND due_ms <= ? ORDER BY due_ms LIMIT 1", (channel, now)).fetchone()
            if row is None:
                return None
            lease = uuid.uuid4().hex
            self.conn.execute("UPDATE alert_deliveries SET state = 'sending', lease = ?, "
                              "due_ms = ?, attempts = attempts + 1, last_attempt_ms = ? "
                              "WHERE delivery_id = ?",
                              (lease, now + LEASE_MS, now, row['delivery_id']))
            self.append_locked('alert.attempt', {'delivery_id': row['delivery_id'],
                                                 'attempt': row['attempts'] + 1})
            return {**dict(row), 'lease': lease, 'attempts': row['attempts'] + 1}

    def finish(self, delivery_id: str, lease: str, outcome: str, *, error: str = '',
               category: str = '', now_ms: int | None = None) -> bool:
        """Record one attempt's result; a retry past its expiry or attempt bound fails instead.

        ``category`` says why it did not go through: retryable, permanent, invalid, expired or
        exhausted. False when the lease is no longer this caller's (it expired and another
        worker took the row): that caller's result is stale and must not overwrite.
        """
        if outcome not in OUTCOMES:
            raise ValueError('invalid delivery outcome')
        now = wall_ms() if now_ms is None else now_ms
        with self.lock, self.conn:
            row = self.conn.execute("SELECT * FROM alert_deliveries WHERE delivery_id = ? "
                                     "AND state = 'sending' AND lease = ?",
                                     (delivery_id, lease)).fetchone()
            if row is None:
                return False
            if outcome == 'queued':
                if row['expires_ms'] is not None and now >= row['expires_ms']:
                    outcome, category = 'failed', 'expired'
                elif row['attempts'] >= MAX_ATTEMPTS:
                    outcome, category = 'failed', 'exhausted'
                else:
                    category = category or 'retryable'
            elif outcome == 'failed':
                category = category or 'permanent'
            elif outcome == 'quarantined':
                category = category or 'invalid'
            base = min(300_000, 1000 * 2 ** min(row['attempts'], 9))
            retry_ms = int(base * min(1.0, max(0.5, self._jitter())))
            self.conn.execute(
                "UPDATE alert_deliveries SET state = ?, lease = NULL, error = ?, due_ms = ?, "
                "accepted_ms = ?, failure_category = ?, "
                "snapshot = CASE WHEN ? IN ('provider_accepted', 'failed', 'cancelled', "
                "'quarantined') THEN NULL ELSE snapshot END WHERE delivery_id = ?",
                (outcome, error[:80], now + retry_ms,
                 now if outcome == 'provider_accepted' else None, category, outcome,
                 delivery_id))
            self.append_locked('alert.' + outcome, {'delivery_id': delivery_id,
                                                    'error': error[:80], 'category': category})
            return True

    def prune(self, before_ms: int) -> dict[str, int]:
        """Forget finished deliveries and decided intents older than ``before_ms``.

        Only terminal rows go, in one transaction with a journal record saying how many. The
        journal itself is never pruned here: its rows are the chain.
        """
        with self.lock, self.conn:
            deliveries = self.conn.execute(
                "DELETE FROM alert_deliveries WHERE state IN "
                "('provider_accepted', 'failed', 'cancelled', 'quarantined') "
                "AND coalesce(accepted_ms, last_attempt_ms, due_ms) < ?", (before_ms,)).rowcount
            intents = self.conn.execute(
                "DELETE FROM alert_intents WHERE state != 'pending' AND created_ms < ? "
                "AND NOT EXISTS (SELECT 1 FROM alert_deliveries d WHERE "
                "d.event_id = alert_intents.event_id AND d.state IN ('queued', 'sending'))",
                (before_ms,)).rowcount
            if deliveries or intents:
                self.append_locked('retention', {'deliveries': deliveries, 'intents': intents,
                                                 'before_ms': before_ms})
        return {'deliveries': deliveries, 'intents': intents}

    def quarantine_intent(self, event_id: str) -> None:
        with self.lock, self.conn:
            self.conn.execute("UPDATE alert_intents SET state = 'quarantined', reason = "
                              "'invalid_payload' WHERE event_id = ? AND state = 'pending'",
                              (event_id,))
            self.append_locked('alert.quarantined', {'event_id': event_id,
                                                     'error': 'invalid_payload'})

    def stats(self) -> dict[str, int]:
        with self.lock:
            stats = {r[0]: r[1] for r in self.conn.execute(
                "SELECT state, count(*) FROM alert_deliveries GROUP BY state")}
            stats['pending'] = self.conn.execute(
                "SELECT count(*) FROM alert_intents WHERE state = 'pending'").fetchone()[0]
            stats['quarantined_intents'] = self.conn.execute(
                "SELECT count(*) FROM alert_intents WHERE state = 'quarantined'").fetchone()[0]
            oldest = self.conn.execute(
                "SELECT min(i.created_ms) FROM alert_intents i WHERE i.state = 'pending' OR "
                "EXISTS (SELECT 1 FROM alert_deliveries d WHERE d.event_id = i.event_id "
                "AND d.state IN ('queued', 'sending'))").fetchone()[0]
            stats['oldest_age_ms'] = max(0, wall_ms() - oldest) if oldest else 0
            stats['database_bytes'] = (self.conn.execute('PRAGMA page_count').fetchone()[0]
                                        * self.conn.execute('PRAGMA page_size').fetchone()[0])
            return stats

    def verify(self, checkpoint: dict[str, Any] | None = None) -> dict[str, Any]:
        """A trusted off-node checkpoint is necessary to detect a rewritten/truncated suffix."""
        with self.lock:
            previous, sequence = '0' * 64, 0
            checkpoint_seen = checkpoint is None
            for row in self.conn.execute('SELECT * FROM security_journal ORDER BY sequence'):
                sequence += 1
                raw = canonical([sequence, row['kind'], row['recorded_ms'],
                                 row['payload'], previous])
                digest = hashlib.sha256(raw.encode()).hexdigest()
                if (row['sequence'] != sequence or row['previous_hash'] != previous
                        or row['hash'] != digest):
                    raise ValueError('journal integrity failure')
                previous = digest
                if checkpoint and sequence == checkpoint['sequence']:
                    if digest != checkpoint['hash']:
                        raise ValueError('checkpoint mismatch')
                    checkpoint_seen = True
            if not checkpoint_seen:
                raise ValueError('journal truncated before checkpoint')
            return {'sequence': sequence, 'hash': previous}
