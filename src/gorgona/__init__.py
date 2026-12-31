"""GORGONA — 24/7 AI camera monitoring platform.

Layering (see docs/ARCHITECTURE.md):
    camera/   transport adapters behind a single CameraSource interface
    ai/       object detection + scene-health analysis
    pipeline/ motion gating, tracking, event engine, recording
    storage/  SQLite event store + retention
    alerting/ notification providers + dispatcher
    api/      FastAPI dashboard, MJPEG stream, SSE event feed
    service/  supervisor, watchdog, autostart
    obs/      structured logging, metrics, health, system telemetry
"""

from __future__ import annotations

from .version import APP_NAME, APP_TITLE, __version__

__all__ = ["APP_NAME", "APP_TITLE", "__version__"]
