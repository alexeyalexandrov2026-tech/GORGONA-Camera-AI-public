"""This node's chronology: the event sequence, its boots, and what the clock did.

Evidence needs an order that the wall clock cannot give: the clock can be set back, by hand or by
a bad time server, and a laptop sleeps. Every accepted event takes the next number of one sequence
kept in the database, in the same transaction that stores it, so the order stands even when the
times do not. Every start of the service is a boot with its own id; one that never recorded a
clean stop ended in a crash, a kill or a power loss, and a boot that begins earlier than the last
moment the previous one was seen alive means the clock went back. Both are written to the security
journal - never used to rewrite a time already stored.

The EventStore owns the connection and the lock; nothing here does network or file I/O.
"""

from __future__ import annotations

import sqlite3
import threading
import uuid
from typing import Any

from .delivery import DeliveryJournal

SCHEMA = """
CREATE TABLE IF NOT EXISTS node_sequence (
 singleton INTEGER PRIMARY KEY CHECK(singleton = 1), value INTEGER NOT NULL
);
INSERT OR IGNORE INTO node_sequence VALUES (1, 0);
CREATE TABLE IF NOT EXISTS node_boots (
 boot_id TEXT PRIMARY KEY, started_wall_ms INTEGER NOT NULL,
 last_seen_wall_ms INTEGER NOT NULL, clean_stop INTEGER NOT NULL DEFAULT 0
);
"""

ROLLBACK_TOLERANCE_MS = 5_000  # a boot this much before the last run was seen: clock went back


class NodeState:
    def __init__(self, conn: sqlite3.Connection, lock: threading.Lock,
                 journal: DeliveryJournal) -> None:
        self.conn = conn
        self.lock = lock
        self.journal = journal
        # Tools that open the database (the examiner, the CLI) never begin a boot, so they cannot
        # be mistaken for a service that crashed. Only the supervisor calls begin() and end().
        self.boot_id = uuid.uuid4().hex
        self.begun = False

    def next_sequence_locked(self) -> int:
        """The next event number. Caller holds the EventStore lock and transaction."""
        self.conn.execute("UPDATE node_sequence SET value = value + 1 WHERE singleton = 1")
        return int(self.conn.execute("SELECT value FROM node_sequence").fetchone()[0])

    def begin(self, now_ms: int) -> dict[str, Any]:
        """Record this start; report an unclean end of the last one, or a clock set back."""
        findings: dict[str, Any] = {"boot_id": self.boot_id}
        with self.lock, self.conn:
            previous = self.conn.execute(
                "SELECT * FROM node_boots ORDER BY rowid DESC LIMIT 1").fetchone()
            self.conn.execute("INSERT INTO node_boots VALUES (?, ?, ?, 0)",
                              (self.boot_id, now_ms, now_ms))
            if previous is not None and not previous["clean_stop"]:
                findings["unclean_shutdown"] = previous["boot_id"]
                self.journal.append_locked("node.unclean_shutdown", {
                    "previous_boot_id": previous["boot_id"],
                    "last_seen_wall_ms": previous["last_seen_wall_ms"]})
            if (previous is not None
                    and now_ms < previous["last_seen_wall_ms"] - ROLLBACK_TOLERANCE_MS):
                back = previous["last_seen_wall_ms"] - now_ms
                findings["clock_rollback_ms"] = back
                self.journal.append_locked("clock.rollback", {"at": "boot", "by_ms": back})
            counter = int(self.conn.execute("SELECT value FROM node_sequence").fetchone()[0])
            highest = self._highest_event_sequence_locked()
            if highest > counter:
                # The counter is behind the events it numbered: a restored or edited database.
                findings["sequence_reset"] = {"counter": counter, "highest": highest}
                self.conn.execute("UPDATE node_sequence SET value = ? WHERE singleton = 1",
                                  (highest,))
                self.journal.append_locked("sequence.reset",
                                           {"counter": counter, "highest": highest})
            self.journal.append_locked("node.boot", {"boot_id": self.boot_id,
                                                     "started_wall_ms": now_ms})
        self.begun = True
        return findings

    def seen(self, now_ms: int) -> None:
        """Still alive at ``now_ms``: what the next boot compares its clock with."""
        if not self.begun:
            return
        with self.lock, self.conn:
            self.conn.execute(
                "UPDATE node_boots SET last_seen_wall_ms = max(last_seen_wall_ms, ?) "
                "WHERE boot_id = ?", (now_ms, self.boot_id))

    def record_clock(self, kind: str, delta_ms: int) -> None:
        """The wall clock jumped while running (obs/timeguard.py): into the journal."""
        with self.lock, self.conn:
            self.journal.append_locked(f"clock.{kind}", {"at": "running", "by_ms": delta_ms,
                                                          "boot_id": self.boot_id})

    def end(self, now_ms: int) -> None:
        if not self.begun:
            return
        with self.lock, self.conn:
            self.conn.execute(
                "UPDATE node_boots SET clean_stop = 1, "
                "last_seen_wall_ms = max(last_seen_wall_ms, ?) WHERE boot_id = ?",
                (now_ms, self.boot_id))
            self.journal.append_locked("node.stop", {"boot_id": self.boot_id})
        self.begun = False

    def _highest_event_sequence_locked(self) -> int:
        try:
            row = self.conn.execute("SELECT max(sequence) FROM events").fetchone()
        except sqlite3.OperationalError:  # an events table without the column yet
            return 0
        return int(row[0] or 0)
