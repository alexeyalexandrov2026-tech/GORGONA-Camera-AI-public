"""Load, validate, and secret-inject the application configuration.

Order of operations:
  1. Resolve the install root.
  2. Load ``config\\.env`` into the process environment (without overriding real env vars).
  3. Parse ``config\\gorgona.yaml`` (create a default if absent).
  4. Build & validate the :class:`AppConfig`.
  5. Inject per-camera credentials and alert secrets from the environment, registering each with
     the log redactor and resolving any ``{user}/{password}/{host}`` templates in stream URLs.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from urllib.parse import quote

import yaml
from dotenv import dotenv_values
from pydantic import SecretStr, ValidationError

from ..core.errors import ConfigError
from .schema import AppConfig, CameraConfig
from .secrets import get_secret

DEFAULT_YAML = """\
# Set up your cameras in the dashboard. Credentials are stored separately in config/.env.
cameras: []
ai:
  providers: [directml, cpu]
  max_infer_fps: 2
  idle_infer_interval_s: 3
storage:
  data_dir: data
  max_disk_gb: 15
  min_free_gb: 5
dashboard:
  host: 127.0.0.1
  port: 8765
  allow_write_api: true
  lan_enabled: false
"""


def resolve_root(explicit: Path | None = None) -> Path:
    if explicit:
        return explicit.resolve()
    env = os.environ.get("GORGONA_ROOT")
    if env:
        return Path(env).resolve()
    # src/gorgona/config/loader.py -> up 4 = install root
    return Path(__file__).resolve().parents[3]


def load_dotenv(env_path: Path) -> None:
    """Minimal .env loader (KEY=VALUE lines); does not override existing environment values."""
    if not env_path.exists():
        return
    for key, val in dotenv_values(env_path, interpolate=False).items():
        if key and val is not None and key not in os.environ:
            os.environ[key] = val


def stream_url(template: str, user: str, password: str, host: str) -> str:
    """A probe and the subsequent decoder must use the exact same address."""
    return (template.replace("{user}", quote(user, safe=""))
            .replace("{password}", quote(password, safe=""))
            .replace("{host}", host))


def _inject_camera_secrets(cam: CameraConfig) -> None:
    upper = cam.id.upper().replace("-", "_")
    user = get_secret(f"CAMERA_{upper}_USERNAME")
    pwd = get_secret(f"CAMERA_{upper}_PASSWORD")
    if cam.shared_login:
        user = user or get_secret("CAMERA_USERNAME")
        pwd = pwd or get_secret("CAMERA_PASSWORD")
    if user is not None:
        cam.username = SecretStr(user)
    if pwd is not None:
        cam.password = SecretStr(pwd)
    if cam.url:
        cam._url_template = cam.url
        cam.url = stream_url(cam.url, user or "", pwd or "", cam.host or "")


def load_config(
    config_path: Path | None = None, root: Path | None = None, create_default: bool = True,
    *, inject_secrets: bool = True,
) -> AppConfig:
    root = resolve_root(root)
    cfg_dir = root / "config"
    cfg_path = config_path or (cfg_dir / "gorgona.yaml")

    demo = cfg_path.name.lower() == "gorgona.demo.yaml"
    if demo:
        create_default = inject_secrets = False
    if inject_secrets:
        load_dotenv(cfg_dir / ".env")

    if not cfg_path.exists():
        if not create_default:
            raise ConfigError(f"configuration not found: {cfg_path}")
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(DEFAULT_YAML, encoding="utf-8")

    try:
        data: dict[str, Any] = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {cfg_path}: {exc}") from exc

    try:
        cfg = AppConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"configuration invalid ({cfg_path}):\n{exc}") from exc

    cfg.root = root
    cfg.source_path = cfg_path.resolve()
    if demo:
        demo_dir = root / "data" / "demo"
        if ((root / cfg.storage.data_dir).resolve() != demo_dir
                or cfg.storage.backup_dir or cfg.storage.google_drive_token_file
                or cfg.ai.read_plates or cfg.alerts.enabled or cfg.netsense.enabled
                or cfg.cloud.enabled
                or cfg.remote.enabled or cfg.tunnel.enabled or cfg.dashboard.allow_write_api
                or cfg.dashboard.host != "127.0.0.1" or cfg.dashboard.lan_enabled
                or not cfg.cameras or any(c.kind != "synthetic" for c in cfg.cameras)):
            raise ConfigError("Demo requires isolated storage and offline synthetic cameras")
        if (cfg_dir / "gorgona.yaml").exists():
            live = load_config(root=root, inject_secrets=False, create_default=False)
            live_dir = (root / live.storage.data_dir).resolve()
            if live_dir.is_relative_to(demo_dir) or live.dashboard.port == cfg.dashboard.port:
                raise ConfigError("Demo storage or port conflicts with the installed monitor")
    if not inject_secrets:
        return cfg
    for cam in cfg.cameras:
        try:
            _inject_camera_secrets(cam)
        except ConfigError:
            # A missing Windows profile must not take unrelated cameras offline.
            from ..obs.logging import get_logger

            cam.enabled = False
            cam._credential_error = True
            get_logger("SYSTEM", "gorgona.config").error(
                "Re-enter the camera login on this Windows profile for %s", cam.id
            )
    # Register alert/webhook/dashboard secrets for redaction (read lazily by providers too).
    for name in ("TELEGRAM_BOT_TOKEN", "SMTP_PASSWORD", "GORGONA_DASHBOARD_TOKEN", "WEBHOOK_URL"):
        get_secret(name)
    return cfg
