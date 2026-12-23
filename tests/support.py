"""Shared helpers for the xpoint test suite (standard library only).

Importing this module:

* puts ``src/`` and ``tests/`` on ``sys.path`` so the suite runs with either
  ``python -m unittest discover -s tests`` or ``... -s tests -t .``
* installs a guard that refuses every non-loopback network operation, so no
  test can reach the real network (or a real reader) by accident
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import pathlib
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_SRC = os.path.join(os.path.dirname(_HERE), "src")
if _SRC not in sys.path and os.path.isfile(os.path.join(_SRC, "xpoint", "cli.py")):
    # Prefer the checkout next to these tests over any installed copy.
    sys.path.insert(0, _SRC)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from mock_device import MockDevice  # noqa: E402

__all__ = [
    "MockDevice", "MockCase", "TempDirCase", "run_cli", "free_port",
    "FakeGitHub", "make_firmware_image", "patch_everywhere", "BLOCKED",
]

# --------------------------------------------------------------------------
# Real-network guard
# --------------------------------------------------------------------------

BLOCKED: List[str] = []
_LOOPBACK_NAMES = ("localhost", "127.0.0.1", "::1", "")


class RealNetworkBlocked(OSError):
    """Raised instead of touching the real network from a test."""


def _is_loopback(host: Any) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if host is None:
        return True
    host = str(host)
    return host in _LOOPBACK_NAMES or host.startswith("127.")


def _install_network_guard() -> None:
    if getattr(socket, "_xpoint_guard", False):
        return
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_sendto = socket.socket.sendto
    real_getaddrinfo = socket.getaddrinfo

    def connect(self: socket.socket, address: Any) -> Any:
        if isinstance(address, tuple) and not _is_loopback(address[0]):
            BLOCKED.append("connect %r" % (address,))
            raise RealNetworkBlocked(101, "test suite blocked a connection to %r" % (address,))
        return real_connect(self, address)

    def connect_ex(self: socket.socket, address: Any) -> Any:
        if isinstance(address, tuple) and not _is_loopback(address[0]):
            BLOCKED.append("connect %r" % (address,))
            return 101
        return real_connect_ex(self, address)

    def sendto(self: socket.socket, *args: Any) -> Any:
        address = args[-1]
        if isinstance(address, tuple) and not _is_loopback(address[0]):
            BLOCKED.append("sendto %r" % (address,))
            raise RealNetworkBlocked(101, "test suite blocked a datagram to %r" % (address,))
        return real_sendto(self, *args)

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        if not _is_loopback(host):
            BLOCKED.append("getaddrinfo %r" % (host,))
            raise socket.gaierror(socket.EAI_NONAME, "test suite blocked a DNS lookup of %r" % (host,))
        return real_getaddrinfo(host, *args, **kwargs)

    socket.socket.connect = connect  # type: ignore[assignment]
    socket.socket.connect_ex = connect_ex  # type: ignore[assignment]
    socket.socket.sendto = sendto  # type: ignore[assignment]
    socket.getaddrinfo = getaddrinfo  # type: ignore[assignment]
    socket._xpoint_guard = True  # type: ignore[attr-defined]


_install_network_guard()


def free_port() -> int:
    """A localhost TCP port with nothing listening on it."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]
    finally:
        probe.close()


def free_udp_port() -> int:
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]
    finally:
        probe.close()


# --------------------------------------------------------------------------
# Base test cases
# --------------------------------------------------------------------------

class TempDirCase(unittest.TestCase):
    """Gives each test a private temp folder, removed afterwards."""

    #: set True in tests that deliberately try non-loopback addresses
    allow_blocked_network = False

    def setUp(self) -> None:
        super().setUp()
        del BLOCKED[:]
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="xpoint-test-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.addCleanup(self._check_network_guard)
        # Retry pauses (0.5 s, 1.5 s) must not slow the suite down.
        sleeper = mock.patch("time.sleep", lambda _seconds: None)
        sleeper.start()
        self.addCleanup(sleeper.stop)

    def _check_network_guard(self) -> None:
        attempts = list(BLOCKED)
        del BLOCKED[:]
        if not self.allow_blocked_network:
            self.assertEqual(attempts, [], "a test tried to use the real network")

    def write_local(self, relative: str, data: bytes = b"") -> pathlib.Path:
        path = self.tmp / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path


class MockCase(TempDirCase):
    """Starts a fresh MockDevice for every test."""

    mock_kwargs: Dict[str, Any] = {}
    #: every test also checks that the code under test talked to the device
    #: one request at a time and in a shape the firmware can parse
    check_protocol = True

    def setUp(self) -> None:
        super().setUp()
        self.dev = MockDevice(**self.mock_kwargs).start()
        self.addCleanup(self.dev.stop)
        self.addCleanup(self._check_protocol)

    def _check_protocol(self) -> None:
        if not self.check_protocol:
            return
        self.assertEqual(self.dev.protocol_violations, [],
                         "the device was sent something the firmware cannot handle")
        self.assertLessEqual(self.dev.max_concurrency, 1,
                             "requests overlapped; the device serves one at a time")
        self.assertEqual(self.dev.ws_unmasked_frames, 0, "client WebSocket frames must be masked")

    def client(self, **kwargs: Any) -> Any:
        from xpoint.client import DeviceClient
        kwargs.setdefault("port", self.dev.port)
        kwargs.setdefault("ws_port", self.dev.ws_port)
        return DeviceClient("127.0.0.1", **kwargs)

    def count(self, method: str, prefix: str = "") -> int:
        return sum(1 for (m, p) in self.dev.requests if m == method and p.startswith(prefix))

    def cli_args(self) -> List[str]:
        return ["--host", "127.0.0.1", "--port", str(self.dev.port), "--ws-port", str(self.dev.ws_port)]

    def cli(self, *argv: str, **kwargs: Any) -> "CliResult":
        return run_cli(list(argv) + self.cli_args(), **kwargs)


# --------------------------------------------------------------------------
# Running the CLI in-process
# --------------------------------------------------------------------------

class CliResult:
    def __init__(self, code: int, out: str, err: str) -> None:
        self.code = code
        self.out = out
        self.err = err

    def json(self) -> Dict[str, Any]:
        """stdout must be exactly one JSON object followed by a newline."""
        if not self.out.endswith("\n"):
            raise AssertionError("JSON output does not end with a newline: %r" % self.out[-80:])
        doc = json.loads(self.out)
        if not isinstance(doc, dict):
            raise AssertionError("JSON output is not an object: %r" % (doc,))
        return doc

    def __repr__(self) -> str:
        return "CliResult(code=%r, out=%r, err=%r)" % (self.code, self.out, self.err)


class _FakeStdin(io.StringIO):
    def __init__(self, text: str, tty: bool) -> None:
        super().__init__(text)
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


class _FakeTerminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def run_cli(argv: Sequence[str], *, stdin: str = "", tty: bool = False, err_tty: bool = False,
            env: Optional[Dict[str, str]] = None, cwd: Optional[os.PathLike] = None) -> CliResult:
    """Run xpoint.cli.main(argv) and capture exit code, stdout and stderr.

    The environment is scrubbed of XPOINT_* and pointed at a config file that
    does not exist, so the developer's own settings never leak into a test.
    """
    from xpoint import cli

    clean = {k: v for k, v in os.environ.items() if not k.startswith("XPOINT_")}
    clean["XPOINT_CONFIG"] = os.path.join(tempfile.gettempdir(), "xpoint-tests-no-such-config.ini")
    clean.update(env or {})
    out = io.StringIO()
    err = _FakeTerminal() if err_tty else io.StringIO()
    old_cwd = os.getcwd()
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.dict(os.environ, clean, clear=True))
        stack.enter_context(mock.patch.object(sys, "stdout", out))
        stack.enter_context(mock.patch.object(sys, "stderr", err))
        stack.enter_context(mock.patch.object(sys, "stdin", _FakeStdin(stdin, tty)))
        if cwd is not None:
            os.chdir(str(cwd))
        try:
            code = cli.main(list(argv))
        except SystemExit as exc:  # argparse's own exit
            code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
        finally:
            os.chdir(old_cwd)
    return CliResult(code if code is not None else 0, out.getvalue(), err.getvalue())


@contextlib.contextmanager
def patch_everywhere(name: str, replacement: Any, home: str,
                     users: Sequence[str] = ("xpoint.cli", "xpoint.config", "xpoint.sync")) -> Iterator[None]:
    """Patch ``home.name`` and any ``from home import name`` copies in users.

    The contract does not say whether cli/config call ``discovery.discover()``
    or import the function by name, so both spellings are covered.
    """
    import importlib

    with contextlib.ExitStack() as stack:
        home_module = importlib.import_module(home)
        original = getattr(home_module, name)
        stack.enter_context(mock.patch.object(home_module, name, replacement))
        for user in users:
            try:
                module = importlib.import_module(user)
            except ImportError:
                continue
            if getattr(module, name, None) is original:
                stack.enter_context(mock.patch.object(module, name, replacement))
        yield


# --------------------------------------------------------------------------
# Fake GitHub (release API + asset downloads) on 127.0.0.1
# --------------------------------------------------------------------------

BOARDS = ("x3-x4", "sticky", "x4pro", "x4c", "papermono", "metalio_eink4",
          "eego_a4", "picco", "onepage", "ws397")


def make_firmware_image(board_tag: Optional[str] = "x4", *, size: int = 70000,
                        appended_hash: bool = True, first_byte: int = 0xE9,
                        filler: int = 0x5A) -> bytes:
    """A syntactically plausible ESP32 image: 0xE9 magic, optional board tag,
    and (when appended_hash) byte 23 == 1 with a trailing SHA-256."""
    body_size = size - 32 if appended_hash else size
    body = bytearray([filler]) * body_size
    body[0] = first_byte
    body[23] = 1 if appended_hash else 0
    if board_tag is not None:
        tag = b"CROSSPOINT-BOARD-V1:" + board_tag.encode("ascii") + b";"
        body[4096:4096 + len(tag)] = tag
    data = bytes(body)
    if appended_hash:
        data += hashlib.sha256(data).digest()
    return data


class FakeGitHub:
    """Serves a release JSON modelled on the real 2.1.0 response, and assets."""

    REPO = "crosspoint-reader/crosspoint-reader"

    def __init__(self, tag: str = "2.1.0") -> None:
        self.tag = tag
        self.requests: List[Tuple[str, Dict[str, str]]] = []
        self.assets: Dict[str, bytes] = {}
        self.routes: Dict[str, Tuple[int, bytes]] = {}
        self.omit_digest: List[str] = []
        self.wrong_digest: List[str] = []
        self.wrong_size: List[str] = []
        self.api_status = 200
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.port = 0
        for board in BOARDS:
            tag_name = "x4" if board == "x3-x4" else board
            self.assets["crosspoint-%s-%s.bin" % (tag, board)] = make_firmware_image(
                tag_name, size=66000 + 16 * len(board))

    # -- addresses -----------------------------------------------------------
    @property
    def api_base(self) -> str:
        return "http://127.0.0.1:%d" % self.port

    @property
    def download_prefix(self) -> str:
        return "http://127.0.0.1:%d/%s/releases/download/" % (self.port, self.REPO)

    def asset_url(self, name: str) -> str:
        return "%s%s/%s" % (self.download_prefix, self.tag, name)

    # -- content -------------------------------------------------------------
    def release_json(self) -> Dict[str, Any]:
        assets = []
        for index, (name, data) in enumerate(sorted(self.assets.items())):
            digest = hashlib.sha256(data).hexdigest()
            if name in self.wrong_digest:
                digest = "0" * 64
            entry: Dict[str, Any] = {
                "url": "%s/repos/%s/releases/assets/%d" % (self.api_base, self.REPO, 1000 + index),
                "id": 1000 + index,
                "name": name,
                "label": "",
                "content_type": "application/octet-stream",
                "state": "uploaded",
                "size": len(data) + (7 if name in self.wrong_size else 0),
                "digest": "sha256:" + digest,
                "download_count": 1234,
                "created_at": "2026-12-15T10:00:00Z",
                "updated_at": "2026-12-15T10:00:05Z",
                "browser_download_url": self.asset_url(name),
            }
            if name in self.omit_digest:
                entry["digest"] = None
            assets.append(entry)
        assets.append({
            "id": 999, "name": "LICENSE", "size": 1071, "state": "uploaded",
            "content_type": "application/octet-stream",
            "digest": "sha256:" + "ab" * 32,
            "browser_download_url": self.asset_url("LICENSE"),
        })
        assets.append({
            "id": 998, "name": "crosspoint-%s-x3-x4.bin.sig" % self.tag, "size": 64,
            "state": "uploaded", "digest": None,
            "browser_download_url": self.asset_url("crosspoint-%s-x3-x4.bin.sig" % self.tag),
        })
        return {
            "url": "%s/repos/%s/releases/1" % (self.api_base, self.REPO),
            "html_url": "https://github.com/%s/releases/tag/%s" % (self.REPO, self.tag),
            "id": 1,
            "tag_name": self.tag,
            "target_commitish": "master",
            "name": self.tag,
            "draft": False,
            "prerelease": False,
            "created_at": "2026-12-15T09:00:00Z",
            "published_at": "2026-12-15T10:01:00Z",
            "assets": assets,
            "body": "Release notes",
        }

    def _respond(self, path: str) -> Tuple[int, str, bytes]:
        if path in self.routes:
            status, body = self.routes[path]
            return status, "application/json", body
        api_prefix = "/repos/%s/releases/" % self.REPO
        if path.startswith(api_prefix):
            if self.api_status != 200:
                return self.api_status, "application/json", b'{"message":"API rate limit exceeded"}'
            rest = path[len(api_prefix):]
            if rest == "latest" or rest == "tags/" + self.tag:
                return 200, "application/json", json.dumps(self.release_json()).encode("utf-8")
            return 404, "application/json", b'{"message":"Not Found"}'
        dl_prefix = "/%s/releases/download/%s/" % (self.REPO, self.tag)
        if path.startswith(dl_prefix):
            name = path[len(dl_prefix):]
            if name in self.assets:
                return 200, "application/octet-stream", self.assets[name]
        return 404, "text/plain", b"Not Found"

    # -- lifecycle -------------------------------------------------------------
    def start(self) -> "FakeGitHub":
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                outer.requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
                status, ctype, body = outer._respond(self.path.split("?", 1)[0])
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                self.close_connection = True

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever,
                                        kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None

    def __enter__(self) -> "FakeGitHub":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    @contextlib.contextmanager
    def patched_into_xpoint(self) -> Iterator[None]:
        """Point xpoint.firmware's GitHub calls at this server.

        The real functions still run; only api_base / allowed_prefix change.
        """
        from xpoint import firmware

        real_fetch = firmware.fetch_release
        real_download = firmware.download_asset

        def fetch_release(tag: Optional[str] = None, **kwargs: Any) -> Any:
            kwargs["api_base"] = self.api_base
            return real_fetch(tag, **kwargs)

        def download_asset(asset: Any, dest_dir: Any, **kwargs: Any) -> Any:
            kwargs["allowed_prefix"] = self.download_prefix
            return real_download(asset, dest_dir, **kwargs)

        with patch_everywhere("fetch_release", fetch_release, "xpoint.firmware"):
            with patch_everywhere("download_asset", download_asset, "xpoint.firmware"):
                yield
