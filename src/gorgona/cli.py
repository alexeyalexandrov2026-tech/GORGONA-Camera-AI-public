"""GORGONA command-line interface.

gorgona run [--service]      start the monitor (foreground; --service = headless)
gorgona status               query the running dashboard and print a summary
gorgona validate             load & validate configuration, print a summary
gorgona probe-camera [id]    exercise the HD login/stream handshake against the real device
gorgona install-autostart    install/remove the per-user logon task
gorgona uninstall-autostart
gorgona autostart-status
gorgona version
gorgona cloud-token          create this PC's cloud credential; print only its fingerprint
gorgona cloud-backfill       queue the events already stored for the cloud feed (explicit only)
gorgona cloud-retry-rejected  retry one event refused by the cloud after repair
"""

from __future__ import annotations

import argparse
import signal
import sys
from pathlib import Path

from .config.loader import load_config
from .config.schema import CameraConfig
from .core.errors import ConfigError, GorgonaError
from .version import APP_TITLE, __version__


def _cmd_run(args: argparse.Namespace) -> int:
    from .service.single_instance import SingleInstance
    from .service.supervisor import Supervisor
    from .storage.paths import DataPaths

    cfg = load_config(Path(args.config) if args.config else None)
    if args.service:
        # Headless (pythonw.exe) has no stdout/stderr; a console log handler would fail on every
        # emit and can kill startup outright. File logging still records everything.
        cfg.logging.console = False

    # A second instance would double every event and open a second NVR login, so refuse to
    # start rather than quietly competing with the copy already running.
    paths = DataPaths.create(cfg.root, cfg.storage.data_dir)
    from .service.lifecycle import requested

    if requested(cfg.root, paths.data_dir):
        return 0
    with SingleInstance(paths.data_dir):
        sup = Supervisor(cfg)

        def _sig(_signum: int, _frame: object) -> None:
            sup.request_stop()

        signal.signal(signal.SIGINT, _sig)
        import contextlib

        with contextlib.suppress(ValueError, AttributeError):
            signal.signal(signal.SIGTERM, _sig)
        try:
            sup.start()
            if not args.service:
                print(f"{APP_TITLE}  v{__version__}")
                print(f"Dashboard:  http://{cfg.dashboard.host}:{cfg.dashboard.port}")
                print("Press Ctrl+C to stop.")
            sup.wait()
        finally:
            sup.stop()
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    import requests

    cfg = load_config(Path(args.config) if args.config else None)
    from .config.secrets import get_secret

    # The supervisor binds to IPv4 loopback or all local IPv4 interfaces. Keep the
    # owner's credential local even if the configured display hostname changes.
    url = f"http://127.0.0.1:{cfg.dashboard.port}/api/status"
    token = get_secret("GORGONA_DASHBOARD_TOKEN")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        with requests.Session() as session:
            session.trust_env = False
            r = session.get(url, timeout=5, headers=headers, allow_redirects=False)
            if r.status_code != 200:
                print(f"dashboard returned HTTP {r.status_code}")
                return 1
            data = r.json()
        lines = [f"{data['app']}  v{data['version']}  uptime {data['uptime_s']:.0f}s  "
                 f"AI={data['ai']['device']}"]
        for c in data["cameras"]:
            lines.append(
                f"  [{c['state']:12}] {c['name']:16} {c['transport']:9} {c['resolution']:10} "
                f"cap={c['capture_fps']:.1f}fps ai={c['inference_ms']:.0f}ms "
                f"recon={c['reconnects']}"
            )
        lines.append(f"  health: {data['health']['overall']}")
    except (requests.RequestException, KeyError, TypeError, ValueError) as exc:
        print(f"could not reach dashboard at {url}: {type(exc).__name__}")
        return 1
    print("\n".join(lines))
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.config) if args.config else None)
    print(f"configuration OK — {len(cfg.cameras)} camera(s), root={cfg.root}")
    for c in cfg.cameras:
        creds = "yes" if (c.username and c.password) else "NO (set in config\\.env)"
        print(f"  - {c.id}: {c.kind} host={c.host} creds={creds} enabled={c.enabled}")
    print(f"  AI: model={cfg.ai.model_path} providers={cfg.ai.providers}")
    print(f"  dashboard: http://{cfg.dashboard.host}:{cfg.dashboard.port}")
    return 0


def _cmd_probe(args: argparse.Namespace) -> int:
    from .camera.hd.source import HdVendorSource

    cfg = load_config(Path(args.config) if args.config else None)
    cam: CameraConfig | None = None
    if args.camera:
        cam = cfg.camera(args.camera)
    else:
        cam = next((c for c in cfg.cameras if c.kind == "hd_vendor"), None)
    if cam is None:
        print("no hd_vendor camera in config")
        return 1
    if not (cam.username and cam.password):
        print("no credentials — set CAMERA_USERNAME / CAMERA_PASSWORD in config\\.env, then retry")
        return 2
    source = HdVendorSource(cam)
    try:
        print(f"connecting to {cam.host}:{cam.control_port} …")
        import time

        source.open()
        deadline = time.monotonic() + 15
        decoded = 0
        while time.monotonic() < deadline and decoded < 30:
            if source.read() is not None:
                decoded += 1
        if decoded < 30:
            print(f"PROBE FAILED: only {decoded}/30 real frames decoded")
            return 3
        info = source.info
        print(f"PROBE PASS: {decoded} decoded frames, {info.codec}, {info.width}x{info.height}")
        return 0
    except (GorgonaError, OSError, ValueError) as exc:
        print(f"PROBE FAILED: {exc}")
        return 3
    finally:
        source.close()


def _cmd_autostart(args: argparse.Namespace, action: str) -> int:
    from .service import autostart

    cfg = load_config(Path(args.config) if args.config else None)
    if action == "install":
        return 0 if autostart.install(cfg.root) else 1
    if action == "uninstall":
        return 0 if autostart.uninstall(cfg.root) else 1
    info = autostart.status()
    for k, v in info.items():
        print(f"  {k}: {v}")
    return 0



def _cmd_discover(args: argparse.Namespace) -> int:
    from .camera.hd.client import HdClient

    print(f"discovering channels on {args.host}:{args.port} ...")
    try:
        info = HdClient.discover(
            host=args.host,
            username=args.username,
            password=args.password,
            control_port=args.port,
        )
        print(f"SUCCESS: board {info.board_name} reports {info.channels} channels")
        return 0
    except Exception as exc:
        print(f"DISCOVER FAILED: {exc}")
        return 1

def _cmd_cloud_token(args: argparse.Namespace) -> int:
    from .cloud.sync import create_token, fingerprint, read_token

    cfg = load_config(Path(args.config) if args.config else None)
    path, created = create_token(cfg.root, cfg.cloud.token_file)
    token = read_token(cfg.root, cfg.cloud.token_file)
    print(("created " if created else "already present: ") + str(path))
    # The Worker keeps only this digest (NODE_KEYS); the credential itself stays in the file.
    print(f"fingerprint (SHA-256): {fingerprint(token)}")
    return 0


def _cmd_cloud_backfill(args: argparse.Namespace) -> int:
    from .storage.db import EventStore
    from .storage.paths import DataPaths

    cfg = load_config(Path(args.config) if args.config else None)
    if not cfg.cloud.enabled:
        print("the cloud feed is off (cloud.enabled: false); nothing was queued")
        return 1
    paths = DataPaths.create(cfg.root, cfg.storage.data_dir)
    store = EventStore(paths.db_path, cloud_sync=True)
    try:
        queued = store.cloud_backfill()
        mode = store.cloud_backlog()["mode"]
    finally:
        store.close()
    if mode == "normal":
        print(f"queued {queued} stored event(s) for the cloud feed")
    else:
        print(f"scheduled a full cloud mirror rebuild from {queued} retained event(s)")
    return 0


def _cmd_cloud_retry_rejected(args: argparse.Namespace) -> int:
    from .storage.db import EventStore
    from .storage.paths import DataPaths

    cfg = load_config(Path(args.config) if args.config else None)
    if not cfg.cloud.enabled:
        print("the cloud feed is off (cloud.enabled: false); nothing was retried")
        return 1
    paths = DataPaths.create(cfg.root, cfg.storage.data_dir)
    store = EventStore(paths.db_path, cloud_sync=True)
    try:
        queued = store.cloud_retry_rejected(args.event_id)
    finally:
        store.close()
    if not queued:
        print("no refused event was requeued (it may already have a newer pending revision)")
        return 1
    print(f"requeued refused event {args.event_id}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="gorgona", description=APP_TITLE)
    p.add_argument("--config", help="path to gorgona.yaml")
    sub = p.add_subparsers(dest="command", required=True)

    r = sub.add_parser("run", help="start the monitor")
    r.add_argument("--service", action="store_true", help="headless (no console output)")
    sub.add_parser("status", help="query the running dashboard")
    sub.add_parser("dashboard-port", help="print the validated local dashboard port")
    sub.add_parser("open-dashboard", help="open the configured loopback dashboard")
    sub.add_parser("validate", help="validate configuration")
    pc = sub.add_parser("probe-camera", help="test the HD camera handshake")
    pc.add_argument("camera", nargs="?", help="camera id")
    sub.add_parser("install-autostart", help="install logon autostart task")
    sub.add_parser("uninstall-autostart", help="remove logon autostart task")
    sub.add_parser("autostart-status", help="show autostart task status")
    sub.add_parser("version", help="print version")
    d = sub.add_parser("discover", help="discover channels on an NVR")
    d.add_argument("host", help="IP address or hostname")
    d.add_argument("--port", type=int, default=6001, help="control port")
    d.add_argument("--username", default="", help="camera username")
    d.add_argument("--password", default="", help="camera password")
    sub.add_parser("cloud-token", help="create the cloud node credential (prints its fingerprint)")
    sub.add_parser("cloud-backfill", help="queue already stored events for the cloud feed")
    retry = sub.add_parser("cloud-retry-rejected", help="retry one refused cloud event")
    retry.add_argument("event_id", help="refused event ID")

    args = p.parse_args(argv)
    try:
        if args.command == "run":
            return _cmd_run(args)
        if args.command in ("dashboard-port", "open-dashboard"):
            cfg = load_config(Path(args.config) if args.config else None,
                              create_default=False, inject_secrets=False)
            if args.command == "dashboard-port":
                print(cfg.dashboard.port)
                return 0
            import webbrowser

            return 0 if webbrowser.open(f"http://127.0.0.1:{cfg.dashboard.port}/") else 1
        if args.command == "status":
            return _cmd_status(args)
        if args.command == "validate":
            return _cmd_validate(args)
        if args.command == "probe-camera":
            return _cmd_probe(args)
        if args.command == "install-autostart":
            return _cmd_autostart(args, "install")
        if args.command == "uninstall-autostart":
            return _cmd_autostart(args, "uninstall")
        if args.command == "autostart-status":
            return _cmd_autostart(args, "status")
        if args.command == "version":
            print(f"{APP_TITLE} v{__version__}")
            return 0
        if args.command == "discover":
            return _cmd_discover(args)
        if args.command == "cloud-token":
            return _cmd_cloud_token(args)
        if args.command == "cloud-backfill":
            return _cmd_cloud_backfill(args)
        if args.command == "cloud-retry-rejected":
            return _cmd_cloud_retry_rejected(args)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    except GorgonaError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
