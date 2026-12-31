"""A closer look at an event, taken while the alert waits a moment for it.

The monitor runs on the 640x360 sub stream. Once something has happened, a full-resolution frame
is worth a second: it is what a plate can be read from, what an operator wants to see in the
event card.

This runs off the analysis thread, so a slow recorder never costs frames. The alert is held until
the closer look is done or :data:`ALERT_WAIT_S` has passed - a plate in the notification itself is
worth a moment's delay, an alert that never arrives is not.
"""

from __future__ import annotations

import contextlib
import queue
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

import cv2

from ..core.clock import monotonic
from ..core.types import BBox, BGRImage, Event
from ..obs.logging import get_logger
from ..pipeline.visits import VISIT_KINDS
from .describe import VEHICLES, Description, ObjectDetail, summarize
from .verify import SecondLook, moment_look, second_look

if TYPE_CHECKING:
    from ..config.schema import CameraConfig, StorageConfig
    from ..storage.db import EventStore
    from ..storage.paths import DataPaths
    from .inference import InferenceService
    from .plates import PlateReader

log = get_logger("AI", "gorgona.ai.enrich")

QUEUE_LIMIT = 16
ALERT_WAIT_S = 3.0  # longest an alert waits for the closer look


@dataclass(slots=True)
class Job:
    event: Event
    camera: CameraConfig
    description: Description
    frame_size: tuple[int, int]  # (width, height) of the frame the event was raised on
    # The detection frame around the object, cut at the moment (ai/verify.py, moment_crop).
    moment: tuple[BGRImage, BBox] | None = None
    on_ready: Callable[[Event], None] | None = None
    done: threading.Event = None  # type: ignore[assignment]
    save_snapshot: bool = True


class Enricher:
    """Takes a full-resolution still per event, reads plates on it, updates the record."""

    def __init__(self, paths: DataPaths, store: EventStore | None, storage: StorageConfig,
                 plates: PlateReader | None = None,
                 still: Callable[[CameraConfig], BGRImage | None] | None = None,
                 detector: InferenceService | None = None) -> None:
        self._paths = paths
        self._store = store
        self._storage = storage
        self._plates = plates
        self._still = still
        self._detector = detector
        self._queue: queue.Queue[Job | None] = queue.Queue(maxsize=QUEUE_LIMIT)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="event-enrich", daemon=True)
        self._thread.start()
        if self._plates is not None:
            # Loading the plate models costs about ten seconds on the graphics card. Do it now,
            # in the background, so the first event of the day does not pay for it.
            threading.Thread(target=self._plates.warm_up, name="plates-warmup",
                             daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        with contextlib.suppress(queue.Full):
            self._queue.put_nowait(None)
        if self._thread:
            self._thread.join(timeout=5)

    def submit(self, job: Job) -> threading.Event:
        """Queue a closer look; the returned event is set once it is done (or was dropped)."""
        job.done = threading.Event()
        try:
            self._queue.put_nowait(job)
        except queue.Full:
            log.warning("closer-look queue is full; %s keeps what it has", job.event.event_id)
            job.done.set()
        return job.done

    # -- worker ----------------------------------------------------------------------------
    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                job = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if job is None:
                return
            try:
                self._enrich(job)
            except Exception as exc:
                log.warning("closer look failed for %s: %s", job.event.event_id, exc)
            finally:
                job.done.set()

    def _enrich(self, job: Job) -> None:
        moment = self._moment_look(job)
        if moment is not None and moment.confirmed:
            job.event.metadata.update(moment.to_metadata())
            if self._store is not None:
                self._store.merge_metadata(job.event.event_id, moment.to_metadata())
        if self._still is None or job.camera.kind != "hd_vendor":
            return
        started = monotonic()
        image = self._still(job.camera)
        if image is None:
            return
        event = job.event
        changes: dict[str, object] = {}
        if job.save_snapshot:
            path = self._paths.event_dir(event.event_id, event.started_wall_ms) / "full.jpg"
            params = [cv2.IMWRITE_JPEG_QUALITY, self._storage.jpeg_quality]
            if cv2.imwrite(str(path), image, params):
                changes["full_path"] = str(path)
            else:
                log.error("failed to save closer look for %s", event.event_id)
        plates = self._read_plates(image, job)
        if plates:
            changes["summary"] = summarize(job.description.objects)
            changes["objects"] = [o.to_dict() for o in job.description.objects]
        look = None if moment is not None and moment.confirmed else self._second_look(image, job)
        if look is not None:
            changes.update(look.to_metadata())
        event.metadata.update(changes)
        if self._store is not None and changes:
            self._store.merge_metadata(event.event_id, changes)
        log.info("[%s] closer look in %.1fs%s%s", event.camera_id, monotonic() - started,
                 ", plate read" if plates else "",
                 "" if look is None else
                 f", confirmed ({look.where})" if look.confirmed else ", not seen again")

    def _moment_look(self, job: Job) -> SecondLook | None:
        """The object looked at closely in the very frame it was seen in: no still needed, and a
        walker cannot have left it (ai/verify.py, moment_look)."""
        kind = VISIT_KINDS.get(job.event.type)
        if self._detector is None or kind is None or job.moment is None:
            return None
        crop, expected = job.moment
        return moment_look(self._detector.detect_many, crop, expected, kind)

    def _second_look(self, image: BGRImage, job: Job) -> SecondLook | None:
        """The object again, on the full still. It confirms; it never cancels an alert: by the
        time the still arrives a walker has often left the picture (ai/verify.py)."""
        kind = VISIT_KINDS.get(job.event.type)
        if self._detector is None or kind is None or job.event.bbox is None:
            return None
        return second_look(self._detector.detect_many, image, job.event.bbox, job.frame_size,
                           kind)

    def _read_plates(self, image: BGRImage, job: Job) -> list[str]:
        """Read plates and hand each to the vehicle it belongs to. Returns the texts found."""
        if self._plates is None:
            return []
        vehicles = [o for o in job.description.objects if o.label in VEHICLES]
        found = self._plates.read(image)
        if not found:
            return []
        width, height = job.frame_size
        scale_x = image.shape[1] / width if width else 1.0
        scale_y = image.shape[0] / height if height else 1.0
        texts: list[str] = []
        for plate in found:
            texts.append(plate.text)
            owner = _closest(vehicles, plate.centre, scale_x, scale_y)
            if owner is not None and not owner.plate:
                owner.plate = plate.text
        return texts


def _closest(vehicles: list[ObjectDetail], centre: tuple[float, float],
             scale_x: float, scale_y: float) -> ObjectDetail | None:
    """A plate can identify a vehicle only inside one unambiguous box."""
    owner = None
    for vehicle in vehicles:
        x1, y1, x2, y2 = (vehicle.box[0] * scale_x, vehicle.box[1] * scale_y,
                          vehicle.box[2] * scale_x, vehicle.box[3] * scale_y)
        if x1 <= centre[0] <= x2 and y1 <= centre[1] <= y2:
            if owner is not None:
                return None
            owner = vehicle
    return owner
