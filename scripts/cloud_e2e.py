"""End-to-end check of the cloud feed on this PC, without any cloud account.

    runtime\\python.exe scripts\\cloud_e2e.py

The real pieces, wired as in production except for the hosted database:
  EventStore outbox -> CloudSync (Python) -> the Worker in workerd (wrangler dev, local)
  -> a PostgREST stand-in -> the real migration on Postgres 17 (PGlite).

It checks delivery, merging of later versions, deletions, an outage with recovery, a refused
credential and that nothing private arrives. Needs node, wrangler and PGlite (cloud/node_modules
after npm install, or WRANGLER_JS / PGLITE_URL / GORGONA_NODE_PATHS pointing at copies).
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from gorgona.cloud.config import CloudSyncConfig  # noqa: E402
from gorgona.cloud.sync import CloudSync, create_token, fingerprint, read_token  # noqa: E402
from gorgona.core.types import BBox, Event, EventType, Severity  # noqa: E402
from gorgona.storage import db as storage_db  # noqa: E402
from gorgona.storage.db import EventStore  # noqa: E402

CLOUD = ROOT / "cloud"
WORKER_PORT = 8787
DB_PORT = 54321
CONTROL_URL = "https://camera.example.org"
PRIVATE = ("Users", "full.jpg", "clip.mp4", "ai_summary", "ABC123", "red jacket",
           "Front gate", "Cam One", "upper")
failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + (f" - {detail}" if detail and not ok else ""))
    if not ok:
        failures.append(name)


def wrangler_js() -> Path:
    if os.environ.get("WRANGLER_JS"):
        return Path(os.environ["WRANGLER_JS"])
    local = CLOUD / "node_modules" / "wrangler" / "bin" / "wrangler.js"
    if local.exists():
        return local
    cache = Path(os.environ.get("LOCALAPPDATA", "")) / "npm-cache" / "_npx"
    found = sorted(cache.glob("*/node_modules/wrangler/bin/wrangler.js"),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    if not found:
        raise SystemExit("wrangler not found: npm install in cloud/ or set WRANGLER_JS")
    return found[0]


def get(url: str) -> tuple[int, dict[str, str], bytes]:
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def wait_for(url: str, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if get(url)[0] == 200:
                return True
        except OSError:
            pass
        time.sleep(0.5)
    return False


def start_worker(env: dict[str, str], log: Path) -> subprocess.Popen[bytes]:
    cmd = ["node", str(wrangler_js()), "dev", "--port", str(WORKER_PORT), "--ip", "127.0.0.1",
           "--local"]
    # From the Worker's own folder: that is where wrangler runs the page build.
    proc = subprocess.Popen(cmd, cwd=CLOUD / "worker", env=env, stdout=log.open("ab"),
                            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    if not wait_for(f"http://127.0.0.1:{WORKER_PORT}/healthz", 90):
        stop(proc)
        raise SystemExit(f"the Worker did not start; see {log}")
    return proc


def stop(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        # wrangler starts workerd as a child: end the whole tree.
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                       capture_output=True, check=False)
        proc.wait(timeout=20)


def event(n: int, **kw: Any) -> Event:
    fields: dict[str, Any] = {
        "camera_id": "driveway" if n % 2 else "garden", "camera_name": "Cam One",
        "type": EventType.PERSON_DETECTED, "severity": Severity.WARNING,
        "started_wall_ms": 1_790_000_000_000 + n * 1000, "confidence": 0.8,
        "object_class": "person", "zone": "Front gate", "bbox": BBox(1, 2, 3, 4),
        "metadata": {"ai_summary": "A man in a red jacket", "plate": "ABC123",
                     "full_path": "C:\\Users\\Example\\data\\full.jpg",
                     "objects": [{"label": "person", "confidence": 0.8, "upper": "red"}]}}
    fields.update(kw)
    return Event(**fields)


def drain(sync: CloudSync, store: EventStore, rounds: int = 40) -> None:
    for _ in range(rounds):
        sync.run_once()
        backlog = store.cloud_backlog()
        if backlog["mode"] == "normal" and not backlog["pending"]:
            return


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="gorgona-e2e-"))
    log = work / "processes.log"
    publishable = "sb_publishable_" + secrets.token_urlsafe(16)
    create_token(work, "secrets/cloud-node.token")
    token = read_token(work, "secrets/cloud-node.token")
    env = dict(os.environ, FAKE_PUBLISHABLE=publishable, FAKE_TOKEN_SHA256=fingerprint(token),
               FAKE_PORT=str(DB_PORT), WRANGLER_SEND_METRICS="false",
               CLOUDFLARE_CF_FETCH_ENABLED="false")
    dev_vars = CLOUD / "worker" / ".dev.vars"
    if dev_vars.exists():
        raise SystemExit("Worker .dev.vars already exists; refusing to replace it")
    dev_vars_created = False
    procs: dict[str, subprocess.Popen[bytes] | None] = {"db": None, "worker": None}
    store: EventStore | None = None
    try:
        db = procs["db"] = subprocess.Popen(
            ["node", str(CLOUD / "supabase" / "tests" / "fake-postgrest.mjs")], cwd=CLOUD,
            env=env, stdout=subprocess.PIPE, stderr=log.open("ab"), stdin=subprocess.DEVNULL)
        assert db.stdout is not None
        node_id = json.loads(db.stdout.readline())["node_id"]
        dev_vars.write_text("\n".join([
            f"SUPABASE_URL=http://127.0.0.1:{DB_PORT}",
            f"SUPABASE_PUBLISHABLE_KEY={publishable}",
            f"CONTROL_URL={CONTROL_URL}",
            "NODE_KEYS=" + json.dumps({fingerprint(token): node_id}),
        ]) + "\n", encoding="utf-8")
        dev_vars_created = True
        procs["worker"] = start_worker(env, log)
        store = EventStore(work / "events.db", cloud_sync=True)
        # The local Worker speaks plain HTTP; production config only accepts an HTTPS origin.
        config = CloudSyncConfig.model_construct(
            enabled=True, endpoint=f"http://127.0.0.1:{WORKER_PORT}",
            token_file="secrets/cloud-node.token", batch_size=2, interval_s=0.25,
            request_timeout_s=10.0, max_backoff_s=2.0)
        sync = CloudSync(store, config, work)
        scenario(store, sync, config, work, publishable, env, log, procs)
    finally:
        if store is not None:
            store.close()
        for proc in procs.values():
            if proc is not None:
                stop(proc)
        if dev_vars_created:
            dev_vars.unlink(missing_ok=True)
    print(f"\n{'ALL PASSED' if not failures else f'{len(failures)} FAILED'} (logs: {log})")
    return 1 if failures else 0


def scenario(store: EventStore, sync: CloudSync, config: CloudSyncConfig, work: Path,
             publishable: str, env: dict[str, str], log: Path,
             procs: dict[str, subprocess.Popen[bytes] | None]) -> None:
    events = [event(n) for n in range(5)]
    for ev in events:
        store.insert(ev, created_wall_ms=ev.started_wall_ms)
    store.update_assessment(events[0].event_id, "high", "high",
                            {"objects": [{"label": "person", "confidence": 0.95}]})
    store.delete_event(events[4].event_id)
    drain(sync, store)
    rows = json.loads(get(f"http://127.0.0.1:{DB_PORT}/debug/events")[2])
    by_id = {r["event_id"]: r for r in rows}
    check("five events delivered in batches of two", len(rows) == 5, f"{len(rows)} rows")
    check("the later assessment arrived", by_id.get(events[0].event_id, {}).get(
        "threat_level") == "high")
    gone = by_id.get(events[4].event_id, {})
    check("a deletion arrived as a tombstone", gone.get("deleted") is True
          and gone.get("type") is None)
    text = json.dumps(rows)
    check("nothing private reached the database", not any(p in text for p in PRIVATE))
    check("the queue is empty", store.cloud_backlog()["pending"] == 0)
    node = json.loads(get(f"http://127.0.0.1:{DB_PORT}/debug/node")[2])
    check("the PC's heartbeat is recorded", bool(node and node[0]["last_seen_at"]))

    status, headers, page = get(f"http://127.0.0.1:{WORKER_PORT}/")
    csp = {k.lower(): v for k, v in headers.items()}.get("content-security-policy", "")
    check("the feed page is served with a strict policy",
          status == 200 and b"feed.bundle.js" in page and "script-src 'self'" in csp)
    status, _, cfg = get(f"http://127.0.0.1:{WORKER_PORT}/config.json")
    check("the page config holds only public values", status == 200
          and json.loads(cfg) == {"supabaseUrl": f"http://127.0.0.1:{DB_PORT}",
                                  "supabaseKey": publishable, "controlUrl": CONTROL_URL})

    # The internet goes away: nothing is lost, the backlog is visible, then it drains.
    worker = procs["worker"]
    assert worker is not None
    stop(worker)
    for ev in (event(10), event(11)):
        store.insert(ev, created_wall_ms=ev.started_wall_ms)
    sync.run_once()
    check("an outage keeps the events queued", store.cloud_backlog()["pending"] == 2
          and sync.status["state"] == "retrying")
    procs["worker"] = start_worker(env, log)
    drain(sync, store)
    rows = json.loads(get(f"http://127.0.0.1:{DB_PORT}/debug/events")[2])
    check("after the outage everything arrives", len(rows) == 7
          and store.cloud_backlog()["pending"] == 0)

    # Another PC's credential, or a stolen guess: refused, and nothing is dropped.
    other = work / "other"
    create_token(other, "secrets/cloud-node.token")
    store.insert(event(20), created_wall_ms=1)
    intruder = CloudSync(store, config, other)
    intruder.run_once()
    check("an unknown credential is refused", intruder.status["state"] == "credential"
          and store.cloud_backlog()["pending"] == 1)
    drain(sync, store)
    check("the real PC then delivers it", store.cloud_backlog()["pending"] == 0)

    # A long outage may exceed the bounded queue. Rebuild the mirror with an epoch fence,
    # including a deletion that was made while the queue was full.
    old_limit = storage_db.MAX_CLOUD_PENDING
    try:
        storage_db.MAX_CLOUD_PENDING = 2
        overflow_events = []
        for n in (30, 31, 32):
            ev = event(n)
            overflow_events.append(ev)
            store.insert(ev, created_wall_ms=ev.started_wall_ms)
        check("queue overflow is bounded", store.cloud_backlog()["mode"] == "overflow"
              and store.cloud_backlog()["pending"] == 0)
        store.delete_event(events[0].event_id)
        drain(sync, store, rounds=50)
        rows = json.loads(get(f"http://127.0.0.1:{DB_PORT}/debug/events")[2])
        by_id = {row["event_id"]: row for row in rows}
        check("bounded queue rebuilt through Worker and database",
              store.cloud_backlog()["mode"] == "normal"
              and store.cloud_backlog()["pending"] == 0
              and all(by_id.get(ev.event_id, {}).get("deleted") is False
                      for ev in overflow_events))
        check("overflow deletion reached cloud", by_id.get(events[0].event_id, {})
              .get("deleted") is True)
    finally:
        storage_db.MAX_CLOUD_PENDING = old_limit


if __name__ == "__main__":
    raise SystemExit(main())
