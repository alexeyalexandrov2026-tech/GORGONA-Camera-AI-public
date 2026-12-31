"""Persist configuration changes made through the dashboard.

Three rules shape this module:

* **Never lose the operator's file.** ``gorgona.yaml`` is hand-written and commented; people edit
  it directly. Writes go through ruamel's round-trip parser so comments, key order and formatting
  survive, and only the keys we actually change are touched. A plain ``yaml.safe_dump`` would
  silently erase every comment in the file.
* **Never write a secret into YAML.** Credentials belong in ``config\\.env`` and nowhere else.
  :class:`~gorgona.config.schema.CameraConfig` marks them ``exclude=True``, and
  :func:`save_cameras` asserts the rule rather than trusting it.
* **Never leave a half-written file.** Every write is: back up, write a sibling temp file,
  ``os.replace``. On Windows the replace can lose a race with an antivirus scanner or a cloud-sync
  client holding the file, so it is retried briefly before failing loudly.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import secrets
import shutil
import time
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap
from ruamel.yaml.scalarstring import DoubleQuotedScalarString

from ..core.errors import ConfigError
from ..obs.logging import get_logger
from .schema import AlertsConfig, CameraConfig, SecurityConfig

log = get_logger("SYSTEM", "gorgona.config.writer")

TOKEN_KEY = "GORGONA_DASHBOARD_TOKEN"

_REPLACE_ATTEMPTS = 5
_REPLACE_BACKOFF_S = 0.1

# Written for every camera even when it equals the default, because these are the fields a human
# scanning the file needs in order to tell one entry from another.
_ALWAYS_WRITE = ("id", "name", "kind")


def _yaml() -> YAML:
    y = YAML(typ="rt")
    y.preserve_quotes = True
    y.width = 100  # match the project's line length so round-tripping does not reflow comments
    return y


def _atomic_write(path: Path, text: str) -> None:
    """Replace ``path`` with ``text``, keeping a ``.bak`` of the previous contents."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        with contextlib.suppress(OSError):
            shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
    tmp = path.with_name(f"{path.name}.tmp{secrets.token_hex(6)}")
    tmp.write_text(text, encoding="utf-8")
    last: OSError | None = None
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(tmp, path)
            return
        except OSError as exc:  # AV scanner / cloud sync holding the file open
            last = exc
            time.sleep(_REPLACE_BACKOFF_S * (attempt + 1))
    with contextlib.suppress(OSError):
        tmp.unlink()
    raise ConfigError(
        f"could not replace {path} after {_REPLACE_ATTEMPTS} attempts ({last}); "
        f"the previous configuration is intact"
    )


def _camera_to_mapping(cam: CameraConfig) -> dict[str, Any]:
    """Plain-data view of a camera: JSON-safe, defaults omitted, secrets impossible."""
    data = cam.model_dump(mode="json", exclude_defaults=True)
    for key in _ALWAYS_WRITE:
        data[key] = getattr(cam, key)
    # `exclude=True` on the secret fields should make this unreachable; assert rather than trust,
    # because the cost of being wrong is a password committed to a config file.
    leaked = {k for k in ("username", "password") if k in data}
    if leaked:
        raise ConfigError(f"refusing to write credentials to YAML: {sorted(leaked)}")
    return data


def save_cameras(cfg_path: Path, cameras: list[CameraConfig]) -> None:
    """Rewrite the ``cameras:`` list, leaving the rest of the document untouched.

    Existing entries are updated in place so their comments and any keys we do not manage
    survive; entries whose id disappeared are removed; new ids are appended.
    """
    yaml = _yaml()
    try:
        doc = yaml.load(cfg_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"cannot read {cfg_path}: {exc}") from exc
    if not isinstance(doc, dict):
        raise ConfigError(f"{cfg_path} is not a YAML mapping")

    existing = {}
    for entry in doc.get("cameras") or []:
        if isinstance(entry, dict) and "id" in entry:
            existing[str(entry["id"])] = entry

    rebuilt = []
    for cam in cameras:
        data = _camera_to_mapping(cam)
        node = existing.get(cam.id)
        if node is None:
            node = CommentedMap()
            for key, value in data.items():
                node[key] = value
        else:
            for key, value in data.items():
                node[key] = value
            # Drop keys the model no longer emits (e.g. a field reset to its default).
            for stale in [k for k in list(node.keys()) if k not in data]:
                del node[stale]
        rebuilt.append(node)

    doc["cameras"] = rebuilt
    buf = io.StringIO()
    yaml.dump(doc, buf)
    _atomic_write(cfg_path, buf.getvalue())
    log.info("configuration written: %d camera(s) -> %s", len(cameras), cfg_path)


def upsert_env(env_path: Path, values: dict[str, str]) -> None:
    """Set ``KEY=value`` lines in ``.env``, preserving comments, blank lines and order.

    The values are also pushed into ``os.environ`` because :func:`~gorgona.config.loader.
    load_dotenv` runs once at startup and never overrides an existing variable, so a freshly
    written credential would otherwise stay invisible until the next restart.
    """
    if not values:
        return
    if any(not re.fullmatch(r"[A-Z][A-Z0-9_]*", k) for k in values):
        raise ConfigError("invalid environment variable name")
    if any("\n" in v or "\r" in v or "\x00" in v for v in values.values()):
        raise ConfigError("credentials cannot contain line breaks or NUL")

    def encoded(value: str) -> str:
        return (
            value
            if re.fullmatch(r"[a-zA-Z0-9_./:@+-]*", value)
            else json.dumps(value, ensure_ascii=False)
        )

    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    remaining = dict(values)

    out: list[str] = []
    for raw in lines:
        stripped = raw.strip()
        key = stripped.partition("=")[0].strip() if "=" in stripped else ""
        if key and not stripped.startswith("#") and key in remaining:
            out.append(f"{key}={encoded(remaining.pop(key))}")
        elif key in values:
            continue
        else:
            out.append(raw)

    if remaining:
        if out and out[-1].strip():
            out.append("")
        out.append("# --- written by the dashboard ---")
        out.extend(f"{k}={encoded(v)}" for k, v in remaining.items())

    _atomic_write(env_path, "\n".join(out) + "\n")
    for key, value in values.items():
        os.environ[key] = value
    log.info("secrets updated in %s (%d key(s))", env_path, len(values))


def camera_env_keys(camera_id: str) -> tuple[str, str]:
    """The per-camera credential variable names, matching the loader's own mangling."""
    upper = camera_id.upper().replace("-", "_")
    return f"CAMERA_{upper}_USERNAME", f"CAMERA_{upper}_PASSWORD"


def ensure_dashboard_token(env_path: Path) -> str:
    """Return the dashboard token, generating and persisting one on first use.

    Write endpoints are useless as a security boundary without a token, and a blank default in
    ``.env.example`` means a fresh install would otherwise accept writes from anything that can
    reach the port.
    """
    current = os.environ.get(TOKEN_KEY, "").strip()
    if current:
        return current
    token = secrets.token_urlsafe(24)
    upsert_env(env_path, {TOKEN_KEY: token})
    log.info("dashboard token generated (stored in %s)", env_path)
    return token


def save_dashboard(cfg_path: Path, enabled: bool) -> None:
    yaml = _yaml()
    doc = yaml.load(cfg_path.read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise ConfigError("configuration is not a mapping")
    settings = doc.setdefault("dashboard", CommentedMap())
    settings["lan_enabled"] = enabled
    # Listener mode is derived from lan_enabled; preserve a safe default on disk.
    settings["host"] = "127.0.0.1"
    buf = io.StringIO()
    yaml.dump(doc, buf)
    _atomic_write(cfg_path, buf.getvalue())


_CLOCK = re.compile(r"^\d{1,2}:\d{2}$")


def _merge_into(node: dict[str, Any], values: dict[str, Any]) -> None:
    """Update a YAML mapping in place, so comments on the keys that stay are kept.

    A time of day is written in quotes: the loader reads YAML 1.1, where a bare 23:00 is the
    number 1380 (base 60) - and a quiet-hours start that is not a string stops the monitor.
    """
    for key, value in values.items():
        existing = node.get(key)
        if isinstance(value, dict) and isinstance(existing, dict):
            _merge_into(existing, value)
        elif isinstance(value, str) and _CLOCK.match(value):
            node[key] = DoubleQuotedScalarString(value)
        elif isinstance(value, dict):
            fresh = CommentedMap()
            _merge_into(fresh, value)
            node[key] = fresh
        else:
            node[key] = value


def save_alerts(cfg_path: Path, alerts: AlertsConfig) -> None:
    """Rewrite the ``alerts:`` section, leaving the rest of the file - comments too - as it was.

    Alert settings hold no secrets: channel credentials live in config\\.env and never pass here.
    """
    _save_section(cfg_path, "alerts", alerts.model_dump(mode="json"))


def save_security(cfg_path: Path, security: SecurityConfig) -> None:
    """Rewrite the ``security:`` section: night hours, lingering time, the household's cars.

    Plates are written in quotes: a plate of digits alone would come back as a number, without
    its leading zeros.
    """
    values = security.model_dump(mode="json")
    values["known_plates"] = [{"plate": DoubleQuotedScalarString(p["plate"]), "name": p["name"]}
                              for p in values["known_plates"]]
    _save_section(cfg_path, "security", values)


def _save_section(cfg_path: Path, name: str, values: dict[str, Any]) -> None:
    yaml = _yaml()
    doc = yaml.load(cfg_path.read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise ConfigError("configuration is not a mapping")
    node = doc.get(name)
    if not isinstance(node, dict):
        node = CommentedMap()
        doc[name] = node
    _merge_into(node, values)
    buf = io.StringIO()
    yaml.dump(doc, buf)
    _atomic_write(cfg_path, buf.getvalue())
