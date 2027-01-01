"""Validated configuration models (pydantic v2).

Ordinary settings live in ``config\\gorgona.yaml``; secrets (camera passwords, tokens) live only
in ``config\\.env`` and are injected by :mod:`gorgona.config.loader` — never present in YAML.
Validation runs at startup and raises :class:`gorgona.core.errors.ConfigError` with an actionable
message on any problem.
"""

from __future__ import annotations

import ipaddress
import re
import warnings
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    Field,
    PrivateAttr,
    SecretStr,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from ..cloud.config import CloudSyncConfig
from .tunnel import TunnelConfig

CameraKind = Literal[
    "hd_vendor", "rtsp", "mjpeg", "snapshot", "onvif", "usb", "rtmp", "srt", "synthetic",
    "file",
]
Sensitivity = Literal["low", "medium", "high"]
# What a place is to the house, from the street to the pool: how much someone there matters.
Role = Literal["street", "perimeter", "entry", "private"]
SecurityMode = Literal["home", "away", "night", "off"]
ThreatLevel = Literal["none", "low", "medium", "high", "critical"]


def _clock_text(value: object) -> object:
    """A time of day as "HH:MM", whatever the file said.

    The loader reads YAML 1.1, where an unquoted 23:00 is the number 1380 (base 60); a hand-edited
    file saying so must not stop the monitor. "7:00" becomes "07:00", because times of day are
    compared as text.
    """
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 24 * 60:
        return f"{value // 60:02d}:{value % 60:02d}"
    if isinstance(value, str) and len(value) == 4 and value[1] == ":":
        value = "0" + value
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise ValueError("time must be HH:MM between 00:00 and 23:59")
    return value

Fraction = Annotated[float, Field(ge=0.0, le=1.0)]
Port = Annotated[int, Field(ge=1, le=65535)]


class ZoneConfig(BaseModel):
    model_config = {"extra": "forbid"}
    name: str
    kind: Literal["include", "exclude", "ignore"] = "include"
    # Polygon vertices as normalized [x, y] in [0,1]. Empty = whole frame.
    polygon: list[tuple[Fraction, Fraction]] = Field(default_factory=list)
    sensitivity: Sensitivity = "medium"
    person_alerts: bool = True
    vehicle_alerts: bool = True
    animal_alerts: bool = True
    role: Role | None = None  # None: the camera's own role

    @field_validator("polygon")
    @classmethod
    def _poly_len(cls, v: list[tuple[float, float]]) -> list[tuple[float, float]]:
        if v and len(v) < 3:
            raise ValueError("a zone polygon needs at least 3 vertices (or none for full-frame)")
        return v


class ReconnectConfig(BaseModel):
    model_config = {"extra": "forbid"}
    base_s: float = Field(1.0, gt=0)
    factor: float = Field(2.0, ge=1.0)
    max_s: float = Field(30.0, gt=0)
    jitter: Fraction = 1.0


class CameraConfig(BaseModel):
    model_config = {"extra": "forbid"}
    _url_template: str | None = PrivateAttr(default=None)
    _credential_error: bool = PrivateAttr(default=False)
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    name: str = Field(min_length=1, max_length=100)
    enabled: bool = True
    kind: CameraKind = "hd_vendor"
    host: str | None = None
    control_port: Port = 6001
    stream_port: Port = 6002
    http_port: Port = 80
    onvif_https: bool = False
    shared_login: bool = True
    channel: int = Field(0, ge=0, le=31)
    stream: Literal["main", "sub"] = "sub"
    # RTSP/MJPEG/snapshot/file URL. The loader resolves {user}/{password}/{host} placeholders.
    url: str | None = None
    transport: Literal["tcp", "udp"] = "tcp"
    target_fps: float = Field(12.0, gt=0, le=60)
    connect_timeout_s: float = Field(8.0, gt=0)
    auth_timeout_s: float = Field(8.0, gt=0)
    read_timeout_s: float = Field(10.0, gt=0)
    hwaccel: Literal["auto", "cuda", "none"] = "auto"
    reconnect: ReconnectConfig = Field(default_factory=ReconnectConfig)
    zones: list[ZoneConfig] = Field(default_factory=list)
    # The place this camera watches, for a zone without a role of its own: the driveway is the
    # perimeter, the pool is private. It decides how much a person there matters (pipeline/threat).
    role: Role = "perimeter"
    snapshot_interval_s: float = Field(1.0, gt=0)  # snapshot-kind polling period
    # Secrets, injected by the loader from .env (never serialized back to YAML):
    username: SecretStr | None = Field(default=None, exclude=True)
    password: SecretStr | None = Field(default=None, exclude=True)

    @model_serializer(mode="wrap")
    def _safe_serialization(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if self._url_template is not None and "url" in data:
            data["url"] = self._url_template
        return data

    @model_validator(mode="after")
    def _check_source(self) -> CameraConfig:
        network = ("hd_vendor", "rtsp", "mjpeg", "snapshot", "onvif", "rtmp", "srt")
        if self.kind in network and not self.host:
            raise ValueError(f"camera '{self.id}': kind '{self.kind}' requires 'host'")
        if self.kind in ("rtmp", "srt"):
            parsed = urlsplit((self.url or "").replace("{host}", self.host or ""))
            schemes = ("rtmp", "rtmps") if self.kind == "rtmp" else ("srt",)
            if (parsed.scheme not in schemes or not parsed.hostname or parsed.fragment
                    or parsed.hostname != (self.host or "").lower() or parsed.username is not None):
                raise ValueError("Use the configured stream host without embedded credentials")
            if self.kind == "srt" and (not parsed.port or parsed.query not in ("", "mode=caller")):
                raise ValueError("SRT requires an explicit port and caller mode")
            if self.kind == "rtmp" and (parsed.query or not parsed.path.strip("/")):
                raise ValueError("Specify a stream path without query secrets")
        if self.kind == "mjpeg" and (not self.url or not self.url.strip()):
            raise ValueError(f"camera '{self.id}': kind 'mjpeg' requires 'url'")
        if self.kind == "file" and not self.url:
            raise ValueError(f"camera '{self.id}': kind 'file' requires 'url' (path to media)")
        return self


class MotionConfig(BaseModel):
    model_config = {"extra": "forbid"}
    enabled: bool = True
    sensitivity: Sensitivity = "medium"
    downscale_width: int = Field(320, ge=64, le=1280)
    min_area_frac: Fraction = 0.0015  # min changed-area fraction to count as motion
    history: int = Field(500, ge=1)
    var_threshold: float = Field(16.0, gt=0)
    dilate_iterations: int = Field(2, ge=0, le=10)
    warmup_frames: int = Field(30, ge=0)


class AIConfig(BaseModel):
    model_config = {"extra": "forbid"}
    enabled: bool = True
    model_path: str = "models/yolov8n.onnx"
    # Used when model_path cannot be loaded, so a missing or broken new model never leaves the
    # house without object detection.
    fallback_model_path: str = "models/yolov8n.onnx"
    # The same model exported for several frames at once (scripts/export_model.py); frames that
    # queue up while the card is busy then share one run. Empty: one frame at a time.
    batch_model_path: str = ""
    # Model files listed in models/registry.json (ai/registry.py) are loaded only while their
    # bytes match the registered SHA-256. With this on, an unregistered file is refused as well.
    registry_required: bool = False
    providers: list[str] = Field(default_factory=lambda: ["directml", "cpu"])
    conf_threshold: Fraction = 0.35
    person_conf_threshold: Fraction | None = None  # None keeps the general model threshold
    human_parts_enabled: bool = False  # install pinned models with scripts/fetch_human_models.py
    human_parts_interval_s: float = Field(1.0, ge=0.5, le=10)
    iou_threshold: Fraction = 0.45
    input_size: int = Field(640, ge=128, le=1280)
    max_infer_fps: float = Field(8.0, gt=0, le=60)
    adaptive_inference: bool = True
    # Explicit opt-in required to exceed an existing installation's inference limit.
    burst_infer_fps: float | None = Field(None, gt=0, le=60)
    motion_gated: bool = True
    # Colours and other details are read off the event's own frame (see ai.describe).
    describe_objects: bool = True
    # A full-resolution still per event, and the licence plates readable on it.
    closer_look: bool = True
    read_plates: bool = True
    idle_infer_interval_s: float = Field(
        2.0, ge=0
    )  # run detector at least this often even w/o motion
    classes_of_interest: list[str] = Field(
        default_factory=lambda: [
            "person",
            "car",
            "truck",
            "bus",
            "motorcycle",
            "bicycle",
            "dog",
            "cat",
            "bird",
            "backpack",
            "handbag",
            "suitcase",
        ]
    )


class EventsConfig(BaseModel):
    model_config = {"extra": "forbid"}
    # "lowfps" named an experimental tracker that was never wired in; it is still accepted so
    # old files load, with a warning, and the IOU tracker runs either way.
    tracker: Literal["iou", "lowfps"] = "iou"
    confirm_frames: int = Field(3, ge=1, le=30)
    cooldown_s: float = Field(30.0, ge=0)
    min_confidence: Fraction = 0.5
    person_min_confidence: Fraction | None = None
    person_confirm_frames: int | None = Field(None, ge=2, le=30)
    # The trust layer (pipeline/events.py): a human seen below person_strong_confidence is
    # reported once movement has been seen inside its box; a face must move; a hand alone is
    # never a person. Weak sightings also stop building "came in from" chains. False restores
    # the plain confidence rule.
    person_proof: bool = True
    person_strong_confidence: Fraction = 0.5
    # ...and, where nothing moved in its box, needs that many of its latest detections in a row
    # at or above it: a still object the detector usually scores 0.35 flashes past 0.5 now and
    # then (the examiner, 25 September). 1 trusts a single strong detection, as before.
    person_strong_frames: int = Field(1, ge=1, le=8)
    # Habituation (pipeline/places.py): places where a "person" stood still again and again
    # are learned per camera; a human there counts only once its box has travelled.
    place_memory: bool = False
    # Where decoys gather, a person that has not walked in counts only at this confidence, and
    # the closer look is no proof there: the left and right border of the picture (foliage at
    # the lens), and inside a car's box for a box much shorter than the car (a bumper corner, a
    # headrest). None leaves the ordinary rules. Measure with scripts/examiner.py before use.
    edge_strong_confidence: Fraction | None = None
    inside_vehicle_confidence: Fraction | None = None
    record_motion: bool = False  # unclassified movement, never labelled as a person
    motion_persist_s: float = Field(0.5, ge=0.1, le=10)
    motion_cooldown_s: float = Field(120.0, ge=10)
    min_displacement_frac: Fraction = 0.05
    # A vehicle or animal alert is not repeated from the same spot within this many seconds (a
    # parked car, or a grill the detector takes for one). 0 turns the memory off.
    static_memory_s: float = Field(1800.0, ge=0)
    pre_event_s: float = Field(10.0, ge=0, le=60)
    post_event_s: float = Field(10.0, ge=0, le=60)
    save_snapshot: bool = True
    save_clip: bool = True
    # Static-scene analysis
    scene_change_persist_s: float = Field(4.0, ge=0)
    object_persist_s: float = Field(6.0, ge=0)
    obstruction_frac: Fraction = 0.6
    # A hand or a bag over the lens stays; three seconds also caught a smeared frame or two.
    obstruction_persist_s: float = Field(10.0, ge=0)
    # Health heuristics
    freeze_seconds: float = Field(6.0, gt=0)
    black_frame_luma: float = Field(16.0, ge=0, le=255)
    offline_seconds: float = Field(12.0, gt=0)
    # A drop shorter than this is not worth an event. On weak Wi-Fi the link to the
    # recorder breaks for a few seconds dozens of times an hour, and each break used to
    # cost a critical alert and two rows in the event list. The dashboard still shows the
    # camera down immediately; only the event waits. 0 reports every drop.
    offline_grace_s: float = Field(60.0, ge=0)
    # A place the owner marked as a false alarm: nothing of the same kind is reported there
    # again. Stricter than the automatic spot memory (0.3), because a dismissed "person" is a
    # judgement about one place and must not swallow the next real visitor walking past it.
    suppression_iou: float = Field(0.4, ge=0.05, le=1.0)
    # 0 keeps a marked place until the owner removes it from the event list.
    suppression_ttl_days: int = Field(0, ge=0)
    # One visit: people, vehicles and animals seen on any camera, each within visit_gap_s of the
    # one before - somebody walking from the driveway round to the back. It alerts once for each
    # kind of thing instead of once per camera. 0 turns visits off.
    visit_gap_s: float = Field(90.0, ge=0)
    visit_max_s: float = Field(600.0, gt=0)  # a cat about all night is not one visit



    @field_validator("tracker")
    @classmethod
    def _tracker_lowfps_is_retired(cls, value: str) -> str:
        if value == "lowfps":
            warnings.warn(
                "events.tracker: lowfps is no longer available; the IOU tracker is used. "
                "Remove the line or set it to iou.",
                UserWarning,
                stacklevel=2,
            )
        return value

class RetentionConfig(BaseModel):
    model_config = {"extra": "forbid"}
    info_days: int = Field(2, ge=0)
    warning_days: int = Field(7, ge=0)
    high_days: int = Field(30, ge=0)
    critical_days: int = Field(60, ge=0)


class StorageConfig(BaseModel):
    model_config = {"extra": "forbid"}
    data_dir: str = "data"
    max_disk_gb: float = Field(15.0, gt=0)
    min_free_gb: float = Field(5.0, gt=0)
    clip_fps: float = Field(12.0, gt=0, le=60)
    jpeg_quality: int = Field(85, ge=40, le=100)
    retention: RetentionConfig = Field(default_factory=RetentionConfig)
    cleanup_interval_s: float = Field(300.0, gt=0)
    backup_dir: str | None = None
    # OAuth token is stored outside Git. Setting this activates the direct Google Drive archive.
    google_drive_token_file: str | None = None
    google_drive_buffer_gb: float = Field(15.0, gt=0)
    google_drive_upload_enabled: bool = True
    google_drive_upload_existing: bool = True
    # Hours an event's media stay in the events folder once their Dropbox copy is confirmed in
    # sync; after that only the online-only Dropbox copy remains (storage/backup.py). None keeps
    # them until retention removes them. Needs backup_dir.
    keep_local_h: float | None = Field(None, ge=0)

    @model_validator(mode="after")
    def archive_backend(self) -> StorageConfig:
        if self.backup_dir and self.google_drive_token_file:
            raise ValueError("Choose one event archive backend: Dropbox or Google Drive")
        return self


class QuietHours(BaseModel):
    model_config = {"extra": "forbid"}
    enabled: bool = False
    start: str = "22:00"
    end: str = "07:00"

    @field_validator("start", "end", mode="before")
    @classmethod
    def _clock(cls, value: object) -> object:
        return _clock_text(value)


class ChannelToggle(BaseModel):
    model_config = {"extra": "forbid"}
    enabled: bool = False
    min_severity: Literal["info", "warning", "high", "critical"] = "warning"


class AlertsConfig(BaseModel):
    model_config = {"extra": "forbid"}
    enabled: bool = True
    min_confidence: Fraction = 0.5
    cooldown_s: float = Field(30.0, ge=0)
    # People, vehicles and animals alert from this threat level up (pipeline/threat.py): a car
    # passing in the street is "none", somebody by the pool at night "critical".
    min_threat: ThreatLevel = "medium"
    quiet_hours: QuietHours = Field(default_factory=QuietHours)
    windows: ChannelToggle = Field(
        default_factory=lambda: ChannelToggle(enabled=True, min_severity="high")
    )
    telegram: ChannelToggle = Field(default_factory=lambda: ChannelToggle(enabled=False))
    email: ChannelToggle = Field(default_factory=lambda: ChannelToggle(enabled=False))
    webhook: ChannelToggle = Field(default_factory=lambda: ChannelToggle(enabled=False))
    # An alarm sounded on this PC's speaker (alerting/sound.py): the channel that works with no
    # Internet at all. Off unless switched on; "high" sounds for high and critical alerts.
    sound: ChannelToggle = Field(
        default_factory=lambda: ChannelToggle(enabled=False, min_severity="high")
    )
    # An alert no channel accepted within this many hours is given up and marked failed (in the
    # security journal and the delivery counts) instead of being retried for ever.
    delivery_ttl_h: float = Field(24.0, gt=0, le=168)
    # Event types that may alert at all (others are recorded but never notified).
    enabled_event_types: list[str] = Field(
        default_factory=lambda: [
            "person_detected",
            "vehicle_detected",
            "loitering",
            "running",
            "vehicle_stopped",
            "object_appeared",
            "object_removed",
            "scene_changed",
            "camera_obstructed",
            "camera_moved",
            "camera_offline",
            "camera_online",
            "stream_frozen",
            "storage_low",
        ]
    )


class KnownPlate(BaseModel):
    """A household car: seen, it lowers the threat instead of raising it."""

    model_config = {"extra": "forbid"}
    plate: str = Field(min_length=2, max_length=12)
    name: str = Field("", max_length=60)

    @field_validator("plate", mode="before")
    @classmethod
    def _plain(cls, value: object) -> object:
        """Letters and digits only, capitals: how the plate reader writes them."""
        if isinstance(value, int) and not isinstance(value, bool):
            value = str(value)  # a hand-written plate of digits alone, unquoted
        if not isinstance(value, str):
            return value
        return "".join(ch for ch in value.upper() if ch.isalnum())


class SecurityConfig(BaseModel):
    """How the house is guarded: the modes' schedule, lingering, the household's cars.

    The mode itself (home / away / night / off) is not here: it changes several times a day from
    the phone, so it lives in data\\security.json (service/security.py).
    """

    model_config = {"extra": "forbid"}
    default_mode: SecurityMode = "home"
    # When the mode is "home", these hours count as "night" by themselves.
    schedule: bool = True
    night_start: str = "23:00"
    night_end: str = "06:00"
    # A person staying this long in one place is reported as lingering.
    loiter_s: float = Field(30.0, ge=5, le=600)
    # A vehicle that drove in and has not moved for this long is reported as stopped.
    stopped_s: float = Field(60.0, ge=10, le=3600)
    known_plates: list[KnownPlate] = Field(default_factory=list)
    # The morning report: what the night brought, sent like an alert (ai/briefing.py).
    briefing: bool = True
    briefing_at: str = "07:00"

    @field_validator("night_start", "night_end", "briefing_at", mode="before")
    @classmethod
    def _clock(cls, value: object) -> object:
        return _clock_text(value)


class DashboardConfig(BaseModel):
    model_config = {"extra": "forbid"}
    host: str = "127.0.0.1"
    allow_write_api: bool = True
    lan_enabled: bool = False
    port: Port = 8765
    mjpeg_fps: float = Field(60.0, gt=0, le=60)
    mjpeg_quality: int = Field(70, ge=40, le=95)
    # Each HD view opens a full-resolution session on the recorder and a decoder on the graphics
    # card. These caps keep a few open browser tabs from exhausting either.
    max_hd_streams: int = Field(2, ge=1, le=16)
    max_viewers_per_stream: int = Field(4, ge=1, le=32)


class WatchdogConfig(BaseModel):
    model_config = {"extra": "forbid"}
    # Process watchdog, checked every 5s after the first heartbeat.
    heartbeat_timeout_s: float = Field(90.0, gt=0, allow_inf_nan=False)
    restart_max: int = Field(5, ge=1)
    restart_window_s: float = Field(60.0, gt=0)
    restart_base_s: float = Field(2.0, gt=0, le=60, allow_inf_nan=False)


class RemoteConfig(BaseModel):
    model_config = {"extra": "forbid"}
    enabled: bool = False
    gateway_description_url: str = ""
    local_address: str = ""
    https_port: Port = 8843
    public_port: Port = 8843
    challenge_port: Port = 8844

    @model_validator(mode="after")
    def _direct_settings(self) -> RemoteConfig:
        if not self.enabled:
            return self
        address = ipaddress.IPv4Address(self.local_address)
        gateway = urlsplit(self.gateway_description_url)
        host = ipaddress.IPv4Address(gateway.hostname or "")
        if (gateway.scheme != "http" or gateway.username or gateway.password
                or not host.is_private or host.is_loopback
                or not address.is_private or address.is_loopback):
            raise ValueError("Direct access requires private IPv4 gateway and client addresses")
        if self.https_port == self.challenge_port or self.public_port == 80:
            raise ValueError("HTTPS and certificate validation must use separate ports")
        return self


class LoggingConfig(BaseModel):
    model_config = {"extra": "forbid"}
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    console: bool = True
    max_bytes: int = Field(10 * 1024 * 1024, gt=0)
    backups: int = Field(10, ge=0)


class NetSenseConfig(BaseModel):
    """The network and power sensor (service/netsense.py): why a camera froze, in plain words."""

    model_config = {"extra": "forbid"}
    enabled: bool = True
    sample_s: float = Field(10.0, ge=2.0, le=120.0, allow_inf_nan=False)
    ping_every_s: float = Field(2.0, ge=0.5, le=30.0, allow_inf_nan=False)
    internet_host: str = "1.1.1.1"  # pinged for the "internet" line; nothing else is sent
    keep_days: int = Field(7, ge=1, le=90)
    weak_signal_pct: int = Field(35, ge=1, le=100)  # Windows' Wi-Fi quality below this is weak
    weak_link_mbps: float = Field(12.0, ge=1.0, le=1000.0, allow_inf_nan=False)
    battery_low_pct: int = Field(25, ge=5, le=90)


class AppConfig(BaseModel):
    model_config = {"extra": "forbid"}
    cameras: list[CameraConfig]
    ai: AIConfig = Field(default_factory=AIConfig)
    motion: MotionConfig = Field(default_factory=MotionConfig)
    events: EventsConfig = Field(default_factory=EventsConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    alerts: AlertsConfig = Field(default_factory=AlertsConfig)
    dashboard: DashboardConfig = Field(default_factory=DashboardConfig)
    watchdog: WatchdogConfig = Field(default_factory=WatchdogConfig)
    remote: RemoteConfig = Field(default_factory=RemoteConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    # Event metadata mirrored to the cloud feed (cloud/sync.py) and the loopback origin a
    # Cloudflare Tunnel reaches (service/tunnel.py). Both off until the owner sets them up.
    cloud: CloudSyncConfig = Field(default_factory=CloudSyncConfig)
    tunnel: TunnelConfig = Field(default_factory=TunnelConfig)
    netsense: NetSenseConfig = Field(default_factory=NetSenseConfig)
    # Absolute root of the installation (resolved by loader); not read from YAML.
    root: Path = Field(default_factory=lambda: Path("."), exclude=True)
    source_path: Path | None = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def _separate_listeners(self) -> AppConfig:
        if self.remote.enabled and self.dashboard.port in (
            self.remote.https_port, self.remote.challenge_port
        ):
            raise ValueError("Remote listeners must not reuse the dashboard port")
        if self.tunnel.enabled:
            taken = {self.dashboard.port}
            if self.remote.enabled:
                taken |= {self.remote.https_port, self.remote.challenge_port}
            if self.tunnel.listen_port in taken:
                # cloudflared must never be pointed at the local administrative listener.
                raise ValueError("The tunnel listener needs a port of its own")
        return self

    @field_validator("cameras")
    @classmethod
    def _unique_ids(cls, v: list[CameraConfig]) -> list[CameraConfig]:
        ids = [c.id for c in v]
        dupes = {i for i in ids if ids.count(i) > 1}
        if dupes:
            raise ValueError(f"duplicate camera ids: {sorted(dupes)}")
        normalized = [value.replace("-", "_") for value in ids]
        if len(set(normalized)) != len(normalized):
            raise ValueError("camera IDs must use distinct credential variable names")
        return v

    def camera(self, camera_id: str) -> CameraConfig:
        for c in self.cameras:
            if c.id == camera_id:
                return c
        raise KeyError(camera_id)
