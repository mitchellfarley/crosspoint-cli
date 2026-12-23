"""HTTP client for the web server built into CrossPoint Reader firmware.

The wire protocol is described in ``docs/device-api.md``. The device serves
one request at a time, so this client opens a new connection per request,
never works in parallel, and puts a timeout on every socket operation.

Nothing here deletes or overwrites anything on the device unless the caller
asks for exactly that (``delete()``, or ``overwrite=True`` on an upload).
"""

from __future__ import annotations

import http.client
import io
import json
import logging
import os
import re
import secrets
import time
import urllib.parse
from dataclasses import dataclass
from typing import (
    Any,
    BinaryIO,
    Callable,
    Dict,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
)

from . import __version__
from .errors import (
    _CONNECTION_LOST,
    AlreadyExistsError,
    DeviceError,
    DeviceUnreachableError,
    DirectoryNotEmptyError,
    InvalidPathError,
    LocalPathError,
    NotCrossPointError,
    NotFoundError,
    ProtectedPathError,
    TransferError,
    UsageError,
    _unreachable,
)
from .ws import ws_upload

__all__ = [
    "DEFAULT_HTTP_PORT",
    "DEFAULT_WS_PORT",
    "DEFAULT_TIMEOUT",
    "LIST_TIMEOUT",
    "TRANSFER_TIMEOUT",
    "SYSTEM_NAMES",
    "FAT_FORBIDDEN_CHARS",
    "MIN_TESTED_VERSION",
    "ProgressCallback",
    "DeviceStatus",
    "RemoteEntry",
    "Setting",
    "DeviceClient",
    "normalize_remote_path",
    "split_remote",
    "join_remote",
    "validate_name",
    "is_protected_name",
    "is_protected_path",
]

DEFAULT_HTTP_PORT = 80
DEFAULT_WS_PORT = 81
DEFAULT_TIMEOUT = 10.0          # seconds, small requests
LIST_TIMEOUT = 30.0             # directory listings, settings
TRANSFER_TIMEOUT = 60.0         # per socket operation during upload/download
SYSTEM_NAMES = ("System Volume Information", "XTCache")
FAT_FORBIDDEN_CHARS = '\\/:*?"<>|'
MIN_TESTED_VERSION = (2, 1, 0)

ProgressCallback = Callable[[int, int], None]     # (bytes_done, bytes_total)

_USER_AGENT = "xpoint/" + __version__
_RETRY_PAUSES = (0.5, 1.5)
_UPLOAD_CHUNK = 16 * 1024
_DOWNLOAD_CHUNK = 64 * 1024
_MAX_ERROR_BODY = 64 * 1024
_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)")
_SYSTEM_NAMES_FOLDED = tuple(name.casefold() for name in SYSTEM_NAMES)

_log = logging.getLogger("xpoint")


# ---------------------------------------------------------------------------
# data classes
# ---------------------------------------------------------------------------

def _opt_str(value: Any) -> Optional[str]:
    return value if isinstance(value, str) else None


def _opt_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value == int(value):
        return int(value)
    return None


@dataclass(frozen=True)
class DeviceStatus:
    """What ``GET /api/status`` reports. Battery and storage are not available."""

    version: str
    firmware_family: Optional[str]
    device: Optional[str]
    ip: Optional[str]
    mode: Optional[str]            # "STA" | "AP"
    rssi: Optional[int]
    free_heap: Optional[int]
    uptime: Optional[int]
    serial: Optional[str]          # None when the device says "Not found"
    embedded_fonts: Optional[bool]
    raw: Dict[str, Any]            # the full JSON object as received

    @property
    def version_tuple(self) -> Optional[Tuple[int, int, int]]:
        """``(major, minor, patch)`` parsed leniently, or None if unparseable."""
        match = _VERSION_RE.match(self.version.strip())
        if not match:
            return None
        return int(match.group(1)), int(match.group(2)), int(match.group(3))

    def to_dict(self) -> Dict[str, Any]:
        """Snake-case fields without ``raw``."""
        return {
            "version": self.version,
            "firmware_family": self.firmware_family,
            "device": self.device,
            "ip": self.ip,
            "mode": self.mode,
            "rssi": self.rssi,
            "free_heap": self.free_heap,
            "uptime": self.uptime,
            "serial": self.serial,
            "embedded_fonts": self.embedded_fonts,
        }

    @classmethod
    def _from_json(cls, data: Dict[str, Any]) -> "DeviceStatus":
        serial = _opt_str(data.get("serial"))
        if serial is not None and (not serial.strip() or serial.strip().lower() == "not found"):
            serial = None
        fonts = data.get("embeddedFonts")
        return cls(
            version=data["version"],
            firmware_family=_opt_str(data.get("firmwareFamily")),
            device=_opt_str(data.get("device")),
            ip=_opt_str(data.get("ip")),
            mode=_opt_str(data.get("mode")),
            rssi=_opt_int(data.get("rssi")),
            free_heap=_opt_int(data.get("freeHeap")),
            uptime=_opt_int(data.get("uptime")),
            serial=serial,
            embedded_fonts=fonts if isinstance(fonts, bool) else None,
            raw=dict(data),
        )


@dataclass(frozen=True)
class RemoteEntry:
    """One file or folder on the device's SD card."""

    name: str
    path: str                      # absolute, normalised
    size: int                      # 0 for directories
    is_dir: bool
    is_epub: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "path": self.path,
            "size": self.size,
            "is_dir": self.is_dir,
            "is_epub": self.is_epub,
        }


@dataclass(frozen=True)
class Setting:
    """One device setting as described by ``GET /api/settings``."""

    key: str
    name: str
    category: Optional[str]
    type: str                      # "toggle" | "enum" | "value" | "string"
    value: Union[int, str, None]
    options: Optional[List[str]]   # enum only
    min: Optional[int]             # value only
    max: Optional[int]
    step: Optional[int]
    has_password: Optional[bool]   # secret strings only

    def to_dict(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "category": self.category,
            "type": self.type,
            "value": self.value,
            "options": list(self.options) if self.options is not None else None,
            "min": self.min,
            "max": self.max,
            "step": self.step,
            "has_password": self.has_password,
        }

    def display_value(self) -> str:
        """Human-readable value: enum label, on/off, or (set)/(not set) for secrets."""
        if self.has_password is not None:
            return "(set)" if self.has_password else "(not set)"
        if self.type == "toggle":
            return "on" if self.value not in (0, None, "", "0") else "off"
        if self.type == "enum" and self.options is not None:
            index = _opt_int(self.value)
            if index is not None and 0 <= index < len(self.options):
                return self.options[index]
        if self.value is None:
            return ""
        return str(self.value)

    @classmethod
    def _from_json(cls, data: Dict[str, Any]) -> "Setting":
        value = data.get("value")
        if isinstance(value, bool):
            value = int(value)
        elif isinstance(value, float) and value == int(value):
            value = int(value)
        elif not isinstance(value, (int, str)):
            value = None
        options = data.get("options")
        if isinstance(options, list):
            options = [str(item) for item in options]
        else:
            options = None
        has_password = data.get("hasPassword")
        key = data["key"]
        return cls(
            key=key,
            name=data["name"] if isinstance(data.get("name"), str) else key,
            category=_opt_str(data.get("category")),
            type=data["type"] if isinstance(data.get("type"), str) else "string",
            value=value,
            options=options,
            min=_opt_int(data.get("min")),
            max=_opt_int(data.get("max")),
            step=_opt_int(data.get("step")),
            has_password=has_password if isinstance(has_password, bool) else None,
        )


# ---------------------------------------------------------------------------
# remote path helpers (pure, no I/O)
# ---------------------------------------------------------------------------

def validate_name(name: str) -> None:
    """Check one path component; raise :class:`InvalidPathError` if the device
    (a FAT file system) could never store it."""
    if not isinstance(name, str):
        raise InvalidPathError("A file or folder name must be text, not {0}.".format(type(name).__name__))
    if name == "":
        raise InvalidPathError("A file or folder name cannot be empty.")
    if name in (".", ".."):
        raise InvalidPathError(
            "'{0}' is not allowed in a path on the reader; give the full path instead.".format(name)
        )
    for char in name:
        if char in FAT_FORBIDDEN_CHARS:
            raise InvalidPathError(
                "The name {0!r} contains {1!r}, which the reader's SD card cannot store "
                "(not allowed: {2}).".format(name, char, " ".join(FAT_FORBIDDEN_CHARS))
            )
        if ord(char) < 0x20:
            raise InvalidPathError("The name {0!r} contains a control character.".format(name))
    if name.startswith(" "):
        raise InvalidPathError("The name {0!r} starts with a space.".format(name))
    if name.endswith(".") or name.endswith(" "):
        raise InvalidPathError("The name {0!r} ends with a dot or a space.".format(name))
    try:
        encoded = name.encode("utf-8")
    except UnicodeEncodeError:
        raise InvalidPathError("The name {0!r} is not valid text.".format(name)) from None
    if len(encoded) > 255:
        raise InvalidPathError(
            "The name {0!r}… is too long ({1} bytes; the limit is 255).".format(name[:40], len(encoded))
        )


def normalize_remote_path(path: str) -> str:
    """'' or '/' -> '/'. Adds leading '/', collapses '//', strips trailing '/'.

    Raises InvalidPathError if any component is '.' or '..', contains a
    FAT-forbidden character or a control character (< 0x20), starts with a
    space, ends with '.' or space, or exceeds 255 UTF-8 bytes. ``..`` is
    rejected, not resolved: the client never guesses.
    """
    if not isinstance(path, str):
        raise InvalidPathError("A path on the reader must be text, not {0}.".format(type(path).__name__))
    if "\\" in path:
        raise InvalidPathError(
            "The path {0!r} contains a backslash; use '/' between folders.".format(path)
        )
    parts = [part for part in path.split("/") if part != ""]
    for part in parts:
        validate_name(part)
    return "/" + "/".join(parts)


def split_remote(path: str) -> Tuple[str, str]:
    """Split into (parent, name): '/Books/a.epub' -> ('/Books', 'a.epub'); root -> ('/', '')."""
    norm = normalize_remote_path(path)
    if norm == "/":
        return "/", ""
    parent, _, name = norm.rpartition("/")
    return parent or "/", name


def join_remote(parent: str, name: str) -> str:
    """Join a folder path and one name; validates both and returns a normalised path."""
    validate_name(name)
    base = normalize_remote_path(parent)
    return "/" + name if base == "/" else base + "/" + name


def is_protected_name(name: str) -> bool:
    """True for names starting with '.' and for the system names (compared
    case-insensitively because the card is FAT)."""
    return name.startswith(".") or name.casefold() in _SYSTEM_NAMES_FOLDED


def is_protected_path(path: str) -> bool:
    """True if any component of the path is protected."""
    return any(is_protected_name(part) for part in path.split("/") if part)


def _child_path(parent: str, name: str) -> str:
    """Join without validation (for names the device itself reported)."""
    return "/" + name if parent == "/" else parent + "/" + name


def _find(entries: Sequence[RemoteEntry], name: str) -> Optional[RemoteEntry]:
    """Match a name exactly, then case-insensitively (FAT)."""
    for entry in entries:
        if entry.name == name:
            return entry
    folded = name.casefold()
    for entry in entries:
        if entry.name.casefold() == folded:
            return entry
    return None


# ---------------------------------------------------------------------------
# response handling
# ---------------------------------------------------------------------------

def _text(body: bytes) -> str:
    return body.decode("utf-8", errors="replace").strip()


def _build_url(path: str, query: Optional[Mapping[str, str]] = None) -> str:
    if not query:
        return path
    pairs = [
        "{0}={1}".format(urllib.parse.quote(str(key), safe=""), urllib.parse.quote(str(value), safe=""))
        for key, value in query.items()
    ]
    return path + ("&" if "?" in path else "?") + "&".join(pairs)


_DELETE_REASON_RE = re.compile(r"\(([^()]*)\);?\s*$")
_EXISTS_PREFIXES = (
    "File already exists",
    "A folder with this name already exists",
    "Folder already exists",
)


def _error_for_response(status: int, text: str, *, method: str, path: str, action: str) -> DeviceError:
    """Map an HTTP error reply to the exception class of architecture.md section 3.

    ``action`` completes the sentence "Cannot <action>", e.g. "delete /Books/a.epub".
    """
    said = " (the reader said: {0})".format(text) if text else ""
    kind = DeviceError
    reason = "the reader answered with error {0}".format(status)
    if status == 500 and path.split("?", 1)[0] == "/delete":
        match = _DELETE_REASON_RE.search(text)
        why = match.group(1).strip().lower() if match else ""
        if why == "not found":
            kind, reason = NotFoundError, "it was not found on the reader"
        elif why == "folder not empty":
            kind, reason = DirectoryNotEmptyError, "the folder is not empty"
        elif why in ("protected file", "cannot delete root"):
            kind, reason = ProtectedPathError, "the reader protects that item"
    elif status == 403:
        kind, reason = ProtectedPathError, "the reader protects hidden and system items"
    elif status == 404:
        kind, reason = NotFoundError, "it was not found on the reader"
    elif status == 409 and "directory not empty" in text.lower():
        kind, reason = DirectoryNotEmptyError, "the folder is not empty"
    elif status == 409 and "does not exist" in text.lower():
        # WebDAV "Destination parent does not exist" / "Parent directory does not exist"
        kind, reason = NotFoundError, "the destination folder does not exist on the reader"
    elif status in (409, 412) or (status == 400 and text.startswith(_EXISTS_PREFIXES)):
        kind, reason = AlreadyExistsError, "something with that name already exists on the reader"
    elif status == 400 and text.startswith("Cannot write protected"):
        kind, reason = ProtectedPathError, "the reader protects that item"
    message = "Cannot {0}: {1}{2}.".format(action, reason, said)
    return kind(message, status=status, method=method, path=path, device_message=text or None)


# ---------------------------------------------------------------------------
# the client
# ---------------------------------------------------------------------------

class DeviceClient:
    """Client for one CrossPoint reader.

    Args:
        host: IP address or host name (for example ``crosspoint.local``).
        port: HTTP port (80 on a real device).
        ws_port: WebSocket upload port; ``None`` means 81 when ``port`` is 80,
            otherwise ``port + 1``.
        timeout: seconds for small requests.
        transfer_timeout: seconds per socket operation during transfers.
        retries: extra attempts for read-only GET requests (status, listings,
            settings) after a connection failure. Writes are never retried.
    """

    def __init__(
        self,
        host: str,
        *,
        port: int = DEFAULT_HTTP_PORT,
        ws_port: Optional[int] = None,
        timeout: float = DEFAULT_TIMEOUT,
        transfer_timeout: float = TRANSFER_TIMEOUT,
        retries: int = 2,
    ) -> None:
        if not isinstance(host, str) or not host.strip():
            raise UsageError("No reader address was given.")
        host = host.strip()
        if any(ch.isspace() or ord(ch) < 0x20 or ch in "/?#@" for ch in host):
            raise UsageError("{0!r} is not a valid reader address.".format(host))
        self.host: str = host
        self.port: int = int(port)
        if ws_port is None:
            ws_port = DEFAULT_WS_PORT if self.port == DEFAULT_HTTP_PORT else self.port + 1
        self.ws_port: int = int(ws_port)
        self.timeout: float = float(timeout)
        self.transfer_timeout: float = float(transfer_timeout)
        self.retries: int = max(0, int(retries))

    def __enter__(self) -> "DeviceClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        """Nothing to release today: every request uses its own connection."""

    def __repr__(self) -> str:
        return "DeviceClient({0!r}, port={1}, ws_port={2})".format(self.host, self.port, self.ws_port)

    # --- low level -----------------------------------------------------------

    def _connect(self, timeout: float) -> http.client.HTTPConnection:
        """Open a TCP connection or raise DeviceUnreachableError."""
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            conn.connect()
        except (OSError, UnicodeError) as exc:
            conn.close()
            raise _unreachable(self.host) from exc
        return conn

    def _start(self, conn: http.client.HTTPConnection, method: str, url: str,
               headers: Optional[Mapping[str, str]] = None) -> None:
        """Send the request line and headers (never 'Expect')."""
        _log.debug("%s http://%s:%s%s", method, self.host, self.port, url)
        conn.putrequest(method, url, skip_accept_encoding=True)
        merged = {"connection": ("Connection", "close"), "user-agent": ("User-Agent", _USER_AGENT)}
        for name, value in (headers or {}).items():
            if name.lower() == "expect":
                continue
            merged[name.lower()] = (name, value)
        merged["connection"] = ("Connection", "close")
        for name, value in merged.values():
            conn.putheader(name, value)

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Mapping[str, str]] = None,
        body: Optional[bytes] = None,
        headers: Optional[Mapping[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> Tuple[int, Dict[str, str], bytes]:
        """One HTTP exchange, never retried.

        ``path`` is an already-encoded URL path; ``query`` values are encoded
        here. Header names in the returned dict are lower-case. Raises only
        connection-level errors (DeviceUnreachableError, or TransferError when
        the reply was cut short or unreadable); never raises for an HTTP status.
        """
        url = _build_url(path, query)
        conn = self._connect(self.timeout if timeout is None else timeout)
        try:
            try:
                self._start(conn, method, url, headers)
                if not any(name.lower() == "content-length" for name in (headers or {})):
                    if body is not None:
                        conn.putheader("Content-Length", str(len(body)))
                    elif method.upper() in ("POST", "PUT"):
                        conn.putheader("Content-Length", "0")
                conn.endheaders(body if body else None)
                response = conn.getresponse()
                data = response.read()
                reply_headers = {name.lower(): value for name, value in response.getheaders()}
                return response.status, reply_headers, data
            except http.client.InvalidURL as exc:
                raise UsageError("Invalid request path {0!r}.".format(url)) from exc
            except OSError as exc:      # includes timeouts, resets, RemoteDisconnected
                raise _unreachable(self.host) from exc
            except http.client.IncompleteRead as exc:
                raise TransferError(
                    "The reader's reply to {0} {1} was cut short.".format(method, path)
                ) from exc
            except http.client.HTTPException as exc:
                raise TransferError(
                    "The reply from {0} to {1} {2} could not be understood.".format(self.host, method, path)
                ) from exc
        finally:
            conn.close()

    def _get(self, path: str, *, query: Optional[Mapping[str, str]] = None,
             timeout: Optional[float] = None) -> Tuple[int, Dict[str, str], bytes]:
        """Read-only GET with up to ``retries`` extra attempts on connection failure."""
        attempt = 0
        while True:
            try:
                return self.request("GET", path, query=query, timeout=timeout)
            except DeviceUnreachableError:
                if attempt >= self.retries:
                    raise
                time.sleep(_RETRY_PAUSES[min(attempt, len(_RETRY_PAUSES) - 1)])
                attempt += 1

    def _post_form(self, path: str, fields: Mapping[str, str], action: str) -> str:
        """POST urlencoded fields (never retried); return the reply text or raise."""
        body = urllib.parse.urlencode(fields).encode("ascii")
        status, _, data = self.request(
            "POST", path, body=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        text = _text(data)
        if status >= 400:
            raise _error_for_response(status, text, method="POST", path=path, action=action)
        return text

    # --- information -----------------------------------------------------------

    def status(self) -> DeviceStatus:
        """``GET /api/status``. Raises NotCrossPointError when something else answers."""
        try:
            status, _, data = self._get("/api/status")
        except TransferError as exc:
            raise self._not_crosspoint() from exc
        if status != 200:
            raise self._not_crosspoint()
        try:
            parsed = json.loads(data.decode("utf-8", errors="replace"))
        except ValueError:
            raise self._not_crosspoint() from None
        if not isinstance(parsed, dict) or not isinstance(parsed.get("version"), str):
            raise self._not_crosspoint()
        return DeviceStatus._from_json(parsed)

    def _not_crosspoint(self) -> NotCrossPointError:
        where = self.host if self.port == DEFAULT_HTTP_PORT else "{0}:{1}".format(self.host, self.port)
        return NotCrossPointError(
            "Something answered at {0}, but it does not look like a CrossPoint reader. "
            "Check the address shown on the reader's File Transfer screen.".format(where)
        )

    # --- listing ---------------------------------------------------------------

    def list_dir(self, path: str = "/", *, check_exists: bool = True) -> List[RemoteEntry]:
        """List one folder (``GET /api/files``), directories first, then by name.

        The device returns ``[]`` for a missing folder, so when the result is
        empty, ``path`` is not ``/`` and ``check_exists`` is true, the parent is
        consulted: NotFoundError if the path is missing, DeviceError if it is a
        file. Hidden and system items are not listed by the device.
        """
        norm = normalize_remote_path(path)
        status, _, data = self._get("/api/files", query={"path": norm}, timeout=LIST_TIMEOUT)
        if status >= 400:
            raise _error_for_response(status, _text(data), method="GET", path="/api/files",
                                      action="list {0}".format(norm))
        try:
            parsed = json.loads(data.decode("utf-8", errors="replace"))
        except ValueError:
            parsed = None
        if not isinstance(parsed, list):
            raise DeviceError(
                "The reader's file list for {0} could not be understood.".format(norm),
                status=status, method="GET", path="/api/files", device_message=_text(data)[:200] or None,
            )
        entries: List[RemoteEntry] = []
        for item in parsed:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            if not isinstance(name, str) or not name or "/" in name:
                continue
            is_dir = bool(item.get("isDirectory"))
            size = _opt_int(item.get("size")) or 0
            is_epub = item.get("isEpub")
            if not isinstance(is_epub, bool):
                is_epub = (not is_dir) and name.lower().endswith(".epub")
            entries.append(RemoteEntry(
                name=name, path=_child_path(norm, name),
                size=0 if is_dir else max(0, size), is_dir=is_dir, is_epub=is_epub,
            ))
        entries.sort(key=lambda e: (not e.is_dir, e.name.casefold(), e.name))
        if not entries and check_exists and norm != "/":
            entry = self.stat(norm)
            if entry is None:
                raise NotFoundError(
                    "{0} was not found on the reader.".format(norm),
                    status=None, method="GET", path=norm,
                )
            if not entry.is_dir:
                raise DeviceError(
                    "{0} is a file, not a folder.".format(norm),
                    status=None, method="GET", path=norm,
                )
        return entries

    def stat(self, path: str) -> Optional[RemoteEntry]:
        """Entry for ``path``, or None when it is missing (or hidden).

        Lists the parent and matches the name exactly, then case-insensitively
        (FAT). ``/`` returns a synthetic directory entry. Never raises
        NotFoundError.
        """
        norm = normalize_remote_path(path)
        if norm == "/":
            return RemoteEntry(name="", path="/", size=0, is_dir=True, is_epub=False)
        parent, name = split_remote(norm)
        return _find(self.list_dir(parent, check_exists=False), name)

    def exists(self, path: str) -> bool:
        """True if ``path`` is visible on the device."""
        return self.stat(path) is not None

    def walk(self, top: str = "/") -> Iterator[Tuple[str, List[RemoteEntry], List[RemoteEntry]]]:
        """Top-down like ``os.walk``: yields ``(dir_path, subdirs, files)``.

        Removing entries from ``subdirs`` in place prunes the walk. Raises
        NotFoundError if ``top`` is missing.
        """
        norm = normalize_remote_path(top)
        pending = [(norm, True)]
        while pending:
            current, is_top = pending.pop()
            entries = self.list_dir(current, check_exists=is_top)
            subdirs = [e for e in entries if e.is_dir]
            files = [e for e in entries if not e.is_dir]
            yield current, subdirs, files
            for sub in reversed(subdirs):
                pending.append((sub.path, False))

    # --- transfer --------------------------------------------------------------

    def download(
        self,
        remote_path: str,
        dest: Union[str, "os.PathLike[str]"],
        *,
        overwrite: bool = False,
        progress: Optional[ProgressCallback] = None,
    ) -> int:
        """Download one file (``GET /download``) and return the bytes written.

        ``dest`` is a file path, or an existing directory (then the remote
        base name is used). Data is streamed to ``<dest>.part``, the byte count
        is checked against Content-Length, and only then is the file renamed
        into place.

        Raises:
            LocalPathError: ``dest`` exists and ``overwrite`` is false, or its
                folder is missing.
            TransferError: the body was cut short (the ``.part`` file is removed).
            NotFoundError, ProtectedPathError, DeviceError: the device refused.
        """
        norm = normalize_remote_path(remote_path)
        if norm == "/":
            raise UsageError("'/' is a folder; only single files can be downloaded.")
        target = os.fspath(dest)
        if os.path.isdir(target):
            target = os.path.join(target, split_remote(norm)[1])
        if os.path.isdir(target):
            raise LocalPathError("{0} is a folder on this computer; cannot save a file there.".format(target))
        if os.path.lexists(target) and not overwrite:
            raise LocalPathError(
                "{0} already exists on this computer; it was not overwritten.".format(target)
            )
        folder = os.path.dirname(os.path.abspath(target))
        if not os.path.isdir(folder):
            raise LocalPathError("The folder {0} does not exist on this computer.".format(folder))
        part = target + ".part"
        url = _build_url("/download", {"path": norm})
        conn = self._connect(self.transfer_timeout)
        started = False
        try:
            try:
                self._start(conn, "GET", url)
                conn.endheaders()
                response = conn.getresponse()
            except OSError as exc:
                raise _unreachable(self.host) from exc
            except http.client.HTTPException as exc:
                raise TransferError(
                    "The reply from {0} to the download request could not be understood.".format(self.host)
                ) from exc
            if response.status != 200:
                try:
                    text = _text(response.read(_MAX_ERROR_BODY))
                except (OSError, http.client.HTTPException):
                    text = ""
                if response.status >= 400:
                    raise _error_for_response(response.status, text, method="GET", path="/download",
                                              action="download {0}".format(norm))
                raise DeviceError(
                    "Cannot download {0}: the reader answered with status {1} instead of the file.".format(
                        norm, response.status),
                    status=response.status, method="GET", path="/download", device_message=text or None,
                )
            length = response.getheader("Content-Length")
            total = int(length) if length is not None and length.strip().isdigit() else None
            done = 0
            try:
                out = open(part, "wb")
            except OSError as exc:
                raise LocalPathError("Cannot write {0}: {1}".format(part, exc.strerror or exc)) from exc
            started = True
            try:
                with out:
                    if progress is not None:
                        progress(0, total or 0)
                    while True:
                        try:
                            chunk = response.read(_DOWNLOAD_CHUNK)
                        except (OSError, http.client.HTTPException) as exc:
                            raise TransferError(
                                "Download of {0} failed after {1} bytes: {2}.".format(
                                    norm, done, _CONNECTION_LOST)
                            ) from exc
                        if not chunk:
                            break
                        try:
                            out.write(chunk)
                        except OSError as exc:
                            raise LocalPathError(
                                "Cannot write {0}: {1}".format(part, exc.strerror or exc)
                            ) from exc
                        done += len(chunk)
                        if progress is not None:
                            progress(done, total if total is not None else done)
                if total is not None and done != total:
                    raise TransferError(
                        "Download of {0} was cut short: got {1} of {2} bytes; {3}.".format(
                            norm, done, total, _CONNECTION_LOST)
                    )
                os.replace(part, target)
                started = False
            finally:
                if started:
                    try:
                        os.remove(part)
                    except OSError:
                        pass
            return done
        finally:
            conn.close()

    def upload_file(
        self,
        local_path: Union[str, "os.PathLike[str]"],
        remote_dir: str,
        *,
        name: Optional[str] = None,
        overwrite: bool = False,
        via: str = "http",
        verify: bool = True,
        progress: Optional[ProgressCallback] = None,
    ) -> RemoteEntry:
        """Upload one file into an existing remote folder.

        ``name`` defaults to the local base name. ``via`` is ``'http'``
        (``POST /upload``) or ``'ws'`` (WebSocket). The target is looked up
        first: a folder there, or a file there without ``overwrite``, raises
        AlreadyExistsError before any bytes are sent. With ``verify`` the size
        on the device is compared afterwards (mismatch: TransferError).
        ``'ws'`` cannot overwrite, so when the target exists and ``overwrite``
        is true the upload uses ``'http'`` instead.

        Raises:
            NotFoundError: ``remote_dir`` is missing.
            LocalPathError: ``local_path`` is not a readable regular file.
        """
        local = os.fspath(local_path)
        if not os.path.exists(local):
            raise LocalPathError("{0} does not exist on this computer.".format(local))
        if not os.path.isfile(local):
            raise LocalPathError("{0} is not a regular file.".format(local))
        if name is None:
            name = os.path.basename(os.path.abspath(local))
        validate_name(name)
        try:
            handle = open(local, "rb")
        except OSError as exc:
            raise LocalPathError("Cannot read {0}: {1}".format(local, exc.strerror or exc)) from exc
        with handle:
            size = os.fstat(handle.fileno()).st_size
            return self._upload(handle, size, remote_dir, name, overwrite, via, verify, progress)

    def upload_bytes(
        self,
        data: bytes,
        remote_dir: str,
        name: str,
        *,
        overwrite: bool = False,
        via: str = "http",
        verify: bool = True,
    ) -> RemoteEntry:
        """Upload in-memory data as ``remote_dir/name``; same rules as ``upload_file``."""
        data = bytes(data)
        return self._upload(io.BytesIO(data), len(data), remote_dir, name, overwrite, via, verify, None)

    def _upload(self, fileobj: BinaryIO, size: int, remote_dir: str, name: str, overwrite: bool,
                via: str, verify: bool, progress: Optional[ProgressCallback]) -> RemoteEntry:
        if via not in ("http", "ws"):
            raise UsageError("Unknown upload method {0!r}; use 'http' or 'ws'.".format(via))
        folder = normalize_remote_path(remote_dir)
        target = join_remote(folder, name)
        # A hidden folder never shows up in its parent's listing, so its
        # existence cannot be checked here; the device decides in that case.
        existing = _find(self.list_dir(folder, check_exists=not is_protected_path(folder)), name)
        if existing is not None:
            if existing.is_dir:
                raise AlreadyExistsError(
                    "Cannot upload {0}: a folder with that name already exists on the reader.".format(target),
                    status=None, method="POST", path=target,
                )
            if not overwrite:
                raise AlreadyExistsError(
                    "Cannot upload {0}: a file with that name already exists on the reader "
                    "(nothing was sent or replaced).".format(target),
                    status=None, method="POST", path=target,
                )
            via = "http"            # the WebSocket protocol never overwrites
        if via == "ws":
            ws_upload(self.host, self.ws_port, fileobj, size, name, folder,
                      timeout=self.transfer_timeout, progress=progress)
        else:
            self._http_upload(fileobj, size, folder, name, overwrite, progress)
        result = RemoteEntry(name=name, path=target, size=size, is_dir=False,
                             is_epub=name.lower().endswith(".epub"))
        if not verify:
            return result
        entry = self.stat(target)
        if entry is None:
            if is_protected_name(name):
                return result       # hidden names are not listed, so cannot be checked
            raise TransferError(
                "Upload of {0} could not be confirmed: the file is not on the reader afterwards.".format(target)
            )
        if entry.is_dir or entry.size != size:
            raise TransferError(
                "Upload of {0} is incomplete: the reader has {1} bytes, expected {2}.".format(
                    target, entry.size, size)
            )
        return entry

    def _http_upload(self, fileobj: BinaryIO, size: int, folder: str, name: str, overwrite: bool,
                     progress: Optional[ProgressCallback]) -> None:
        """Multipart ``POST /upload`` with an exact Content-Length (API section 6.1)."""
        target = _child_path(folder, name)
        boundary = "----xpoint" + secrets.token_hex(16)
        preamble = (
            "--{0}\r\n"
            'Content-Disposition: form-data; name="file"; filename="{1}"\r\n'
            "Content-Type: application/octet-stream\r\n"
            "\r\n"
        ).format(boundary, name).encode("utf-8")
        epilogue = "\r\n--{0}--\r\n".format(boundary).encode("ascii")
        query = {"path": folder}
        if overwrite:
            query["overwrite"] = "1"
        url = _build_url("/upload", query)
        conn = self._connect(self.transfer_timeout)
        try:
            response = None
            try:
                self._start(conn, "POST", url, {
                    "Content-Type": "multipart/form-data; boundary=" + boundary,
                    "Content-Length": str(len(preamble) + size + len(epilogue)),
                })
                conn.endheaders()
                conn.send(preamble)
                sent = 0
                if progress is not None:
                    progress(0, size)
                while sent < size:
                    try:
                        chunk = fileobj.read(min(_UPLOAD_CHUNK, size - sent))
                    except OSError as exc:
                        raise LocalPathError(
                            "Cannot read the local file for {0}: {1}".format(name, exc.strerror or exc)
                        ) from exc
                    if not chunk:
                        raise TransferError(
                            "The local file for {0} ended after {1} of {2} bytes; the upload was abandoned.".format(
                                name, sent, size)
                        )
                    conn.send(chunk)
                    sent += len(chunk)
                    if progress is not None:
                        progress(sent, size)
                conn.send(epilogue)
                response = conn.getresponse()
                data = response.read(_MAX_ERROR_BODY)
            except (OSError, http.client.HTTPException) as exc:
                # The device may have answered before dropping the connection.
                data = b""
                if response is None:
                    try:
                        response = conn.getresponse()
                        data = response.read(_MAX_ERROR_BODY)
                    except (OSError, http.client.HTTPException):
                        response = None
                if response is None or response.status < 400:
                    raise TransferError(
                        "Upload of {0} failed: {1}.".format(target, _CONNECTION_LOST)
                    ) from exc
            status = response.status
        finally:
            conn.close()
        if status >= 400:
            raise _error_for_response(status, _text(data), method="POST", path="/upload",
                                      action="upload {0}".format(target))
        if not 200 <= status < 300:
            raise DeviceError(
                "Cannot upload {0}: the reader answered with unexpected status {1}.".format(target, status),
                status=status, method="POST", path="/upload", device_message=_text(data) or None,
            )

    # --- changes ---------------------------------------------------------------

    def mkdir(self, path: str, *, parents: bool = False, exist_ok: bool = False) -> bool:
        """Create a folder (``POST /mkdir``, one level per request).

        Returns True if anything was created. An existing folder returns False
        with ``exist_ok``, else raises AlreadyExistsError. An existing *file*
        at any level always raises AlreadyExistsError. A missing parent without
        ``parents=True`` raises NotFoundError.
        """
        norm = normalize_remote_path(path)
        if norm == "/":
            if exist_ok:
                return False
            raise AlreadyExistsError("The top folder '/' always exists.", status=None, method="POST", path="/")
        parts = norm.split("/")[1:]
        current = "/"
        created = False
        missing = False     # once one level is missing, everything below is too
        for index, part in enumerate(parts):
            nxt = _child_path(current, part)
            last = index == len(parts) - 1
            entry = None if missing else self.stat(nxt)
            if entry is not None:
                if not entry.is_dir:
                    raise AlreadyExistsError(
                        "Cannot create the folder {0}: {1} is a file on the reader.".format(norm, entry.path),
                        status=None, method="POST", path=nxt,
                    )
                if last:
                    if exist_ok:
                        return created
                    raise AlreadyExistsError(
                        "The folder {0} already exists on the reader.".format(norm),
                        status=None, method="POST", path=nxt,
                    )
            else:
                if not last and not parents:
                    raise NotFoundError(
                        "Cannot create {0}: the folder {1} does not exist on the reader.".format(norm, nxt),
                        status=None, method="POST", path=nxt,
                    )
                self._post_form("/mkdir", {"name": part, "path": current},
                                "create the folder {0}".format(nxt))
                created = True
                missing = True
            current = nxt
        return created

    def delete(self, path: str) -> None:
        """Delete one file or one EMPTY folder (``POST /delete``).

        Refuses ``/`` client-side (UsageError). Not recursive, by design.
        """
        norm = normalize_remote_path(path)
        if norm == "/":
            raise UsageError("Refusing to delete '/': the top folder of the reader cannot be deleted.")
        self._post_form("/delete", {"path": norm}, "delete {0}".format(norm))

    def rename(self, path: str, new_name: str) -> str:
        """Rename a file in place (``POST /rename``, files only); returns the new path.

        Never overwrites: an existing target raises AlreadyExistsError.
        """
        norm = normalize_remote_path(path)
        if norm == "/":
            raise UsageError("The top folder '/' cannot be renamed.")
        parent, _ = split_remote(norm)
        new_path = join_remote(parent, new_name)
        self._post_form("/rename", {"path": norm, "name": new_name},
                        "rename {0} to {1}".format(norm, new_name))
        return new_path

    def move(self, path: str, dest_dir: str) -> str:
        """Move a file into an existing folder (``POST /move``, files only);
        returns the new path. Never overwrites."""
        norm = normalize_remote_path(path)
        if norm == "/":
            raise UsageError("The top folder '/' cannot be moved.")
        dest = normalize_remote_path(dest_dir)
        new_path = _child_path(dest, split_remote(norm)[1])
        self._post_form("/move", {"path": norm, "dest": dest}, "move {0} to {1}".format(norm, dest))
        return new_path

    def dav_move(self, src: str, dst: str) -> None:
        """WebDAV ``MOVE`` with ``Overwrite: F`` always (API section 9).

        Works for folders and for move+rename in one step. ``dst`` is the full
        new path. An existing destination raises AlreadyExistsError (412).
        """
        source = normalize_remote_path(src)
        target = normalize_remote_path(dst)
        if source == "/" or target == "/":
            raise UsageError("The top folder '/' cannot be moved or replaced.")
        if target == source:
            return
        if target.casefold().startswith(source.casefold() + "/"):
            raise UsageError("Cannot move {0} into itself ({1}).".format(source, target))
        url = urllib.parse.quote(source, safe="/")
        status, _, data = self.request("MOVE", url, headers={
            "Destination": urllib.parse.quote(target, safe="/"),
            "Overwrite": "F",
        })
        if status >= 400:
            raise _error_for_response(status, _text(data), method="MOVE", path=source,
                                      action="move {0} to {1}".format(source, target))

    # --- settings --------------------------------------------------------------

    def get_settings(self, keys: Optional[Sequence[str]] = None) -> List[Setting]:
        """``GET /api/settings`` (optionally only ``keys``; unknown keys are
        silently left out by the device)."""
        query = None
        if keys is not None:
            if isinstance(keys, str):
                keys = [keys]
            wanted = [str(key) for key in keys]
            for key in wanted:
                if not key or "," in key:
                    raise UsageError("{0!r} is not a valid setting key.".format(key))
            if not wanted:
                return []
            query = {"keys": ",".join(wanted)}
        status, _, data = self._get("/api/settings", query=query, timeout=LIST_TIMEOUT)
        if status >= 400:
            raise _error_for_response(status, _text(data), method="GET", path="/api/settings",
                                      action="read the settings")
        try:
            parsed = json.loads(data.decode("utf-8", errors="replace"))
        except ValueError:
            parsed = None
        if not isinstance(parsed, list):
            raise DeviceError(
                "The reader's settings list could not be understood.",
                status=status, method="GET", path="/api/settings", device_message=_text(data)[:200] or None,
            )
        return [
            Setting._from_json(item) for item in parsed
            if isinstance(item, dict) and isinstance(item.get("key"), str)
        ]

    def set_settings(self, values: Mapping[str, Union[int, str]]) -> int:
        """``POST /api/settings`` with a JSON object; returns the device's
        'Applied N' count. Does no validation or label mapping."""
        payload = dict(values)
        if not payload:
            return 0
        body = json.dumps(payload).encode("utf-8")
        status, _, data = self.request(
            "POST", "/api/settings", body=body,
            headers={"Content-Type": "application/json"}, timeout=LIST_TIMEOUT,
        )
        text = _text(data)
        if status >= 400:
            raise _error_for_response(status, text, method="POST", path="/api/settings",
                                      action="change the settings")
        match = re.search(r"Applied\s+(\d+)", text)
        if not match:
            raise DeviceError(
                "The reader's answer to the settings change could not be understood: {0}".format(
                    text or "(empty)"),
                status=status, method="POST", path="/api/settings", device_message=text or None,
            )
        return int(match.group(1))
