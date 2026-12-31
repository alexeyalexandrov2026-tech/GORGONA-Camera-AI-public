"""The GORGONA Intelligence Core: one brain, replaceable parts.

Every model GORGONA runs is an implementation detail behind one of these interfaces: a detector,
a tracker, a re-identifier, a vision-language reasoner, a calibrator. Business logic (events,
threat, alerts) talks to the interfaces, never to a vendor's output format, so any part can be
benchmarked against a challenger (scripts/bench) and replaced through the model registry
(ai/registry.py) without rebuilding the product.

``Decision`` is the shape every high-value judgement takes: not "person = 0.94" but the evidence
behind it and an explicit state, UNKNOWN included. Unknown does not mean safe: in a critical zone
an uncertain decision asks for more verification, it is never silently dropped.

Status (26 September): interfaces only. The existing detector (ai/detector.py) and trackers
(pipeline/tracker.py) already satisfy DetectorBackend and TrackerBackend;
the rest have no implementation yet and nothing in the live path depends on them.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol, runtime_checkable

from ..core.types import BBox, BGRImage, Detection, Track


class DecisionState(str, Enum):
    CONFIRMED = "confirmed"  # independent evidence agrees
    PROBABLE = "probable"  # one strong line of evidence
    UNCERTAIN = "uncertain"  # evidence conflicts or is weak: verify before deciding
    UNKNOWN = "unknown"  # outside what the models know (out of distribution)
    REJECTED = "rejected"  # evidence says it is not what the detector claimed


@dataclass(slots=True)
class Decision:
    """One judgement with its evidence. Probabilities are 0..1; None where not measured."""

    state: DecisionState
    label: str
    raw_confidence: float
    calibrated_probability: float | None = None
    temporal_confidence: float | None = None  # agreement along the track over time
    scene_confidence: float | None = None  # how well the camera sees now (light, blur, signal)
    verifier_confidence: float | None = None  # a closer look, an HD crop, a reasoner
    ood_score: float | None = None  # novelty: high = unlike anything seen
    model_agreement: float | None = None  # share of models that agree
    final_uncertainty: float | None = None
    reasons: list[str] = field(default_factory=list)

    def needs_verification(self, critical_zone: bool) -> bool:
        """Uncertainty in a critical zone asks for more evidence instead of being dropped."""
        if self.state in (DecisionState.UNCERTAIN, DecisionState.UNKNOWN):
            return True
        return critical_zone and self.state is DecisionState.PROBABLE


@runtime_checkable
class DetectorBackend(Protocol):
    """Boxes, labels and confidences for one picture. ai/detector.YoloOnnxDetector is one."""

    def detect(self, image: BGRImage) -> list[Detection]: ...


@runtime_checkable
class TrackerBackend(Protocol):
    """Identities across the frames of one camera. pipeline/tracker."""

    def update(self, detections: list[Detection], image: BGRImage | None = None,
               now: float | None = None) -> list[Track]: ...

    @property
    def active(self) -> list[Track]: ...


@runtime_checkable
class ReIdBackend(Protocol):
    """An appearance embedding for a box: the same body on another camera lies close to it.

    Re-identification links sightings; it never establishes who a person is.
    """

    def embed(self, image: BGRImage, boxes: Sequence[BBox]) -> list[list[float] | None]: ...


@runtime_checkable
class VisionReasonerBackend(Protocol):
    """Event-driven deep verification (a vision-language model): asked, never run per frame."""

    def verify(self, image: BGRImage, box: BBox | None, question: str) -> Decision: ...


@runtime_checkable
class Calibrator(Protocol):
    """Raw detector confidence to a probability, per camera and light condition."""

    def probability(self, raw: float, camera_id: str, night: bool) -> float: ...
