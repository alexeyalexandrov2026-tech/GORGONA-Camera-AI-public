"""Tests for :mod:`gorgona.config.writer`.

This module rewrites the operator's own configuration file, so the tests care most about what
must NOT happen: losing comments, leaking a password into YAML, or leaving a truncated file
behind when the replace fails.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml
from pydantic import SecretStr

from gorgona.config.schema import CameraConfig
from gorgona.config.writer import (
    TOKEN_KEY,
    camera_env_keys,
    ensure_dashboard_token,
    save_cameras,
    upsert_env,
)
from gorgona.core.errors import ConfigError

SAMPLE = """\
# GORGONA configuration. Secrets belong in config\\.env, never here.
cameras:
  - id: backyard
    name: Backyard
    kind: hd_vendor        # proprietary protocol
    host: 10.0.0.73
    channel: 0

ai:
  enabled: true
  # this comment explains the budget
  max_infer_fps: 2

dashboard:
  host: 127.0.0.1
  port: 8765
"""


@pytest.fixture
def cfg(tmp_path: Path) -> Path:
    p = tmp_path / "gorgona.yaml"
    p.write_text(SAMPLE, encoding="utf-8")
    return p


def cam(cid: str = "backyard", **kw) -> CameraConfig:
    base = {"id": cid, "name": cid.title(), "kind": "hd_vendor", "host": "10.0.0.73"}
    base.update(kw)
    return CameraConfig(**base)


# --- save_cameras -----------------------------------------------------------------------
def test_comments_survive_a_camera_edit(cfg: Path) -> None:
    save_cameras(cfg, [cam(name="Renamed")])
    text = cfg.read_text(encoding="utf-8")
    assert "# this comment explains the budget" in text
    assert "Secrets belong in" in text
    assert "Renamed" in text


def test_unrelated_sections_are_untouched(cfg: Path) -> None:
    save_cameras(cfg, [cam()])
    data = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert data["ai"] == {"enabled": True, "max_infer_fps": 2}
    assert data["dashboard"] == {"host": "127.0.0.1", "port": 8765}


def test_adding_a_camera_keeps_the_existing_one(cfg: Path) -> None:
    save_cameras(cfg, [cam(), cam("deck", channel=4)])
    data = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert [c["id"] for c in data["cameras"]] == ["backyard", "deck"]
    assert data["cameras"][1]["channel"] == 4


def test_removing_a_camera_drops_only_that_entry(cfg: Path) -> None:
    save_cameras(cfg, [cam(), cam("deck", channel=4)])
    save_cameras(cfg, [cam("deck", channel=4)])
    data = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert [c["id"] for c in data["cameras"]] == ["deck"]


def test_credentials_never_reach_the_file(cfg: Path) -> None:
    """The single most important guarantee in this module."""
    secret = "hunter2-should-never-appear"
    c = cam()
    c.username = SecretStr("test-operator")
    c.password = SecretStr(secret)
    save_cameras(cfg, [c])
    text = cfg.read_text(encoding="utf-8")
    assert secret not in text
    assert "password" not in text
    assert "username" not in text


def test_a_backup_of_the_previous_file_is_kept(cfg: Path) -> None:
    save_cameras(cfg, [cam(name="Second")])
    backup = cfg.with_suffix(cfg.suffix + ".bak")
    assert backup.exists()
    assert "name: Backyard" in backup.read_text(encoding="utf-8")


def test_written_file_still_loads_as_valid_config(cfg: Path) -> None:
    save_cameras(cfg, [cam(), cam("deck", channel=4, target_fps=8)])
    data = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    cams = [CameraConfig(**c) for c in data["cameras"]]
    assert [c.id for c in cams] == ["backyard", "deck"]
    assert cams[1].target_fps == 8


def test_no_temp_files_are_left_behind(cfg: Path) -> None:
    save_cameras(cfg, [cam()])
    assert not list(cfg.parent.glob("*.tmp*"))


def test_rejects_a_document_that_is_not_a_mapping(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("- just\n- a list\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        save_cameras(bad, [cam()])


# --- upsert_env -------------------------------------------------------------------------
def test_env_upsert_replaces_in_place_and_keeps_comments(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("# credentials\nCAMERA_USERNAME=old\n\n# other\nFOO=1\n", encoding="utf-8")
    upsert_env(env, {"CAMERA_USERNAME": "new"})
    text = env.read_text(encoding="utf-8")
    assert "CAMERA_USERNAME=new" in text
    assert "old" not in text
    assert "# credentials" in text
    assert "FOO=1" in text


def test_env_upsert_appends_unknown_keys(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("FOO=1\n", encoding="utf-8")
    upsert_env(env, {"BAR": "2"})
    text = env.read_text(encoding="utf-8")
    assert "FOO=1" in text
    assert "BAR=2" in text


def test_env_upsert_creates_a_missing_file(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    upsert_env(env, {"BAR": "2"})
    assert "BAR=2" in env.read_text(encoding="utf-8")


def test_env_upsert_exports_to_the_running_process(tmp_path: Path, monkeypatch) -> None:
    """load_dotenv never overrides an existing variable, so the writer must export directly."""
    monkeypatch.delenv("GORGONA_TEST_KEY", raising=False)
    upsert_env(tmp_path / ".env", {"GORGONA_TEST_KEY": "live"})
    assert os.environ["GORGONA_TEST_KEY"] == "live"


def test_commented_out_key_is_not_treated_as_a_match(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("#FOO=commented\n", encoding="utf-8")
    upsert_env(env, {"FOO": "real"})
    text = env.read_text(encoding="utf-8")
    assert "#FOO=commented" in text
    assert "FOO=real" in text


# --- token ------------------------------------------------------------------------------
def test_token_is_generated_once_and_persisted(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv(TOKEN_KEY, raising=False)
    env = tmp_path / ".env"
    first = ensure_dashboard_token(env)
    assert len(first) >= 20
    assert f"{TOKEN_KEY}={first}" in env.read_text(encoding="utf-8")
    assert ensure_dashboard_token(env) == first


def test_existing_token_is_left_alone(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(TOKEN_KEY, "already-set")
    assert ensure_dashboard_token(tmp_path / ".env") == "already-set"
    assert not (tmp_path / ".env").exists()


def test_camera_env_keys_match_the_loader_mangling() -> None:
    assert camera_env_keys("side-yard") == (
        "CAMERA_SIDE_YARD_USERNAME",
        "CAMERA_SIDE_YARD_PASSWORD",
    )
