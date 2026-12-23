"""A deliberately tiny RFC 6455 WebSocket client.

It implements only what the CrossPoint upload protocol on port 81 needs
(device-api.md section 6.2): the opening handshake, masked text and binary
frames, ping/pong, continuation frames and the close frame. No extensions,
no subprotocols, no TLS.
"""

from __future__ import annotations

import base64
import hashlib
import os
import select
import socket
import struct
import time
from typing import BinaryIO, Callable, List, Optional, Tuple

from .errors import (
    _CONNECTION_LOST,
    AlreadyExistsError,
    DeviceError,
    InvalidPathError,
    ProtectedPathError,
    TransferError,
    UsageError,
    _unreachable,
)

__all__ = ["WebSocketError", "WebSocketClient", "ws_upload"]

ProgressCallback = Callable[[int, int], None]

OP_CONTINUATION = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA

_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_HANDSHAKE = 16 * 1024
_MAX_MESSAGE = 16 * 1024 * 1024
#: the device parses the size with a 32-bit toInt() (device-api.md section 6)
_MAX_WS_SIZE = 2 ** 31 - 1


class WebSocketError(TransferError):
    """The WebSocket handshake or framing failed, or the peer went away."""


def _mask(payload: bytes, key: bytes) -> bytes:
    """XOR payload with the 4-byte masking key (its own inverse)."""
    if not payload:
        return b""
    n = len(payload)
    full = (key * (n // 4 + 1))[:n]
    return (int.from_bytes(payload, "big") ^ int.from_bytes(full, "big")).to_bytes(n, "big")


def _encode_frame(opcode: int, payload: bytes, *, fin: bool = True) -> bytes:
    """Build one masked client frame."""
    first = (0x80 if fin else 0) | (opcode & 0x0F)
    n = len(payload)
    if n < 126:
        header = struct.pack("!BB", first, 0x80 | n)
    elif n < 65536:
        header = struct.pack("!BBH", first, 0x80 | 126, n)
    else:
        header = struct.pack("!BBQ", first, 0x80 | 127, n)
    key = os.urandom(4)
    return header + key + _mask(payload, key)


class WebSocketClient:
    """Minimal WebSocket client connection.

    Connects and performs the opening handshake (Sec-WebSocket-Version 13,
    random 16-byte key, no subprotocol, no extensions) and verifies the 101
    status and ``Sec-WebSocket-Accept``.

    Raises:
        DeviceUnreachableError: the TCP connection could not be opened.
        WebSocketError: the handshake failed.
    """

    def __init__(self, host: str, port: int, path: str = "/", *, timeout: float = 60.0) -> None:
        self.host = host
        self.port = port
        self.path = path or "/"
        self.timeout = timeout
        self._buf = bytearray()
        self._closed = False
        self._fragments: List[bytes] = []
        self._fragment_opcode: Optional[int] = None
        self._sock: Optional[socket.socket] = None
        try:
            self._sock = socket.create_connection((host, port), timeout=timeout)
        except (OSError, UnicodeError) as exc:
            self._closed = True
            raise _unreachable(host) from exc
        try:
            self._handshake()
        except BaseException:
            self._drop()
            raise

    # -- handshake -----------------------------------------------------------

    def _handshake(self) -> None:
        assert self._sock is not None
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_header = self.host if self.port == 80 else "{0}:{1}".format(self.host, self.port)
        if ":" in self.host and not self.host.startswith("["):
            host_header = "[{0}]:{1}".format(self.host, self.port)
        request = (
            "GET {path} HTTP/1.1\r\n"
            "Host: {host}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        ).format(path=self.path, host=host_header, key=key)
        try:
            self._sock.settimeout(self.timeout)
            self._sock.sendall(request.encode("ascii"))
            data = bytearray()
            while b"\r\n\r\n" not in data:
                if len(data) > _MAX_HANDSHAKE:
                    raise WebSocketError("The reader's WebSocket handshake reply was too long.")
                chunk = self._sock.recv(4096)
                if not chunk:
                    raise WebSocketError(
                        "The reader closed the WebSocket connection during the handshake."
                    )
                data += chunk
        except WebSocketError:
            raise
        except (OSError, UnicodeError) as exc:
            raise WebSocketError("WebSocket handshake failed: {0}".format(exc)) from exc
        head, _, rest = bytes(data).partition(b"\r\n\r\n")
        self._buf += rest
        lines = head.decode("iso-8859-1").split("\r\n")
        parts = lines[0].split(None, 2)
        if len(parts) < 2 or not parts[0].startswith("HTTP/") or parts[1] != "101":
            raise WebSocketError(
                "The reader did not accept the WebSocket connection (it answered: {0}).".format(
                    lines[0].strip() or "nothing"
                )
            )
        headers = {}
        for line in lines[1:]:
            name, sep, value = line.partition(":")
            if sep:
                headers[name.strip().lower()] = value.strip()
        expected = base64.b64encode(hashlib.sha1(key.encode("ascii") + _GUID).digest()).decode("ascii")
        if headers.get("sec-websocket-accept") != expected:
            raise WebSocketError(
                "WebSocket handshake failed: the reader sent a wrong Sec-WebSocket-Accept value."
            )

    # -- sending -------------------------------------------------------------

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self._closed or self._sock is None:
            raise WebSocketError("The WebSocket connection is closed.")
        try:
            self._sock.settimeout(self.timeout)
            self._sock.sendall(_encode_frame(opcode, payload))
        except OSError as exc:
            raise WebSocketError(_CONNECTION_LOST) from exc

    def send_text(self, text: str) -> None:
        """Send one text message."""
        self._send_frame(OP_TEXT, text.encode("utf-8"))

    def send_binary(self, data: bytes) -> None:
        """Send one binary message as a single masked frame with FIN set."""
        self._send_frame(OP_BINARY, bytes(data))

    # -- receiving -----------------------------------------------------------

    def _parse_frame(self) -> Optional[Tuple[bool, int, bytes]]:
        """Pop one complete frame from the buffer: (fin, opcode, payload)."""
        buf = self._buf
        if len(buf) < 2:
            return None
        b0, b1 = buf[0], buf[1]
        if b0 & 0x70:
            raise WebSocketError("WebSocket protocol error: unexpected extension bits.")
        fin = bool(b0 & 0x80)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        offset = 2
        if length == 126:
            if len(buf) < 4:
                return None
            (length,) = struct.unpack_from("!H", buf, 2)
            offset = 4
        elif length == 127:
            if len(buf) < 10:
                return None
            (length,) = struct.unpack_from("!Q", buf, 2)
            offset = 10
        if length > _MAX_MESSAGE:
            raise WebSocketError("WebSocket protocol error: frame too large.")
        key = b""
        if masked:
            if len(buf) < offset + 4:
                return None
            key = bytes(buf[offset:offset + 4])
            offset += 4
        if len(buf) < offset + length:
            return None
        payload = bytes(buf[offset:offset + length])
        del buf[:offset + length]
        if masked:
            payload = _mask(payload, key)
        return fin, opcode, payload

    def _next_message(self) -> Optional[Tuple[int, bytes]]:
        """Handle buffered frames; return a complete data message if there is one."""
        while True:
            frame = self._parse_frame()
            if frame is None:
                return None
            fin, opcode, payload = frame
            if opcode == OP_PING:
                try:
                    self._send_frame(OP_PONG, payload)
                except WebSocketError:
                    pass
                continue
            if opcode == OP_PONG:
                continue
            if opcode == OP_CLOSE:
                try:
                    self._send_frame(OP_CLOSE, payload[:2])
                except WebSocketError:
                    pass
                self._drop()
                raise WebSocketError("The reader closed the WebSocket connection.")
            if opcode in (OP_TEXT, OP_BINARY):
                if self._fragment_opcode is not None:
                    raise WebSocketError("WebSocket protocol error: interleaved messages.")
                if fin:
                    return opcode, payload
                self._fragment_opcode = opcode
                self._fragments = [payload]
                continue
            if opcode == OP_CONTINUATION:
                if self._fragment_opcode is None:
                    raise WebSocketError("WebSocket protocol error: unexpected continuation frame.")
                self._fragments.append(payload)
                if sum(len(p) for p in self._fragments) > _MAX_MESSAGE:
                    raise WebSocketError("WebSocket protocol error: message too large.")
                if fin:
                    message = (self._fragment_opcode, b"".join(self._fragments))
                    self._fragment_opcode = None
                    self._fragments = []
                    return message
                continue
            raise WebSocketError("WebSocket protocol error: unknown frame type {0}.".format(opcode))

    def recv(self, timeout: Optional[float] = None) -> Optional[Tuple[int, bytes]]:
        """Return the next data message as ``(opcode, payload)``.

        Opcode 1 is text, 2 is binary. Pings are answered transparently and
        continuation frames are reassembled. Returns ``None`` if no complete
        message arrives within ``timeout`` seconds (``timeout=0`` polls;
        ``None`` uses the connection's timeout).

        Raises:
            WebSocketError: the peer closed the connection or sent a close frame.
        """
        if timeout is None:
            timeout = self.timeout
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            message = self._next_message()
            if message is not None:
                return message
            if self._closed or self._sock is None:
                raise WebSocketError("The WebSocket connection is closed.")
            remaining = deadline - time.monotonic()
            if remaining < 0:
                remaining = 0.0
            try:
                readable, _, _ = select.select([self._sock], [], [], remaining)
                if not readable:
                    return None
                chunk = self._sock.recv(65536)
            except (OSError, ValueError) as exc:
                self._drop()
                raise WebSocketError(_CONNECTION_LOST) from exc
            if not chunk:
                self._drop()
                raise WebSocketError(_CONNECTION_LOST)
            self._buf += chunk

    # -- closing -------------------------------------------------------------

    def _drop(self) -> None:
        self._closed = True
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def close(self) -> None:
        """Send a close frame and close the socket. Safe to call repeatedly."""
        if self._closed or self._sock is None:
            self._drop()
            return
        try:
            self._sock.settimeout(min(self.timeout, 2.0))
            self._sock.sendall(_encode_frame(OP_CLOSE, struct.pack("!H", 1000)))
        except OSError:
            pass
        self._drop()

    def __enter__(self) -> "WebSocketClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _ws_error(message: str, name: str, remote_dir: str) -> DeviceError:
    """Turn the text after ``ERROR:`` into the matching exception."""
    target = (remote_dir.rstrip("/") or "") + "/" + name
    if message.startswith("File already exists"):
        return AlreadyExistsError(
            "Cannot upload {0}: a file with that name already exists on the reader.".format(target),
            status=None, method="WS", path=target, device_message=message,
        )
    if message.startswith("Cannot write protected"):
        return ProtectedPathError(
            "Cannot upload {0}: the reader protects that item.".format(target),
            status=None, method="WS", path=target, device_message=message,
        )
    return DeviceError(
        "The reader rejected the upload of {0}: {1}".format(target, message or "unknown error"),
        status=None, method="WS", path=target, device_message=message,
    )


def ws_upload(
    host: str,
    ws_port: int,
    fileobj: BinaryIO,
    size: int,
    name: str,
    remote_dir: str,
    *,
    timeout: float = 60.0,
    chunk_size: int = 4096,
    progress: Optional[ProgressCallback] = None,
) -> None:
    """Upload ``size`` bytes from ``fileobj`` as ``remote_dir/name`` over WebSocket.

    The device never overwrites through this protocol: an existing target
    raises :class:`AlreadyExistsError` before any file data is sent.

    Raises:
        InvalidPathError: ``name`` contains ``:`` (the protocol cannot carry it)
            or a path separator.
        UsageError: the file is 2 GiB or larger (use the HTTP upload instead).
        DeviceUnreachableError: the WebSocket port could not be reached.
        AlreadyExistsError, DeviceError: the device answered ``ERROR:…``.
        TransferError: the connection was lost or the device never confirmed.
    """
    if not name or name in (".", ".."):
        raise InvalidPathError("Invalid file name: {0!r}.".format(name))
    if ":" in name:
        raise InvalidPathError(
            "The file name {0!r} contains ':', which the WebSocket upload cannot send.".format(name)
        )
    if "/" in name or "\\" in name or any(ord(c) < 0x20 for c in name):
        raise InvalidPathError("Invalid file name: {0!r}.".format(name))
    if any(ord(c) < 0x20 for c in remote_dir):
        raise InvalidPathError("Invalid folder: {0!r}.".format(remote_dir))
    if size < 0:
        raise UsageError("The upload size cannot be negative.")
    if size > _MAX_WS_SIZE:
        raise UsageError(
            "{0} is too large for the WebSocket upload (2 GiB limit); use the HTTP upload.".format(name)
        )
    if chunk_size < 1:
        raise UsageError("chunk_size must be at least 1.")

    def check(message: Optional[Tuple[int, bytes]]) -> Optional[str]:
        """Return 'READY'/'DONE' for those messages, raise on ERROR, else None."""
        if message is None or message[0] != OP_TEXT:
            return None
        text = message[1].decode("utf-8", errors="replace").strip()
        if text.startswith("ERROR:"):
            raise _ws_error(text[len("ERROR:"):].strip(), name, remote_dir)
        if text in ("READY", "DONE"):
            return text
        return None  # PROGRESS:… and anything unknown

    ws = WebSocketClient(host, ws_port, "/", timeout=timeout)
    try:
        ws.send_text("START:{0}:{1}:{2}".format(name, size, remote_dir))
        done = False
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            message = ws.recv(timeout=max(0.0, remaining)) if remaining > 0 else None
            if message is None:
                raise TransferError(
                    "The reader did not answer the upload request for {0} within {1:g} seconds.".format(
                        name, timeout
                    )
                )
            state = check(message)
            if state == "READY":
                break
            if state == "DONE":
                if size == 0:
                    done = True
                    break
                raise TransferError(
                    "The reader reported the upload of {0} as finished before any data was sent.".format(name)
                )
        sent = 0
        if progress is not None:
            progress(0, size)
        while sent < size and not done:
            try:
                chunk = fileobj.read(min(chunk_size, size - sent))
            except OSError as exc:
                raise TransferError("Could not read the local data for {0}: {1}".format(name, exc)) from exc
            if not chunk:
                raise TransferError(
                    "The local data for {0} ended after {1} of {2} bytes.".format(name, sent, size)
                )
            ws.send_binary(chunk)
            sent += len(chunk)
            if progress is not None:
                progress(sent, size)
            while True:
                message = ws.recv(timeout=0)
                if message is None:
                    break
                if check(message) == "DONE" and sent >= size:
                    done = True
        deadline = time.monotonic() + timeout
        while not done:
            remaining = deadline - time.monotonic()
            message = ws.recv(timeout=max(0.0, remaining)) if remaining > 0 else None
            if message is None:
                raise TransferError(
                    "The reader did not confirm the upload of {0} within {1:g} seconds; "
                    "the file may be incomplete.".format(name, timeout)
                )
            if check(message) == "DONE":
                done = True
    finally:
        ws.close()
