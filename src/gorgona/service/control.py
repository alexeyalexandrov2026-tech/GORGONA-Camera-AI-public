"""The only object the HTTP layer is allowed to use to change the camera set.

It owns one ordering rule: **validate, then persist, then apply.**

Validation runs against a candidate *whole* configuration, so every constraint the loader would
enforce at startup - unique ids, per-kind required fields, field ranges - is enforced here for
free, and a request that would produce an unloadable file is rejected before anything is written.

Persisting before applying is deliberate. If the supervisor then fails to bring a pipeline up,
the configuration on disk is still correct: the watchdog reports the camera as down and the next
restart brings it back. The reverse order could leave a running camera that vanishes on restart,
which is far harder to explain.
"""

from __future__ import annotations

import contextlib
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import parse_qsl, urlsplit

from pydantic import ValidationError

from ..camera import onboarding
from ..config.loader import _inject_camera_secrets, stream_url
from ..config.schema import AlertsConfig, AppConfig, CameraConfig, SecurityConfig
from ..config.vault import protect
from ..config.writer import camera_env_keys, save_cameras, upsert_env
from ..core.errors import CameraAuthError, ConfigError, GorgonaError
from ..core.types import Frame
from ..obs.logging import get_logger

if TYPE_CHECKING:  # pragma: no cover - import cycle only matters for type checkers
    from .supervisor import Supervisor

log = get_logger("SYSTEM", "gorgona.control")

# A probe must not hang a dashboard request; the device answers a login in well under a second
# on a healthy LAN.
PROBE_TIMEOUT_S = 6.0
MAX_CHANNELS = 32


class CameraNotFoundError(GorgonaError):
    """No camera with that id is configured."""


class DuplicateCameraError(GorgonaError):
    """A camera with that id already exists."""


@dataclass(frozen=True, slots=True)
class ProbeResult:
    ok: bool
    detail: str
    board_name: str = ""
    codec: str = ""
    width: int = 0
    height: int = 0
    frame: Frame | None = field(default=None, repr=False, compare=False)
    auth_failed: bool = False


@dataclass(frozen=True, slots=True)
class DiscoveredChannel:
    channel: int
    ok: bool
    detail: str
    codec: str = ""
    width: int = 0
    height: int = 0
    auth_failed: bool = False


def validate_connection(cam: CameraConfig) -> None:
    """Dashboard endpoints may reuse credentials only for the configured recipient."""
    host = cam.host or ""
    if any(c in host for c in "/\\?#@%{}") or any(c.isspace() for c in host):
        raise ConfigError("Enter a host without a path or credentials.")
    if ":" in host and not (host.startswith("[") and host.endswith("]")):
        raise ConfigError("Enter ports separately from the host.")
    template = cam._url_template or cam.url
    if not template or cam.kind == "file":
        return
    schemes = {"rtsp": ("rtsp", "rtsps"), "snapshot": ("http", "https"),
               "mjpeg": ("http", "https"), "rtmp": ("rtmp", "rtmps"), "srt": ("srt",)}
    try:
        parts = urlsplit(template.replace("{host}", host))
        if (parts.scheme not in schemes.get(cam.kind, ())
                or parts.hostname != host.strip("[]").lower() or parts.port == 0
                or parts.username not in (None, "{user}") or parts.fragment
                or parts.password not in (None, "{password}") or "\\" in template
                or any(c.isspace() for c in template) or parts.netloc.count("@") > 1
                or any(t in parts.path + parts.query for t in ("{user}", "{password}"))
                or any(k.lower() in {"pass", "pwd", "password", "token", "key", "auth",
                                     "access_token", "apikey", "signature", "secret"}
                       for k, _ in parse_qsl(parts.query))):
            raise ValueError
    except ValueError:
        raise ConfigError("Use the same camera host and separate login fields.") from None


class CameraController:
    def __init__(self, supervisor: Supervisor) -> None:
        self._change_lock = threading.RLock()
        self._sup = supervisor
        self._cfg: AppConfig = supervisor._cfg
        self._root: Path = supervisor._cfg.root

    def _audit(self, camera_id: str, action: Literal["create", "edit", "delete", "rotate"],
               result: Literal["requested", "saved", "unconfirmed", "reconnect_required"]) -> None:
        try:
            onboarding.audit(self._root / self._cfg.storage.data_dir, camera_id, action, result)
        except OSError:
            if result == "requested":
                raise ConfigError("Cannot write the local camera audit log.") from None
            log.error("Cannot record camera action for %s", camera_id)

    def rotate(self, camera_id: str, expected_host: str, account: str,
               port: int, admin: str, secret: str, replacement: str,
               targets: list[str]) -> list[str]:
        """Only commit credentials after the device acknowledges the change."""
        with self._change_lock:
            cam = self._find(camera_id)
            if (not cam.host or cam.host != expected_host or not cam.username
                    or cam.username.get_secret_value() != account
                    or cam.kind not in ("onvif", "rtsp", "mjpeg", "snapshot")):
                raise ConfigError("Check the saved device address and exact camera username.")
            linked = [c for c in self._cfg.cameras if c.host == cam.host and c.username
                      and c.username.get_secret_value() == account and c.id in targets
                      and c.kind in ("rtsp", "onvif", "mjpeg", "snapshot")]
            if camera_id not in targets or sorted(c.id for c in linked) != sorted(targets):
                raise ConfigError("Select only channels sharing this device and login.")
            values = {}
            for item in linked:
                validate_connection(item)
                user_key, pwd_key = camera_env_keys(item.id)
                values[user_key] = protect(user_key, account)
                values[pwd_key] = protect(pwd_key, replacement)
            self._audit(camera_id, "rotate", "requested")
            try:
                onboarding.change_password(cam.host, port, admin, secret, account, replacement)
            except ConfigError:
                self._audit(camera_id, "rotate", "unconfirmed")
                raise
            try:
                upsert_env(self.env_path, values)
                for item in linked:
                    refreshed = CameraConfig.model_validate(item.model_dump(mode="json"))
                    _inject_camera_secrets(refreshed)
                    self._sup.update_camera(refreshed)
                    self._audit(item.id, "rotate", "saved")
            except Exception:
                self._audit(camera_id, "rotate", "reconnect_required")
                raise ConfigError(
                    "Device confirmed the change. Save the new login in camera settings "
                    "and reconnect. Do not repeat the password change."
                ) from None
            return [item.id for item in linked]

    # -- paths ---------------------------------------------------------------------------
    def set_lan(self, enabled: bool) -> None:
        from ..config.writer import save_dashboard
        from .network import configure_firewall

        with self._change_lock:
            configure_firewall(self._root, self._cfg.dashboard.port, enabled)
            save_dashboard(self.config_path, enabled)
            self._cfg.dashboard.lan_enabled = enabled
            self._sup.restart_api()

    def update_alerts(self, patch: dict[str, Any]) -> AlertsConfig:
        """Change how alerts are sent: validated, saved to gorgona.yaml, applied at once.

        A nested setting is merged one level down, so switching Telegram on keeps its minimum
        severity. The same lock as camera edits: both rewrite the same file.
        """
        from ..config.writer import save_alerts

        with self._change_lock:
            current = self._cfg.alerts.model_dump(mode="json")
            for key, value in patch.items():
                if isinstance(value, dict) and isinstance(current.get(key), dict):
                    current[key] = {**current[key], **value}
                else:
                    current[key] = value
            try:
                alerts = AlertsConfig.model_validate(current)
            except ValidationError as exc:
                raise ConfigError("; ".join(
                    ".".join(str(v) for v in e["loc"]) + ": " + e["msg"]
                    for e in exc.errors(include_input=False))) from exc
            save_alerts(self.config_path, alerts)
            self._cfg.alerts = alerts
            self._sup.restart_alerts()
            return alerts

    def update_security(self, patch: dict[str, Any]) -> SecurityConfig:
        """Change the night hours, lingering time or household cars: saved, applied at once."""
        from ..config.writer import save_security

        with self._change_lock:
            current = self._cfg.security.model_dump(mode="json")
            current.update(patch)
            try:
                security = SecurityConfig.model_validate(current)
            except ValidationError as exc:
                raise ConfigError("; ".join(
                    ".".join(str(v) for v in e["loc"]) + ": " + e["msg"]
                    for e in exc.errors(include_input=False))) from exc
            save_security(self.config_path, security)
            self._cfg.security = security
            self._sup._security.update_config(security)
            return security

    @property
    def config_path(self) -> Path:
        return self._cfg.source_path or self._root / "config" / "gorgona.yaml"

    @property
    def env_path(self) -> Path:
        if self.config_path.name.lower() == "gorgona.demo.yaml":
            return self._root / "data" / "demo" / ".env"
        return self._root / "config" / ".env"

    # -- reads ---------------------------------------------------------------------------
    def list_cameras(self) -> list[dict[str, Any]]:
        """Configuration merged with live runtime status; never includes a secret."""
        pipes = dict(self._sup._pipelines)
        out: list[dict[str, Any]] = []
        for cam in list(self._cfg.cameras):
            row = cam.model_dump(mode="json")
            row["has_credentials"] = bool(cam.username and cam.password)
            row["login_required"] = cam._credential_error
            pipe = pipes.get(cam.id)
            if pipe is not None:
                s = pipe.status
                row["runtime"] = {
                    "state": s.state,
                    "capture_fps": s.capture_fps,
                    "resolution": s.resolution,
                    "reconnects": s.reconnects,
                    "detail": s.detail,
                }
            else:
                row["runtime"] = None
            out.append(row)
        return out

    # -- writes --------------------------------------------------------------------------
    def create(self, spec: dict[str, Any], username: str | None, password: str | None) -> str:
        with self._change_lock:
            cid = str(spec.get("id") or "").strip()
            if not cid:
                raise ConfigError("camera id is required")
            if any(c.id == cid for c in self._cfg.cameras):
                raise DuplicateCameraError(f"camera already exists: {cid}")

            if any(camera_env_keys(c.id) == camera_env_keys(cid) for c in self._cfg.cameras):
                raise ConfigError("Choose a different camera identifier.")
            spec = {**spec, "shared_login": False}
            candidate = self._validated([*self._dump_existing(), spec])
            cam = candidate.camera(cid)
            if cam.kind == "hd_vendor":
                username, password = self._resolve_credentials(
                    "", username, password, cam.host or "", hd_port=cam.control_port
                )
            self._persist(candidate, cam, username, password)
            self._sup.add_camera(cam)
            self._audit(cid, "create", "saved")
            return cid

    def update(self, camera_id: str, patch: dict[str, Any]) -> None:
        with self._change_lock:
            current = self._find(camera_id)
            username = patch.pop("username", None)
            password = patch.pop("password", None)

            if current._credential_error and not (username and password):
                raise ConfigError("Enter the camera username and password on this Windows profile.")
            merged = current.model_dump(mode="json")
            if (patch.get("kind", current.kind) != current.kind
                    or patch.get("host", current.host) != current.host
                    or (current.kind == "hd_vendor" and
                        patch.get("control_port", current.control_port) != current.control_port)):
                merged["url"] = None
                merged["shared_login"] = False
                if (current.username or current.password) and not (username and password):
                    raise ConfigError("Re-enter credentials or use a new camera ID")
            merged.update(patch)
            merged["id"] = camera_id  # renaming would orphan the event history and the credentials

            # Substitute in place so the file does not reshuffle on every edit.
            candidate = self._validated(
                [merged if d["id"] == camera_id else d for d in self._dump_existing()]
            )
            cam = candidate.camera(camera_id)
            self._persist(candidate, cam, username, password)
            self._sup.update_camera(cam)
            self._audit(camera_id, "edit", "saved")

    def delete(self, camera_id: str) -> None:
        with self._change_lock:
            self._find(camera_id)
            remaining = [d for d in self._dump_existing() if d["id"] != camera_id]
            candidate = self._validated(remaining)
            save_cameras(self.config_path, candidate.cameras)
            self._sup.remove_camera(camera_id)
            self._audit(camera_id, "delete", "saved")

        # -- device probing ------------------------------------------------------------------

    def test(self, spec: dict[str, Any], username: str | None, password: str | None) -> ProbeResult:
        """Try a login (and one video frame) without persisting anything."""
        host = str(spec.get("host") or "").strip()
        if not host and spec.get('kind') != 'usb':
            return ProbeResult(False, "host is required")
        camera_id = str(spec.get("id") or "")
        for saved in self._cfg.cameras:
            if (saved.id == camera_id and saved.host == host
                    and saved.kind == spec.get("kind", saved.kind)):
                # The edit form deliberately omits the saved stream URL. Reuse its
                # template only for this camera and this host, as for credentials.
                spec = {**saved.model_dump(mode="json"), **spec}
                break
        channel = int(spec.get("channel") or 0)
        if spec.get("kind", "hd_vendor") == "hd_vendor" or any(
            c.id == camera_id and c.kind == spec.get("kind") for c in self._cfg.cameras
        ):
            hd = spec.get("kind", "hd_vendor") == "hd_vendor"
            # New channel IDs do not yet exist. Only a matching HD control endpoint
            # can share its saved viewing account with the new channel.
            saved_id = camera_id if any(c.id == camera_id for c in self._cfg.cameras) else ""
            user, pwd = self._resolve_credentials(
                saved_id, username, password, host,
                hd_port=int(spec.get("control_port") or 6001) if hd else None,
            )
        else:
            user, pwd = username or "", password or ""
        if spec.get("kind", "hd_vendor") != "hd_vendor":
            from pydantic import SecretStr

            from ..camera.registry import build_source

            try:
                candidate = {
                    **spec,
                    "id": "probe",
                    "name": "Probe",
                    "connect_timeout_s": PROBE_TIMEOUT_S,
                    "read_timeout_s": PROBE_TIMEOUT_S,
                }
                cam = CameraConfig.model_validate(candidate)
                validate_connection(cam)
                cam.username, cam.password = SecretStr(user), SecretStr(pwd)
                if cam.url:
                    cam._url_template = cam.url
                    cam.url = stream_url(cam.url, user, pwd, host)
                return _probe_source(build_source(cam, root=self._root))
            except (ValueError, GorgonaError):
                return ProbeResult(False, "Check the stream type, address and URL")
        return _probe_channel(
            host,
            int(spec.get("control_port") or 6001),
            int(spec.get("stream_port") or 6002),
            user,
            pwd,
            channel,
            0 if spec.get("stream") == "main" else 1,
        )

    def discover(
        self,
        host: str,
        username: str | None,
        password: str | None,
        *,
        control_port: int = 6001,
        stream_port: int = 6002,
        max_channels: int = 8,
        first_channel: int = 0,
        stream: Literal["main", "sub"] = "sub",
    ) -> list[DiscoveredChannel]:
        """Walk the channel slots and report which ones actually deliver video.

        An empty slot may answer a handshake. Only a decoded frame counts as video.
        """
        user, pwd = self._resolve_credentials(
            "", username, password, host, hd_port=control_port
        )
        found: list[DiscoveredChannel] = []
        if not 0 <= first_channel < MAX_CHANNELS:
            raise ConfigError("Invalid first channel")
        for ch in range(first_channel, min(first_channel + max_channels, MAX_CHANNELS)):
            r = _probe_channel(host, control_port, stream_port, user, pwd, ch,
                               0 if stream == "main" else 1)
            found.append(
                DiscoveredChannel(
                    channel=ch,
                    ok=r.ok,
                    detail=r.detail,
                    codec=r.codec,
                    width=r.width,
                    height=r.height,
                    auth_failed=r.auth_failed,
                )
            )
            if r.auth_failed:
                break
        return found

    # -- helpers -------------------------------------------------------------------------
    def _find(self, camera_id: str) -> CameraConfig:
        for c in self._cfg.cameras:
            if c.id == camera_id:
                return c
        raise CameraNotFoundError(camera_id)

    def _dump_existing(self) -> list[dict[str, Any]]:
        return [c.model_dump(mode="json") for c in self._cfg.cameras]

    def _validated(self, cameras: list[dict[str, Any]]) -> AppConfig:
        """Validate the whole document, so loader-level rules apply to dashboard edits too."""
        data = self._cfg.model_dump(mode="json")
        data["cameras"] = cameras
        try:
            cfg = AppConfig.model_validate(data)
        except ValidationError as exc:
            errors = "; ".join(
                ".".join(str(v) for v in e["loc"]) + ": " + e["msg"]
                for e in exc.errors(include_input=False)
            )
            raise ConfigError(errors) from exc
        cfg.root = self._root
        return cfg

    def _write_credentials(
        self, camera_id: str, username: str | None, password: str | None
    ) -> None:
        user_key, pwd_key = camera_env_keys(camera_id)
        values = {}
        if username:
            values[user_key] = protect(user_key, username)
        if password:
            values[pwd_key] = protect(pwd_key, password)
        if values:
            upsert_env(self.env_path, values)

    def _persist(
        self, candidate: AppConfig, cam: CameraConfig, username: str | None, password: str | None
    ) -> None:
        from ..config.writer import _atomic_write

        validate_connection(cam)
        prior_file = self.env_path.read_text(encoding="utf-8") if self.env_path.exists() else None
        keys = camera_env_keys(cam.id)
        prior_env = {key: os.environ.get(key) for key in keys}
        try:
            # Do not inherit credentials from a recycled identifier.
            if (not any(c.id == cam.id for c in self._cfg.cameras)
                    and any(os.environ.get(k) for k in keys)):
                upsert_env(self.env_path, {k: "" for k in keys})
            self._write_credentials(cam.id, username, password)
            _inject_camera_secrets(cam)
            save_cameras(self.config_path, candidate.cameras)
        except Exception:
            if prior_file is not None:
                _atomic_write(self.env_path, prior_file)
            else:
                self.env_path.unlink(missing_ok=True)
            for key, value in prior_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            raise

    def _resolve_credentials(
        self, camera_id: str, username: str | None, password: str | None, host: str,
        *, hd_port: int | None = None,
    ) -> tuple[str, str]:
        # Never send an existing device's credentials to a newly entered, different host.
        for cam in self._cfg.cameras:
            if cam.host != host or (camera_id and cam.id != camera_id):
                continue
            if hd_port is not None and (cam.kind != "hd_vendor" or cam.control_port != hd_port):
                continue
            if cam.username and cam.password:
                if username and username != cam.username.get_secret_value() and not password:
                    continue
                return (
                    username or cam.username.get_secret_value(),
                    password or cam.password.get_secret_value(),
                )
        return username or "", password or ""


def _probe_channel(
    host: str,
    control_port: int,
    stream_port: int,
    username: str,
    password: str,
    channel: int,
    stream_type: int,
) -> ProbeResult:
    """Exercise the production transport AND decoder, without changing configuration."""
    from pydantic import SecretStr

    from ..camera.hd.source import HdVendorSource

    cam = CameraConfig(
        id="probe",
        name="Probe",
        kind="hd_vendor",
        host=host,
        control_port=control_port,
        stream_port=stream_port,
        channel=channel,
        stream="main" if stream_type == 0 else "sub",
        username=SecretStr(username),
        password=SecretStr(password),
        connect_timeout_s=PROBE_TIMEOUT_S,
        auth_timeout_s=PROBE_TIMEOUT_S,
        read_timeout_s=PROBE_TIMEOUT_S,
    )
    source = HdVendorSource(cam)
    return _probe_source(source)


def _probe_source(source: Any) -> ProbeResult:
    from ..core.clock import monotonic

    try:
        source.open()
        deadline = monotonic() + PROBE_TIMEOUT_S
        while monotonic() < deadline:
            frame = source.read()
            if frame is not None:
                return ProbeResult(
                    True,
                    "Video decoded successfully",
                    codec=source.info.codec,
                    width=frame.width,
                    height=frame.height,
                    frame=frame,
                )
        return ProbeResult(False, "No decoded video arrived before the timeout")
    except CameraAuthError:
        return ProbeResult(False, "Check the device login and access rights.", auth_failed=True)
    except (GorgonaError, OSError, ValueError):
        # Network libraries may include credential-bearing URLs in exception strings.
        return ProbeResult(
            False, "Connection or decoding failed. Check address, credentials and channel."
        )
    finally:
        with contextlib.suppress(Exception):
            source.close()
