"""Installer safety: scope shutdown and autostart to one installation."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from gorgona.service import autostart, lifecycle


def test_stop_request_is_root_scoped_and_rejected_when_malformed(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    assert not lifecycle.requested(tmp_path, data)
    marker = data / lifecycle.REQUEST_NAME
    marker.write_text('{"version":1,"root":"other","id":"bad"}')
    assert not lifecycle.requested(tmp_path, data)
    marker.write_text('{"version":1,"root":"' + str(tmp_path).replace('\\', '\\\\') +
                      '","id":"81825242-260b-40cb-a8d8-56ec35622669"}')
    assert lifecycle.requested(tmp_path, data)
    assert not lifecycle.requested(tmp_path / "other", data)


def test_unsupported_running_worker_aborts_without_termination(tmp_path: Path, monkeypatch) -> None:
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(lifecycle, "_data_dir", lambda _root: data)
    live = SimpleNamespace(pid=123)
    monkeypatch.setattr(lifecycle, "_owned_processes", lambda _root: [live])
    assert not lifecycle.prepare(tmp_path, timeout=0.01)
    assert not (data / lifecycle.REQUEST_NAME).exists()


def test_prepare_finish_preserves_existing_non_running_service(tmp_path: Path, monkeypatch) -> None:
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(lifecycle, "_data_dir", lambda _root: data)
    monkeypatch.setattr(lifecycle, "_owned_processes", lambda _root: [])
    assert lifecycle.prepare(tmp_path)
    assert lifecycle.requested(tmp_path, data)
    assert not lifecycle.prepare(tmp_path)  # concurrent installer cannot take ownership
    assert lifecycle.finish(tmp_path, restart=True)
    assert not (data / lifecycle.REQUEST_NAME).exists()


def test_foreign_autostart_is_not_deleted(tmp_path: Path, monkeypatch) -> None:
    foreign = tmp_path / "foreign"
    requested_root = tmp_path / "requested"
    calls = []

    def run(args):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, autostart.task_xml(foreign, "S-1-5-21-1"), "")

    monkeypatch.setattr(autostart, "_run", run)
    monkeypatch.setattr(autostart, "_registry_run_target", lambda: autostart._target(foreign))
    monkeypatch.setattr(autostart, "_remove_registry_run", lambda: calls.append("registry delete"))
    assert not autostart.uninstall(requested_root)
    assert not autostart.install(requested_root)
    assert all(isinstance(call, list) and "/Delete" not in call for call in calls)


def test_owned_autostart_can_be_removed(tmp_path: Path, monkeypatch) -> None:
    calls = []

    def run(args):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, autostart.task_xml(tmp_path, "S-1-5-21-1"), "")

    monkeypatch.setattr(autostart, "_run", run)
    monkeypatch.setattr(autostart, "_registry_run_target", lambda: autostart._target(tmp_path))
    monkeypatch.setattr(autostart, "_remove_registry_run", lambda: True)
    assert autostart.uninstall(tmp_path)
    assert any("/Delete" in call for call in calls)


def test_linked_program_directory_is_rejected_before_shutdown(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "is_junction", lambda path: path == tmp_path / "runtime")
    monkeypatch.setattr(lifecycle, "_data_dir", lambda _root: pytest.fail("must not touch data"))
    assert not lifecycle.prepare(tmp_path)
