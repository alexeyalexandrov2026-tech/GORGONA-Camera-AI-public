"""In-process live-event hub for Server-Sent Events.

The pipeline publishes event dicts from worker threads; SSE subscribers (browser dashboards)
receive them on the asyncio loop. Thread -> loop handoff uses ``call_soon_threadsafe``. A small
ring of recent events lets a newly-opened dashboard backfill immediately.
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections import deque
from typing import Any


class Publication(dict[str, Any]):
    """Keep the cursor out of the public JSON event schema."""

    def __init__(self, event: dict[str, Any], cursor: str) -> None:
        super().__init__(event)
        self.cursor = cursor


class EventHub:
    def __init__(self, history: int = 50) -> None:
        self._generation = uuid.uuid4().hex
        self._position = 0
        self._subscribers: set[asyncio.Queue[Publication]] = set()
        self._recent: deque[Publication] = deque(maxlen=history)
        self._lock = threading.Lock()
        self._gaps: set[asyncio.Queue[Publication]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def publish(self, event: dict[str, Any]) -> None:
        """Thread-safe: called from pipeline worker threads."""
        with self._lock:
            self._position += 1
            message = Publication(event, f"{self._generation}-{self._position}")
            self._recent.append(message)
            if self._loop is not None and self._subscribers:
                self._loop.call_soon_threadsafe(self._fanout, tuple(self._subscribers), message)

    def _fanout(self, targets: tuple[asyncio.Queue[Publication], ...],
                event: Publication) -> None:
        for q in targets:
            if q not in self._subscribers:
                continue
            if q.full():
                self._gaps.add(q)
                while not q.empty():
                    q.get_nowait()
            q.put_nowait(event)

    def subscribe_with_history(
        self, last_id: str | None = None,
    ) -> tuple[asyncio.Queue[Publication], list[Publication]]:
        q: asyncio.Queue[Publication] = asyncio.Queue(maxsize=100)
        with self._lock:
            self._subscribers.add(q)
            history = list(self._recent)
            if last_id:
                for index, message in enumerate(history):
                    if message.cursor == last_id:
                        return q, history[index + 1:]
                # A different boot or an evicted cursor requires a fresh database read.
                self._gaps.add(q)
                return q, []
            return q, history[-10:]

    async def subscribe(self) -> asyncio.Queue[Publication]:
        return self.subscribe_with_history()[0]

    def take_gap(self, q: asyncio.Queue[Publication]) -> bool:
        if q not in self._gaps:
            return False
        self._gaps.remove(q)
        return True

    def unsubscribe(self, q: asyncio.Queue[Publication]) -> None:
        with self._lock:
            self._subscribers.discard(q)
            self._gaps.discard(q)

    def recent(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._recent)
