"""SQLite event store (single-file, WAL, crash-safe).

Thread-safe via one shared connection guarded by a lock (writes are short; WAL lets the dashboard
read concurrently). Evidence files live on disk; this table holds the metadata and paths.

Durability settings, stated rather than left to defaults: WAL journal; synchronous=FULL, so a
committed event survives a power cut; a busy timeout of ``BUSY_TIMEOUT_S`` for another process
holding the write lock (the loops that write retry after it); the default WAL auto-checkpoint
(1000 pages); a quick integrity check on every open, reported, never repaired silently. No
foreign keys are declared, so none are enforced. When the disk is full a write raises: the camera
pipeline then alerts from memory (pipeline/engine.py) instead of losing the event.

Every event carries an envelope (schema version, node, site, the node's sequence number, boot,
monotonic receive time, rules and model versions), numbered in the transaction that stores it.
"""

from __future__ import annotations

import builtins
import contextlib
import json
import math
import sqlite3
import threading
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ..brain.records import CorrectionRecord
from ..core.clock import monotonic, wall_ms
from ..core.types import Event, EventType, Severity
from ..obs.logging import get_logger
from .decisions import DecisionLedger
from .delivery import SCHEMA as DELIVERY_SCHEMA
from .delivery import DeliveryJournal
from .node import SCHEMA as NODE_SCHEMA
from .node import NodeState

log = get_logger("STORAGE", "gorgona.storage.db")

BUSY_TIMEOUT_S = 10.0
ENVELOPE_VERSION = 1
MAX_CLOUD_PENDING = 1000
_ENVELOPE_COLUMNS = {"schema_version": "INTEGER", "node_id": "TEXT", "site_id": "TEXT",
                     "sequence": "INTEGER", "boot_id": "TEXT", "received_monotonic_ms": "INTEGER",
                     "rules_version": "TEXT", "model_version": "TEXT"}

THREAT_LEVELS = ("none", "low", "medium", "high", "critical")  # as pipeline/threat.py assigns them

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    event_id       TEXT PRIMARY KEY,
    camera_id      TEXT NOT NULL,
    camera_name    TEXT NOT NULL,
    type           TEXT NOT NULL,
    severity       TEXT NOT NULL,
    status         TEXT NOT NULL,
    started_wall_ms INTEGER NOT NULL,
    ended_wall_ms  INTEGER,
    confidence     REAL NOT NULL DEFAULT 0,
    object_class   TEXT,
    track_id       INTEGER,
    zone           TEXT,
    bbox           TEXT,
    snapshot_path  TEXT,
    clip_path      TEXT,
    before_path    TEXT,
    after_path     TEXT,
    metadata       TEXT,
    created_wall_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_started ON events(started_wall_ms DESC);
CREATE INDEX IF NOT EXISTS idx_events_directory ON events(event_id COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_events_cam     ON events(camera_id);
CREATE INDEX IF NOT EXISTS idx_events_type    ON events(type);
CREATE INDEX IF NOT EXISTS idx_events_sev     ON events(severity);

-- Places the owner marked as a false alarm. Coordinates are fractions of the frame, so a rule
-- keeps matching whatever resolution the analysis stream happens to run at.
CREATE TABLE IF NOT EXISTS suppression_rules (
    rule_id         TEXT PRIMARY KEY,
    camera_id       TEXT NOT NULL,
    kind            TEXT NOT NULL,
    label           TEXT,
    x1              REAL NOT NULL,
    y1              REAL NOT NULL,
    x2              REAL NOT NULL,
    y2              REAL NOT NULL,
    source_event_id TEXT,
    reason          TEXT,
    created_wall_ms INTEGER NOT NULL,
    expires_wall_ms INTEGER
);
CREATE INDEX IF NOT EXISTS idx_suppression_cam ON suppression_rules(camera_id);

-- The owner's word on an event's threat level: "not a threat" / "a threat". With what the event
-- was - camera, kind, place, mode, hour - so that like events can be weighed by it.
CREATE TABLE IF NOT EXISTS feedback (
    event_id        TEXT PRIMARY KEY,
    camera_id       TEXT NOT NULL,
    kind            TEXT NOT NULL,
    role            TEXT NOT NULL,
    mode            TEXT NOT NULL,
    hour            INTEGER NOT NULL,
    verdict         TEXT NOT NULL,
    created_wall_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_feedback_cam ON feedback(camera_id);
"""

FEEDBACK_COLUMNS = ("event_id", "camera_id", "kind", "role", "mode", "hour", "verdict",
                    "created_wall_ms")

_RULE_COLUMNS = ("rule_id", "camera_id", "kind", "label", "x1", "y1", "x2", "y2",
                 "source_event_id", "reason", "created_wall_ms", "expires_wall_ms")

_CLOUD_SCHEMA = """
CREATE TABLE IF NOT EXISTS cloud_sequence (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    revision INTEGER NOT NULL
);
INSERT OR IGNORE INTO cloud_sequence VALUES (1, 0);
CREATE TABLE IF NOT EXISTS cloud_outbox (
    event_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    deleted INTEGER NOT NULL,
    payload TEXT NOT NULL,
    queued_wall_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cloud_revision ON cloud_outbox(revision);
CREATE TABLE IF NOT EXISTS cloud_local_only (
    event_id TEXT PRIMARY KEY,
    legacy INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS cloud_snapshot_progress (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    sent INTEGER NOT NULL DEFAULT 0,
    interrupted INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO cloud_snapshot_progress (singleton) VALUES (1);
CREATE TABLE IF NOT EXISTS cloud_reconcile_state (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    mode TEXT NOT NULL CHECK (mode IN ('normal', 'overflow', 'snapshot')),
    epoch TEXT,
    floor INTEGER,
    begun INTEGER NOT NULL DEFAULT 0,
    cursor TEXT NOT NULL DEFAULT ''
);
INSERT OR IGNORE INTO cloud_reconcile_state (singleton, mode) VALUES (1, 'normal');
CREATE TABLE IF NOT EXISTS cloud_rejections (
    event_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    deleted INTEGER NOT NULL,
    payload TEXT NOT NULL,
    queued_wall_ms INTEGER NOT NULL,
    rejected_wall_ms INTEGER NOT NULL,
    reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cloud_request_usage (
    day_utc TEXT PRIMARY KEY,
    requests INTEGER NOT NULL CHECK (requests >= 0)
);
"""

# Only detector class names, never arbitrary descriptions, OCR or user-provided metadata.
_CLOUD_LABELS = frozenset({
    "person", "face", "hand", "head", "car", "truck", "bus", "motorcycle", "bicycle",
    "dog", "cat", "bird", "horse", "sheep", "cow", "bear", "backpack", "handbag", "suitcase",
})


def _cloud_confidence(value: Any) -> float:
    if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value):
        return round(max(0.0, min(1.0, float(value))), 4)
    return 0.0


def _cloud_projection(row: dict[str, Any]) -> dict[str, Any]:
    """An allowlist, not a filtered event dump: private evidence never leaves the PC here."""
    metadata = row.get("metadata")
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except (ValueError, TypeError):
            metadata = {}
    metadata = metadata if isinstance(metadata, dict) else {}
    objects = metadata.get("objects")
    objects = objects if isinstance(objects, list) else []
    safe_objects = [
        {"label": obj["label"], "confidence": _cloud_confidence(obj.get("confidence"))}
        for obj in objects[:100]
        if isinstance(obj, dict) and isinstance(obj.get("label"), str)
        and obj["label"] in _CLOUD_LABELS
    ]
    end = row.get("ended_wall_ms")
    # A clock correction may precede the start. Keep the source untouched and the end unknown.
    if end is not None and end < row["started_wall_ms"]:
        end = None
    return {
        "camera_id": row["camera_id"],
        "type": row["type"],
        "severity": row["severity"],
        "status": row.get("status") if row.get("status") in ("active", "closed") else "closed",
        "started_wall_ms": row["started_wall_ms"],
        "ended_wall_ms": end,
        "confidence": _cloud_confidence(row.get("confidence")),
        "object_class": row.get("object_class")
        if row.get("object_class") in _CLOUD_LABELS else None,
        "objects": safe_objects,
        "threat_level": row.get("threat_level")
        if row.get("threat_level") in THREAT_LEVELS else None,
        "has_snapshot": bool(row.get("snapshot_path")),
        "has_clip": bool(row.get("clip_path")),
    }


def search_text(camera_name: str | None, zone: str | None, object_class: str | None,
                metadata: dict[str, Any] | None) -> str:
    """Everything someone might type to find this event, as one lower-case line.

    The camera, the class, and the local description with its colours and plates are kept beside
    the row and matched with LIKE: a household keeps
    thousands of events, not millions, so a full-text index would add machinery and buy nothing.
    """
    meta = metadata if isinstance(metadata, dict) else {}
    parts: list[Any] = [camera_name, zone, object_class, meta.get("summary"),
                        meta.get("ai_summary")]
    for obj in meta.get("objects") or []:
        if isinstance(obj, dict):
            parts += [obj.get(key) for key in ("label", "colour", "upper", "lower", "plate")]
    details = meta.get("ai_details")
    if isinstance(details, dict):
        for key in ("people", "vehicles"):
            parts += list(details.get(key) or [])
        parts.append(details.get("notes"))
    return " ".join(p for p in parts if isinstance(p, str) and p).lower()


def _like(term: str) -> str:
    """A LIKE pattern matching the term anywhere, with its own wildcards taken literally."""
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


class EventStore:
    def __init__(self, db_path: Path, *, cloud_sync: bool = False,
                 delivery_context: dict[str, str] | None = None,
                 busy_timeout_s: float = BUSY_TIMEOUT_S) -> None:
        self._lock = threading.Lock()
        self._cloud_sync = cloud_sync
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False,
                                     timeout=busy_timeout_s)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_s * 1000)}")
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=FULL")
            self.integrity = self._quick_check()
            self._conn.executescript(_SCHEMA)
            self._conn.executescript(DELIVERY_SCHEMA)
            self._conn.executescript(NODE_SCHEMA)
            self._conn.commit()
            self._searchable = self._ensure_search_column()
            self._has_visits = self._ensure_column("visit_id", "idx_events_visit")
            self._has_threat = self._ensure_column("threat_level", "idx_events_threat")
            self._has_envelope = self._ensure_envelope()
            self._prepare_cloud_locked()
        self.delivery = DeliveryJournal(self._conn, self._lock, context=delivery_context)
        self.node = NodeState(self._conn, self._lock, self.delivery)
        self.decisions = DecisionLedger(self._conn, self._lock, self.delivery)

    def _quick_check(self) -> str:
        """SQLite's quick integrity check: "ok", or what it found. Reported, never repaired."""
        try:
            result = str(self._conn.execute("PRAGMA quick_check").fetchone()[0])
        except sqlite3.DatabaseError as exc:
            result = f"{type(exc).__name__}: {exc}"
        if result != "ok":
            log.error("event database integrity check failed: %s", result[:200])
        return result

    def _ensure_envelope(self) -> bool:
        """The envelope columns, added to older databases. A failure costs the envelope only."""
        try:
            columns = {r["name"] for r in self._conn.execute("PRAGMA table_info(events)")}
            for name, kind in _ENVELOPE_COLUMNS.items():
                if name not in columns:
                    self._conn.execute(f"ALTER TABLE events ADD COLUMN {name} {kind}")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_events_sequence ON events(sequence)")
            self._conn.commit()
        except sqlite3.Error as exc:
            log.error("event envelope is unavailable: %s", exc)
            return False
        return True

    def _envelope_locked(self, event_id: str) -> dict[str, Any]:
        """The envelope for an event; one already stored keeps its number, boot and time."""
        stored = self._conn.execute(
            "SELECT sequence, boot_id, received_monotonic_ms FROM events WHERE event_id = ?",
            (event_id,)).fetchone()
        context = self.delivery.context
        envelope: dict[str, Any] = {
            "schema_version": ENVELOPE_VERSION, "node_id": context["node_id"],
            "site_id": context["site_id"], "rules_version": context["rules_version"],
            "model_version": context["model_version"]}
        if stored is not None and stored["sequence"] is not None:
            envelope.update(sequence=stored["sequence"], boot_id=stored["boot_id"],
                            received_monotonic_ms=stored["received_monotonic_ms"])
        else:
            envelope.update(sequence=self.node.next_sequence_locked(), boot_id=self.node.boot_id,
                            received_monotonic_ms=int(monotonic() * 1000))
        return envelope

    def backup_to(self, path: Path) -> dict[str, Any]:
        """A consistent online copy (SQLite backup API), integrity-checked after it is made."""
        path.parent.mkdir(parents=True, exist_ok=True)
        target = sqlite3.connect(str(path))
        try:
            with self._lock:
                self._conn.backup(target)
            check = str(target.execute("PRAGMA integrity_check").fetchone()[0])
            events = int(target.execute("SELECT count(*) FROM events").fetchone()[0])
        finally:
            target.close()
        return {"path": str(path), "integrity": check, "events": events}

    def _prepare_cloud_locked(self) -> None:
        """Never include local-only history in an automatic snapshot, even after downtime."""
        tables = {row[0] for row in self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        if not self._cloud_sync and "cloud_outbox" not in tables:
            return
        # Initialize consent metadata in the same transaction as its schema. On an interrupted
        # first start a committed, empty allowlist would otherwise leak pre-existing history.
        self._conn.executescript("BEGIN IMMEDIATE;\n" + _CLOUD_SCHEMA)
        with self._conn:
            if "cloud_outbox" not in tables:
                self._conn.execute("INSERT OR IGNORE INTO cloud_local_only(event_id) "
                                   "SELECT event_id FROM events")
            elif "cloud_snapshot_progress" not in tables:
                # Legacy nodes did not distinguish acknowledged rows from never-shared history.
                # Continue their known deltas, but do not infer consent to a full replacement.
                self._conn.execute(
                    "INSERT OR IGNORE INTO cloud_local_only(event_id, legacy) "
                    "SELECT event_id, 1 FROM events WHERE event_id NOT IN "
                    "(SELECT event_id FROM cloud_outbox WHERE deleted = 0)")
                self._conn.execute(
                    "UPDATE cloud_snapshot_progress SET interrupted = 1 WHERE EXISTS ("
                    "SELECT 1 FROM cloud_reconcile_state WHERE mode <> 'normal') OR EXISTS ("
                    "SELECT 1 FROM cloud_outbox WHERE deleted = 0 AND event_id NOT IN "
                    "(SELECT event_id FROM events))")
            if not self._cloud_sync:
                # Only this connection is offline. No network or new outbox entries.
                self._conn.execute(
                    "CREATE TEMP TRIGGER cloud_offline_insert AFTER INSERT ON events BEGIN "
                    "INSERT OR IGNORE INTO cloud_local_only(event_id) VALUES (new.event_id); END")
                for action in ("UPDATE", "DELETE"):
                    self._conn.execute(
                        f"CREATE TEMP TRIGGER cloud_offline_{action} AFTER {action} ON events "
                        "WHEN NOT EXISTS (SELECT 1 FROM cloud_local_only "
                        "WHERE event_id = old.event_id AND legacy = 0) BEGIN "
                        "UPDATE cloud_snapshot_progress SET interrupted = 1; END")
                return
            self._conn.execute("DELETE FROM cloud_local_only WHERE NOT EXISTS "
                               "(SELECT 1 FROM events WHERE events.event_id = "
                               "cloud_local_only.event_id)")
            interrupted = self._conn.execute(
                "SELECT interrupted FROM cloud_snapshot_progress").fetchone()[0]
            pending = self._conn.execute("SELECT COUNT(*) FROM cloud_outbox").fetchone()[0]
            if interrupted:
                # Fence every previous revision, including a pre-upgrade partial snapshot.
                self._conn.execute("UPDATE cloud_sequence SET revision = revision + 1")
                self._conn.execute("UPDATE cloud_snapshot_progress SET interrupted = 0")
                self._cloud_overflow_locked()
            elif pending > MAX_CLOUD_PENDING:
                self._cloud_overflow_locked()

    def _queue_cloud_locked(self, event_id: str, *, deleted: bool = False,
                            camera_id: str | None = None) -> None:
        """Called only inside the event write's lock AND transaction. No network or files."""
        if not self._cloud_sync:
            return
        if self._conn.execute("SELECT 1 FROM cloud_local_only WHERE event_id = ?",
                              (event_id,)).fetchone():
            if deleted:
                self._conn.execute("DELETE FROM cloud_local_only WHERE event_id = ?", (event_id,))
            return
        if deleted:
            if camera_id is None:
                return
            payload = {"camera_id": camera_id}
        else:
            row = self._conn.execute(
                "SELECT * FROM events WHERE event_id = ?", (event_id,)
            ).fetchone()
            if row is None:
                return
            payload = _cloud_projection(dict(row))
        self._conn.execute("UPDATE cloud_sequence SET revision = revision + 1 WHERE singleton = 1")
        revision = self._conn.execute("SELECT revision FROM cloud_sequence").fetchone()[0]
        mode = self._conn.execute(
            "SELECT mode FROM cloud_reconcile_state WHERE singleton = 1").fetchone()[0]
        if mode == "overflow":
            return
        self._conn.execute(
            "INSERT INTO cloud_outbox (event_id, revision, deleted, payload, queued_wall_ms) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(event_id) DO UPDATE SET "
            "revision = excluded.revision, deleted = excluded.deleted, payload = excluded.payload",
            (event_id, revision, int(deleted), json.dumps(payload, allow_nan=False), wall_ms()),
        )
        pending = self._conn.execute("SELECT COUNT(*) FROM cloud_outbox").fetchone()[0]
        if pending > MAX_CLOUD_PENDING:
            self._cloud_overflow_locked()

    def _cloud_overflow_locked(self) -> None:
        """Keep the authoritative events; a fenced snapshot will rebuild their cloud mirror."""
        self._conn.execute("UPDATE cloud_reconcile_state SET mode = 'overflow', "
                           "epoch = NULL, floor = NULL, begun = 0, cursor = '' "
                           "WHERE singleton = 1")
        self._conn.execute("DELETE FROM cloud_outbox")

    def cloud_reconcile_start(self) -> dict[str, Any] | None:
        if not self._cloud_sync:
            return None
        with self._lock, self._conn:
            state = self._conn.execute(
                "SELECT mode, epoch, floor, begun, cursor FROM cloud_reconcile_state "
                "WHERE singleton = 1"
            ).fetchone()
            if state["mode"] == "normal":
                return None
            if self._conn.execute(
                    "SELECT 1 FROM cloud_local_only WHERE legacy = 1 LIMIT 1").fetchone():
                return {"requires_consent": True}
            if state["mode"] == "overflow":
                epoch = str(uuid.uuid4())
                self._conn.execute("UPDATE cloud_snapshot_progress SET sent = 0")
                floor = int(self._conn.execute(
                    "SELECT revision FROM cloud_sequence WHERE singleton = 1").fetchone()[0])
                self._conn.execute(
                    "UPDATE cloud_reconcile_state SET mode = 'snapshot', epoch = ?, floor = ?, "
                    "begun = 0, cursor = '' WHERE singleton = 1", (epoch, floor),
                )
                return {"epoch": epoch, "floor": floor, "begun": False, "cursor": ""}
            return {"epoch": state["epoch"], "floor": state["floor"],
                    "begun": bool(state["begun"]), "cursor": state["cursor"]}

    def cloud_reconcile_mark_begun(self, epoch: str) -> bool:
        if not self._cloud_sync:
            return False
        with self._lock, self._conn:
            return bool(self._conn.execute(
                "UPDATE cloud_reconcile_state SET begun = 1 WHERE singleton = 1 "
                "AND mode = 'snapshot' AND epoch = ?", (epoch,),
            ).rowcount)

    def cloud_snapshot_page(self, epoch: str, limit: int = 32
                            ) -> tuple[list[dict[str, Any]], str] | None:
        """Read current retained events by key; concurrent changes enter the delta outbox."""
        if not self._cloud_sync:
            return None
        with self._lock:
            state = self._conn.execute(
                "SELECT mode, epoch, floor, cursor FROM cloud_reconcile_state WHERE singleton = 1"
            ).fetchone()
            if state["mode"] != "snapshot" or state["epoch"] != epoch:
                return None
            rows = self._conn.execute(
                "SELECT * FROM events WHERE event_id > ? AND event_id NOT IN "
                "(SELECT event_id FROM cloud_local_only) ORDER BY event_id LIMIT ?",
                (state["cursor"], max(1, min(100, limit))),
            ).fetchall()
        items = [{"event_id": row["event_id"], "revision": state["floor"],
                  "deleted": False, "payload": _cloud_projection(dict(row))} for row in rows]
        return items, rows[-1]["event_id"] if rows else state["cursor"]

    def cloud_snapshot_advance(self, epoch: str, cursor: str, sent: int = 1) -> bool:
        if not self._cloud_sync:
            return False
        with self._lock, self._conn:
            advanced = bool(self._conn.execute(
                "UPDATE cloud_reconcile_state SET cursor = ? WHERE singleton = 1 "
                "AND mode = 'snapshot' AND epoch = ? AND cursor < ?",
                (cursor, epoch, cursor),
            ).rowcount)
            if advanced:
                self._conn.execute("UPDATE cloud_snapshot_progress SET sent = sent + ?", (sent,))
            return advanced

    def cloud_snapshot_finish_count(self, epoch: str, cursor: str) -> int | None:
        """Authorize only a complete pass. Never hold SQLite locks over an HTTP request."""
        with self._lock:
            row = self._conn.execute(
                "SELECT sent FROM cloud_snapshot_progress JOIN cloud_reconcile_state "
                "USING (singleton) WHERE mode = 'snapshot' AND epoch = ? AND cursor = ? "
                "AND begun = 1 AND NOT EXISTS (SELECT 1 FROM events WHERE event_id > ? "
                "AND event_id NOT IN (SELECT event_id FROM cloud_local_only))",
                (epoch, cursor, cursor)).fetchone()
            return int(row[0]) if row else None

    def cloud_snapshot_restart(self, epoch: str) -> None:
        """Invalidate a mismatched snapshot only if it is still the active one."""
        if not self._cloud_sync:
            return
        with self._lock, self._conn:
            if self._conn.execute(
                    "UPDATE cloud_sequence SET revision = revision + 1 WHERE EXISTS ("
                    "SELECT 1 FROM cloud_reconcile_state WHERE mode = 'snapshot' AND epoch = ?)",
                    (epoch,)).rowcount:
                self._cloud_overflow_locked()

    def cloud_reconcile_done(self, epoch: str) -> bool:
        if not self._cloud_sync:
            return False
        with self._lock, self._conn:
            return bool(self._conn.execute(
                "UPDATE cloud_reconcile_state SET mode = 'normal', cursor = '' "
                "WHERE singleton = 1 AND mode = 'snapshot' AND epoch = ?",
                (epoch,),
            ).rowcount)

    def cloud_pending(self, limit: int = 32) -> builtins.list[dict[str, Any]]:
        """A bounded, detached snapshot; callers may do network I/O after this returns."""
        if not self._cloud_sync:
            return []
        with self._lock:
            if self._conn.execute(
                "SELECT mode FROM cloud_reconcile_state WHERE singleton = 1"
            ).fetchone()[0] != "normal":
                return []
            rows = self._conn.execute(
                "SELECT event_id, revision, deleted, payload FROM cloud_outbox "
                "ORDER BY revision LIMIT ?", (max(1, min(100, limit)),)
            ).fetchall()
        return [{"event_id": row["event_id"], "revision": row["revision"],
                 "deleted": bool(row["deleted"]), "payload": json.loads(row["payload"])}
                for row in rows]

    def cloud_request_slot(self, day_utc: str, daily_limit: int) -> bool:
        """Reserve one attempt before sending; failed HTTP calls still consume the pilot budget."""
        if not self._cloud_sync or daily_limit < 1:
            return False
        with self._lock, self._conn:
            current = self._conn.execute(
                "SELECT requests FROM cloud_request_usage WHERE day_utc = ?",
                (day_utc,)).fetchone()
            if current is not None and current[0] >= daily_limit:
                return False
            self._conn.execute(
                "INSERT INTO cloud_request_usage (day_utc, requests) VALUES (?, 1) "
                "ON CONFLICT(day_utc) DO UPDATE SET requests = requests + 1",
                (day_utc,))
        return True

    def cloud_requests_today(self, day_utc: str) -> int:
        if not self._cloud_sync:
            return 0
        with self._lock:
            row = self._conn.execute(
                "SELECT requests FROM cloud_request_usage WHERE day_utc = ?",
                (day_utc,)).fetchone()
        return int(row[0]) if row else 0

    def cloud_ack(self, accepted: Sequence[dict[str, Any]]) -> int:
        """Do not discard newer enrichment or a deletion racing an in-flight upload."""
        if not self._cloud_sync:
            return 0
        removed = 0
        with self._lock, self._conn:
            for item in accepted:
                if (isinstance(item.get("event_id"), str)
                        and type(item.get("revision")) is int):
                    acknowledged = self._conn.execute(
                        "DELETE FROM cloud_outbox WHERE event_id = ? AND revision = ?",
                        (item["event_id"], item["revision"]),
                    ).rowcount
                    removed += acknowledged
                    if acknowledged:
                        self._conn.execute(
                            "DELETE FROM cloud_rejections WHERE event_id = ? AND revision < ?",
                            (item["event_id"], item["revision"]),
                        )
        return removed

    def cloud_reject(self, rejected: Sequence[dict[str, Any]], reason: str) -> int:
        """Quarantine only the in-flight revision; a newer write must remain queued."""
        if not self._cloud_sync or reason not in ("invalid", "http_400", "http_413"):
            return 0
        moved = 0
        with self._lock, self._conn:
            for item in rejected:
                if not (isinstance(item.get("event_id"), str)
                        and type(item.get("revision")) is int):
                    continue
                row = self._conn.execute(
                    "SELECT event_id, revision, deleted, payload, queued_wall_ms "
                    "FROM cloud_outbox WHERE event_id = ? AND revision = ?",
                    (item["event_id"], item["revision"]),
                ).fetchone()
                if row is None:
                    continue
                self._conn.execute(
                    "INSERT INTO cloud_rejections "
                    "(event_id, revision, deleted, payload, queued_wall_ms, "
                    "rejected_wall_ms, reason) VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(event_id) DO UPDATE SET "
                    "revision = excluded.revision, deleted = excluded.deleted, "
                    "payload = excluded.payload, queued_wall_ms = excluded.queued_wall_ms, "
                    "rejected_wall_ms = excluded.rejected_wall_ms, reason = excluded.reason "
                    "WHERE cloud_rejections.revision < excluded.revision",
                    (row["event_id"], row["revision"], row["deleted"], row["payload"],
                     row["queued_wall_ms"], wall_ms(), reason),
                )
                moved += self._conn.execute(
                    "DELETE FROM cloud_outbox WHERE event_id = ? AND revision = ?",
                    (row["event_id"], row["revision"]),
                ).rowcount
        return moved

    def cloud_retry_rejected(self, event_id: str) -> bool:
        """Explicitly retry a preserved refusal after its cause has been corrected."""
        if not self._cloud_sync:
            return False
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT event_id, revision, deleted, payload, queued_wall_ms "
                "FROM cloud_rejections WHERE event_id = ?", (event_id,),
            ).fetchone()
            if row is None:
                return False
            if not row["deleted"] and not self._conn.execute(
                    "SELECT 1 FROM events WHERE event_id = ? AND event_id NOT IN "
                    "(SELECT event_id FROM cloud_local_only)", (event_id,)).fetchone():
                return False
            inserted = self._conn.execute(
                "INSERT OR IGNORE INTO cloud_outbox "
                "(event_id, revision, deleted, payload, queued_wall_ms) "
                "VALUES (?, ?, ?, ?, ?)",
                (row["event_id"], row["revision"], row["deleted"], row["payload"],
                 row["queued_wall_ms"]),
            ).rowcount
            if inserted:
                self._conn.execute("DELETE FROM cloud_rejections WHERE event_id = ?",
                                   (event_id,))
            return bool(inserted)

    def cloud_backlog(self) -> dict[str, Any]:
        if not self._cloud_sync:
            return {"pending": 0, "oldest_age_s": 0.0, "rejected": 0, "mode": "off"}
        with self._lock:
            mode = self._conn.execute(
                "SELECT mode FROM cloud_reconcile_state WHERE singleton = 1"
            ).fetchone()[0]
            row = self._conn.execute(
                "SELECT COUNT(*) AS pending, MIN(queued_wall_ms) AS oldest FROM cloud_outbox"
            ).fetchone()
            rejected = self._conn.execute("SELECT COUNT(*) FROM cloud_rejections").fetchone()[0]
        age = max(0.0, (wall_ms() - row["oldest"]) / 1000) if row["oldest"] else 0.0
        return {"pending": row["pending"], "oldest_age_s": round(age, 1),
                "rejected": rejected, "mode": mode}

    def cloud_backfill(self) -> int:
        """Explicit opt-in export of current retained records. Never called at startup."""
        if not self._cloud_sync:
            return 0
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM cloud_local_only")
            rows = self._conn.execute("SELECT event_id FROM events").fetchall()
            for row in rows:
                self._queue_cloud_locked(row["event_id"])
        return len(rows)

    def _ensure_search_column(self) -> bool:
        """Add the search column to a database made before it existed, and fill it in.

        Also fills rows a build without the column wrote after a downgrade. A failure here costs
        search, never recording: the column is then left out of every write.
        """
        try:
            columns = {r["name"] for r in self._conn.execute("PRAGMA table_info(events)")}
            if "search_text" not in columns:
                self._conn.execute("ALTER TABLE events ADD COLUMN search_text TEXT")
            rows = self._conn.execute(
                "SELECT event_id, camera_name, zone, object_class, metadata FROM events "
                "WHERE search_text IS NULL"
            ).fetchall()
            updates = []
            for row in rows:
                try:
                    meta = json.loads(row["metadata"]) if row["metadata"] else {}
                except (json.JSONDecodeError, TypeError):
                    meta = {}
                text = search_text(row["camera_name"], row["zone"], row["object_class"], meta)
                updates.append((text, row["event_id"]))
            self._conn.executemany("UPDATE events SET search_text = ? WHERE event_id = ?",
                                   updates)
            self._conn.commit()
        except sqlite3.Error as exc:
            log.error("event search is unavailable: %s", exc)
            return False
        if updates:
            log.info("search: indexed %d existing event(s)", len(updates))
        return True

    def _ensure_column(self, name: str, index: str) -> bool:
        """A text column that came later (visits, threat levels), added to older databases.

        A failure costs that feature, never recording: the column is then left out of writes.
        """
        try:
            columns = {r["name"] for r in self._conn.execute("PRAGMA table_info(events)")}
            if name not in columns:
                self._conn.execute(f"ALTER TABLE events ADD COLUMN {name} TEXT")
            self._conn.execute(f"CREATE INDEX IF NOT EXISTS {index} ON events({name})")
            self._conn.commit()
        except sqlite3.Error as exc:
            log.error("%s is unavailable: %s", name, exc)
            return False
        return True

    def insert(self, ev: Event, created_wall_ms: int) -> None:
        row = ev.to_dict()
        if not self._has_visits:
            row.pop("visit_id", None)
        row["bbox"] = json.dumps(row["bbox"]) if row["bbox"] is not None else None
        if self._searchable:
            row["search_text"] = search_text(ev.camera_name, ev.zone, ev.object_class,
                                             ev.metadata)
        row["metadata"] = json.dumps(row["metadata"])
        row["created_wall_ms"] = created_wall_ms
        with self._lock, self._conn:
            # An event ID binds the immutable decision, alert intent and original observation.
            prior = self._conn.execute(
                "SELECT camera_id, type, started_wall_ms FROM events WHERE event_id = ?",
                (ev.event_id,)).fetchone()
            if prior is not None:
                if tuple(prior) != (ev.camera_id, ev.type.value, ev.started_wall_ms):
                    raise ValueError("event identity conflict")
                return  # A replay must never undo a later close, correction or enrichment.
            envelope = self._envelope_locked(ev.event_id) if self._has_envelope else {}
            if envelope:
                for key in ("model_version", "rules_version"):
                    if isinstance(ev.metadata.get(key), str) and ev.metadata[key]:
                        envelope[key] = ev.metadata[key]
            full = {**row, **envelope}
            cols = ", ".join(full.keys())
            ph = ", ".join(f":{k}" for k in full)
            self._conn.execute(f"INSERT INTO events ({cols}) VALUES ({ph})", full)
            self._queue_cloud_locked(ev.event_id)
            self.delivery.accept_locked(
                ev.to_dict(), created_wall_ms,
                {k: envelope[k] for k in ("sequence", "boot_id", "model_version", "rules_version")
                 if k in envelope})
            self.decisions.record_event_locked(ev, created_wall_ms)

    def update_paths(
        self,
        event_id: str,
        *,
        snapshot: str | None = None,
        clip: str | None = None,
        before: str | None = None,
        after: str | None = None,
        ended_wall_ms: int | None = None,
        status: str | None = None,
        recording_reason: str | None = None,
        original: dict[str, object] | None = None,
    ) -> None:
        sets: list[str] = []
        params: dict[str, Any] = {"event_id": event_id}
        for col, val in (
            ("snapshot_path", snapshot),
            ("clip_path", clip),
            ("before_path", before),
            ("after_path", after),
            ("ended_wall_ms", ended_wall_ms),
            ("status", status),
        ):
            if val is not None:
                sets.append(f"{col} = :{col}")
                params[col] = val
        if not sets:
            return
        with self._lock, self._conn:
            self._conn.execute(
                f"UPDATE events SET {', '.join(sets)} WHERE event_id = :event_id", params
            )
            if recording_reason is not None:
                self._merge_metadata_locked(event_id, {"recording_reason": recording_reason})
            if original is not None:
                self._merge_metadata_locked(event_id, {"original": original})
            self._queue_cloud_locked(event_id)

    def update_metadata(self, event_id: str, metadata: dict[str, Any]) -> None:
        """Replace an event's metadata - what a closer look added after the event was stored."""
        with self._lock, self._conn:
            self._update_metadata_locked(event_id, metadata)
            self._queue_cloud_locked(event_id)

    def merge_metadata(self, event_id: str, changes: dict[str, Any]) -> None:
        """Merge stage-owned keys under the same lock as operator feedback and cloud sync."""
        with self._lock, self._conn:
            self._merge_metadata_locked(event_id, changes)
            self._queue_cloud_locked(event_id)

    def _merge_metadata_locked(self, event_id: str, changes: dict[str, Any]) -> None:
        row = self._conn.execute(
            "SELECT metadata FROM events WHERE event_id = ?", (event_id,)
        ).fetchone()
        if row is not None:
            self._update_metadata_locked(event_id, {**json.loads(row[0] or "{}"), **changes})

    def _update_metadata_locked(self, event_id: str, metadata: dict[str, Any]) -> None:
        params: dict[str, Any] = {"metadata": json.dumps(metadata, ensure_ascii=False),
                                  "event_id": event_id}
        if self._searchable:
            # The plate and local closer-look details arrive here after the row was written.
            row = self._conn.execute(
                "SELECT camera_name, zone, object_class FROM events WHERE event_id = ?",
                (event_id,),
            ).fetchone()
            params["search_text"] = (search_text(row["camera_name"], row["zone"],
                                                 row["object_class"], metadata)
                                     if row else None)
            self._conn.execute(
                "UPDATE events SET metadata = :metadata, search_text = :search_text "
                "WHERE event_id = :event_id", params)
        else:
            self._conn.execute(
                "UPDATE events SET metadata = :metadata WHERE event_id = :event_id", params)

    def update_assessment(self, event_id: str, severity: str, level: str,
                          metadata: dict[str, Any]) -> None:
        """Store the threat assessment: the level, the severity it sets, and the reasons."""
        with self._lock, self._conn:
            self._merge_metadata_locked(event_id, {k: metadata[k] for k in ("threat", "visit_trail")
                                                    if k in metadata})
            if self._has_threat:
                self._conn.execute(
                    "UPDATE events SET severity = ?, threat_level = ? WHERE event_id = ?",
                    (severity, level, event_id))
            else:
                self._conn.execute("UPDATE events SET severity = ? WHERE event_id = ?",
                                   (severity, event_id))
            self.decisions.record_threat_locked(event_id, level, metadata)
            self._queue_cloud_locked(event_id)

    def hourly_counts(self, since_ms: int) -> dict[tuple[str, str, int], int]:
        """People, vehicles and animals per camera and hour of the day since ``since_ms``."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT camera_id, type, "
                "CAST(strftime('%H', started_wall_ms / 1000, 'unixepoch', 'localtime') AS INTEGER)"
                " AS hour, COUNT(*) AS n FROM events WHERE started_wall_ms >= ? AND type IN "
                "('person_detected', 'vehicle_detected', 'animal_detected') "
                "GROUP BY camera_id, type, hour", (since_ms,)).fetchall()
        return {(r["camera_id"], r["type"], int(r["hour"])): int(r["n"]) for r in rows}

    def close_interrupted(self, older_than_ms: int | None = None) -> int:
        """Recover prior boots at startup. A supplied cutoff retains the maintenance API."""
        with self._lock, self._conn:
            params: tuple[int | str, ...]
            if older_than_ms is not None:
                criterion, params = "started_wall_ms < ?", (older_than_ms,)
            elif self._has_envelope:
                criterion, params = "boot_id IS NOT ?", (self.node.boot_id,)
            else:
                criterion, params = "1", ()
            affected = self._conn.execute(
                "UPDATE events SET status = 'closed', "
                "ended_wall_ms = MAX(started_wall_ms, COALESCE(ended_wall_ms, ?)), "
                "metadata = CASE WHEN json_valid(metadata) "
                "THEN json_set(metadata, '$.interrupted', json('true')) ELSE metadata END "
                f"WHERE status = 'active' AND {criterion} RETURNING event_id",
                (wall_ms(), *params)).fetchall()
            for row in affected:
                self._queue_cloud_locked(row["event_id"])
            return len(affected)

    def owns_directory(self, event_id: str, suffix: str) -> bool:
        """A pre-upgrade directory may contain files from multiple events, even active ones."""
        if not suffix or suffix not in (event_id, event_id[:12]):
            return False
        with self._lock:
            if len(suffix) == 12:
                rows = self._conn.execute(
                    "SELECT event_id,status FROM events WHERE event_id COLLATE NOCASE >= ? "
                    "AND event_id COLLATE NOCASE < ? LIMIT 2", (suffix, suffix + "\uffff")
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT event_id,status FROM events WHERE event_id COLLATE NOCASE = ? LIMIT 2",
                    (suffix,)).fetchall()
            return len(rows) == 1 and tuple(rows[0]) == (event_id, "closed")

    def retention_page(
        self, severity: str, cutoff: int, cursor: tuple[int, str] | None,
    ) -> list[dict[str, Any]]:
        """Keyset pagination stays stable when the preceding page is deleted."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT event_id, started_wall_ms, snapshot_path, before_path, "
                "after_path, clip_path FROM events WHERE severity = ? AND status = 'closed' "
                "AND started_wall_ms < ? AND (started_wall_ms, event_id) > (?, ?) "
                "ORDER BY started_wall_ms, event_id LIMIT 500",
                (severity, cutoff, *(cursor or (-1, "")))).fetchall()
        return [dict(row) for row in rows]

    def list(
        self,
        *,
        camera_id: str | None = None,
        type: str | None = None,
        severity: str | None = None,
        min_confidence: float = 0.0,
        day: str | None = None,
        limit: int = 100,
        offset: int = 0,
        oldest_first: bool = False,
        min_threat: str | None = None,
    ) -> list[dict[str, Any]]:
        where, params = self._filters(camera_id, type, severity, min_confidence, day)
        self._threat_filter(where, params, min_threat)
        return self._select(where, params, limit, offset, oldest_first)

    def search(
        self,
        *,
        terms: Sequence[Sequence[str]] = (),
        camera_id: str | None = None,
        type: str | None = None,
        severity: str | None = None,
        min_confidence: float = 0.0,
        day: str | None = None,
        since_ms: int | None = None,
        until_ms: int | None = None,
        limit: int = 100,
        offset: int = 0,
        min_threat: str | None = None,
    ) -> builtins.list[dict[str, Any]]:
        """Events matching the filters and every group of ``terms``.

        Each group is a set of alternatives - ("grey", "silver") - of which one must appear in
        what was written about the event. An event nothing was written about (a camera going
        offline) matches no words at all, but is still found by the filters alone.
        """
        where, params = self._filters(camera_id, type, severity, min_confidence, day)
        self._threat_filter(where, params, min_threat)
        if since_ms is not None:
            where.append("started_wall_ms >= :since")
            params["since"] = since_ms
        if until_ms is not None:
            where.append("started_wall_ms < :until")
            params["until"] = until_ms
        groups = [[t.lower() for t in group if t] for group in terms]
        groups = [g for g in groups if g]
        if groups and not self._searchable:
            return []
        for i, group in enumerate(groups):
            alternatives = []
            for j, term in enumerate(group):
                params[f"t{i}_{j}"] = _like(term)
                alternatives.append(f"search_text LIKE :t{i}_{j} ESCAPE '\\'")
            where.append("(" + " OR ".join(alternatives) + ")")
        return self._select(where, params, limit, offset, False)

    def _threat_filter(self, where: builtins.list[str], params: dict[str, Any],
                       min_threat: str | None) -> None:
        """Only events assessed at ``min_threat`` or above ("Threats only" in the events tab)."""
        if not min_threat or min_threat not in THREAT_LEVELS:
            return
        if not self._has_threat:
            where.append("0")
            return
        levels = THREAT_LEVELS[THREAT_LEVELS.index(min_threat):]
        names = [f":threat{i}" for i in range(len(levels))]
        where.append(f"threat_level IN ({', '.join(names)})")
        params.update({name[1:]: level for name, level in zip(names, levels, strict=True)})

    @staticmethod
    def _filters(camera_id: str | None, type: str | None, severity: str | None,
                 min_confidence: float, day: str | None) -> tuple[builtins.list[str],
                                                                  dict[str, Any]]:
        where = ["confidence >= :minc"]
        params: dict[str, Any] = {"minc": min_confidence}
        if camera_id:
            where.append("camera_id = :camera_id")
            params["camera_id"] = camera_id
        if type:
            where.append("type = :type")
            params["type"] = type
        if severity:
            where.append("severity = :severity")
            params["severity"] = severity
        if day:
            where.append("date(started_wall_ms/1000, 'unixepoch', 'localtime') = :day")
            params["day"] = day
        return where, params

    def _select(self, where: builtins.list[str], params: dict[str, Any], limit: int,
                offset: int, oldest_first: bool) -> builtins.list[dict[str, Any]]:
        params = dict(params, limit=limit, offset=offset)
        sql = (
            f"SELECT * FROM events WHERE {' AND '.join(where)} "
            f"ORDER BY started_wall_ms {'ASC' if oldest_first else 'DESC'} "
            "LIMIT :limit OFFSET :offset"
        )
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def phone_events(
        self, cameras: tuple[str, ...], section: str, offset: int, limit: int
    ) -> builtins.list[dict[str, Any]]:
        """Read a page without fetching metadata, filenames or notification payloads."""
        if not cameras:
            return []
        clause = {
            "events": "",
            "clips": "AND clip_path IS NOT NULL AND clip_path != ''",
            "alerts": "AND severity IN ('warning', 'high', 'critical')",
        }[section]
        slots = ",".join("?" for _ in cameras)
        query = (
            "SELECT event_id, camera_id, type, severity, started_wall_ms, confidence, "
            "coalesce(clip_path != '', 0) AS has_clip FROM events "
            f"WHERE camera_id IN ({slots}) {clause} "
            "ORDER BY started_wall_ms DESC, event_id DESC LIMIT ? OFFSET ?"
        )
        with self._lock:
            rows = self._conn.execute(query, (*cameras, limit, offset)).fetchall()
        return [dict(row) for row in rows]

    def list_visit(self, visit_id: str) -> builtins.list[dict[str, Any]]:
        """The events of one visit, first to last."""
        if not self._has_visits or not visit_id:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE visit_id = ? ORDER BY started_wall_ms LIMIT 100",
                (visit_id,),
            ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def get(self, event_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM events WHERE event_id = ?", (event_id,)
            ).fetchone()
        return self._row_to_dict(row) if row else None

    def counts_today(self, camera_id: str | None = None) -> dict[str, int]:
        sql = (
            "SELECT type, COUNT(*) c FROM events WHERE "
            "date(started_wall_ms/1000,'unixepoch','localtime') = date('now','localtime')"
        )
        params: list[Any] = []
        if camera_id:
            sql += " AND camera_id = ?"
            params.append(camera_id)
        sql += " GROUP BY type"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return {r["type"]: r["c"] for r in rows}

    def delete_older_than(
        self, wall_ms_cutoff: int, severities: builtins.list[str]
    ) -> builtins.list[dict[str, Any]]:
        """Delete events of the given severities older than the cutoff; return their rows (so the
        caller can remove evidence files)."""
        qmarks = ", ".join("?" for _ in severities)
        with self._lock, self._conn:
            rows = self._conn.execute(
                f"SELECT * FROM events WHERE started_wall_ms < ? AND severity IN ({qmarks})",
                [wall_ms_cutoff, *severities],
            ).fetchall()
            self._conn.execute(
                f"DELETE FROM events WHERE started_wall_ms < ? AND severity IN ({qmarks})",
                [wall_ms_cutoff, *severities],
            )
            for row in rows:
                self._queue_cloud_locked(row["event_id"], deleted=True, camera_id=row["camera_id"])
        return [self._row_to_dict(r) for r in rows]

    def total_count(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])

    def journal(self, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        """One entry in the hash-chained security journal, in its own transaction."""
        with self._lock, self._conn:
            return self.delivery.append_locked(kind, payload)

    def delete_event(self, event_id: str) -> None:
        """Delete exactly the event whose evidence retention has removed."""
        with self._lock, self._conn:
            row = (self._conn.execute("SELECT camera_id FROM events WHERE event_id = ?",
                                      (event_id,)).fetchone() if self._cloud_sync else None)
            self._conn.execute("DELETE FROM events WHERE event_id = ?", [event_id])
            if row is not None:
                self._queue_cloud_locked(event_id, deleted=True, camera_id=row["camera_id"])

    # -- places the owner marked as false alarms ------------------------------------------
    def mark_false_alarm(self, event_id: str, reason: str,
                         rule: dict[str, Any] | None) -> tuple[str | None, bool]:
        """Commit rule and owner metadata together, even across concurrent API requests."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute("SELECT metadata FROM events WHERE event_id=?",
                                     (event_id,)).fetchone()
            if row is None:
                raise KeyError(event_id)
            metadata = json.loads(row[0] or "{}")
            now = wall_ms()
            existing = metadata.get("suppression_rule_id")
            if existing and self._conn.execute(
                "SELECT 1 FROM suppression_rules WHERE rule_id=? AND "
                "(expires_wall_ms IS NULL OR expires_wall_ms>?)", (existing, now)
            ).fetchone():
                return existing, False
            if existing:
                self._conn.execute("DELETE FROM suppression_rules WHERE rule_id=?", (existing,))
                metadata.pop("suppression_rule_id", None)
            metadata.update(false_alarm=True, false_alarm_at=now)
            if reason:
                metadata["false_alarm_reason"] = reason
            if rule:
                cols = ", ".join(_RULE_COLUMNS)
                ph = ", ".join(f":{k}" for k in _RULE_COLUMNS)
                self._conn.execute(f"INSERT INTO suppression_rules ({cols}) VALUES ({ph})", rule)
                metadata["suppression_rule_id"] = rule["rule_id"]
            self._update_metadata_locked(event_id, metadata)
            self._queue_cloud_locked(event_id)
            return metadata.get("suppression_rule_id"), True

    def add_suppression_rule(self, rule: dict[str, Any]) -> None:
        row = {column: rule.get(column) for column in _RULE_COLUMNS}
        cols = ", ".join(row)
        ph = ", ".join(f":{k}" for k in row)
        with self._lock:
            self._conn.execute(f"INSERT OR REPLACE INTO suppression_rules ({cols}) VALUES ({ph})",
                               row)
            self._conn.commit()

    # -- the owner's verdicts on threat levels ---------------------------------------------
    def set_feedback(self, row: dict[str, Any]) -> None:
        """Record (or replace) the owner's verdict on one event."""
        values = {k: row[k] for k in FEEDBACK_COLUMNS}
        cols = ", ".join(FEEDBACK_COLUMNS)
        marks = ", ".join(f":{k}" for k in FEEDBACK_COLUMNS)
        with self._lock:
            self._conn.execute(f"INSERT OR REPLACE INTO feedback ({cols}) VALUES ({marks})",
                               values)
            self._conn.commit()

    def clear_feedback(self, event_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM feedback WHERE event_id = ?", (event_id,))
            self._conn.commit()

    def apply_feedback(self, event_id: str, row: dict[str, Any] | None,
                       metadata: dict[str, Any], correction: CorrectionRecord) -> bool:
        """Change the compatibility view and append the audit record atomically."""
        with self._lock, self._conn:
            self.decisions.ensure_for_event_locked(event_id)
            if row is None:
                self._conn.execute("DELETE FROM feedback WHERE event_id = ?", (event_id,))
            else:
                values = {key: row[key] for key in FEEDBACK_COLUMNS}
                cols = ", ".join(FEEDBACK_COLUMNS)
                marks = ", ".join(f":{key}" for key in FEEDBACK_COLUMNS)
                self._conn.execute(
                    f"INSERT OR REPLACE INTO feedback ({cols}) VALUES ({marks})", values)
            current = self._conn.execute("SELECT metadata FROM events WHERE event_id=?",
                                         (event_id,)).fetchone()
            if current is None:
                raise KeyError(event_id)
            fresh = json.loads(current[0] or "{}")
            if row is None:
                fresh.pop("feedback", None)
            else:
                fresh["feedback"] = metadata["feedback"]
            self._update_metadata_locked(event_id, fresh)
            applied = self.decisions.append_correction_locked(correction)
            self._queue_cloud_locked(event_id)
            return applied

    def feedback_for(self, camera_id: str, since_ms: int) -> builtins.list[dict[str, Any]]:
        """This camera's verdicts since ``since_ms``: what like events are weighed against."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM feedback WHERE camera_id = ? AND created_wall_ms >= ?",
                (camera_id, since_ms)).fetchall()
        return [dict(r) for r in rows]

    def list_suppression_rules(self, camera_id: str | None = None) -> builtins.list[dict[str, Any]]:
        sql = "SELECT * FROM suppression_rules"
        params: builtins.list[Any] = []
        if camera_id:
            sql += " WHERE camera_id = ?"
            params.append(camera_id)
        sql += " ORDER BY created_wall_ms DESC"
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def delete_suppression_rule(self, rule_id: str) -> dict[str, Any] | None:
        """Forget one rule. Returns it, so the caller can tell the camera it belongs to."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT * FROM suppression_rules WHERE rule_id = ?", (rule_id,)
            ).fetchone()
            if row is None:
                return None
            self._conn.execute("DELETE FROM suppression_rules WHERE rule_id = ?", (rule_id,))
            event_id = row["source_event_id"]
            source = self._conn.execute(
                "SELECT metadata FROM events WHERE event_id=?", (event_id,)).fetchone()
            if source:
                metadata = json.loads(source[0] or "{}")
                if metadata.get("suppression_rule_id") == rule_id:
                    for key in ("false_alarm", "false_alarm_at", "false_alarm_reason",
                                "suppression_rule_id"):
                        metadata.pop(key, None)
                    self._update_metadata_locked(event_id, metadata)
                    self._queue_cloud_locked(event_id)
        return dict(row)

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d.pop("search_text", None)  # an index, not something to show
        if d.get("bbox"):
            with contextlib.suppress(json.JSONDecodeError, TypeError):
                d["bbox"] = json.loads(d["bbox"])
        if d.get("metadata"):
            try:
                d["metadata"] = json.loads(d["metadata"])
            except (json.JSONDecodeError, TypeError):
                d["metadata"] = {}
        return d

    def close(self) -> None:
        with self._lock:
            self._conn.close()


# Convenience for validating enum values coming from the API filter params.
VALID_TYPES = {e.value for e in EventType}
VALID_SEVERITIES = {s.value for s in Severity}
