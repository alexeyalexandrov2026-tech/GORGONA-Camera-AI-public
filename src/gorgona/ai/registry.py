"""The model registry: every model file is a supply-chain asset with a manifest and a lifecycle.

A model is executable input to the security system. Before one is loaded it must be known:
``models/registry.json`` lists each file with its SHA-256, size, source repository and commit,
training-code commit, dataset and configuration hashes, licence, creation time, evaluation
reference and an optional Ed25519 signature over the canonical manifest. A registered file whose
bytes no longer match its hash is refused, always. An unregistered file is refused only when
``ai.registry_required`` is on; until then it loads with a warning, so switching the registry on
is a separate, deliberate step.

Lifecycle: CANDIDATE -> OFFLINE_EVALUATION -> SHADOW -> APPROVED -> ACTIVE, and RETIRED or
REJECTED from anywhere. Three gates are separate and none implies another: the signature is
valid, the evaluation passed, a human approved. Nothing here promotes a model by itself.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from ..obs.logging import get_logger

log = get_logger("AI", "gorgona.registry")

REGISTRY_FILE = "models/registry.json"
SCHEMA_VERSION = 1


class Stage(str, Enum):
    CANDIDATE = "candidate"
    OFFLINE_EVALUATION = "offline_evaluation"
    SHADOW = "shadow"
    APPROVED = "approved"
    ACTIVE = "active"
    RETIRED = "retired"
    REJECTED = "rejected"


_NEXT = {Stage.CANDIDATE: Stage.OFFLINE_EVALUATION, Stage.OFFLINE_EVALUATION: Stage.SHADOW,
         Stage.SHADOW: Stage.APPROVED, Stage.APPROVED: Stage.ACTIVE, Stage.ACTIVE: Stage.RETIRED}
LOADABLE = (Stage.SHADOW, Stage.APPROVED, Stage.ACTIVE)  # may run: in shadow, or in production


class RegistryError(Exception):
    pass


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"),
                      allow_nan=False).encode()


@dataclass(slots=True)
class ModelEntry:
    id: str  # e.g. "yolo11s@2026-09-24"
    file: str  # relative to the installation root
    sha256: str
    size: int
    role: str  # "detector", "detector-batch", "face", "palm", ...
    license: str  # SPDX identifier as found at the source, e.g. "AGPL-3.0"
    source_repo: str = ""
    source_commit: str = ""
    training_commit: str = ""
    dataset_hash: str = ""
    config_hash: str = ""
    created: str = ""  # ISO-8601
    stage: Stage = Stage.CANDIDATE
    evaluation: str = ""  # a bench/examiner report this stage rests on
    approved_by: str = ""  # who approved APPROVED/ACTIVE, and when
    history: list[dict[str, str]] = field(default_factory=list)
    signature: str = ""  # hex Ed25519 over signed_bytes()

    def signed_bytes(self) -> bytes:
        """What the signature covers: the manifest without the signature, stage or history."""
        data = asdict(self)
        for key in ("signature", "stage", "history", "approved_by", "evaluation"):
            data.pop(key)
        return canonical(data)

    def to_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["stage"] = self.stage.value
        return data

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> ModelEntry:
        fields = dict(data)
        fields["stage"] = Stage(fields.get("stage", Stage.CANDIDATE.value))
        return cls(**fields)


@dataclass(slots=True)
class Verdict:
    ok: bool
    entry: ModelEntry | None
    reasons: list[str]


class ModelRegistry:
    def __init__(self, root: Path, *, public_key: bytes | None = None) -> None:
        self.root = root
        self.path = root / REGISTRY_FILE
        self.public_key = public_key  # raw 32-byte Ed25519 key; None: signatures not checked
        self.entries: dict[str, ModelEntry] = {}
        if self.path.exists():
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if data.get("schema_version") != SCHEMA_VERSION:
                raise RegistryError(f"unsupported registry schema {data.get('schema_version')}")
            for item in data.get("models", []):
                entry = ModelEntry.from_json(item)
                self.entries[entry.id] = entry

    @property
    def exists(self) -> bool:
        return self.path.exists()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {"schema_version": SCHEMA_VERSION,
                "models": [e.to_json() for e in sorted(self.entries.values(), key=lambda e: e.id)]}
        temporary = self.path.with_name(self.path.name + ".tmp")
        temporary.write_text(json.dumps(data, indent=1), encoding="utf-8")
        temporary.replace(self.path)

    def register(self, entry_id: str, file: str, role: str, license: str, *,
                 created: str = "", source_repo: str = "", source_commit: str = "",
                 training_commit: str = "", dataset_hash: str = "",
                 config_hash: str = "") -> ModelEntry:
        """A new CANDIDATE, hashed from the file as it is now."""
        if entry_id in self.entries:
            raise RegistryError(f"{entry_id} is already registered")
        path = self.root / file
        entry = ModelEntry(id=entry_id, file=file, sha256=file_sha256(path),
                           size=path.stat().st_size, role=role, license=license,
                           created=created, source_repo=source_repo,
                           source_commit=source_commit, training_commit=training_commit,
                           dataset_hash=dataset_hash, config_hash=config_hash)
        entry.history.append({"stage": Stage.CANDIDATE.value, "at": created})
        self.entries[entry_id] = entry
        return entry

    def advance(self, entry_id: str, to: Stage, *, at: str, evidence: str = "",
                approved_by: str = "") -> ModelEntry:
        """One step of the lifecycle, never skipping one; approval steps need a name."""
        entry = self.entries[entry_id]
        if to in (Stage.REJECTED, Stage.RETIRED):
            pass  # a model can always be taken out
        elif _NEXT.get(entry.stage) is not to:
            raise RegistryError(f"{entry_id}: {entry.stage.value} cannot become {to.value}")
        if to in (Stage.APPROVED, Stage.ACTIVE) and not approved_by:
            raise RegistryError(f"{entry_id}: {to.value} needs a person's approval")
        if to in (Stage.SHADOW, Stage.APPROVED) and not (evidence or entry.evaluation):
            raise RegistryError(f"{entry_id}: {to.value} needs an evaluation report")
        entry.stage = to
        entry.evaluation = evidence or entry.evaluation
        if approved_by:
            entry.approved_by = approved_by
        entry.history.append({"stage": to.value, "at": at, "evidence": evidence,
                              "by": approved_by})
        return entry

    def entry_for(self, file: str) -> ModelEntry | None:
        wanted = (self.root / file).resolve()
        return next((e for e in self.entries.values()
                     if (self.root / e.file).resolve() == wanted), None)

    def verify(self, file: str, *, required: bool = False) -> Verdict:
        """May this file be loaded? Its bytes must match; its stage must allow running."""
        entry = self.entry_for(file)
        if entry is None:
            if required:
                return Verdict(False, None, [f"{file} is not in the model registry"])
            return Verdict(True, None, [f"{file} is not in the model registry (allowed for now)"])
        reasons: list[str] = []
        path = self.root / entry.file
        try:
            if path.stat().st_size != entry.size or file_sha256(path) != entry.sha256:
                reasons.append(f"{file}: bytes differ from the registered SHA-256")
        except OSError as exc:
            reasons.append(f"{file}: unreadable ({type(exc).__name__})")
        if entry.stage not in LOADABLE:
            reasons.append(f"{file}: stage {entry.stage.value} may not run")
        if self.public_key is not None:
            if not entry.signature:
                reasons.append(f"{file}: not signed")
            elif not _signature_valid(self.public_key, entry):
                reasons.append(f"{file}: signature invalid")
        return Verdict(not reasons, entry, reasons)


def _signature_valid(public_key: bytes, entry: ModelEntry) -> bool:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(bytes.fromhex(entry.signature),
                                                              entry.signed_bytes())
    except (InvalidSignature, ValueError):
        return False
    return True
