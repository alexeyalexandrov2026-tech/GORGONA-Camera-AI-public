"""Immutable, typed records for decisions that can affect an event or alert."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Literal

DecisionKind = Literal["event", "threat"]


def decision_id(event_id: str, kind: DecisionKind) -> str:
    """Stable across retries of the same event; never depends on camera names or evidence."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"gorgona:decision:{event_id}:{kind}"))


@dataclass(frozen=True, slots=True)
class DecisionRecord:
    decision_id: str
    event_id: str
    camera_id: str
    kind: DecisionKind
    label: str
    raw_confidence: float
    evidence_sha256: str | None
    model_version: str
    rules_version: str
    agent_version: str
    context: dict[str, Any]
    created_wall_ms: int


@dataclass(frozen=True, slots=True)
class CorrectionRecord:
    correction_id: str
    decision_id: str
    corrected_label: str
    note: str
    actor: str
    share_for_learning: bool
    created_wall_ms: int
    crop_sha256: str | None = None
    validation_status: Literal["unreviewed", "validated", "rejected"] = "unreviewed"


@dataclass(frozen=True, slots=True)
class CorrectionReview:
    review_id: str
    correction_id: str
    status: Literal["validated", "rejected"]
    actor: str
    note: str
    created_wall_ms: int
