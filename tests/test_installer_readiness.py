"""Offline installer regressions. Never launch a service or change the host firewall."""
from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from scripts import check_release_runtime, sbom, stage_release

from gorgona import cli
from gorgona.config.loader import load_config
from gorgona.core.errors import ConfigError
from gorgona.service import lifecycle
from gorgona.service.control import CameraController

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("failure", ["file", "exit", "timeout"])
def test_restart_intent_survives_failure_and_rollback(tmp_path, monkeypatch, failure):
    data = tmp_path / "data"
    monkeypatch.setattr(lifecycle, "_data_dir", lambda root: data)
    active = iter([[object()]])
    monkeypatch.setattr(lifecycle, "_owned_processes", lambda root: next(active, []))
    assert lifecycle.prepare(tmp_path)
    calls = []

    def launch(*args, **kwargs):
        assert not lifecycle.requested(tmp_path, data)
        calls.append(args)
        if len(calls) == 1:
            if failure == "file":
                raise FileNotFoundError
            return SimpleNamespace(pid=41, poll=lambda: 2 if failure == "exit" else None)
        return SimpleNamespace(pid=42, poll=lambda: None)

    monkeypatch.setattr(subprocess, "Popen", launch)
    monkeypatch.setattr(lifecycle, "_ready", lambda root, path, start, pid: pid == 42)
    assert not lifecycle.finish(tmp_path, restart=True, timeout=0.01)
    assert json.loads((data / lifecycle.RESUME_NAME).read_text())["was_running"]
    assert not lifecycle.prepare(tmp_path)
    if failure != "file":
        assert lifecycle.pause_restart(tmp_path)
        assert lifecycle.requested(tmp_path, data)
    assert lifecycle.finish(tmp_path, restart=True)
    assert len(calls) == 2
    assert not lifecycle.requested(tmp_path, data)
    assert not (data / lifecycle.RESUME_NAME).exists()


def test_restart_requires_live_child_and_fresh_heartbeat(tmp_path, monkeypatch):
    worker = SimpleNamespace(pid=22, ppid=lambda: 21, cmdline=lambda: ["p", "s", "--worker"],
                             is_running=lambda: True)
    guardian = SimpleNamespace(pid=21, cmdline=lambda: ["p", "s"], is_running=lambda: True)
    monkeypatch.setattr(lifecycle, "_owned_processes", lambda root: [guardian, worker])
    (tmp_path / "gorgona.lock").write_text("22")
    started = time.time()
    (tmp_path / "heartbeat.json").write_text(json.dumps(
        {"pid": 22, "time": started, "analysis_age": 0}))
    assert lifecycle._ready(tmp_path, tmp_path, started, 21)
    assert not lifecycle._ready(tmp_path, tmp_path, started, 23)
    assert not lifecycle._ready(tmp_path, tmp_path, started + 1, 21)
    worker.is_running = lambda: False
    assert not lifecycle._ready(tmp_path, tmp_path, started, 21)


def test_partial_backup_is_not_success_even_without_runtime():
    script = (ROOT / "installer/gorgona.iss").read_text()
    prepare = script.split("function PrepareToInstall")[1].split("procedure CurStepChanged")[0]
    assert prepare.index("DirExists(BackupPath)") < prepare.index("FileExists(ExpandConstant")
    assert "if not BinaryBackupComplete or not BackupIntact" in prepare
    check = script.split("function BackupIntact")[1].split("function BackupBinaries")[0]
    assert "Preserved[Index] <>" in check
    assert "Result := MovedFilesIntact" in check
    assert "GetSHA256OfFile(Item)" in script
    assert "SavedInventory[Index] <> Inventory(BackupPath, Index)" in script
    restore = script.split("function RestoreBinaries")[1].split("function RunLifecycle")[0]
    assert restore.index("if not MovedFilesIntact") < restore.index("DelTree(Destination")
    assert prepare.index("Validation builds require") < prepare.index("RunLifecycle('prepare')")
    assert "BinaryBackupComplete := BackupIntact" in script
    assert "BinaryBackupComplete and not BackupIntact" in script
    assert "if BinaryBackupCreated and not RestoreBinaries" in prepare
    assert "not RunLifecycle('pause')" in script
    post_install = script.split("procedure CurStepChanged")[1]
    backup_check = post_install.index("if not BackupIntact")
    assert backup_check < post_install.index("RestartAttempted := True")
    restart = post_install.split("if not RunLifecycle('finish') then begin", 1)[1]
    assert restart.index("RunLifecycle('pause')") < restart.index("RaiseException")


def test_upgrade_progress_is_balanced_and_only_counts_verified_files():
    script = (ROOT / "installer/gorgona.iss").read_text()
    assert "SetupLogging=yes" in script and "SetupMutex=" in script
    assert script.count("Check: CanLaunch") == 2
    assert "Result := not QuiescedBySetup;" in script
    status = script.split("function GetCustomSetupExitCode")[1].split("procedure CurPageChanged")[0]
    assert "if QuiescedBySetup then" in status and "Result := 20;" in status
    assert "UpdatePage.Animate;" in script and "UpdatePage.SetProgress" not in script
    assert "if not ShowingUpdate then Exit;" in script
    inventory = script.split("procedure InventoryEntry")[1].split("function Inventory")[0]
    assert inventory.index("GetSHA256OfFile(Item)") < inventory.index("FileChecked;")
    updates = script.split("function PrepareToInstall")[1].split("procedure DeinitializeSetup")[0]
    assert updates.count("ShowUpdate;") == updates.count("HideUpdate;") == 3
    for block in updates.split("ShowUpdate;")[1:]:
        assert re.match(r"\s*try\b", block)
        assert re.search(r"finally\s+HideUpdate;\s+end;", block)


def test_offline_demo_is_separate_even_in_an_installed_tree(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    demo = config / "gorgona.demo.yaml"
    demo.write_bytes((ROOT / "config" / demo.name).read_bytes())
    monkeypatch.setattr("gorgona.config.loader.load_dotenv", lambda path: pytest.fail("secret"))
    settings = load_config(demo, root=tmp_path)
    assert [c.kind for c in settings.cameras] == ["synthetic"]
    assert not settings.netsense.enabled and not settings.cloud.enabled
    assert not settings.ai.read_plates
    control = CameraController(SimpleNamespace(_cfg=settings))
    assert control.env_path == tmp_path / "data" / "demo" / ".env"
    assert not settings.alerts.enabled and not settings.dashboard.allow_write_api
    assert settings.storage.data_dir == "data/demo" and settings.dashboard.port == 8766
    (config / "gorgona.yaml").write_text("cameras: []\nstorage: {data_dir: data/demo}")
    with pytest.raises(ConfigError, match="conflicts"):
        load_config(demo, root=tmp_path)
    demo.write_text(demo.read_text().replace("data/demo", "data"))
    with pytest.raises(ConfigError, match="isolated"):
        load_config(demo, root=tmp_path)


def test_dashboard_launchers_use_only_the_numeric_configured_port(tmp_path, capsys, monkeypatch):
    config = tmp_path / "configuration.yaml"
    config.write_text("cameras: []\ndashboard: {port: 18765}")
    args = ["--config", str(config)]
    assert cli.main([*args, "dashboard-port"]) == 0
    assert capsys.readouterr().out.strip() == "18765"
    seen = []
    monkeypatch.setattr("webbrowser.open", lambda url: seen.append(url) or True)
    assert cli.main([*args, "open-dashboard"]) == 0
    assert seen == ["http://127.0.0.1:18765/"]


def test_every_bundle_byte_requires_a_reviewed_digest_and_license(tmp_path):
    file = tmp_path / "pythonw.exe"
    file.write_bytes(b"one")
    reviewed = {"pythonw.exe": {"source": "cpython", "size": 3,
                                "sha256": stage_release.digest(file), "license": "PSF-2.0"}}
    files = stage_release.tree(tmp_path)
    stage_release.verify(files, reviewed)
    with pytest.raises(ValueError, match="file list"):
        stage_release.verify({**files, "extra.dll": file}, reviewed)
    file.write_bytes(b"two")
    with pytest.raises(ValueError, match="hash"):
        stage_release.verify(files, reviewed)
    reviewed["pythonw.exe"]["license"] = "UNKNOWN"
    with pytest.raises(ValueError, match="license"):
        stage_release.verify(files, reviewed)


def test_extra_packages_and_false_model_hashes_are_refused(tmp_path, monkeypatch):
    lock = tmp_path / "requirements.lock"
    lock.write_text("approved_package==1.0\n")
    packages = [SimpleNamespace(metadata={"Name": n}) for n in ("Approved-Package", "extra")]
    monkeypatch.setattr(check_release_runtime, "distributions", lambda: packages)
    assert check_release_runtime.check_inventory(lock) == ["Unpinned runtime package: extra"]
    folder = tmp_path / "models"
    folder.mkdir()
    model = folder / "model.onnx"
    model.write_bytes(b"one")
    entry = {"file": "models/model.onnx", "size": 3, "sha256": stage_release.digest(model)}
    (folder / "registry.json").write_text(json.dumps({"models": [entry]}))
    assert sbom.models(tmp_path) == [entry]
    model.write_bytes(b"two")
    with pytest.raises(ValueError, match="registry"):
        sbom.models(tmp_path)


def test_release_source_comes_from_commit_and_uses_the_offline_demo(tmp_path):
    archive = tmp_path / "source.zip"
    stage = tmp_path / "stage"
    with ZipFile(archive, "w") as source:
        for name in stage_release.SOURCE | {"src/gorgona/service/lifecycle.py"}:
            source.write(ROOT / name, name)
        source.writestr("scripts/unreviewed.py", "ignored")
    stage_release.stage_source(archive, stage)
    demo = stage / "config/gorgona.demo.yaml"
    assert not (stage / "scripts/unreviewed.py").exists()
    assert demo.read_bytes() == (ROOT / "config/gorgona.demo.yaml").read_bytes()
    assert load_config(demo, root=stage).storage.data_dir == "data/demo"
    assert load_config(root=stage).storage.data_dir == "data"
    assert (stage / "scripts/firewall_rules.ps1").is_file()


def test_release_is_published_only_after_verifying_the_desktop_and_installer():
    script = (ROOT / "scripts/build_installer.ps1").read_text()
    assert "if (-not $InnoLicenseConfirmed)" in script
    assert "TimeStamperCertificate" in script
    assert script.index("Assert-ReleaseSignature (Join-Path $stage") < script.index("& $iscc")
    assert script.index("Assert-ReleaseSignature $candidate") < script.index("[IO.File]::Move")
    assert script.index("stage_release.py") < script.index("check_release_runtime.py")


@pytest.mark.parametrize("key,value", [
    ("stage", "approved"), ("role", "detector-batch"), ("approved_by", " "),
    ("evaluation", ""), ("id", ""), ("license", "other")
])
def test_unloadable_release_detector_fails_before_packaging(key, value):
    entry = {"id": "detector-v1", "file": "models/yolo11s.onnx", "stage": "active",
             "role": "detector", "approved_by": "lab", "evaluation": "evaluation-ref",
             "license": "MIT"}
    stage_release.verify_model(entry, {"license": "MIT"})
    with pytest.raises(ValueError):
        stage_release.verify_model({**entry, key: value}, {"license": "MIT"})


@pytest.mark.windows_only
def test_restart_waits_for_real_windows_parent_and_worker(tmp_path, monkeypatch):
    """Use a disposable pair of processes, no real service, camera, port or installation."""
    import os
    import shutil
    import sys

    base = Path(sys.base_prefix)
    data = tmp_path / "data"
    runtime = tmp_path / "runtime"
    scripts = tmp_path / "scripts"
    for folder in (data, runtime, scripts):
        folder.mkdir()
    monkeypatch.setattr(lifecycle, "_data_dir", lambda root: data)
    monkeypatch.setenv("PYTHONHOME", str(base))
    monkeypatch.setenv("PATH", str(base) + os.pathsep + os.environ["PATH"])
    shutil.copyfile(base / "pythonw.exe", runtime / "pythonw.exe")
    script = scripts / "run_service.py"
    script.write_text("""
import json, os, subprocess, sys, time
from pathlib import Path
data = Path("data")
if len(sys.argv) == 2:
    (data / "gorgona.lock").write_text(str(os.getpid()))
    end = time.monotonic() + 20
    while time.monotonic() < end and not (data / ".gorgona-install-stop.json").exists():
        (data / "heartbeat.json").write_text(json.dumps(dict(
            pid=os.getpid(), time=time.time(), analysis_age=0)))
        time.sleep(.1)
else:
    subprocess.run([sys.executable, __file__, "--worker"], timeout=25, check=True)
""", encoding="utf-8")
    assert lifecycle.prepare(tmp_path)
    marker = data / lifecycle.REQUEST_NAME
    state = json.loads(marker.read_text())
    marker.write_text(json.dumps({**state, "was_running": True}))
    try:
        assert lifecycle.finish(tmp_path, restart=True, timeout=10)
        assert len(lifecycle._owned_processes(tmp_path)) == 2
        assert not (data / lifecycle.RESUME_NAME).exists()
    finally:
        if not marker.exists():
            lifecycle.prepare(tmp_path, timeout=10)
    assert not lifecycle._owned_processes(tmp_path)
    assert json.loads(marker.read_text())["was_running"]
    assert lifecycle.finish(tmp_path, restart=False)


def test_distribution_requires_registry_and_starts_without_saved_cameras():
    cfg = load_config(ROOT / "config/gorgona.distribution.yaml", root=ROOT,
                      create_default=False, inject_secrets=False)
    assert cfg.ai.enabled and cfg.ai.registry_required
    assert not cfg.cameras
    assert cfg.dashboard.host == "127.0.0.1" and not cfg.dashboard.lan_enabled


def test_distribution_requires_component_sources_and_notices():
    assert {
        "third_party/ffmpeg/source/FFmpeg.tar.gz", "third_party/ffmpeg/source/recipes.tar.gz",
        "third_party/ffmpeg/source/sources.json", "third_party/ffmpeg/PROVENANCE.md",
        "third_party/human_models/README.md", "third_party/human_models/YuNet-LICENSE.txt",
        "third_party/human_models/Palm-LICENSE.txt",
    } <= stage_release.REQUIRED


@pytest.mark.parametrize("field", [
    "scope", "status", "approved_at", "approved_by", "rights_review",
])
def test_production_inventory_requires_positive_release_approval(field):
    inventory = {"scope": "commercial-distribution", "status": "approved",
                 "approved_at": "2026-12-30T20:00:00Z", "approved_by": "publisher",
                 "rights_review": "publisher-release-review"}
    stage_release.require_distribution_approval(inventory)
    for value in (None, "", " "):
        with pytest.raises(ValueError):
            stage_release.require_distribution_approval({**inventory, field: value})
    with pytest.raises(ValueError):
        stage_release.require_distribution_approval({**inventory, "scope": "local field test only"})
    with pytest.raises(ValueError):
        stage_release.require_distribution_approval({**inventory, "status": "pending"})
    with pytest.raises(ValueError):
        stage_release.require_distribution_approval({**inventory, "approved_at": "2026-12-30"})


def test_production_signing_includes_uninstaller_and_rejects_untrusted_signers():
    script = (ROOT / "scripts/build_installer.ps1").read_text()
    setup = (ROOT / "installer/gorgona.iss").read_text()
    assert "SignedUninstaller=yes" in setup and "SignTool=GorgonaRelease" in setup
    assert "/SGorgonaRelease=" in script and "--commercial" in script
    assert "verify /pa /all /tw" in script
    assert "SignerCertificate.Subject" in script
    assert "SignerCertificate.Issuer" in script


def test_every_replaced_stage_path_belongs_to_rollback_inventory():
    script = (ROOT / "installer/gorgona.iss").read_text()
    entries = re.findall(r"^\s+\d+: Result := '([^']+)';", script, re.MULTILINE)
    paths = (stage_release.SOURCE - {"config/gorgona.distribution.yaml"}) | {
        "config/.env.example", "src", "source", *(s.split("/")[0] for s in stage_release.REQUIRED)
    }
    covered = {entry.replace("\\", "/") for entry in entries}
    for path in paths:
        assert path in covered or path.split("/")[0] in covered, path
    assert {"config", "docs", "data", "config/gorgona.yaml", "config/.env"}.isdisjoint(covered)
    assert len(entries) == len(covered)
    assert "array[0..LastManaged]" in script
    assert f"LastManaged = {len(entries) - 1};" in script


def test_self_signed_distribution_requires_explicit_pin_and_the_same_approval():
    build = (ROOT / "scripts/build_installer.ps1").read_text()
    verify = (ROOT / "scripts/verify_windows_release.ps1").read_text()
    desktop = (ROOT / "desktop/scripts/package.cjs").read_text()
    assert "if ($production) { $approvalArgs += '--commercial' }" in build
    assert "if ($SelfSignedSha256)" in build and "if ($SelfSignedSha256)" in verify
    assert "GORGONA_SELF_SIGNED_SHA256" in desktop
    for code in (build, verify, desktop):
        assert "pinned_authenticode.ps1" in code
    assert desktop.index("pinned_authenticode.ps1") < desktop.index("await digest(executable)")
    helper = (ROOT / "scripts/pinned_authenticode.ps1").read_text()
    assert "CheckSignature($true)" in helper
    assert "GetCertHashString('SHA256')" in helper
    assert "Import-Certificate" not in helper
