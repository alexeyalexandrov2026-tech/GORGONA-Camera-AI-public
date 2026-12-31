"""Loopback-only UI fixture: zero cameras, no AI, no real network administration."""

from __future__ import annotations

import argparse
import sys
import tempfile
import threading
from pathlib import Path

import uvicorn
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from gorgona.api.auth import DashboardAuth
from gorgona.api.hub import EventHub
from gorgona.api.server import create_app
from gorgona.api.state import ApiState
from gorgona.config.schema import AppConfig
from gorgona.core.clock import wall_ms
from gorgona.core.types import Event, EventType, Severity
from gorgona.service import network
from gorgona.storage.db import EventStore
from gorgona.storage.paths import DataPaths


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18867)
    parser.add_argument("--nonce", required=True)
    parser.add_argument("--fail-discovery-once", action="store_true")
    args = parser.parse_args()
    build = Path(__file__).resolve().parents[1] / "build"
    build.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="access-links-smoke-", dir=build) as directory:
        root = Path(directory)
        config = AppConfig(cameras=[], ai={"enabled": False},
                           dashboard={"port": args.port, "lan_enabled": True})
        config.root = root
        paths = DataPaths.create(root, "data")
        store = EventStore(paths.db_path)
        if args.fail_discovery_once:
            now = wall_ms()
            store.insert(Event("fixture", "Test", EventType.SYSTEM_NOTICE, Severity.INFO, now,
                               status="closed", ended_wall_ms=now,
                               metadata={"title": "Keyboard fixture"}), now)
            for index in range(3):
                when = now - (index + 1) * 1000
                store.insert(Event("fixture", "Test", EventType.PERSON_DETECTED,
                                   Severity.INFO, when, status="closed", ended_wall_ms=when,
                                   visit_id="keyboard" if index else None), when)
        state = ApiState(config=config, paths=paths, store=store, hub=EventHub(),
                         auth=DashboardAuth("smoke-only-not-a-production-secret", paths.data_dir))
        # Only this test process sees a loopback address as its fictional LAN interface.
        network.lan_addresses = lambda: [{"address": "127.0.0.1", "interface": "UI fixture"}]
        api = create_app(state)

        @api.get("/__test__/identity")
        def identity() -> dict[str, str]:
            return {"nonce": args.nonce}

        async def fixture(scope: Scope, receive: Receive, send: Send) -> None:
            if args.fail_discovery_once and scope.get("path") == "/api/network":
                args.fail_discovery_once = False
                await JSONResponse({"detail": "offline"}, status_code=503)(scope, receive, send)
                return
            if (b"x-gorgona-test-remote", args.nonce.encode()) in scope.get("headers", []):
                scope = dict(scope, gorgona_remote=True)
            await api(scope, receive, send)

        server = uvicorn.Server(uvicorn.Config(fixture, host="127.0.0.1", port=args.port,
                                               access_log=False, log_level="warning"))
        def stop_on_stdin() -> None:
            sys.stdin.readline()
            server.should_exit = True
        threading.Thread(target=stop_on_stdin, daemon=True).start()
        try:
            server.run()
        finally:
            store.close()


if __name__ == "__main__":
    main()
