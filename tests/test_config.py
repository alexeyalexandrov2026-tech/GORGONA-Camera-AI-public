"""Tests for the configuration layer.

Covers :mod:`gorgona.config.schema` (validation rules), :mod:`gorgona.config.loader`
(default-yaml creation, .env loading, secret injection, URL templating) and
:mod:`gorgona.config.secrets` (SecretStr handling / redaction registration).

Everything runs against ``tmp_path``; the real ``config/`` and ``data/`` trees are never
touched and no network/camera/GPU is required.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import SecretStr, ValidationError

from gorgona.config import loader as loader_mod
from gorgona.config.loader import (
    DEFAULT_YAML,
    load_config,
    load_dotenv,
    resolve_root,
)
from gorgona.config.schema import (
    AppConfig,
    CameraConfig,
    ZoneConfig,
)
from gorgona.config.secrets import get_plain, get_secret
from gorgona.core.errors import ConfigError
from gorgona.obs.logging import RedactingFilter

HOST_REQUIRED_KINDS = ("hd_vendor", "rtsp", "mjpeg", "snapshot", "onvif")

# Environment names the config layer reads. Cleared before every test so ambient
# values on the developer machine can never make a test pass or fail by accident.
_SECRET_ENV_KEYS = (
    "TELEGRAM_BOT_TOKEN",
    "SMTP_PASSWORD",
    "GORGONA_DASHBOARD_TOKEN",
    "WEBHOOK_URL",
)


@pytest.fixture(autouse=True)
def _isolated_env() -> Any:
    """Snapshot/restore ``os.environ`` and strip config-relevant vars for the test.

    ``load_dotenv`` mutates ``os.environ`` directly (not via monkeypatch), so a full
    snapshot/restore is the only reliable isolation.
    """
    saved = dict(os.environ)
    for key in list(os.environ):
        if key.startswith(("CAMERA_", "GORGONA_")) or key in _SECRET_ENV_KEYS:
            del os.environ[key]
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


# --------------------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------------------

def _cam(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"id": "cam1", "name": "Cam One", "kind": "synthetic"}
    base.update(over)
    return base


def _write_yaml(root: Path, data: dict[str, Any]) -> Path:
    cfg_dir = root / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    path = cfg_dir / "gorgona.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _scrubbed(text: str) -> str:
    """Push ``text`` through the logging redactor and return what would be logged."""
    record = logging.LogRecord("t", logging.INFO, __file__, 1, text, None, None)
    RedactingFilter().filter(record)
    return str(record.msg)


# ======================================================================================
# schema: AppConfig
# ======================================================================================

def test_app_config_fixture_is_valid(app_config: AppConfig) -> None:
    assert isinstance(app_config, AppConfig)
    assert [c.id for c in app_config.cameras] == ["cam1"]
    assert app_config.ai.enabled is False
    assert app_config.events.confirm_frames == 1


def test_minimal_app_config_applies_defaults() -> None:
    cfg = AppConfig(cameras=[CameraConfig(**_cam())])
    assert cfg.ai.enabled is True
    assert cfg.motion.sensitivity == "medium"
    assert cfg.storage.data_dir == "data"
    assert cfg.dashboard.port == 8765
    assert cfg.logging.level == "INFO"
    assert cfg.root == Path(".")


def test_camera_lookup_by_id_and_keyerror() -> None:
    cfg = AppConfig(cameras=[CameraConfig(**_cam(id="a")), CameraConfig(**_cam(id="b"))])
    assert cfg.camera("b").id == "b"
    with pytest.raises(KeyError):
        cfg.camera("nope")


def test_duplicate_camera_ids_rejected() -> None:
    cams = [CameraConfig(**_cam(id="dup")), CameraConfig(**_cam(id="dup", name="Other"))]
    with pytest.raises(ValidationError) as excinfo:
        AppConfig(cameras=cams)
    assert "duplicate camera ids" in str(excinfo.value)
    assert "dup" in str(excinfo.value)


def test_distinct_camera_ids_accepted() -> None:
    cfg = AppConfig(cameras=[CameraConfig(**_cam(id="a")), CameraConfig(**_cam(id="b"))])
    assert len(cfg.cameras) == 2


def test_empty_camera_list_opens_first_run_setup() -> None:
    assert AppConfig(cameras=[]).cameras == []


def test_app_config_forbids_unknown_top_level_keys() -> None:
    with pytest.raises(ValidationError) as excinfo:
        AppConfig.model_validate({"cameras": [_cam()], "bogus": 1})
    assert "bogus" in str(excinfo.value)


# ======================================================================================
# schema: CameraConfig source requirements
# ======================================================================================

@pytest.mark.parametrize("kind", HOST_REQUIRED_KINDS)
def test_kind_requiring_host_raises_without_host(kind: str) -> None:
    with pytest.raises(ValidationError) as excinfo:
        CameraConfig(**_cam(kind=kind))
    msg = str(excinfo.value)
    assert "requires 'host'" in msg
    assert kind in msg
    assert "cam1" in msg


@pytest.mark.parametrize("kind", HOST_REQUIRED_KINDS)
def test_kind_requiring_host_ok_with_host(kind: str) -> None:
    url = "http://{host}/stream" if kind == "mjpeg" else None
    cam = CameraConfig(**_cam(kind=kind, host="10.0.0.99", url=url))
    assert cam.kind == kind
    assert cam.host == "10.0.0.99"


def test_rtsp_with_url_but_no_host_still_raises() -> None:
    """Host is required for rtsp even when an explicit url is supplied."""
    with pytest.raises(ValidationError) as excinfo:
        CameraConfig(**_cam(kind="rtsp", url="rtsp://10.0.0.9:554/s1"))
    assert "requires 'host'" in str(excinfo.value)


def test_file_kind_without_url_raises() -> None:
    with pytest.raises(ValidationError) as excinfo:
        CameraConfig(**_cam(kind="file"))
    assert "requires 'url'" in str(excinfo.value)


def test_file_kind_with_url_ok() -> None:
    cam = CameraConfig(**_cam(kind="file", url="C:/clips/sample.mp4"))
    assert cam.host is None
    assert cam.url == "C:/clips/sample.mp4"


def test_synthetic_kind_needs_neither_host_nor_url() -> None:
    cam = CameraConfig(**_cam(kind="synthetic"))
    assert cam.host is None and cam.url is None


def test_unknown_camera_kind_rejected() -> None:
    with pytest.raises(ValidationError):
        CameraConfig(**_cam(kind="telepathy"))


def test_camera_defaults() -> None:
    cam = CameraConfig(**_cam())
    assert cam.enabled is True
    assert (cam.control_port, cam.stream_port, cam.http_port) == (6001, 6002, 80)
    assert cam.stream == "sub"
    assert cam.transport == "tcp"
    assert cam.target_fps == 12.0
    assert cam.zones == []
    assert cam.reconnect.base_s == 1.0 and cam.reconnect.factor == 2.0


def test_camera_forbids_unknown_keys() -> None:
    with pytest.raises(ValidationError) as excinfo:
        CameraConfig(**_cam(nickname="spooky"))
    assert "nickname" in str(excinfo.value)


@pytest.mark.parametrize("port", [0, 65536, -1])
def test_invalid_port_rejected(port: int) -> None:
    with pytest.raises(ValidationError):
        CameraConfig(**_cam(control_port=port))


@pytest.mark.parametrize("fps", [0, -3, 61])
def test_invalid_target_fps_rejected(fps: float) -> None:
    with pytest.raises(ValidationError):
        CameraConfig(**_cam(target_fps=fps))


# ======================================================================================
# schema: ZoneConfig polygons
# ======================================================================================

def test_zone_polygon_empty_is_allowed() -> None:
    zone = ZoneConfig(name="whole-frame")
    assert zone.polygon == []
    assert zone.kind == "include"
    assert zone.sensitivity == "medium"


@pytest.mark.parametrize(
    "polygon",
    [
        [(0.1, 0.1)],
        [(0.1, 0.1), (0.9, 0.1)],
    ],
)
def test_zone_polygon_with_fewer_than_three_points_rejected(
    polygon: list[tuple[float, float]],
) -> None:
    with pytest.raises(ValidationError) as excinfo:
        ZoneConfig(name="bad", polygon=polygon)
    assert "at least 3 vertices" in str(excinfo.value)


def test_zone_polygon_with_three_points_accepted() -> None:
    zone = ZoneConfig(name="tri", polygon=[(0.0, 0.0), (1.0, 0.0), (0.5, 1.0)])
    assert len(zone.polygon) == 3


@pytest.mark.parametrize("bad_point", [(1.5, 0.5), (0.5, -0.2)])
def test_zone_polygon_vertices_must_be_normalized(bad_point: tuple[float, float]) -> None:
    with pytest.raises(ValidationError):
        ZoneConfig(name="oob", polygon=[(0.0, 0.0), (1.0, 0.0), bad_point])


def test_camera_accepts_zones_with_mixed_polygons() -> None:
    cam = CameraConfig(
        **_cam(
            zones=[
                {"name": "all", "polygon": []},
                {"name": "gate", "kind": "exclude",
                 "polygon": [(0.0, 0.0), (0.5, 0.0), (0.5, 0.5)]},
            ]
        )
    )
    assert [z.name for z in cam.zones] == ["all", "gate"]
    assert cam.zones[1].kind == "exclude"


def test_invalid_zone_inside_camera_bubbles_up() -> None:
    with pytest.raises(ValidationError) as excinfo:
        CameraConfig(**_cam(zones=[{"name": "bad", "polygon": [(0.1, 0.1), (0.2, 0.2)]}]))
    assert "at least 3 vertices" in str(excinfo.value)


# ======================================================================================
# loader: resolve_root
# ======================================================================================

def test_resolve_root_explicit_wins_over_env(tmp_path: Path) -> None:
    os.environ["GORGONA_ROOT"] = str(tmp_path / "from-env")
    explicit = tmp_path / "explicit"
    explicit.mkdir()
    assert resolve_root(explicit) == explicit.resolve()


def test_resolve_root_reads_env(tmp_path: Path) -> None:
    os.environ["GORGONA_ROOT"] = str(tmp_path)
    assert resolve_root() == tmp_path.resolve()


def test_resolve_root_defaults_to_install_root() -> None:
    root = resolve_root()
    assert (root / "src" / "gorgona" / "config" / "loader.py").is_file()


# ======================================================================================
# loader: load_config / default yaml
# ======================================================================================

def test_load_config_creates_default_yaml_when_missing(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config" / "gorgona.yaml"
    assert not cfg_path.exists()

    cfg = load_config(root=tmp_path)

    assert cfg_path.is_file()
    assert cfg_path.read_text(encoding="utf-8") == DEFAULT_YAML
    assert isinstance(cfg, AppConfig)
    assert cfg.cameras == []
    assert "10.0.0.73" not in DEFAULT_YAML
    assert cfg.ai.providers == ["directml", "cpu"]
    assert cfg.root == tmp_path.resolve()


def test_default_yaml_is_itself_valid() -> None:
    cfg = AppConfig.model_validate(yaml.safe_load(DEFAULT_YAML))
    assert cfg.dashboard.port == 8765
    assert cfg.alerts.windows.enabled is True


def test_load_config_is_idempotent_and_does_not_rewrite(tmp_path: Path) -> None:
    load_config(root=tmp_path)
    cfg_path = tmp_path / "config" / "gorgona.yaml"
    cfg_path.write_text(
        yaml.safe_dump({"cameras": [_cam(id="edited")]}, sort_keys=False), encoding="utf-8"
    )

    cfg = load_config(root=tmp_path)

    assert [c.id for c in cfg.cameras] == ["edited"]


def test_load_config_without_create_default_raises(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load_config(root=tmp_path, create_default=False)
    assert "configuration not found" in str(excinfo.value)


def test_load_config_reads_existing_yaml(tmp_path: Path) -> None:
    _write_yaml(tmp_path, {"cameras": [_cam(id="porch", name="Porch")],
                           "dashboard": {"port": 9100}})

    cfg = load_config(root=tmp_path)

    assert cfg.camera("porch").name == "Porch"
    assert cfg.dashboard.port == 9100


def test_load_config_accepts_explicit_config_path(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    alt = tmp_path / "config" / "alternate.yaml"
    alt.write_text(yaml.safe_dump({"cameras": [_cam(id="alt")]}), encoding="utf-8")

    cfg = load_config(config_path=alt, root=tmp_path)

    assert [c.id for c in cfg.cameras] == ["alt"]
    assert not (tmp_path / "config" / "gorgona.yaml").exists()


def test_load_config_invalid_yaml_raises_config_error(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "gorgona.yaml").write_text("cameras: [ unclosed\n  - nope", encoding="utf-8")

    with pytest.raises(ConfigError) as excinfo:
        load_config(root=tmp_path)
    assert "invalid YAML" in str(excinfo.value)


def test_load_config_schema_violation_raises_config_error(tmp_path: Path) -> None:
    _write_yaml(tmp_path, {"cameras": [_cam(id="dup"), _cam(id="dup", name="Two")]})

    with pytest.raises(ConfigError) as excinfo:
        load_config(root=tmp_path)
    assert "configuration invalid" in str(excinfo.value)
    assert "duplicate camera ids" in str(excinfo.value)


def test_load_config_missing_host_raises_config_error(tmp_path: Path) -> None:
    _write_yaml(tmp_path, {"cameras": [_cam(id="rt", kind="rtsp")]})

    with pytest.raises(ConfigError) as excinfo:
        load_config(root=tmp_path)
    assert "requires 'host'" in str(excinfo.value)


def test_load_config_empty_yaml_raises_config_error(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "gorgona.yaml").write_text("", encoding="utf-8")

    with pytest.raises(ConfigError):
        load_config(root=tmp_path)


# ======================================================================================
# loader: load_dotenv
# ======================================================================================

def test_load_dotenv_sets_unset_variables(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("CAMERA_USERNAME=test-operator\nCAMERA_PASSWORD=hunter2\n", encoding="utf-8")

    load_dotenv(env)

    assert os.environ["CAMERA_USERNAME"] == "test-operator"
    assert os.environ["CAMERA_PASSWORD"] == "hunter2"


def test_load_dotenv_does_not_override_existing_environment(tmp_path: Path) -> None:
    os.environ["CAMERA_PASSWORD"] = "from-real-environment"
    env = tmp_path / ".env"
    env.write_text("CAMERA_PASSWORD=from-dotenv-file\n", encoding="utf-8")

    load_dotenv(env)

    assert os.environ["CAMERA_PASSWORD"] == "from-real-environment"


def test_load_dotenv_does_not_override_even_when_blank(tmp_path: Path) -> None:
    """An explicitly-empty env var still counts as 'already set'."""
    os.environ["CAMERA_PASSWORD"] = ""
    (tmp_path / ".env").write_text("CAMERA_PASSWORD=from-dotenv-file\n", encoding="utf-8")

    load_dotenv(tmp_path / ".env")

    assert os.environ["CAMERA_PASSWORD"] == ""


def test_load_dotenv_strips_comments_blanks_and_quotes(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text(
        "\n"
        "# a comment\n"
        '  CAMERA_USERNAME = "test-operator"  \n'
        "CAMERA_PASSWORD='p@ss word'\n"
        "not-a-pair-line\n"
        "GORGONA_DASHBOARD_TOKEN=tok123\n",
        encoding="utf-8",
    )

    load_dotenv(env)

    assert os.environ["CAMERA_USERNAME"] == "test-operator"
    assert os.environ["CAMERA_PASSWORD"] == "p@ss word"
    assert os.environ["GORGONA_DASHBOARD_TOKEN"] == "tok123"
    assert "not-a-pair-line" not in os.environ


def test_load_dotenv_missing_file_is_noop(tmp_path: Path) -> None:
    before = dict(os.environ)
    load_dotenv(tmp_path / "does-not-exist.env")
    assert dict(os.environ) == before


def test_load_config_reads_dotenv_from_config_dir(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / ".env").write_text("CAMERA_PASSWORD=dotenv-secret\n", encoding="utf-8")
    _write_yaml(tmp_path, {"cameras": [_cam(id="cam1")]})

    cfg = load_config(root=tmp_path)

    assert cfg.camera("cam1").password is not None
    assert cfg.camera("cam1").password.get_secret_value() == "dotenv-secret"


# ======================================================================================
# loader: secret injection
# ======================================================================================

def test_per_camera_password_overrides_global(tmp_path: Path) -> None:
    os.environ["CAMERA_PASSWORD"] = "global-pw"
    os.environ["CAMERA_BACKYARD_PASSWORD"] = "backyard-pw"
    _write_yaml(tmp_path, {"cameras": [_cam(id="backyard"), _cam(id="garage")]})

    cfg = load_config(root=tmp_path)

    assert cfg.camera("backyard").password.get_secret_value() == "backyard-pw"
    assert cfg.camera("garage").password.get_secret_value() == "global-pw"


def test_per_camera_username_overrides_global(tmp_path: Path) -> None:
    os.environ["CAMERA_USERNAME"] = "global-user"
    os.environ["CAMERA_BACKYARD_USERNAME"] = "backyard-user"
    _write_yaml(tmp_path, {"cameras": [_cam(id="backyard"), _cam(id="garage")]})

    cfg = load_config(root=tmp_path)

    assert cfg.camera("backyard").username.get_secret_value() == "backyard-user"
    assert cfg.camera("garage").username.get_secret_value() == "global-user"


def test_camera_id_dashes_map_to_underscored_env_name(tmp_path: Path) -> None:
    os.environ["CAMERA_PASSWORD"] = "global-pw"
    os.environ["CAMERA_FRONT_DOOR_PASSWORD"] = "front-door-pw"
    _write_yaml(tmp_path, {"cameras": [_cam(id="front-door")]})

    cfg = load_config(root=tmp_path)

    assert cfg.camera("front-door").password.get_secret_value() == "front-door-pw"


def test_camera_id_lowercase_maps_to_uppercase_env_name(tmp_path: Path) -> None:
    os.environ["CAMERA_BACKYARD_PASSWORD"] = "specific"
    _write_yaml(tmp_path, {"cameras": [_cam(id="backyard")]})

    assert load_config(root=tmp_path).camera("backyard").password.get_secret_value() == "specific"


def test_no_credentials_leaves_secrets_none(tmp_path: Path) -> None:
    _write_yaml(tmp_path, {"cameras": [_cam(id="cam1")]})

    cam = load_config(root=tmp_path).camera("cam1")

    assert cam.username is None
    assert cam.password is None


def test_blank_env_secret_is_treated_as_unset(tmp_path: Path) -> None:
    os.environ["CAMERA_PASSWORD"] = "   "
    _write_yaml(tmp_path, {"cameras": [_cam(id="cam1")]})

    assert load_config(root=tmp_path).camera("cam1").password is None


def test_blank_per_camera_secret_falls_back_to_global(tmp_path: Path) -> None:
    os.environ["CAMERA_PASSWORD"] = "global-pw"
    os.environ["CAMERA_CAM1_PASSWORD"] = ""
    _write_yaml(tmp_path, {"cameras": [_cam(id="cam1")]})

    assert load_config(root=tmp_path).camera("cam1").password.get_secret_value() == "global-pw"


def test_env_secret_whitespace_is_stripped(tmp_path: Path) -> None:
    os.environ["CAMERA_PASSWORD"] = "  padded-pw  "
    _write_yaml(tmp_path, {"cameras": [_cam(id="cam1")]})

    assert load_config(root=tmp_path).camera("cam1").password.get_secret_value() == "padded-pw"


# ======================================================================================
# loader: URL templating
# ======================================================================================

def test_url_template_substitutes_user_password_and_host(tmp_path: Path) -> None:
    os.environ["CAMERA_USERNAME"] = "test-operator"
    os.environ["CAMERA_PASSWORD"] = "s3cr3t-pw"
    _write_yaml(
        tmp_path,
        {"cameras": [_cam(id="cam1", kind="rtsp", host="10.0.0.9",
                          url="rtsp://{user}:{password}@{host}:554/stream1")]},
    )

    cam = load_config(root=tmp_path).camera("cam1")

    assert cam.url == "rtsp://test-operator:s3cr3t-pw@10.0.0.9:554/stream1"
    assert "{user}" not in cam.url and "{password}" not in cam.url and "{host}" not in cam.url


def test_url_template_uses_per_camera_override(tmp_path: Path) -> None:
    os.environ["CAMERA_PASSWORD"] = "global-pw"
    os.environ["CAMERA_CAM1_PASSWORD"] = "cam1-pw"
    _write_yaml(
        tmp_path,
        {"cameras": [_cam(id="cam1", kind="rtsp", host="10.0.0.9",
                          url="rtsp://{password}@{host}/s")]},
    )

    assert load_config(root=tmp_path).camera("cam1").url == "rtsp://cam1-pw@10.0.0.9/s"


def test_url_template_missing_secrets_substitutes_empty_strings(tmp_path: Path) -> None:
    _write_yaml(
        tmp_path,
        {"cameras": [_cam(id="cam1", kind="rtsp", host="10.0.0.9",
                          url="rtsp://{user}:{password}@{host}:554/s")]},
    )

    assert load_config(root=tmp_path).camera("cam1").url == "rtsp://:@10.0.0.9:554/s"


def test_url_without_placeholders_is_untouched(tmp_path: Path) -> None:
    os.environ["CAMERA_PASSWORD"] = "s3cr3t-pw"
    _write_yaml(tmp_path, {"cameras": [_cam(id="cam1", kind="file", url="C:/clips/a.mp4")]})

    assert load_config(root=tmp_path).camera("cam1").url == "C:/clips/a.mp4"


def test_file_kind_host_placeholder_becomes_empty(tmp_path: Path) -> None:
    """``file`` cameras have no host, so ``{host}`` resolves to an empty string."""
    _write_yaml(tmp_path, {"cameras": [_cam(id="cam1", kind="file", url="clips/{host}a.mp4")]})

    assert load_config(root=tmp_path).camera("cam1").url == "clips/a.mp4"


# ======================================================================================
# secrets: SecretStr containment & redaction
# ======================================================================================

def test_injected_secrets_are_secretstr(tmp_path: Path) -> None:
    os.environ["CAMERA_USERNAME"] = "test-operator"
    os.environ["CAMERA_PASSWORD"] = "s3cr3t-pw"
    _write_yaml(tmp_path, {"cameras": [_cam(id="cam1")]})

    cam = load_config(root=tmp_path).camera("cam1")

    assert isinstance(cam.password, SecretStr)
    assert isinstance(cam.username, SecretStr)
    assert "s3cr3t-pw" not in str(cam.password)
    assert "s3cr3t-pw" not in repr(cam.password)
    assert cam.password.get_secret_value() == "s3cr3t-pw"


def test_secrets_absent_from_model_dump(tmp_path: Path) -> None:
    os.environ["CAMERA_USERNAME"] = "test-operator"
    os.environ["CAMERA_PASSWORD"] = "s3cr3t-pw"
    _write_yaml(tmp_path, {"cameras": [_cam(id="cam1")]})

    cfg = load_config(root=tmp_path)
    dumped = cfg.model_dump()
    cam_dump = dumped["cameras"][0]

    assert "password" not in cam_dump
    assert "username" not in cam_dump
    assert "s3cr3t-pw" not in repr(dumped)
    assert "test-operator" not in repr(dumped)


def test_root_excluded_from_model_dump(tmp_path: Path) -> None:
    _write_yaml(tmp_path, {"cameras": [_cam(id="cam1")]})
    dumped = load_config(root=tmp_path).model_dump()
    assert "root" not in dumped


def test_model_dump_json_omits_secrets(tmp_path: Path) -> None:
    os.environ["CAMERA_PASSWORD"] = "s3cr3t-pw"
    _write_yaml(tmp_path, {"cameras": [_cam(id="cam1")]})

    payload = load_config(root=tmp_path).model_dump_json()

    assert "s3cr3t-pw" not in payload
    assert '"password"' not in payload


def test_model_dump_round_trips_through_validation(tmp_path: Path) -> None:
    _write_yaml(
        tmp_path,
        {"cameras": [_cam(id="cam1", zones=[{"name": "t",
                                             "polygon": [(0.0, 0.0), (1.0, 0.0), (0.5, 1.0)]}])]},
    )
    cfg = load_config(root=tmp_path)

    again = AppConfig.model_validate(cfg.model_dump())

    assert again.camera("cam1").zones[0].name == "t"


def test_loaded_camera_secret_is_registered_with_log_redactor(tmp_path: Path) -> None:
    os.environ["CAMERA_PASSWORD"] = "ultra-unique-camera-pw-9134"
    _write_yaml(tmp_path, {"cameras": [_cam(id="cam1")]})

    load_config(root=tmp_path)

    assert "ultra-unique-camera-pw-9134" not in _scrubbed(
        "connecting with ultra-unique-camera-pw-9134 now"
    )


def test_alert_secrets_are_registered_with_log_redactor(tmp_path: Path) -> None:
    os.environ["TELEGRAM_BOT_TOKEN"] = "tg-unique-token-7781"
    _write_yaml(tmp_path, {"cameras": [_cam(id="cam1")]})

    load_config(root=tmp_path)

    assert "tg-unique-token-7781" not in _scrubbed("sending via tg-unique-token-7781")


# ======================================================================================
# secrets module
# ======================================================================================

def test_get_secret_returns_none_when_unset() -> None:
    assert get_secret("CAMERA_DEFINITELY_UNSET_PASSWORD") is None


def test_get_secret_strips_surrounding_whitespace() -> None:
    os.environ["CAMERA_TEST_PASSWORD"] = "  padded-value-xyz  "
    assert get_secret("CAMERA_TEST_PASSWORD") == "padded-value-xyz"


@pytest.mark.parametrize("raw", ["", "   ", "\t\n"])
def test_get_secret_treats_blank_as_unset(raw: str) -> None:
    os.environ["CAMERA_TEST_PASSWORD"] = raw
    assert get_secret("CAMERA_TEST_PASSWORD") is None


def test_get_secret_registers_value_for_redaction() -> None:
    os.environ["CAMERA_TEST_PASSWORD"] = "registered-value-4412"
    get_secret("CAMERA_TEST_PASSWORD")
    assert "registered-value-4412" not in _scrubbed("value is registered-value-4412")


def test_get_plain_returns_value_and_default() -> None:
    os.environ["GORGONA_SMTP_HOST"] = "  smtp.example.org  "
    assert get_plain("GORGONA_SMTP_HOST") == "smtp.example.org"
    assert get_plain("GORGONA_MISSING_KEY") == ""
    assert get_plain("GORGONA_MISSING_KEY", "fallback") == "fallback"


def test_get_plain_does_not_register_for_redaction() -> None:
    os.environ["GORGONA_PLAIN_HOST"] = "plainhost-6620.example.org"
    get_plain("GORGONA_PLAIN_HOST")
    assert "plainhost-6620.example.org" in _scrubbed("host is plainhost-6620.example.org")


def test_loader_module_exposes_expected_api() -> None:
    for name in ("DEFAULT_YAML", "resolve_root", "load_dotenv", "load_config"):
        assert hasattr(loader_mod, name)


def test_the_retired_lowfps_tracker_still_loads_but_warns() -> None:
    from gorgona.config.schema import EventsConfig

    with pytest.warns(UserWarning, match="lowfps is no longer available"):
        EventsConfig(tracker="lowfps")
    assert EventsConfig().tracker == "iou"


def test_the_unwired_low_fps_tracker_module_is_gone() -> None:
    import importlib.util

    assert importlib.util.find_spec("gorgona.pipeline.tracking") is None
