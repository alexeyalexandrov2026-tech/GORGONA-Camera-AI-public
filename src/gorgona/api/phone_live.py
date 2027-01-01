"""Outbound-only viewer with optional read-only history. No HTTP forwarding or controls."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import secrets
from contextlib import suppress
from typing import TYPE_CHECKING

import aiohttp
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ..alerting.webpush import MAX_VIEWERS, LiveGrant
from ..obs.logging import get_logger
from .phone_history import PhoneHistory
from .phone_pair import ORIGIN

if TYPE_CHECKING:
    from ..alerting.webpush import WebPushNotifier
    from ..pipeline.engine import CameraPipeline
    from .state import ApiState

log = get_logger("API", "gorgona.phone.live")
MAX_FRAME = 256 * 1024


class Stream:
    """A fresh challenge for each request, including after a WebSocket reconnect."""

    def __init__(self, key: bytes, cameras: dict[str, CameraPipeline],
                 history: PhoneHistory | None = None) -> None:
        self.box = AESGCM(key)
        self.cameras = cameras
        self.history = history
        self.challenge = secrets.token_bytes(16)

    def _read(self, camera: str) -> bytes:
        if camera.startswith("@1/") and self.history is not None:
            return self.history.read(camera)
        if not camera:
            items = [[k, v.status.name[:128]] for k, v in self.cameras.copy().items()]
            return b"L" + json.dumps(items, ensure_ascii=False).encode()
        pipe = self.cameras.get(camera)
        if not pipe:
            return b"W"
        frame = pipe.fresh_jpeg(5.0)
        if not frame:
            return b"W"
        if len(frame) > MAX_FRAME:
            import cv2
            import numpy as np

            image = cv2.imdecode(np.frombuffer(frame, np.uint8), cv2.IMREAD_REDUCED_COLOR_2)
            if image is None:
                return b"W"
            ok, small = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 68])
            if not ok or small.size > MAX_FRAME:
                return b"W"
            frame = small.tobytes()
        return b"F" + frame

    def answer(self, packet: bytes) -> bytes:
        if not 28 <= len(packet) <= 540:
            raise ValueError("Invalid request size")
        iv = packet[:12]
        camera = self.box.decrypt(iv, packet[12:], b"ask" + self.challenge).decode()
        binding = b"show" + self.challenge + iv
        self.challenge = secrets.token_bytes(16)
        data = self._read(camera)
        nonce = secrets.token_bytes(12)
        return nonce + self.box.encrypt(nonce, self.challenge + data, binding)


async def _connect(
    client: aiohttp.ClientSession,
    state: ApiState,
    wp: WebPushNotifier,
    device: str,
    grant: LiveGrant,
) -> None:
    key, room = grant.key, grant.room
    proof = hmac.new(key, b"pc", hashlib.sha256).hexdigest()
    url = ORIGIN.replace("https:", "wss:") + "/live/pc/" + room
    async with client.ws_connect(
        url, protocols=(proof,), heartbeat=35, max_msg_size=540, compress=0
    ) as socket:
        stream = Stream(key, state.pipelines, PhoneHistory(state, grant.history))
        async for msg in socket:
            if msg.type != aiohttp.WSMsgType.BINARY:
                break
            if msg.data == b"?":
                stream = Stream(key, state.pipelines, PhoneHistory(state, grant.history))
                await socket.send_bytes(stream.challenge)
            else:
                response = await asyncio.to_thread(stream.answer, msg.data)
                if (await asyncio.to_thread(wp.live_grants)).get(device) != grant:
                    return
                async with asyncio.timeout(6):
                    await socket.send_bytes(response)
            await asyncio.sleep(0.20)


async def _maintain(
    client: aiohttp.ClientSession,
    state: ApiState,
    wp: WebPushNotifier,
    device: str,
    grant: LiveGrant,
) -> None:
    delay = 1
    while True:
        since = asyncio.get_running_loop().time()
        # Do not log URLs, keys or provider exceptions.
        with suppress(ValueError, InvalidTag, aiohttp.ClientError, OSError, TimeoutError):
            await _connect(client, state, wp, device, grant)
        if asyncio.get_running_loop().time() - since > 15:
            delay = 1
        await asyncio.sleep(delay)
        delay = min(delay * 2, 30)


async def run_viewers(state: ApiState) -> None:
    """One bounded, idle outbound socket per approved device. Fail closed on storage errors."""
    tasks: dict[str, tuple[LiveGrant, asyncio.Task[None]]] = {}
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=15), cookie_jar=aiohttp.DummyCookieJar()
    ) as client:
        try:
            while True:
                wp: WebPushNotifier | None = state.webpush
                grants: dict[str, LiveGrant] = {}
                if wp is not None:
                    with suppress(OSError):
                        grants = await asyncio.to_thread(wp.live_grants)
                for name, (secret, job) in list(tasks.items()):
                    if job.done() or grants.get(name) != secret:
                        job.cancel()
                        result = await asyncio.gather(job, return_exceptions=True)
                        if isinstance(result[0], Exception):
                            log.warning("Live view disconnected (%s)", type(result[0]).__name__)
                        del tasks[name]
                if wp is not None:
                    for name, access in grants.items():
                        if name not in tasks and len(tasks) < MAX_VIEWERS:
                            tasks[name] = (
                                access,
                                asyncio.create_task(_maintain(client, state, wp, name, access)),
                            )
                await asyncio.sleep(2)
        finally:
            for _, job in tasks.values():
                job.cancel()
            await asyncio.gather(*(t for _, t in tasks.values()), return_exceptions=True)
