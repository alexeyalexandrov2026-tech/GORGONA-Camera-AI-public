"""Encode a list of JPEG frames into an MP4 event clip via ffmpeg (image2pipe)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from ..camera.ffmpeg import _CREATE_NO_WINDOW, find_ffmpeg
from ..obs.logging import get_logger

log = get_logger("STORAGE", "gorgona.encode")


def encode_clip(jpegs: list[bytes], out_path: Path, fps: float, codec: str = "libopenh264") -> bool:
    if not jpegs:
        return False
    ffmpeg = find_ffmpeg()
    for cdc in dict.fromkeys((codec, "h264_mf")):
        cmd = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "image2pipe",
            "-framerate",
            f"{fps:.3f}",
            "-i",
            "pipe:0",
            "-c:v",
            cdc,
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(out_path),
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                creationflags=_CREATE_NO_WINDOW,
            )
            try:
                _, err = proc.communicate(input=b"".join(jpegs), timeout=60)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                raise
            if proc.returncode == 0 and out_path.exists() and out_path.stat().st_size > 0:
                return True
            log.warning(
                "clip encode with %s failed: %s", cdc, err.decode("utf-8", "replace")[-160:]
            )
        except Exception as exc:
            log.warning("clip encode with %s errored: %s", cdc, exc)
    return False
