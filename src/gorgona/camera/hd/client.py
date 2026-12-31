"""Blocking client for the Anko/HD (HiSilicon-NVR) proprietary protocol.

Sequence (control port 6001, data port 6002):
    connect(6001) -> login(user,pass)  [cmd 0x64, Message envelope; reply -> login_id + data_port]
    -> query dev_info (0x44C) and stream_ch (0x454)
    -> connect(data_port) -> read media hello (session) -> media read loop (H.264)

Login is CONFIRMED against the live device (captured from the vendor DLL's own Winsock send). Every
socket op has a timeout; a keepalive keeps the control session alive. Credentials come from the
local .env only.
"""

from __future__ import annotations

import socket
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

from ...core.clock import monotonic
from ...core.errors import CameraAuthError, CameraConnectError, CameraStreamError
from ...obs.logging import get_logger
from . import protocol as P

log = get_logger("CAMERA", "gorgona.camera.hd.client")

OnMedia = Callable[[bytes], None]


@dataclass(slots=True)
class HdParams:
    host: str
    control_port: int = 6001
    stream_port: int = 6002
    channel: int = 0
    stream_type: int = 1
    username: str = ""
    password: str = ""
    connect_timeout: float = 8.0
    auth_timeout: float = 8.0
    read_timeout: float = 10.0


@dataclass(slots=True)
class DeviceInfo:
    login_id: int = 0
    data_port: int = 6002
    board_name: str = ""
    channels: int = 0
    attrs: dict[str, str] = field(default_factory=dict)


class HdClient:
    def __init__(self, params: HdParams, on_media: OnMedia) -> None:
        self._p = params
        self._on_media = on_media
        self._ctrl: socket.socket | None = None
        self._media: socket.socket | None = None
        self._seq = 0
        self._seq_lock = threading.Lock()
        self.info = DeviceInfo(data_port=params.stream_port)
        self._session = 0
        self._stop = threading.Event()
        self._media_thread: threading.Thread | None = None
        self._keepalive_thread: threading.Thread | None = None
        self._last_media = 0.0
        self.media_header: P.MediaHeader | None = None
        self._control_lock = threading.Lock()
        self._reply_cv = threading.Condition(self._control_lock)
        self._pending_replies: list[P.Packet] = []
        self.error: str | None = None

    def _request(
        self, cmd: int, payload: bytes = b"", *, login: int = 0, index: int = 0
    ) -> P.Packet:
        """Send a request and wait for the reply, coordinating with the keepalive thread."""
        assert self._ctrl is not None
        with self._control_lock:
            self._send(self._ctrl, cmd, payload, login=login, index=index)

            if self._keepalive_thread is None or not self._keepalive_thread.is_alive():
                # Read synchronously if no background reader
                for _ in range(16):
                    reply = self._recv_packet(self._ctrl)
                    self._ack_heartbeat(reply)
                    if reply.cmd == cmd:
                        return reply
            else:
                # Wait for background reader to deliver the reply
                def has_reply() -> bool:
                    return any(p.cmd == cmd for p in self._pending_replies)

                if not self._reply_cv.wait_for(has_reply, timeout=self._p.read_timeout):
                    raise CameraStreamError("timeout waiting for control reply")

                for i, p in enumerate(self._pending_replies):
                    if p.cmd == cmd:
                        return self._pending_replies.pop(i)

        raise CameraStreamError("no matching control reply")

    def _ack_heartbeat(self, packet: P.Packet) -> None:
        if packet.cmd == P.CMD_HEARTBEAT and packet.field3 == 0 and self._ctrl is not None:
            self._ctrl.sendall(
                P.pack(P.CMD_HEARTBEAT, seq=packet.seq, field3=1, login=self.info.login_id)
            )

    def _next_seq(self) -> int:
        with self._seq_lock:
            self._seq = (self._seq + 1) & 0xFFFFFFFF
            return self._seq

    def _send(
        self, sock: socket.socket, cmd: int, payload: bytes = b"", *, login: int = 0, index: int = 0
    ) -> None:
        sock.sendall(P.pack(cmd, payload, seq=self._next_seq(), login=login, index=index))

    def _recv_packet(self, sock: socket.socket) -> P.Packet:
        header = self._recv_exact(sock, P.HEADER_SIZE)
        seq, cmd, field3, length = P.parse_header(header)
        result = P.parse_result(header)
        payload = self._recv_exact(sock, length) if length else b""
        return P.Packet(seq=seq, cmd=cmd, field3=field3, payload=payload, result=result)

    @staticmethod
    def _recv_exact(sock: socket.socket, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise CameraStreamError("connection closed by device")
            buf += chunk
        return bytes(buf)

    def connect(self) -> None:
        try:
            self._ctrl = socket.create_connection(
                (self._p.host, self._p.control_port), timeout=self._p.connect_timeout
            )
            self._ctrl.settimeout(self._p.auth_timeout)
            self._ctrl.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError as exc:
            raise CameraConnectError(
                f"cannot reach control port {self._p.host}:{self._p.control_port}: {exc}"
            ) from exc
        log.info("control connected %s:%d", self._p.host, self._p.control_port)

    def login(self) -> int:
        assert self._ctrl is not None
        body = P.build_login_xml(self._p.username, self._p.password)
        reply = self._request(P.CMD_LOGIN, body, login=P.NO_LOGIN)
        if (
            reply.cmd != P.CMD_LOGIN
            or reply.result != P.RESULT_OK
            or b"login_reply" not in reply.payload
        ):
            raise CameraAuthError(f"device rejected login (result={reply.result})")
        lid = P.extract_attr(reply.payload, "login_id")
        dp = P.extract_attr(reply.payload, "data_port")
        if not lid or not lid.isdigit() or not 0 <= int(lid) < P.NO_LOGIN:
            raise CameraAuthError("invalid login identifier in device response")
        if not dp or not dp.isdigit() or not 1 <= int(dp) <= 65535:
            raise CameraAuthError("invalid media port in device response")
        self.info.login_id = int(lid)
        self.info.data_port = int(dp)
        log.info("login OK login_id=%d data_port=%d", self.info.login_id, self.info.data_port)
        self._query_device()
        return self.info.login_id

    def _query_device(self) -> None:
        assert self._ctrl is not None
        lid = self.info.login_id
        try:
            r = self._request(P.CMD_DEV_INFO, login=lid)
            if b"dev_info" in r.payload:
                self.info.board_name = P.extract_attr(r.payload, "board_name") or ""
            r = self._request(P.CMD_STREAM_CH, login=lid, index=1)
            if b"stream_ch" in r.payload:
                cc = P.extract_attr(r.payload, "ch_cnt")
                self.info.channels = int(cc) if cc and cc.isdigit() else 0
        except (OSError, ValueError, CameraStreamError) as exc:
            log.debug("device query incomplete: %s", exc)

    def start_stream(self) -> None:
        """Bind the media session to a channel, then validate its first real video packet."""
        assert self._ctrl is not None
        if not 0 <= self._p.channel < 32:
            raise CameraStreamError("HD channel must fit a 32-bit channel mask")
        try:
            self._media = socket.create_connection(
                (self._p.host, self.info.data_port), timeout=self._p.connect_timeout
            )
            self._media.settimeout(self._p.read_timeout)
            self._media.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError as exc:
            raise CameraConnectError(
                f"cannot reach data port {self._p.host}:{self.info.data_port}: {exc}"
            ) from exc
        hello = self._recv_packet(self._media)
        if hello.cmd != P.CMD_MEDIA_HELLO or len(hello.payload) != 4:
            raise CameraStreamError("invalid media session hello")
        self._session = int.from_bytes(hello.payload, "little")
        reply = self._request(
            P.CMD_OPEN_CHANNEL,
            P.build_live_open_xml(self._session, self._p.stream_type),
            login=self.info.login_id,
            index=1 << self._p.channel,
        )
        if reply.result != P.RESULT_OK:
            raise CameraStreamError(f"live stream rejected (result={reply.result})")
        self._stop.clear()
        self.error = None
        self._read_media()
        self._media_thread = threading.Thread(target=self._media_loop, name="hd-media", daemon=True)
        self._media_thread.start()
        self._keepalive_thread = threading.Thread(
            target=self._keepalive_loop, name="hd-keepalive", daemon=True
        )
        self._keepalive_thread.start()

    def _media_loop(self) -> None:
        sock = self._media
        if sock is None:
            return
        try:
            while not self._stop.is_set():
                self._read_media()
        except Exception as exc:
            if not self._stop.is_set():
                self.error = f"media receiver failed: {type(exc).__name__}"
                log.warning("media loop ended: %s", exc)

    def _read_media(self) -> None:
        assert self._media is not None
        header = P.parse_media_header(self._recv_exact(self._media, P.MEDIA_HEADER_SIZE))
        if self.media_header and (header.codec, header.width, header.height) != (
            self.media_header.codec,
            self.media_header.width,
            self.media_header.height,
        ):
            raise CameraStreamError("media format changed; reconnect required")
        self.media_header = header
        data = self._recv_exact(self._media, header.payload_length)
        self._on_media(data)
        self._last_media = monotonic()

    def _keepalive_loop(self) -> None:
        # Device sends 0x321 requests every five seconds. Its SDK responds with field3=1;
        # ordinary device-info queries do NOT keep the authenticated session alive.
        while not self._stop.is_set():
            ctrl = self._ctrl
            if ctrl is None:
                return
            try:
                reply = self._recv_packet(ctrl)
                with self._control_lock:
                    if reply.cmd == P.CMD_HEARTBEAT and reply.field3 == 0:
                        self._ack_heartbeat(reply)
                    else:
                        self._pending_replies.append(reply)
                        # Cap the list size to prevent memory leaks from unexpected replies
                        if len(self._pending_replies) > 32:
                            self._pending_replies.pop(0)
                        self._reply_cv.notify_all()
            except (OSError, ValueError, CameraStreamError):
                self.error = "control keepalive failed"
                return

    @property
    def last_media_age(self) -> float:
        return monotonic() - self._last_media if self._last_media else 1e9

    def close(self) -> None:
        self._stop.set()
        for sock in (self._media, self._ctrl):
            try:
                if sock is not None:
                    sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                if sock is not None:
                    sock.close()
            except OSError:
                pass
        self._media = None
        self._ctrl = None
        for worker in (self._media_thread, self._keepalive_thread):
            if worker is not None and worker is not threading.current_thread():
                worker.join(timeout=2)

    @classmethod
    def discover(
        cls, host: str, username: str = "", password: str = "", control_port: int = 6001
    ) -> DeviceInfo:
        """Connect, login, query device info (like channel count), and disconnect immediately."""
        params = HdParams(
            host=host,
            control_port=control_port,
            stream_port=0,
            channel=0,
            username=username,
            password=password,
            connect_timeout=3.0,
            auth_timeout=3.0,
            read_timeout=3.0,
        )
        client = cls(params, lambda x: None)
        try:
            client.connect()
            client.login()
            return client.info
        finally:
            client.close()
