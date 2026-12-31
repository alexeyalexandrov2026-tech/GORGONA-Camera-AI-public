"""The offline relay harness must not write to the developer's configuration."""
import hashlib
from pathlib import Path
from unittest.mock import Mock

import pytest
from scripts import relay_e2e


def test_parallel_workspaces_isolate_developer_settings(tmp_path: Path) -> None:
    for label in ("first", "second"):
        folder = tmp_path / label
        stage = relay_e2e.stage_worker(folder, label)
        assert stage.resolve().is_relative_to(folder.resolve())
        assert stage != relay_e2e.RELAY
        assert (stage / "src/index.js").is_file()
        assert (stage / "../worker/src/ingest.js").is_file()
        assert (stage / "wrangler.toml").is_file()
        assert label in (stage / ".dev.vars").read_text()
    assert "second" not in (tmp_path / "first/relay/.dev.vars").read_text()


@pytest.mark.parametrize("failure", ["none", "bind", "worker"])
def test_relay_runner_preserves_existing_settings_and_cleans_temporary_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    checkout = tmp_path / "fixture"
    relay_e2e.stage_worker(checkout, "synthetic-developer-config")
    settings = checkout / "relay/.dev.vars"
    before = hashlib.sha256(settings.read_bytes()).digest()
    monkeypatch.setattr(relay_e2e, "RELAY", settings.parent)
    monkeypatch.setattr(relay_e2e.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(relay_e2e, "ThreadingHTTPServer",
                        Mock(side_effect=OSError("busy") if failure == "bind" else None))
    monkeypatch.setattr(relay_e2e.threading, "Thread", Mock())
    monkeypatch.setattr(relay_e2e.uvicorn, "Server", Mock())
    monkeypatch.setattr(relay_e2e, "start_worker",
                        Mock(side_effect=OSError("start") if failure == "worker" else None))
    monkeypatch.setattr(relay_e2e, "stop", Mock())
    monkeypatch.setattr(relay_e2e, "scenario", Mock())
    if failure == "none":
        assert relay_e2e.main() == 0
    else:
        with pytest.raises(OSError):
            relay_e2e.main()
    assert hashlib.sha256(settings.read_bytes()).digest() == before
    assert list(tmp_path.rglob(".dev.vars")) == [settings]
    assert not list(tmp_path.rglob("*.token"))
