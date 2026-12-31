"""Build a :class:`CameraSource` from a :class:`CameraConfig` (the source factory).

The rest of the application depends only on :class:`CameraSource`; this is the single place that
knows which concrete adapter implements each ``kind``.
"""

from __future__ import annotations

from pathlib import Path

from ..config.schema import CameraConfig
from ..core.errors import ConfigError
from .base import CameraSource
from .hd.source import HdVendorSource
from .standard import FfmpegNetworkSource, SnapshotSource
from .synthetic import SyntheticScene, SyntheticSource


def build_source(cam: CameraConfig, root: Path | None = None) -> CameraSource:
    kind = cam.kind
    if kind == "hd_vendor":
        return HdVendorSource(cam)
    if kind == "usb":
        from .usb import UsbSource

        return UsbSource(cam)
    if kind in ("rtsp", "mjpeg", "file", "rtmp", "srt"):
        return FfmpegNetworkSource(cam)
    if kind == "snapshot":
        return SnapshotSource(cam)
    if kind == "onvif":
        from .onvif import OnvifSource

        return OnvifSource(cam)
    if kind == "synthetic":
        sprites_dir = (root / "models" / "sprites") if root else None
        scene = SyntheticScene(night_mode=("night" in cam.id.lower()))
        return SyntheticSource(
            cam.id, scene=scene, sprites_dir=sprites_dir, target_fps=cam.target_fps
        )
    raise ConfigError(f"unknown camera kind: {kind}")
