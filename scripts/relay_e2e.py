"""End-to-end check of the 443 relay on this PC, without any Cloudflare account.

    runtime\\python.exe scripts\\relay_e2e.py

The real pieces, wired as in production except for Cloudflare's edge:
  browser (urllib) -> the relay Worker and its Durable Object in workerd (wrangler dev, local)
  -> first a stand-in for the tunnel (answers 200, or 530 as when cloudflared cannot connect)
  -> then RelayClient (Python) over a WebSocket -> the real TunnelBoundary -> a stand-in page.

It checks that a working tunnel is used untouched, that a 530 goes over the relay through the
same boundary (allowlist, origin check, cookies, a long answer in pieces), that a wrong
credential never takes the connection over, that the keep-alive holds and that "offline" is said
when no PC is connected. Needs node and wrangler (see scripts/cloud_e2e.py).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from cloud_e2e import check, failures, stop, wrangler_js  # noqa: E402

from gorgona.cloud.sync import create_token, fingerprint, read_token  # noqa: E402
from gorgona.config.tunnel import TunnelConfig  # noqa: E402
from gorgona.service.relay import RelayClient  # noqa: E402
from gorgona.service.tunnel import TunnelBoundary  # noqa: E402

RELAY = ROOT / "cloud" / "relay"
WORKER_PORT = 8797
TUNNEL_PORT = 8798
LISTENER_PORT = 8799
PUBLIC = "https://cam.example.org"
BIG = os.urandom(3 * 1024 * 1024 + 12345)
tunnel_mode = {"status": 200}
tunnel_hits: list[str] = []


class Tunnel(BaseHTTPRequestHandler):
    """Stands in for Cloudflare's side of the tunnel: 200 while "connected", else 530."""

    def _answer(self) -> None:
        tunnel_hits.append(f"{self.command} {self.path}")
        length = int(self.headers.get("content-length") or 0)
        if length:
            self.rfile.read(length)
        status = tunnel_mode["status"]
        if status == 0:  # a connector that just vanished: Cloudflare still waits on it
            time.sleep(12)
            status = 200
        body = b"from the tunnel" if status == 200 else b"error code: 1033"
        try:
            self.send_response(status)
            self.send_header("content-type", "text/plain")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except OSError:
            pass  # the Worker stopped waiting

    do_GET = do_POST = do_HEAD = _answer

    def log_message(self, *args: Any) -> None:
        pass


async def page(scope: dict[str, Any], receive: Any, send: Any) -> None:
    """Stands in for the dashboard behind the boundary."""
    if scope["type"] != "http":
        return
    body = b""
    while True:
        message = await receive()
        body += message.get("body", b"")
        if not message.get("more_body"):
            break
    if scope["path"] == "/static/big.js":
        payload, kind = BIG, b"text/javascript"
    elif scope["path"] == "/api/session":
        payload, kind = b"session:" + body, b"application/json"
    else:
        payload, kind = b"dashboard page", b"text/html"
    await send({"type": "http.response.start", "status": 200,
                "headers": [(b"content-type", kind), (b"set-cookie", b"a=1; Secure"),
                            (b"set-cookie", b"b=2; Secure")]})
    await send({"type": "http.response.body", "body": payload})


def request(method: str, path: str, body: bytes | None = None,
            headers: dict[str, str] | None = None) -> tuple[int, Any, bytes]:
    req = urllib.request.Request(f"http://127.0.0.1:{WORKER_PORT}{path}", data=body,
                                 method=method, headers=headers or {})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=30) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def until(check_: Any, seconds: float = 15.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check_():
            return True
        time.sleep(0.1)
    return bool(check_())


def stage_worker(work: Path, fingerprint_value: str) -> Path:
    """Copy only public Worker inputs. Never read or overwrite the checkout's .dev.vars."""
    relay = work / "relay"
    relay.mkdir(parents=True, exist_ok=False)
    for rel in ("relay/src/index.js", "relay/src/frames.js", "relay/wrangler.toml",
                "worker/src/ingest.js"):
        target = work / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(RELAY.parent / rel, target)
    with (relay / ".dev.vars").open("x", encoding="utf-8") as stream:
        stream.write("PUBLIC_HOST=127.0.0.1\nNODE_KEYS=" + json.dumps(
            {fingerprint_value: "11111111-2222-4333-8444-555555555555"}) + "\n")
    return relay


def start_worker(env: dict[str, str], log: Path, relay: Path) -> subprocess.Popen[bytes]:
    cmd = ["node", str(wrangler_js()), "dev", "--port", str(WORKER_PORT), "--ip", "127.0.0.1",
           "--local", "--local-upstream", f"127.0.0.1:{TUNNEL_PORT}"]
    with log.open("ab") as output:
        proc = subprocess.Popen(cmd, cwd=relay, env=env, stdout=output,
                                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)

    def ready() -> bool:
        try:
            return request("GET", "/v1/relay/connect")[0] == 426
        except OSError:
            return False

    if not until(ready, 90):
        stop(proc)
        raise SystemExit(f"the relay Worker did not start; see {log}")
    return proc


def main() -> int:
    output = Path(tempfile.mkdtemp(prefix="gorgona-relay-e2e-"))
    # Keep only the process log, including on early failures (e.g. a second runner).
    with tempfile.TemporaryDirectory(dir=output, prefix="runtime-") as work:
        return _exercise(Path(work), output / "processes.log")


def _exercise(work: Path, log: Path) -> int:
    create_token(work, "secrets/cloud-node.token")
    token = read_token(work, "secrets/cloud-node.token")
    env = dict(os.environ, WRANGLER_SEND_METRICS="false", CLOUDFLARE_CF_FETCH_ENABLED="false")
    relay = stage_worker(work, fingerprint(token))
    tunnel = ThreadingHTTPServer(("127.0.0.1", TUNNEL_PORT), Tunnel)
    threading.Thread(target=tunnel.serve_forever, daemon=True).start()
    boundary = TunnelBoundary(page, TunnelConfig(enabled=True, public_origin=PUBLIC),
                              is_owner=lambda scope: False)
    listener = uvicorn.Server(uvicorn.Config(boundary, host="127.0.0.1", port=LISTENER_PORT,
                                             log_level="warning", lifespan="off"))
    threading.Thread(target=listener.run, daemon=True).start()
    worker: subprocess.Popen[bytes] | None = None
    clients: list[RelayClient] = []
    try:
        worker = start_worker(env, log, relay)
        until(lambda: listener.started, 10)
        scenario(token, clients)
    finally:
        for client in clients:
            client.stop()
        if worker is not None:
            stop(worker)
        listener.should_exit = True
        tunnel.shutdown()
        tunnel.server_close()
    print(f"\n{'ALL PASSED' if not failures else f'{len(failures)} FAILED'} (logs: {log})")
    return 1 if failures else 0


def connect(token: str, clients: list[RelayClient]) -> RelayClient:
    client = RelayClient(f"ws://127.0.0.1:{WORKER_PORT}/v1/relay/connect", lambda: token,
                         LISTENER_PORT, PUBLIC, ping_every_s=1.0, backoff=(0.5,))
    clients.append(client)
    client.start()
    return client


def scenario(token: str, clients: list[RelayClient]) -> None:
    status, headers, body = request("GET", "/api/status")
    check("while the tunnel works its answer passes untouched", status == 200
          and body == b"from the tunnel" and headers.get("x-gorgona-path") is None,
          f"{status} {body[:80]!r} hits={tunnel_hits[-3:]}")

    tunnel_mode["status"] = 530
    status, headers, body = request("GET", "/")
    check("with the tunnel down and no PC connected, the answer says offline",
          status == 503 and headers.get("x-gorgona-path") == "none", f"{status} {body[:80]!r}")

    client = connect(token, clients)
    check("the PC connects with its node credential", until(lambda: client.connected),
          str(client.status))
    status, headers, body = request("GET", "/")
    check("a 530 goes over the relay to the page behind the boundary", status == 200
          and body == b"dashboard page" and headers.get("x-gorgona-path") == "relay",
          f"{status} {body[:80]!r}")
    cookies = headers.get_all("set-cookie")
    check("every cookie comes back", cookies == ["a=1; Secure", "b=2; Secure"], str(cookies))
    for path in ("/api/cameras", "/api/snapshot/cam1", "/api/events/stream"):
        status, headers, _ = request("GET", path)
        check(f"the boundary still refuses {path}", status == 403
              and headers.get("x-gorgona-path") == "relay", str(status))
    status, _, body = request("POST", "/api/session", b'{"pin":"1"}',
                              {"content-type": "application/json", "origin": PUBLIC})
    check("a sign-in POST passes with its body", status == 200 and body == b'session:{"pin":"1"}',
          f"{status} {body[:80]!r}")
    status, _, _ = request("POST", "/api/session", b"{}", {"origin": "https://evil.example"})
    check("a foreign page's POST is refused as through the tunnel", status == 403, str(status))
    status, _, body = request("GET", "/static/big.js")
    check("a long answer arrives whole, in pieces", status == 200 and body == BIG,
          f"{status} {len(body)} of {len(BIG)} bytes")
    status, headers, body = request("HEAD", "/")
    check("a HEAD answer has no body", body == b"" and headers.get("x-gorgona-path") == "relay",
          str(status))

    intruder = RelayClient(f"ws://127.0.0.1:{WORKER_PORT}/v1/relay/connect", lambda: "x" * 43,
                           LISTENER_PORT, PUBLIC, ping_every_s=1.0, backoff=(0.5,))
    clients.append(intruder)
    intruder.start()
    check("a wrong credential is refused", until(lambda: intruder.status["state"] == "credential"),
          str(intruder.status))
    status, _, body = request("GET", "/")
    check("and the real PC keeps the relay", status == 200 and body == b"dashboard page",
          f"{status} {body[:80]!r}")

    since = client.status["connected_since_wall_ms"]
    time.sleep(4.5)  # over four keep-alive rounds; silence past 2.8 would reconnect
    check("the keep-alive holds the same connection", client.connected
          and client.status["connected_since_wall_ms"] == since, str(client.status))

    client.stop()
    status, headers, _ = request("GET", "/")
    check("a PC that left is reported offline at once", status == 503
          and headers.get("x-gorgona-path") == "none", str(status))
    again = connect(token, clients)
    check("and a new connection serves again", until(lambda: again.connected)
          and request("GET", "/")[2] == b"dashboard page", str(again.status))

    tunnel_mode["status"] = 0
    started = time.monotonic()
    status, headers, body = request("GET", "/")
    waited = time.monotonic() - started
    check("a GET the tunnel leaves hanging is answered over the relay after the wait",
          body == b"dashboard page" and headers.get("x-gorgona-path") == "relay"
          and 7 < waited < 12, f"{status} {body[:40]!r} after {waited:.1f} s")

    tunnel_mode["status"] = 200
    status, headers, body = request("GET", "/")
    check("when the tunnel is back it is used again", body == b"from the tunnel"
          and headers.get("x-gorgona-path") is None, f"{status} {body[:80]!r}")


if __name__ == "__main__":
    raise SystemExit(main())
