"""The model registry: known bytes, a lifecycle without shortcuts, separate gates."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from gorgona.ai.registry import ModelRegistry, RegistryError, Stage
from gorgona.core.errors import ModelLoadError
from gorgona.service.supervisor import Supervisor

AT = "2026-09-26T03:00:00"


def model(root: Path, name: str = "models/net.onnx", data: bytes = b"weights") -> str:
    (root / name).parent.mkdir(parents=True, exist_ok=True)
    (root / name).write_bytes(data)
    return name


def active(registry: ModelRegistry, entry_id: str) -> None:
    registry.advance(entry_id, Stage.OFFLINE_EVALUATION, at=AT)
    registry.advance(entry_id, Stage.SHADOW, at=AT, evidence="bench/2026-09-26.json")
    registry.advance(entry_id, Stage.APPROVED, at=AT, approved_by="owner")
    registry.advance(entry_id, Stage.ACTIVE, at=AT, approved_by="owner")


def test_a_candidate_may_not_run_and_steps_cannot_be_skipped(tmp_path: Path) -> None:
    registry = ModelRegistry(tmp_path)
    file = model(tmp_path)
    registry.register("net@1", file, "detector", "Apache-2.0", created=AT)
    assert not registry.verify(file).ok, "a candidate is not loaded"
    with pytest.raises(RegistryError):
        registry.advance("net@1", Stage.ACTIVE, at=AT, approved_by="owner")
    registry.advance("net@1", Stage.OFFLINE_EVALUATION, at=AT)
    with pytest.raises(RegistryError, match="evaluation"):
        registry.advance("net@1", Stage.SHADOW, at=AT)
    registry.advance("net@1", Stage.SHADOW, at=AT, evidence="bench/2026-09-26.json")
    with pytest.raises(RegistryError, match="approval"):
        registry.advance("net@1", Stage.APPROVED, at=AT)
    assert registry.verify(file).ok, "shadow may run beside the champion"


def test_changed_bytes_are_refused_and_the_registry_survives_a_restart(tmp_path: Path) -> None:
    registry = ModelRegistry(tmp_path)
    file = model(tmp_path)
    registry.register("net@1", file, "detector", "Apache-2.0", created=AT,
                      source_repo="https://github.com/example/net", source_commit="abc123")
    active(registry, "net@1")
    registry.save()
    again = ModelRegistry(tmp_path)
    assert again.verify(file).ok
    assert [h["stage"] for h in again.entries["net@1"].history][-1] == "active"
    (tmp_path / file).write_bytes(b"weightz")  # same size, other bytes
    verdict = again.verify(file)
    assert not verdict.ok and "SHA-256" in verdict.reasons[0]


def test_an_unregistered_file_loads_only_until_the_registry_is_required(tmp_path: Path) -> None:
    registry = ModelRegistry(tmp_path)
    file = model(tmp_path)
    assert registry.verify(file).ok
    assert not registry.verify(file, required=True).ok


def test_signatures_are_checked_when_a_key_is_configured(tmp_path: Path) -> None:
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    registry = ModelRegistry(tmp_path, public_key=public)
    file = model(tmp_path)
    entry = registry.register("net@1", file, "detector", "Apache-2.0", created=AT)
    active(registry, "net@1")
    assert registry.verify(file).reasons == [f"{file}: not signed"]
    entry.signature = key.sign(entry.signed_bytes()).hex()
    assert registry.verify(file).ok, "stage changes do not break the signature"
    entry.license = "MIT"  # the manifest was edited after signing
    assert registry.verify(file).reasons == [f"{file}: signature invalid"]


def test_the_supervisor_refuses_a_model_that_fails_the_registry(tmp_path: Path) -> None:
    registry = ModelRegistry(tmp_path)
    file = model(tmp_path)
    registry.register("net@1", file, "detector", "Apache-2.0", created=AT)
    active(registry, "net@1")
    registry.save()
    host = SimpleNamespace(_root=tmp_path, _cfg=SimpleNamespace(
        ai=SimpleNamespace(registry_required=False)))
    Supervisor._check_registry(host, file)  # type: ignore[arg-type]
    with pytest.raises(ModelLoadError, match="role"):
        Supervisor._check_registry(host, file, role="detector-batch")  # type: ignore[arg-type]
    (tmp_path / file).write_bytes(b"tampered")
    with pytest.raises(ModelLoadError, match="SHA-256"):
        Supervisor._check_registry(host, file)  # type: ignore[arg-type]
