"""Frame annotation helpers (bounding boxes, labels, status banner). Never mutates the input."""

from __future__ import annotations

import cv2

from ..core.types import BGRImage, Detection, Track

_COLORS = {
    "person": (0, 200, 0),
    "car": (255, 160, 0),
    "truck": (255, 160, 0),
    "bus": (255, 160, 0),
    "motorcycle": (255, 160, 0),
    "bicycle": (255, 200, 0),
    "dog": (0, 180, 255),
    "cat": (0, 180, 255),
    "bird": (0, 180, 255),
}
_DEFAULT = (0, 165, 255)


def _color(label: str) -> tuple[int, int, int]:
    return _COLORS.get(label, _DEFAULT)


def annotate(
    image: BGRImage,
    detections: list[Detection] | None = None,
    tracks: list[Track] | None = None,
    banner: str | None = None,
) -> BGRImage:
    out = image.copy()
    for d in detections or []:
        c = _color(d.label)
        b = d.bbox
        cv2.rectangle(out, (int(b.x1), int(b.y1)), (int(b.x2), int(b.y2)), c, 2)
        text = f"{d.label} {d.confidence * 100:.0f}%"
        _label(out, text, int(b.x1), int(b.y1), c)
    for t in tracks or []:
        if not t.confirmed:
            continue
        c = _color(t.label)
        b = t.bbox
        cv2.rectangle(out, (int(b.x1), int(b.y1)), (int(b.x2), int(b.y2)), c, 2)
        _label(out, f"{t.label} #{t.track_id}", int(b.x1), int(b.y1), c)
    if banner:
        cv2.rectangle(out, (0, 0), (out.shape[1], 24), (0, 0, 0), -1)
        cv2.putText(
            out, banner, (8, 17), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1, cv2.LINE_AA
        )
    return out


def _label(img: BGRImage, text: str, x: int, y: int, color: tuple[int, int, int]) -> None:
    (tw, th), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
    y0 = max(th + 4, y)
    cv2.rectangle(img, (x, y0 - th - 4), (x + tw + 4, y0), color, -1)
    cv2.putText(
        img, text, (x + 2, y0 - 3), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0), 1, cv2.LINE_AA
    )


def encode_jpeg(image: BGRImage, quality: int = 80) -> bytes:
    ok, buf = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, quality])
    return buf.tobytes() if ok else b""
