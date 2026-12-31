"""The morning report: what the night brought, in a few lines, on the phone at seven.

A night guard hands over in the morning: who came, what was serious, whether every camera stayed
up, whether anything needs the owner. This does the same from the event history - locally, from
the threat levels and visits already recorded (pipeline/threat.py, pipeline/visits.py) - and sends
it like an alert, once a day at ``security.briefing_at``. It is stored as a ``daily_report`` event,
so it is in the event list too and the notification opens it.
"""

from __future__ import annotations

import json
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..core.clock import wall_ms
from ..core.types import Event, EventType, Severity
from ..obs.logging import get_logger
from ..pipeline.threat import rank, same_plate

if TYPE_CHECKING:
    from ..config.schema import SecurityConfig
    from ..storage.db import EventStore

log = get_logger("AI", "gorgona.ai.briefing")

REPORT_HOURS = 12  # seven in the morning looks back to seven in the evening
MAX_THREAT_LINES = 5
KINDS = {"person_detected": "person", "vehicle_detected": "vehicle", "animal_detected": "animal"}


@dataclass(slots=True)
class Report:
    since_ms: int
    until_ms: int
    title: str
    lines: list[str] = field(default_factory=list)
    highest: str = "none"

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    def to_metadata(self) -> dict[str, Any]:
        return {"title": self.title, "text": self.text, "lines": self.lines,
                "highest": self.highest, "since_ms": self.since_ms, "until_ms": self.until_ms}


def _clock(ms: int) -> str:
    return time.strftime("%H:%M", time.localtime(ms / 1000))


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def build_report(store: EventStore, security: SecurityConfig, *, until_ms: int | None = None,
                 hours: float = REPORT_HOURS,
                 health: list[dict[str, Any]] | None = None) -> Report:
    """The report for the ``hours`` before ``until_ms`` (now), from the stored events."""
    until = until_ms if until_ms is not None else wall_ms()
    since = until - int(hours * 3600 * 1000)
    rows = store.search(terms=(), since_ms=since, until_ms=until, limit=5001)
    truncated = len(rows) > 5000
    rows = rows[:5000]
    rows.sort(key=lambda r: r["started_wall_ms"])

    sightings = [r for r in rows if r["type"] in KINDS]
    kinds = Counter(KINDS[r["type"]] for r in sightings)
    visits = {r.get("visit_id") or r["event_id"] for r in sightings}
    lines = [f"{_clock(since)}-{_clock(until)} · " + (
        f"{_plural(len(visits), 'visit')}: " + ", ".join(
            _plural(kinds[k], "person" if k == "person" else k).replace("persons", "people")
            for k in ("person", "vehicle", "animal") if kinds[k])
        if sightings else "no visits recorded")]
    if truncated:
        lines.append("Partial report, limited to the latest 5000 events.")
    if rows:
        lines.append(f"Recorded events from {_clock(rows[0]['started_wall_ms'])}"
                     f" to {_clock(rows[-1]['started_wall_ms'])}.")

    threats = []
    for row in rows:
        threat = (row.get("metadata") or {}).get("threat") or {}
        if rank(threat.get("level", "none")) >= rank("medium"):
            threats.append((row, threat))
    highest = max((t["level"] for _, t in threats), key=rank, default="none")
    if threats:
        for row, threat in threats[:MAX_THREAT_LINES]:
            reasons = " · ".join(threat.get("reasons") or [])
            lines.append(f"{_clock(row['started_wall_ms'])} {row['camera_name']}: "
                         f"{threat['level'].upper()} — {reasons}")
        if len(threats) > MAX_THREAT_LINES:
            lines.append(f"…and {len(threats) - MAX_THREAT_LINES} more in the event list")
    else:
        lines.append("No threats in the reviewed records.")

    household: Counter[str] = Counter()
    strangers: set[str] = set()
    for row in sightings:
        for obj in (row.get("metadata") or {}).get("objects") or []:
            plate = obj.get("plate") if isinstance(obj, dict) else None
            if not plate:
                continue
            known = next((k for k in security.known_plates if same_plate(plate, k.plate)), None)
            if known is not None:
                household[known.name or known.plate] += 1
            else:
                strangers.add(str(plate))
    if household or strangers:
        parts = []
        if household:
            parts.append("household: " + ", ".join(f"{name} ({n}x)"
                                                   for name, n in household.items()))
        if strangers:
            parts.append("unknown plates: " + ", ".join(sorted(strangers)[:6]))
        lines.append("Cars — " + "; ".join(parts))

    drops = Counter(r["camera_name"] for r in rows if r["type"] == "camera_offline")
    tamper = Counter(r["camera_name"] for r in rows
                     if r["type"] in ("camera_moved", "camera_obstructed"))
    if drops:
        lines.append("Cameras lost: " + ", ".join(f"{c} ({_plural(n, 'time')})"
                                                  for c, n in drops.most_common()))
    lines.append("Camera continuity unverified by the event log.")
    if tamper:
        lines.append("Camera moved or covered: " + ", ".join(
            f"{c} ({n}x)" for c, n in tamper.most_common()))

    for item in health or []:
        # Real trouble only: "unknown" is a check that has not run yet since a restart.
        if item.get("status") in ("degraded", "down") and item.get("name", "").startswith(
                ("backup:", "alert:webpush", "remote:")):
            lines.append(f"Needs you: {item['name']} — {item.get('detail', '')}")

    if highest == "none":
        title = "Overnight: no event data" if not rows else "Overnight: no recorded threats"
    else:
        title = (f"Overnight: {_plural(len(threats), 'threat')}"
                 f" (highest {highest.upper()})")
    if truncated:
        title += " (partial)"
    return Report(since, until, title, lines, highest)


def report_event(report: Report) -> Event:
    """The report as an event: in the list, and what the notification opens."""
    serious = rank(report.highest) >= rank("high")
    return Event(camera_id="system", camera_name="GORGONA", type=EventType.DAILY_REPORT,
                 severity=Severity.HIGH if serious else Severity.WARNING,
                 started_wall_ms=report.until_ms, metadata=report.to_metadata(), status="closed")


class BriefingScheduler:
    """Sends the report once a day at ``security.briefing_at``, and not twice after a restart."""

    def __init__(self, store: EventStore, security: Any, send: Any, state_path: Path,
                 health: Any = None) -> None:
        self._store = store
        self._security = security  # service/security.py: its config holds the time
        self._send = send  # callable(Event) -> None
        self._state_path = state_path
        self._health = health
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="briefing", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _last_date(self) -> str:
        try:
            return str(json.loads(self._state_path.read_text(encoding="utf-8")).get("date", ""))
        except (OSError, ValueError):
            return ""

    def due(self, now: time.struct_time) -> bool:
        config = self._security.config
        if not config.briefing:
            return False
        today = time.strftime("%Y-%m-%d", now)
        return time.strftime("%H:%M", now) >= config.briefing_at and self._last_date() != today

    def run_once(self, now: time.struct_time | None = None) -> Event | None:
        now = now or time.localtime()
        if not self.due(now):
            return None
        health = self._health() if self._health else None
        report = build_report(self._store, self._security.config, health=health)
        event = report_event(report)
        self._store.insert(event, created_wall_ms=event.started_wall_ms)
        self._state_path.write_text(json.dumps({"date": time.strftime("%Y-%m-%d", now)}),
                                    encoding="utf-8")
        self._send(event)
        log.info("morning report sent: %s", report.title)
        return event

    def _run(self) -> None:
        while not self._stop.wait(30):
            try:
                self.run_once()
            except Exception as exc:  # a failed report must not stop the scheduler
                log.warning("morning report failed: %s", exc)
