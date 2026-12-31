"""Append-only decision and correction ledger on the event store's SQLite transaction."""

from __future__ import annotations

import json
import math
import re
import sqlite3
import threading
import uuid
from typing import Any

from ..brain.records import CorrectionRecord, CorrectionReview, DecisionRecord, decision_id
from ..core.types import Event
from ..version import __version__
from .delivery import DeliveryJournal

_HASH = re.compile(r"[0-9a-f]{64}\Z")
_LABEL = re.compile(r"[a-z][a-z0-9_ -]{0,63}\Z")
MAX_CROP_BYTES = 96 * 1024
MAX_LOCAL_CROP_BUFFER = 64 * 1024 * 1024

SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_decisions (
 decision_id TEXT PRIMARY KEY, event_id TEXT NOT NULL, camera_id TEXT NOT NULL,
 kind TEXT NOT NULL CHECK (kind IN ('event', 'threat')), label TEXT NOT NULL,
 raw_confidence REAL NOT NULL CHECK (raw_confidence BETWEEN 0 AND 1),
 evidence_sha256 TEXT, model_version TEXT NOT NULL, rules_version TEXT NOT NULL,
 agent_version TEXT NOT NULL, context_json TEXT NOT NULL, created_wall_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ai_decisions_event ON ai_decisions(event_id, kind);
CREATE TABLE IF NOT EXISTS ai_corrections (
 correction_id TEXT PRIMARY KEY, decision_id TEXT NOT NULL REFERENCES ai_decisions(decision_id),
 corrected_label TEXT NOT NULL, note TEXT NOT NULL, actor TEXT NOT NULL,
 share_for_learning INTEGER NOT NULL CHECK (share_for_learning IN (0, 1)),
 created_wall_ms INTEGER NOT NULL, crop_sha256 TEXT,
 validation_status TEXT NOT NULL
    CHECK (validation_status IN ('unreviewed', 'validated', 'rejected'))
);
CREATE INDEX IF NOT EXISTS idx_ai_corrections_decision
    ON ai_corrections(decision_id, created_wall_ms);
CREATE TABLE IF NOT EXISTS ai_correction_media (
 correction_id TEXT PRIMARY KEY REFERENCES ai_corrections(correction_id),
 crop_jpeg BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS ai_correction_receipts (
    correction_id TEXT PRIMARY KEY REFERENCES ai_corrections(correction_id),
    delivered_wall_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS ai_correction_rejections (
    correction_id TEXT PRIMARY KEY REFERENCES ai_corrections(correction_id),
    status TEXT NOT NULL CHECK (status IN ('invalid', 'conflict')),
    rejected_wall_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS ai_correction_reviews (
 review_id TEXT PRIMARY KEY,
 correction_id TEXT NOT NULL REFERENCES ai_corrections(correction_id),
 status TEXT NOT NULL CHECK (status IN ('validated', 'rejected')),
 actor TEXT NOT NULL, note TEXT NOT NULL,
 created_wall_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ai_correction_reviews_correction
    ON ai_correction_reviews(correction_id, created_wall_ms);
"""

# This ledger is append-only. Use insertion order even after a wall-clock rollback.
VALIDATED_DATASET_QUERY = (
    "SELECT c.correction_id, c.corrected_label, c.note, c.created_wall_ms, "
    "d.decision_id, d.event_id, d.camera_id, d.kind, d.label AS original_label, "
    "d.raw_confidence, d.evidence_sha256, d.model_version, d.rules_version, "
    "d.agent_version, e.snapshot_path, r.status AS review_status "
    "FROM ai_corrections c JOIN ai_decisions d ON d.decision_id = c.decision_id "
    "JOIN events e ON e.event_id = d.event_id "
    "JOIN ai_correction_reviews r ON r.review_id = "
    "(SELECT rr.review_id FROM ai_correction_reviews rr "
    "WHERE rr.correction_id = c.correction_id "
    "ORDER BY rr.rowid DESC LIMIT 1) "
    "WHERE r.status = 'validated' ORDER BY c.correction_id"
)


class DecisionLedger:
    def __init__(self, conn: sqlite3.Connection, lock: threading.Lock,
                 journal: DeliveryJournal) -> None:
        self._conn = conn
        self._lock = lock
        self._journal = journal
        with lock, conn:
            conn.executescript(SCHEMA)

    def _record_locked(self, record: DecisionRecord) -> None:
        """The caller already holds the event transaction and lock."""
        if not math.isfinite(record.raw_confidence):
            raise ValueError("decision confidence must be finite")
        if record.evidence_sha256 is not None and not _HASH.fullmatch(record.evidence_sha256):
            raise ValueError("invalid evidence digest")
        cursor = self._conn.execute(
            "INSERT OR IGNORE INTO ai_decisions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (record.decision_id, record.event_id, record.camera_id, record.kind, record.label,
             record.raw_confidence, record.evidence_sha256, record.model_version,
             record.rules_version, record.agent_version,
             json.dumps(record.context, ensure_ascii=False, allow_nan=False),
             record.created_wall_ms),
        )
        if cursor.rowcount:
            self._journal.append_locked("ai.decision", {
                "decision_id": record.decision_id, "event_id": record.event_id,
                "kind": record.kind, "label": record.label,
                "evidence_sha256": record.evidence_sha256,
                "model_version": record.model_version, "rules_version": record.rules_version,
            })

    def record_event_locked(self, event: Event, created_wall_ms: int) -> None:
        context = {"event_type": event.type.value, "zone": event.zone,
                   "track_id": event.track_id,
                   "evidence_format": event.metadata.get("evidence_format")}
        digest = event.metadata.get("evidence_sha256")
        self._record_locked(DecisionRecord(
            decision_id(event.event_id, "event"), event.event_id, event.camera_id, "event",
            event.object_class or event.type.value,
            max(0.0, min(1.0, event.confidence)),
            digest if isinstance(digest, str) else None,
            event.metadata.get("model_version") or self._journal.context["model_version"],
            event.metadata.get("rules_version") or self._journal.context["rules_version"],
            __version__, context, created_wall_ms))

    def record_threat_locked(self, event_id: str, level: str,
                             metadata: dict[str, Any]) -> None:
        row = self._conn.execute(
            "SELECT camera_id, confidence, started_wall_ms FROM events WHERE event_id = ?",
            (event_id,)).fetchone()
        if row is None:
            return
        source = self._conn.execute(
            "SELECT evidence_sha256, model_version, rules_version FROM ai_decisions "
            "WHERE decision_id = ?",
            (decision_id(event_id, "event"),)).fetchone()
        threat = metadata.get("threat")
        threat = threat if isinstance(threat, dict) else {}
        self._record_locked(DecisionRecord(
            decision_id(event_id, "threat"), event_id, row["camera_id"], "threat", level,
            max(0.0, min(1.0, float(row["confidence"] or 0))),
            source[0] if source else None,
            source[1] if source else self._journal.context["model_version"],
            source[2] if source else self._journal.context["rules_version"],
            __version__, {"score": threat.get("score"), "mode": threat.get("mode"),
                          "role": threat.get("role"), "kind": threat.get("kind")},
            int(row["started_wall_ms"])))

    @staticmethod
    def _decision(row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        result["context"] = json.loads(result.pop("context_json"))
        return result

    def get(self, identifier: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ai_decisions WHERE decision_id = ?", (identifier,)).fetchone()
        return self._decision(row) if row else None

    def ensure_for_event_locked(self, event_id: str) -> None:
        """Lazily recover a reviewable decision for events written before this ledger existed."""
        row = self._conn.execute("SELECT * FROM events WHERE event_id = ?", (event_id,)).fetchone()
        if row is None:
            raise KeyError("event not found")
        try:
            metadata = json.loads(row["metadata"] or "{}")
        except (TypeError, ValueError):
            metadata = {}
        metadata = metadata if isinstance(metadata, dict) else {}
        digest = metadata.get("evidence_sha256")
        digest = digest if isinstance(digest, str) and _HASH.fullmatch(digest) else None
        keys = row.keys()
        model = row["model_version"] if "model_version" in keys else None
        rules = row["rules_version"] if "rules_version" in keys else None
        common = (model or "unverified", rules or "unversioned", "legacy",
                  int(row["started_wall_ms"]))
        self._record_locked(DecisionRecord(
            decision_id(event_id, "event"), event_id, row["camera_id"], "event",
            row["object_class"] or row["type"],
            max(0.0, min(1.0, float(row["confidence"] or 0))), digest,
            common[0], common[1], common[2],
            {"event_type": row["type"], "zone": row["zone"],
             "track_id": row["track_id"],
             "evidence_format": metadata.get("evidence_format")}, common[3]))
        threat = metadata.get("threat")
        threat = threat if isinstance(threat, dict) else {}
        level = (row["threat_level"] if "threat_level" in keys else None) or threat.get("level")
        if isinstance(level, str) and level:
            self._record_locked(DecisionRecord(
                decision_id(event_id, "threat"), event_id, row["camera_id"], "threat",
                level, max(0.0, min(1.0, float(row["confidence"] or 0))), digest,
                common[0], common[1], common[2],
                {"score": threat.get("score"), "mode": threat.get("mode"),
                 "role": threat.get("role"), "kind": threat.get("kind")}, common[3]))

    def ensure_for_event(self, event_id: str) -> None:
        with self._lock, self._conn:
            self.ensure_for_event_locked(event_id)

    def for_event(self, event_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ai_decisions WHERE event_id = ? ORDER BY created_wall_ms, kind",
                (event_id,)).fetchall()
        return [self._decision(row) for row in rows]

    def append_correction(self, record: CorrectionRecord,
                          crop_jpeg: bytes | None = None) -> bool:
        with self._lock, self._conn:
            return self.append_correction_locked(record, crop_jpeg)

    def append_correction_locked(self, record: CorrectionRecord,
                                 crop_jpeg: bytes | None = None) -> bool:
        """Caller holds the EventStore lock and transaction."""
        if not _LABEL.fullmatch(record.corrected_label) or len(record.note) > 500:
            raise ValueError("invalid correction")
        try:
            uuid.UUID(record.correction_id)
        except ValueError as exc:
            raise ValueError("invalid correction ID") from exc
        existing = self._conn.execute(
            "SELECT * FROM ai_corrections WHERE correction_id = ?",
            (record.correction_id,)).fetchone()
        values = (record.correction_id, record.decision_id, record.corrected_label,
                  record.note, record.actor, int(record.share_for_learning),
                  record.created_wall_ms, record.crop_sha256, record.validation_status)
        if existing:
            if (tuple(existing)[:6] == values[:6]
                    and tuple(existing)[7:] == values[7:]):
                return False
            raise ValueError("correction ID already used for different data")
        if record.share_for_learning:
            if (crop_jpeg is None or not 0 < len(crop_jpeg) <= MAX_CROP_BYTES
                    or crop_jpeg[:3] != b"\xff\xd8\xff"
                    or record.crop_sha256 is None or not _HASH.fullmatch(record.crop_sha256)):
                raise ValueError("central correction requires a bounded JPEG crop and digest")
            import hashlib

            if hashlib.sha256(crop_jpeg).hexdigest() != record.crop_sha256:
                raise ValueError("crop digest mismatch")
        elif crop_jpeg is not None or record.crop_sha256 is not None:
            raise ValueError("local correction must not include cloud media")
        original = self._conn.execute(
            "SELECT event_id FROM ai_decisions WHERE decision_id = ?",
            (record.decision_id,)).fetchone()
        if original is None:
            raise KeyError("decision not found")
        if crop_jpeg is not None:
            current = self._conn.execute(
                "SELECT coalesce(sum(length(crop_jpeg)), 0) FROM ai_correction_media"
            ).fetchone()[0]
            if current + len(crop_jpeg) > MAX_LOCAL_CROP_BUFFER:
                raise OverflowError("central learning media buffer is full")
        self._conn.execute("INSERT INTO ai_corrections VALUES (?,?,?,?,?,?,?,?,?)", values)
        if crop_jpeg is not None:
            self._conn.execute("INSERT INTO ai_correction_media VALUES (?,?)",
                               (record.correction_id, crop_jpeg))
        self._journal.append_locked("ai.correction", {
            "correction_id": record.correction_id,
            "decision_id": record.decision_id, "event_id": original["event_id"],
            "corrected_label": record.corrected_label,
            "share_for_learning": record.share_for_learning,
        })
        return True

    def corrections_for(self, decision: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ai_corrections WHERE decision_id = ? "
                "ORDER BY created_wall_ms, correction_id", (decision,)).fetchall()
        return [dict(row) | {"share_for_learning": bool(row["share_for_learning"])}
                for row in rows]

    def pending_reviews(self, limit: int = 50) -> list[dict[str, Any]]:
        """Owner queue; a review remains an immutable, separate decision."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT c.correction_id, c.corrected_label, c.note, c.created_wall_ms, "
                "d.event_id, d.kind, d.label AS original_label "
                "FROM ai_corrections c JOIN ai_decisions d ON d.decision_id = c.decision_id "
                "WHERE NOT EXISTS (SELECT 1 FROM ai_correction_reviews r "
                "WHERE r.correction_id = c.correction_id) "
                "ORDER BY c.created_wall_ms DESC, c.correction_id DESC LIMIT ?",
                (max(1, min(limit, 50)),)).fetchall()
        return [dict(row) for row in rows]

    def get_correction(self, identifier: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ai_corrections WHERE correction_id = ?", (identifier,)
            ).fetchone()
        return dict(row) if row else None

    def append_review(self, record: CorrectionReview) -> bool:
        """Keep each review immutable; a later review can supersede an earlier one."""
        try:
            uuid.UUID(record.review_id)
        except ValueError as exc:
            raise ValueError("invalid review ID") from exc
        if record.status not in ("validated", "rejected") or not record.actor:
            raise ValueError("invalid review status or actor")
        if len(record.note) > 500 or record.created_wall_ms <= 0:
            raise ValueError("invalid review note or timestamp")
        values = (record.review_id, record.correction_id, record.status, record.actor,
                  record.note, record.created_wall_ms)
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT * FROM ai_correction_reviews WHERE review_id = ?",
                (record.review_id,)).fetchone()
            if existing:
                if tuple(existing)[:5] == values[:5]:
                    return False
                raise ValueError("review ID already used for different data")
            if self._conn.execute(
                "SELECT 1 FROM ai_corrections WHERE correction_id = ?",
                (record.correction_id,)).fetchone() is None:
                raise KeyError("correction not found")
            self._conn.execute("INSERT INTO ai_correction_reviews VALUES (?,?,?,?,?,?)", values)
            self._journal.append_locked("ai.correction.review", {
                "review_id": record.review_id, "correction_id": record.correction_id,
                "status": record.status,
            })
        return True

    def reviews_for(self, correction: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ai_correction_reviews WHERE correction_id = ? "
                "ORDER BY rowid", (correction,)).fetchall()
        return [dict(row) for row in rows]

    def validated_dataset_rows(self) -> list[dict[str, Any]]:
        """Local curation input; only the latest human review may admit a correction."""
        with self._lock:
            rows = self._conn.execute(VALIDATED_DATASET_QUERY).fetchall()
        return [dict(row) for row in rows]

    def pending_for_cloud(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT c.*, d.event_id, d.camera_id, d.kind, d.label AS original_label, "
                "d.raw_confidence, d.evidence_sha256, d.model_version, d.rules_version, "
                "d.agent_version, m.crop_jpeg FROM ai_corrections c "
                "JOIN ai_decisions d ON d.decision_id = c.decision_id "
                "JOIN ai_correction_media m ON m.correction_id = c.correction_id "
                "LEFT JOIN ai_correction_receipts r ON r.correction_id = c.correction_id "
                "LEFT JOIN ai_correction_rejections x ON x.correction_id = c.correction_id "
                "WHERE c.share_for_learning = 1 AND r.correction_id IS NULL "
                "AND x.correction_id IS NULL "
                "ORDER BY c.created_wall_ms LIMIT ?", (max(1, min(10, limit)),)
            ).fetchall()
        return [dict(row) for row in rows]

    def cloud_backlog(self) -> dict[str, int]:
        """Report queue size without reading private JPEG bytes on every status poll."""
        with self._lock:
            row = self._conn.execute(
                "SELECT count(*), coalesce(sum(length(m.crop_jpeg)), 0), "
                "count(x.correction_id) FROM ai_correction_media m "
                "LEFT JOIN ai_correction_rejections x ON x.correction_id = m.correction_id"
            ).fetchone()
        return {"pending": int(row[0]) - int(row[2]), "bytes": int(row[1]),
                "rejected": int(row[2])}

    def reject_cloud(self, correction_id: str, status: str, rejected_wall_ms: int) -> None:
        """Retain a refused crop for review without letting it block later uploads."""
        if status not in ("invalid", "conflict"):
            raise ValueError("only permanent correction refusals can be quarantined")
        with self._lock, self._conn:
            if self._conn.execute(
                "SELECT 1 FROM ai_correction_media WHERE correction_id = ?",
                (correction_id,),
            ).fetchone() is None:
                raise KeyError("correction media not found")
            self._conn.execute(
                "INSERT OR IGNORE INTO ai_correction_rejections VALUES (?,?,?)",
                (correction_id, status, rejected_wall_ms),
            )

    def ack_cloud(self, correction_ids: list[str], delivered_wall_ms: int) -> int:
        accepted = 0
        with self._lock, self._conn:
            for identifier in correction_ids:
                if not isinstance(identifier, str):
                    continue
                row = self._conn.execute(
                    "SELECT 1 FROM ai_correction_media WHERE correction_id = ?",
                    (identifier,)).fetchone()
                if row is None:
                    continue
                self._conn.execute(
                    "INSERT OR IGNORE INTO ai_correction_receipts VALUES (?,?)",
                    (identifier, delivered_wall_ms))
                self._conn.execute(
                    "DELETE FROM ai_correction_media WHERE correction_id = ?", (identifier,))
                accepted += 1
        return accepted
