"""Event metadata to the cloud feed: a bounded, retrying sender over the SQLite outbox.

The PC stays the record. storage/db.py writes every change of an event into ``cloud_outbox`` in
the same transaction as the change itself; this thread takes a detached batch, posts it to the
Cloudflare Worker and removes exactly the revisions the Worker answered for. A newer version
queued while a batch was in flight is kept and goes next, so the cloud always ends on the latest
one. Only the allowlisted projection travels here: no pictures, paths, plates or descriptions.

The Worker answers every item: "applied", "stale" (the cloud already has a newer revision) or
"invalid" (it can never be accepted). A refused revision is retained in a local quarantine;
anything unanswered stays queued.
"""

from __future__ import annotations

import base64
import json
import random
import secrets
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..core.clock import monotonic, wall_ms
from ..core.errors import GorgonaError
from ..obs.health import HEALTH, Status
from ..obs.logging import get_logger, register_secret
from ..obs.metrics import METRICS
from ..storage.db import EventStore
from .config import CloudSyncConfig

log = get_logger("STORAGE", "gorgona.cloud.sync")

SYNC_PATH = "/v1/sync"
RECONCILE_PATH = "/v1/reconcile/"
CORRECTIONS_PATH = "/v1/corrections"
# An empty batch now and then, so the cloud can show when the PC was last heard from.
HEARTBEAT_S = 60.0
# What the Worker accepts in one request; a larger batch is split before it is sent.
MAX_BODY = 256 * 1024
ANSWERS = frozenset({"applied", "stale", "invalid"})
TOKEN_BYTES = 32

# (url, body, headers, timeout) -> (HTTP status, response body). Tests pass their own.
Post = Callable[[str, bytes, dict[str, str], float], tuple[int, bytes]]


class CredentialError(GorgonaError):
    """The node credential is missing or the Worker refused it: nothing will be sent."""

    code = "cloud_credential"


def token_path(root: Path, token_file: str) -> Path:
    path = Path(token_file).expanduser()
    return path if path.is_absolute() else root / path


def read_token(root: Path, token_file: str) -> str:
    """The node credential, or an error that says what is wrong with it (never its value)."""
    path = token_path(root, token_file)
    try:
        value = path.read_text(encoding="utf-8-sig").strip()
    except FileNotFoundError as exc:
        raise CredentialError("node credential missing - run: gorgona cloud-token") from exc
    except (OSError, UnicodeError) as exc:
        raise CredentialError(f"node credential unreadable ({type(exc).__name__})") from exc
    if len(value) < 32 or any(c.isspace() for c in value):
        raise CredentialError("node credential malformed - create a new one")
    register_secret(value)
    return value


def create_token(root: Path, token_file: str) -> tuple[Path, bool]:
    """Make the node credential if there is none; return its path and whether it is new."""
    path = token_path(root, token_file)
    if path.exists():
        return path, False
    path.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive create: two runs at once must not leave two different credentials behind.
    with path.open("x", encoding="utf-8") as fh:
        fh.write(secrets.token_urlsafe(TOKEN_BYTES) + "\n")
    return path, True


def fingerprint(token: str) -> str:
    """SHA-256 of the credential - what the Worker stores; it cannot be turned back into it."""
    import hashlib

    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _requests_post() -> Post:
    import requests

    session = requests.Session()
    session.trust_env = False  # a proxy variable must not route the credential elsewhere

    def post(url: str, body: bytes, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
        # No redirects: a 30x must never carry the credential to another address.
        r = session.post(url, data=body, headers=headers, timeout=timeout,
                         allow_redirects=False)
        return r.status_code, r.content[:MAX_BODY]

    return post


class CloudSync:
    """One background thread; ``run_once`` is the whole protocol and is what the tests drive."""

    def __init__(self, store: EventStore, config: CloudSyncConfig, root: Path,
                 post: Post | None = None) -> None:
        self._store = store
        self._cfg = config
        self._root = root
        self._post = post
        self._url = config.endpoint + SYNC_PATH
        self._token: str | None = None
        self._batch = config.batch_size
        self._failures = 0
        self._next_heartbeat = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._state = "starting"
        self._detail = ""
        self._last_success_wall_ms: int | None = None
        self._sent_total = 0
        self._invalid_total = 0
        self._prefer_corrections = True
        self._correction_quota_day: str | None = None
        self._correction_total_full = False

    # -- lifecycle ----------------------------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        HEALTH.register("cloud:sync", stale_after=max(120.0, self._cfg.max_backoff_s * 2))
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="cloud-sync", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=self._cfg.request_timeout_s + 2)
        HEALTH.remove("cloud:sync")

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                delay = self.run_once()
            except Exception:  # never let the mirror take the monitor down
                log.exception("cloud sync pass failed")
                delay = self._backoff("internal error")
            self._stop.wait(delay)

    # -- one pass -----------------------------------------------------------------------
    def run_once(self) -> float:
        """Send at most one batch; return how long to wait before the next pass."""
        try:
            token = self._credential()
        except CredentialError as exc:
            self._set("credential", Status.DOWN, str(exc))
            return self._cfg.max_backoff_s
        reconcile = self._store.cloud_reconcile_start()
        if reconcile is not None:
            if reconcile.get("requires_consent"):
                self._set("reconciling", Status.DEGRADED,
                          "mirror rebuild paused: legacy history requires owner consent "
                          "before cloud-backfill")
                return self._cfg.max_backoff_s
            return self._reconcile_once(reconcile, token)
        items = self._store.cloud_pending(self._batch)
        items = self._fit(items)
        corrections = (self._store.decisions.pending_for_cloud(1)
                       if self._correction_quota() is None else [])
        if corrections and (not items or self._prefer_corrections):
            self._prefer_corrections = False
            return self._send_correction(corrections[0], token)
        self._prefer_corrections = True
        if not items and monotonic() < self._next_heartbeat:
            return self._cfg.interval_s
        if not self._reserve_request():
            return self._budget_paused()
        body = json.dumps({"items": items, "backlog": self._store.cloud_backlog()},
                          separators=(",", ":"), allow_nan=False).encode("utf-8")
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                   "User-Agent": "GORGONA-node"}
        post = self._post or _requests_post()
        self._post = post
        try:
            code, raw = post(self._url, body, headers, self._cfg.request_timeout_s)
        except Exception as exc:  # timeouts, DNS, TLS, refused: all "try again later"
            return self._backoff(f"cloud unreachable ({type(exc).__name__})")
        if code == 200:
            return self._answered(items, raw)
        if code in (401, 403):
            # A refused credential is not solved by sending sooner; keep the queue and wait.
            self._token = None
            self._set("credential", Status.DOWN, f"cloud refused the node credential ({code})")
            return self._cfg.max_backoff_s
        if code in (400, 413):
            return self._refused(items, code)
        return self._backoff(f"cloud answered {code}")

    def _reconcile_post(self, action: str, body: dict[str, Any], token: str
                        ) -> dict[str, Any] | None:
        if not self._reserve_request():
            self._budget_paused()
            return None
        raw_body = json.dumps(body, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(raw_body) > MAX_BODY:
            self._set("reconciling", Status.DEGRADED, "snapshot page exceeds request limit")
            return None
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                   "User-Agent": "GORGONA-node"}
        post = self._post or _requests_post()
        self._post = post
        try:
            code, raw = post(self._cfg.endpoint + RECONCILE_PATH + action, raw_body,
                             headers, self._cfg.request_timeout_s)
        except Exception as exc:
            self._backoff(f"snapshot unavailable ({type(exc).__name__})")
            return None
        if code in (401, 403):
            self._token = None
            self._set("credential", Status.DOWN, f"cloud refused the node credential ({code})")
            return None
        if code != 200:
            self._backoff(f"snapshot answered {code}")
            return None
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError):
            self._backoff("snapshot answer unreadable")
            return None
        if not isinstance(data, dict):
            self._backoff("snapshot answer unreadable")
            return None
        self._failures = 0
        return data

    def _reconcile_once(self, state: dict[str, Any], token: str) -> float:
        """One durable step of a fenced full mirror rebuild; camera writes continue."""
        epoch = state["epoch"]
        if not state["begun"]:
            answer = self._reconcile_post("begin", {"epoch": epoch, "floor": state["floor"]},
                                          token)
            if answer is None:
                return self._cfg.max_backoff_s
            if answer.get("state") == "normal":
                self._store.cloud_reconcile_done(epoch)
                return 0.0
            if answer.get("state") != "snapshot":
                return self._backoff("snapshot begin answer invalid")
            self._store.cloud_reconcile_mark_begun(epoch)
            self._set("reconciling", Status.DEGRADED, "rebuilding cloud event mirror")
            return 0.0

        page = self._store.cloud_snapshot_page(epoch, min(self._cfg.batch_size, 32))
        if page is None:
            return 0.0  # superseded epoch
        items, cursor = page
        if items:
            answer = self._reconcile_post("page", {"epoch": epoch, "items": items}, token)
            if answer is None:
                return self._cfg.max_backoff_s
            results = answer.get("results")
            expected = {(item["event_id"], item["revision"]) for item in items}
            accepted = ({(item.get("event_id"), item.get("revision")) for item in results
                         if isinstance(item, dict) and item.get("status") in ("applied", "stale")}
                        if isinstance(results, list) else set())
            if accepted != expected:
                self._set("reconciling", Status.DEGRADED,
                          "snapshot page incomplete or invalid; local records retained")
                return self._cfg.max_backoff_s
            if self._store.cloud_snapshot_advance(epoch, cursor, len(items)):
                self._set("reconciling", Status.DEGRADED, "rebuilding cloud event mirror")
            return 0.0

        sent = self._store.cloud_snapshot_finish_count(epoch, cursor)
        if sent is None:
            return 0.0
        answer = self._reconcile_post("finish", {"epoch": epoch, "expected": sent}, token)
        if answer is None:
            return self._cfg.max_backoff_s
        if answer.get("state") == "incomplete":
            self._store.cloud_snapshot_restart(epoch)
            self._set("reconciling", Status.DEGRADED,
                      "snapshot count mismatch; restarting without pruning the mirror")
            return self._cfg.interval_s
        if answer.get("state") != "normal":
            return self._backoff("snapshot finish answer invalid")
        if self._store.cloud_reconcile_done(epoch):
            self._set("ok", Status.OK, "cloud event mirror rebuilt; sending recent changes")
        return 0.0

    @staticmethod
    def _utc_day() -> str:
        return datetime.now(UTC).date().isoformat()

    def _reserve_request(self) -> bool:
        return self._store.cloud_request_slot(self._utc_day(),
                                              self._cfg.daily_request_limit)

    def _correction_quota(self) -> str | None:
        if self._correction_total_full:
            return "total"
        if self._correction_quota_day == self._utc_day():
            return "daily"
        return None

    def _budget_paused(self) -> float:
        self._set("quota", Status.DEGRADED,
                  f"cloud request budget reached ({self._cfg.daily_request_limit}/day); "
                  "local monitoring continues")
        return self._cfg.max_backoff_s

    def _send_correction(self, row: dict[str, Any], token: str) -> float:
        """One consented crop per request; never log the note, image, or credential."""
        if not self._reserve_request():
            return self._budget_paused()
        payload = {
            "correction_id": row["correction_id"], "decision_id": row["decision_id"],
            "event_id": row["event_id"], "camera_id": row["camera_id"],
            "kind": row["kind"], "original_label": row["original_label"],
            "corrected_label": row["corrected_label"], "note": row["note"],
            "actor": row["actor"], "original_confidence": row["raw_confidence"],
            "evidence_sha256": row["evidence_sha256"],
            "crop_sha256": row["crop_sha256"],
            "crop_jpeg_b64": base64.b64encode(row["crop_jpeg"]).decode("ascii"),
            "model_version": row["model_version"], "rules_version": row["rules_version"],
            "agent_version": row["agent_version"],
            "created_wall_ms": row["created_wall_ms"],
        }
        body = json.dumps({"items": [payload]}, separators=(",", ":"),
                          ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(body) > MAX_BODY:
            self._set("correction", Status.DEGRADED,
                      "correction exceeds request limit; kept locally")
            return self._cfg.max_backoff_s
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                   "User-Agent": "GORGONA-node"}
        post = self._post or _requests_post()
        self._post = post
        try:
            code, raw = post(self._cfg.endpoint + CORRECTIONS_PATH, body, headers,
                             self._cfg.request_timeout_s)
        except Exception as exc:
            return self._backoff(f"correction upload unavailable ({type(exc).__name__})")
        if code in (401, 403):
            self._token = None
            self._set("credential", Status.DOWN, f"cloud refused the node credential ({code})")
            return self._cfg.max_backoff_s
        if code != 200:
            return self._backoff(f"correction upload answered {code}")
        try:
            results = json.loads(raw.decode("utf-8"))["results"]
            answer = next((item for item in results
                           if isinstance(item, dict)
                           and item.get("correction_id") == row["correction_id"]), None)
        except (ValueError, KeyError, TypeError, UnicodeError):
            return self._backoff("correction answer unreadable")
        if answer is None or answer.get("status") not in ("applied", "duplicate"):
            status = answer.get("status") if answer else "missing"
            self._set("correction", Status.DEGRADED,
                      f"correction refused ({status}); retained locally")
            if status in ("invalid", "conflict"):
                self._store.decisions.reject_cloud(row["correction_id"], status, wall_ms())
                return self._cfg.interval_s
            if status == "quota_total":
                self._correction_total_full = True
                self._set("correction", Status.DEGRADED,
                          "correction storage full; owner intervention required")
                return self._cfg.interval_s
            if status in ("quota", "quota_daily"):
                self._correction_quota_day = self._utc_day()
                return self._cfg.interval_s
            return self._cfg.max_backoff_s
        self._store.decisions.ack_cloud([row["correction_id"]], wall_ms())
        self._failures = 0
        rejected = self._store.decisions.cloud_backlog()["rejected"]
        event_rejected = self._store.cloud_backlog()["rejected"]
        if event_rejected:
            self._set("event", Status.DEGRADED,
                      f"correction delivered; {event_rejected} event refusal(s) retained locally")
        elif rejected:
            self._set("correction", Status.DEGRADED,
                      f"correction delivered; {rejected} permanent refusal(s) retained locally")
        else:
            self._set("ok", Status.OK, "correction delivered; local monitoring continues")
        return self._cfg.interval_s

    def _answered(self, items: list[dict[str, Any]], raw: bytes) -> float:
        try:
            results = json.loads(raw.decode("utf-8"))["results"]
            if not isinstance(results, list):
                raise TypeError
        except (ValueError, KeyError, TypeError, UnicodeError):
            return self._backoff("cloud answer unreadable")
        sent = {(i["event_id"], i["revision"]) for i in items}
        done: list[dict[str, Any]] = []
        refused: list[dict[str, Any]] = []
        answered: set[tuple[str, int]] = set()
        for r in results:
            if not (isinstance(r, dict) and isinstance(r.get("status"), str)
                    and isinstance(r.get("event_id"), str)
                    and type(r.get("revision")) is int and r.get("status") in ANSWERS
                    and (r.get("event_id"), r.get("revision")) in sent):
                continue  # an answer for something not asked about is ignored
            pair = (r["event_id"], r["revision"])
            if pair in answered:
                return self._backoff("duplicate cloud acknowledgement")
            answered.add(pair)
            key = {"event_id": r["event_id"], "revision": r["revision"]}
            if r["status"] == "invalid":
                refused.append(key)
            else:
                done.append(key)
        removed = self._store.cloud_ack(done)
        invalid = self._store.cloud_reject(refused, "invalid")
        for item in refused:
            log.warning("cloud refused event %s as invalid; retained locally",
                        item["event_id"])
        with self._lock:
            self._sent_total += removed
            self._invalid_total += invalid
        METRICS.inc("cloud_sync_sent_total", removed)
        if invalid:
            METRICS.inc("cloud_sync_invalid_total", invalid)
        if answered != sent:
            return self._backoff("incomplete cloud acknowledgement")
        self._failures = 0
        self._batch = self._cfg.batch_size
        self._next_heartbeat = monotonic() + HEARTBEAT_S
        with self._lock:
            self._last_success_wall_ms = wall_ms()
        backlog = self._store.cloud_backlog()
        rejected = self._store.decisions.cloud_backlog()["rejected"]
        if backlog["mode"] != "normal":
            self._set("reconciling", Status.DEGRADED, "rebuilding cloud event mirror")
        elif backlog["rejected"]:
            self._set("event", Status.DEGRADED,
                      f"{backlog['rejected']} event refusal(s) retained locally; "
                      f"{backlog['pending']} waiting")
        elif rejected:
            self._set("correction", Status.DEGRADED,
                      f"events in sync; {rejected} permanent correction refusal(s) "
                      "retained locally")
        else:
            self._set("ok", Status.OK, f"in sync; {backlog['pending']} waiting")
        # More waiting and the last batch was full: go straight on.
        return 0.0 if backlog["pending"] and len(items) >= self._batch else self._cfg.interval_s

    def _refused(self, items: list[dict[str, Any]], code: int) -> float:
        """400/413 is about the request itself: narrow it down to the item that causes it."""
        if len(items) > 1:
            self._batch = max(1, len(items) // 2)
            return 0.0
        if items:
            # Preserve the refused revision for diagnosis while later events proceed.
            moved = self._store.cloud_reject([items[0]], f"http_{code}")
            if moved:
                with self._lock:
                    self._invalid_total += moved
                METRICS.inc("cloud_sync_invalid_total", moved)
            log.warning("cloud refused event %s (%d); retained locally",
                        items[0]["event_id"], code)
            backlog = self._store.cloud_backlog()
            self._set("event", Status.DEGRADED,
                      f"{backlog['rejected']} event refusal(s) retained locally; "
                      f"{backlog['pending']} waiting")
            return 0.0
        return self._backoff(f"cloud answered {code}")

    def _fit(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Keep the request under the Worker's limit; an item never grows past a few hundred
        bytes (the projection is fixed), so this only trims an unusually full batch."""
        size = 64
        fitted: list[dict[str, Any]] = []
        for item in items:
            size += len(json.dumps(item, separators=(",", ":"))) + 1
            if fitted and size > MAX_BODY // 2:
                break
            fitted.append(item)
        return fitted

    def _credential(self) -> str:
        if self._token is None:
            self._token = read_token(self._root, self._cfg.token_file)
        return self._token

    def _backoff(self, detail: str) -> float:
        self._failures += 1
        pending = self._store.cloud_backlog()
        self._set("retrying", Status.DEGRADED,
                  f"{detail}; {pending['pending']} waiting, oldest {pending['oldest_age_s']:.0f} s")
        growth = float(2 ** min(self._failures, 16))
        base = min(self._cfg.max_backoff_s, self._cfg.interval_s * growth)
        return base * random.uniform(0.5, 1.0)

    def _set(self, state: str, health: Status, detail: str) -> None:
        quota = self._correction_quota()
        if state == "ok" and quota:
            state, health = "correction", Status.DEGRADED
            detail = ("events in sync; correction storage full; owner intervention required"
                      if quota == "total" else "events in sync; correction daily limit reached")
        with self._lock:
            changed = (state, detail) != (self._state, self._detail)
            self._state, self._detail = state, detail
        HEALTH.set("cloud:sync", health, detail)
        if changed and state != "ok":
            log.warning("cloud sync: %s", detail)

    # -- what the dashboard shows ---------------------------------------------------------
    @property
    def status(self) -> dict[str, Any]:
        backlog = self._store.cloud_backlog()
        correction_backlog = self._store.decisions.cloud_backlog()
        with self._lock:
            return {
                "enabled": True,
                "endpoint": self._cfg.endpoint,
                "state": self._state,
                "detail": self._detail,
                "pending": backlog["pending"],
                "oldest_age_s": backlog["oldest_age_s"],
                "last_success_wall_ms": self._last_success_wall_ms,
                "sent_total": self._sent_total,
                "invalid_total": self._invalid_total,
                "events_rejected": backlog["rejected"],
                "queue_mode": backlog["mode"],
                "requests_today": self._store.cloud_requests_today(self._utc_day()),
                "daily_request_limit": self._cfg.daily_request_limit,
                "corrections_pending": correction_backlog["pending"],
                "correction_quota": self._correction_quota(),
                "correction_buffer_bytes": correction_backlog["bytes"],
                "corrections_rejected": correction_backlog["rejected"],
            }
