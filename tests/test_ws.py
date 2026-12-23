"""The minimal WebSocket client and the upload sequence (architecture 5, API 6.2)."""
from __future__ import annotations

import base64
import io
import os
import socket
import struct
import threading
import time
import unittest

try:
    from tests import support
except ImportError:
    import support

from xpoint import errors
from xpoint.ws import WebSocketClient, WebSocketError, ws_upload

FRAME_SIZES = (0, 125, 126, 65535, 65536)


def wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        threading.Event().wait(0.01)
    return predicate()


class CannedServer:
    """Accepts one TCP connection, reads the request head, sends a canned reply."""

    def __init__(self, reply: bytes) -> None:
        self.reply = reply
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.sock.settimeout(5)
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        try:
            conn, _addr = self.sock.accept()
        except OSError:
            return
        try:
            conn.settimeout(5)
            data = b""
            while b"\r\n\r\n" not in data:
                piece = conn.recv(4096)
                if not piece:
                    break
                data += piece
            conn.sendall(self.reply)
            conn.settimeout(1)
            try:
                conn.recv(4096)
            except OSError:
                pass
        except OSError:
            pass
        finally:
            conn.close()

    def close(self) -> None:
        self.sock.close()
        self.thread.join(timeout=3)


class Handshake(support.MockCase):
    def connect(self, **kwargs):
        ws = WebSocketClient("127.0.0.1", self.dev.ws_port, **kwargs)
        self.addCleanup(ws.close)
        return ws

    def test_opening_handshake(self):
        self.connect()
        self.assertEqual(len(self.dev.ws_handshakes), 1)
        head = self.dev.ws_handshakes[0]
        self.assertEqual(head[":request-line"], "GET / HTTP/1.1")
        self.assertEqual(head["upgrade"].lower(), "websocket")
        self.assertIn("upgrade", head["connection"].lower())
        self.assertEqual(head["sec-websocket-version"], "13")
        self.assertEqual(len(base64.b64decode(head["sec-websocket-key"])), 16)
        self.assertIn("host", head)
        self.assertNotIn("sec-websocket-protocol", head)
        self.assertNotIn("sec-websocket-extensions", head)

    def test_key_is_random(self):
        self.connect()
        self.connect()
        keys = [h["sec-websocket-key"] for h in self.dev.ws_handshakes]
        self.assertEqual(len(set(keys)), 2)

    def test_connection_refused(self):
        with self.assertRaises(errors.DeviceUnreachableError):
            WebSocketClient("127.0.0.1", support.free_port(), timeout=2)

    def test_non_101_reply_is_a_websocket_error(self):
        server = CannedServer(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        self.addCleanup(server.close)
        with self.assertRaises(WebSocketError):
            WebSocketClient("127.0.0.1", server.port, timeout=3)

    def test_wrong_accept_key_is_a_websocket_error(self):
        server = CannedServer(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                              b"Connection: Upgrade\r\nSec-WebSocket-Accept: bm90IHRoZSByaWdodCBrZXk=\r\n\r\n")
        self.addCleanup(server.close)
        with self.assertRaises(WebSocketError):
            WebSocketClient("127.0.0.1", server.port, timeout=3)

    def test_websocket_error_is_a_transfer_error(self):
        self.assertTrue(issubclass(WebSocketError, errors.TransferError))
        self.assertEqual(WebSocketError.exit_code, 5)


class Framing(support.MockCase):
    def setUp(self):
        super().setUp()
        self.ws = WebSocketClient("127.0.0.1", self.dev.ws_port, timeout=5)
        self.addCleanup(self.ws.close)

    def test_send_binary_at_every_length_boundary(self):
        for size in FRAME_SIZES:
            payload = os.urandom(size)
            self.ws.send_binary(payload)
            # no upload is active, so the device answers each frame with an error
            self.assertEqual(self.ws.recv(timeout=5), (1, b"ERROR:No upload in progress"), size)
            self.assertEqual(self.dev.ws_messages[-1], (2, payload), size)
        self.assertEqual(self.dev.ws_unmasked_frames, 0)
        self.assertEqual(len(self.dev.ws_messages), len(FRAME_SIZES))

    def test_send_text(self):
        self.ws.send_text("hello ünïcödé 書")
        self.ws.send_binary(b"x")
        self.ws.recv(timeout=5)
        self.assertEqual(self.dev.ws_messages[0], (1, "hello ünïcödé 書".encode("utf-8")))

    def test_masks_differ_between_frames(self):
        # indirect check: a repeated payload still arrives intact twice
        self.ws.send_binary(b"same payload")
        self.ws.send_binary(b"same payload")
        self.ws.recv(timeout=5)
        self.ws.recv(timeout=5)
        self.assertEqual(self.dev.ws_messages, [(2, b"same payload")] * 2)

    def test_recv_at_every_length_boundary(self):
        for size in FRAME_SIZES:
            payload = os.urandom(size)
            self.assertEqual(self.dev.ws_broadcast(2, payload), 1)
            self.assertEqual(self.ws.recv(timeout=5), (2, payload), size)

    def test_recv_text(self):
        self.dev.ws_broadcast(1, b"PROGRESS:65536:100000")
        self.assertEqual(self.ws.recv(timeout=5), (1, b"PROGRESS:65536:100000"))

    def test_recv_reassembles_continuation_frames(self):
        payload = b"0123456789" * 50
        self.dev.ws_broadcast(1, payload, fragments=4)
        self.assertEqual(self.ws.recv(timeout=5), (1, payload))

    def test_recv_times_out_with_none(self):
        self.assertIsNone(self.ws.recv(timeout=0))
        started = time.monotonic()
        self.assertIsNone(self.ws.recv(timeout=0.1))
        self.assertLess(time.monotonic() - started, 2.0)
        # and the connection is still usable afterwards
        self.dev.ws_broadcast(1, b"later")
        self.assertEqual(self.ws.recv(timeout=5), (1, b"later"))

    def test_messages_queued_together_are_returned_one_by_one(self):
        self.dev.ws_broadcast(1, b"one")
        self.dev.ws_broadcast(1, b"two")
        self.dev.ws_broadcast(2, b"three")
        self.assertEqual([self.ws.recv(timeout=5) for _ in range(3)],
                         [(1, b"one"), (1, b"two"), (2, b"three")])
        self.assertIsNone(self.ws.recv(timeout=0))

    def test_ping_is_answered_with_pong_transparently(self):
        self.dev.ws_broadcast(9, b"are you there")
        self.dev.ws_broadcast(1, b"after ping")
        self.assertEqual(self.ws.recv(timeout=5), (1, b"after ping"))
        self.assertTrue(wait_until(lambda: self.dev.ws_pongs == [b"are you there"]), self.dev.ws_pongs)

    def test_close_frame_from_peer_raises(self):
        self.dev.ws_broadcast(8, struct.pack("!H", 1000))
        with self.assertRaises(WebSocketError):
            self.ws.recv(timeout=5)

    def test_peer_disconnect_raises(self):
        self.dev.stop()
        with self.assertRaises(WebSocketError):
            self.ws.recv(timeout=5)

    def test_close_is_idempotent_and_releases_the_device_slot(self):
        self.assertEqual(self.dev.ws_connection_count(), 1)
        self.ws.close()
        self.ws.close()
        self.assertTrue(wait_until(lambda: self.dev.ws_connection_count() == 0))


class UploadSequence(support.MockCase):
    def setUp(self):
        super().setUp()
        self.dev.add_dir("/Books")

    def upload(self, data, name="a.bin", folder="/Books", **kwargs):
        size = kwargs.pop("size", len(data))
        return ws_upload("127.0.0.1", self.dev.ws_port, io.BytesIO(data), size, name, folder,
                         timeout=5, **kwargs)

    def starts(self):
        return [p for (m, p) in self.dev.requests if m == "WS"]

    def test_happy_path(self):
        data = os.urandom(10000)
        self.assertIsNone(self.upload(data))
        self.assertEqual(self.dev.read_file("/Books/a.bin"), data)
        self.assertEqual(self.starts(), ["START:a.bin:10000:/Books"])
        frames = [len(p) for (op, p) in self.dev.ws_messages if op == 2]
        self.assertEqual(sum(frames), 10000)
        self.assertEqual(frames, [4096, 4096, 1808])  # 4096-byte chunks, like the web UI
        self.assertEqual(self.dev.ws_unmasked_frames, 0)
        self.assertTrue(wait_until(lambda: self.dev.ws_connection_count() == 0),
                        "ws_upload must always close its connection")

    def test_chunk_size(self):
        self.upload(b"x" * 3000, chunk_size=1024)
        frames = [len(p) for (op, p) in self.dev.ws_messages if op == 2]
        self.assertEqual(frames, [1024, 1024, 952])

    def test_progress_callback(self):
        calls = []
        self.upload(b"y" * 9000, progress=lambda d, t: calls.append((d, t)))
        self.assertEqual(calls[-1], (9000, 9000))
        self.assertTrue(all(t == 9000 for _d, t in calls))

    def test_zero_bytes_gets_done_without_ready(self):
        self.upload(b"", name="empty.txt")
        self.assertEqual(self.dev.read_file("/Books/empty.txt"), b"")
        self.assertEqual(self.starts(), ["START:empty.txt:0:/Books"])
        self.assertEqual([m for m in self.dev.ws_messages if m[0] == 2], [])

    def test_large_upload_ignores_progress_messages(self):
        data = os.urandom(200000)  # the device sends PROGRESS three times and at the end
        self.upload(data, name="big.bin")
        self.assertEqual(self.dev.read_file("/Books/big.bin"), data)

    def test_folder_may_contain_colons_free_text_and_root(self):
        self.upload(b"r", name="root.txt", folder="/")
        self.assertEqual(self.dev.read_file("/root.txt"), b"r")
        self.dev.add_dir("/Sci Fi & Co")
        self.upload(b"s", name="Ünï cödé.txt", folder="/Sci Fi & Co")
        self.assertEqual(self.dev.read_file("/Sci Fi & Co/Ünï cödé.txt"), b"s")

    def test_colon_in_name_is_rejected_before_connecting(self):
        with self.assertRaises(errors.InvalidPathError):
            self.upload(b"x", name="a:b.txt")
        self.assertEqual(self.dev.ws_handshakes, [])

    def test_existing_file_never_overwritten(self):
        self.dev.add_file("/Books/a.bin", b"original")
        with self.assertRaises(errors.AlreadyExistsError) as ctx:
            self.upload(b"new data")
        self.assertIsNone(ctx.exception.status)
        self.assertEqual(ctx.exception.device_message, "File already exists: a.bin")
        self.assertEqual(self.dev.read_file("/Books/a.bin"), b"original")
        self.assertEqual([m for m in self.dev.ws_messages if m[0] == 2], [])
        self.assertTrue(wait_until(lambda: self.dev.ws_connection_count() == 0))

    def expect_device_error(self, text, call):
        with self.assertRaises(errors.DeviceError) as ctx:
            call()
        self.assertIsNone(ctx.exception.status)
        self.assertEqual(ctx.exception.device_message, text)
        self.assertNotIsInstance(ctx.exception, errors.AlreadyExistsError)
        self.assertEqual(ctx.exception.exit_code, 4)

    def test_error_failed_to_create_file(self):
        self.expect_device_error("Failed to create file", lambda: self.upload(b"x", folder="/Nope"))

    def test_error_protected(self):
        self.dev.add_dir("/.crosspoint")
        self.expect_device_error("Cannot write protected items",
                                 lambda: self.upload(b"{}", name="wifi.json", folder="/.crosspoint"))
        self.assertFalse(self.dev.exists("/.crosspoint/wifi.json"))

    def test_error_invalid_file_name(self):
        # ws_upload may refuse such a name itself; either way nothing is written.
        with self.assertRaises((errors.InvalidPathError, errors.DeviceError)):
            self.upload(b"x", name="..")
        ws = WebSocketClient("127.0.0.1", self.dev.ws_port, timeout=5)
        self.addCleanup(ws.close)
        ws.send_text("START:..:1:/Books")
        self.assertEqual(ws.recv(timeout=5), (1, b"ERROR:Invalid file name"))
        self.assertEqual(self.dev.tree(), ["/Books/"])

    def test_error_disk_full(self):
        self.dev.set_disk_full(True)
        self.expect_device_error("Write failed - disk full?", lambda: self.upload(b"x" * 9000))
        self.assertFalse(self.dev.exists("/Books/a.bin"))

    def test_error_upload_already_in_progress(self):
        other = WebSocketClient("127.0.0.1", self.dev.ws_port, timeout=5)
        self.addCleanup(other.close)
        other.send_text("START:other.bin:100000:/Books")
        self.assertEqual(other.recv(timeout=5), (1, b"READY"))
        self.expect_device_error("Upload already in progress", lambda: self.upload(b"x" * 10))
        self.assertFalse(self.dev.exists("/Books/a.bin"))
        other.close()  # disconnecting removes the unfinished file
        self.assertTrue(wait_until(lambda: not self.dev.exists("/Books/other.bin")))
        self.upload(b"x" * 10)  # and the device is free again
        self.assertEqual(self.dev.read_file("/Books/a.bin"), b"x" * 10)

    def test_error_overflow_and_bad_start_at_protocol_level(self):
        ws = WebSocketClient("127.0.0.1", self.dev.ws_port, timeout=5)
        self.addCleanup(ws.close)
        ws.send_text("START:nocolons")
        self.assertEqual(ws.recv(timeout=5), (1, b"ERROR:Invalid START format"))
        ws.send_text("START:a.bin:ten:/Books")
        self.assertEqual(ws.recv(timeout=5), (1, b"ERROR:Invalid START format"))
        ws.send_text("this is ignored")
        ws.send_text("START:a.bin:+10:/Books")
        self.assertEqual(ws.recv(timeout=5), (1, b"READY"))
        ws.send_binary(b"x" * 20)
        self.assertEqual(ws.recv(timeout=5), (1, b"ERROR:Upload overflow"))
        self.assertFalse(self.dev.exists("/Books/a.bin"))

    def test_connection_dropped_mid_upload(self):
        self.dev.drop_next_upload(8192)
        with self.assertRaises(errors.TransferError):
            self.upload(os.urandom(100000))
        self.assertFalse(self.dev.exists("/Books/a.bin"))
        self.assertFalse(self.dev.ws_upload_active())

    def test_no_done_within_timeout_is_a_transfer_error(self):
        # A peer that completes the handshake, says READY, then goes silent.
        import hashlib

        def serve(listener):
            conn, _addr = listener.accept()
            conn.settimeout(5)
            data = b""
            while b"\r\n\r\n" not in data:
                data += conn.recv(4096)
            key = [l.split(b":", 1)[1].strip() for l in data.split(b"\r\n")
                   if l.lower().startswith(b"sec-websocket-key")][0]
            accept = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
            conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                         b"Sec-WebSocket-Accept: " + accept + b"\r\n\r\n")
            conn.sendall(b"\x81\x05READY")
            try:
                while conn.recv(65536):
                    pass
            except OSError:
                pass
            conn.close()

        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        thread = threading.Thread(target=serve, args=(listener,), daemon=True)
        thread.start()
        started = time.monotonic()
        with self.assertRaises(errors.TransferError):
            ws_upload("127.0.0.1", listener.getsockname()[1], io.BytesIO(b"abc"), 3, "a.bin", "/",
                      timeout=0.3)
        self.assertLess(time.monotonic() - started, 5)
        thread.join(timeout=3)

    def test_server_not_running(self):
        with self.assertRaises(errors.DeviceUnreachableError):
            ws_upload("127.0.0.1", support.free_port(), io.BytesIO(b"x"), 1, "a.bin", "/", timeout=2)

    def test_third_connection_is_refused_by_the_device(self):
        first = WebSocketClient("127.0.0.1", self.dev.ws_port, timeout=5)
        second = WebSocketClient("127.0.0.1", self.dev.ws_port, timeout=5)
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        with self.assertRaises(errors.XPointError):
            WebSocketClient("127.0.0.1", self.dev.ws_port, timeout=2)


if __name__ == "__main__":
    unittest.main()
