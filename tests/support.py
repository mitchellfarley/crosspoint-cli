"""Shared helpers for the xpoint test suite (standard library only).

Importing this module:

* puts ``src/`` and ``tests/`` on ``sys.path`` so the suite runs with either
  ``python -m unittest discover -s tests`` or ``... -s tests -t .``
* installs a guard that refuses every non-loopback network operation, so no
  test can reach the real network (or a real reader) by accident
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import shutil
import socket
import sys
import tempfile
import unittest
from typing import Any, Dict, Iterator, List, Optional, Sequence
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
    "patch_everywhere", "BLOCKED",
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
                     users: Sequence[str] = ("xpoint.cli", "xpoint.config")) -> Iterator[None]:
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
