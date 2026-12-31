"""Shared, read-mostly state the API serves. Populated by the supervisor."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..config.schema import AppConfig
from ..core.clock import monotonic
from ..storage.paths import DataPaths

if TYPE_CHECKING:
    from ..ai.inference import InferenceService
    from ..cloud.sync import CloudSync
    from ..pipeline.engine import CameraPipeline
    from ..service.control import CameraController
    from ..service.netsense import NetworkSensor
    from ..service.remote import RemoteAccess
    from ..service.security import SecurityState
    from ..service.tunnel import TunnelAccess
    from ..storage.db import EventStore
    from ..storage.google_drive import GoogleDriveArchive
    from .auth import DashboardAuth
    from .hub import EventHub


@dataclass(slots=True)
class ApiState:
    config: AppConfig
    paths: DataPaths
    store: EventStore
    hub: EventHub
    pipelines: dict[str, CameraPipeline] = field(default_factory=dict)
    # Set by the supervisor before the API starts; the write endpoints go through it and
    # nothing else in the API is allowed to mutate configuration.
    control: CameraController | None = None
    # The push notifier. Shared with the alert dispatcher where one exists, so a phone
    # that subscribes is visible to whatever actually sends the notifications.
    webpush: Any = None
    auth: DashboardAuth | None = None
    remote: RemoteAccess | None = None
    # The Cloudflare Tunnel origin (service/tunnel.py) and the cloud feed sender (cloud/sync.py).
    tunnel: TunnelAccess | None = None
    cloud: CloudSync | None = None
    drive_archive: GoogleDriveArchive | None = None
    # Why a camera froze and how the PC is powered (service/netsense.py).
    netsense: NetworkSensor | None = None
    detector_device: str = "unknown"
    detector_provider: str = "unknown"
    # The shared detector (ai/inference.py), for its timing on the System tab.
    detector: InferenceService | None = None
    # The house's security mode (service/security.py): read by the threat assessment, set here.
    security: SecurityState | None = None
    started_monotonic: float = field(default_factory=monotonic)

    @property
    def uptime_s(self) -> float:
        return monotonic() - self.started_monotonic
