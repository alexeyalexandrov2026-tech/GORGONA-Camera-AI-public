"""Reading a licence plate off a full-resolution frame.

Two small ONNX models: one finds the plate, one reads it. Both are loaded on first use and kept,
because loading costs a second and an event should not wait for it twice.

A plate is only reported when the reader is actually sure. A misread plate in an alert is worse
than no plate at all: it points at the wrong car. Night is the usual cause - infrared light
bounces off the retroreflective plate and burns it to white - and the character confidences show
it plainly, so they, not the detector's box score, decide.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fast_plate_ocr.inference.hub import OcrModel

from ..core.types import BGRImage
from ..obs.logging import get_logger

log = get_logger("AI", "gorgona.ai.plates")

DETECTOR_MODEL = "yolo-v9-t-640-license-plate-end2end"
OCR_MODEL: OcrModel = "cct-xs-v1-global-model"
MIN_BOX_CONFIDENCE = 0.4
MIN_CHAR_CONFIDENCE = 0.55  # the least confident character still has to be believable
MIN_CHARACTERS = 4


@dataclass(slots=True)
class Plate:
    text: str
    confidence: float
    box: tuple[int, int, int, int]

    @property
    def centre(self) -> tuple[float, float]:
        return ((self.box[0] + self.box[2]) / 2, (self.box[1] + self.box[3]) / 2)


class PlateReader:
    """Finds and reads plates. Safe to call from any thread; the models load once."""

    def __init__(self, *, detector_model: str = DETECTOR_MODEL, ocr_model: OcrModel = OCR_MODEL,
                 min_char_confidence: float = MIN_CHAR_CONFIDENCE) -> None:
        self._detector_model = detector_model
        self._ocr_model = ocr_model
        self._min_char = min_char_confidence
        self._lock = threading.Lock()
        self._detector: Any = None
        self._ocr: Any = None
        self.unavailable: str | None = None

    def _load(self) -> bool:
        """Load both models once. False (and a reason) when they are not installed."""
        if self._detector is not None and self._ocr is not None:
            return True
        if self.unavailable:
            return False
        with self._lock:
            if self._detector is not None and self._ocr is not None:
                return True
            try:
                from fast_plate_ocr import LicensePlateRecognizer
                from open_image_models import create_detector

                # On the processor, deliberately. Two ONNX sessions on DirectML at once -
                # the object detector on one thread, these on another - crashed the NVIDIA
                # driver outright (nvwgf2umx.dll, access violation, seven times on
                # 17 September), taking the monitor down mid-recording. These models are
                # small and run once per event; the graphics card stays with the detector.
                self._detector = create_detector(self._detector_model,
                                                 providers=["CPUExecutionProvider"])
                self._ocr = LicensePlateRecognizer(self._ocr_model, device="cpu")
                log.info("plate reader ready (%s + %s)", self._detector_model, self._ocr_model)
            except Exception as exc:  # not installed, or no model could be fetched
                self.unavailable = str(exc)[:160]
                log.warning("plate reading is off: %s", self.unavailable)
                return False
        return True

    def warm_up(self) -> bool:
        """Load the models now (about ten seconds), so no event has to wait for them."""
        return self._load()

    def read(self, image: BGRImage) -> list[Plate]:
        """Every plate in the frame that could be read with confidence."""
        if image is None or not self._load():
            return []
        try:
            found = self._detector.predict(image)
        except Exception as exc:
            log.warning("plate detection failed: %s", exc)
            return []
        plates: list[Plate] = []
        for item in found:
            if getattr(item, "confidence", 0.0) < MIN_BOX_CONFIDENCE:
                continue
            box = item.bounding_box
            height, width = image.shape[:2]
            x1, y1 = max(0, box.x1 - 5), max(0, box.y1 - 5)
            x2, y2 = min(width, box.x2 + 5), min(height, box.y2 + 5)
            if x2 - x1 < 16 or y2 - y1 < 8:
                continue
            plate = self._read_crop(image[y1:y2, x1:x2])
            if plate is not None:
                plates.append(Plate(plate[0], plate[1], (x1, y1, x2, y2)))
        return plates

    def _read_crop(self, crop: BGRImage) -> tuple[str, float] | None:
        try:
            results = self._ocr.run(crop, return_confidence=True)
        except Exception as exc:
            log.warning("plate OCR failed: %s", exc)
            return None
        for result in results if isinstance(results, list) else [results]:
            text = str(getattr(result, "plate", "") or "").strip().upper()
            # char_probs is a numpy array: ask for its length, never for its truth.
            raw = getattr(result, "char_probs", None)
            probabilities = [float(p) for p in raw] if raw is not None and len(raw) else []
            if not text or len(text) < MIN_CHARACTERS:
                continue
            # Padding characters carry their own (high) confidence; judge the ones that were read.
            certainty = min(probabilities[-len(text):]) if probabilities else 0.0
            if certainty < self._min_char:
                log.debug("plate %r discarded: weakest character %.2f", text, certainty)
                continue
            return text, float(certainty)
        return None
