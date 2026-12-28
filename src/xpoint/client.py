"""HTTP client for the web server built into CrossPoint Reader firmware.

The wire protocol is described in ``docs/device-api.md``. The device serves
one request at a time, so this client opens a new connection per request,
never works in parallel, and puts a timeout on every socket operation.

Nothing the device sends is trusted: every reply is read up to a fixed size,
small requests have an overall deadline as well as per-operation timeouts,
transfers must keep making progress, and a download never writes more bytes
than the device announced.

Nothing here deletes or overwrites anything on the device unless the caller
asks for exactly that (``delete()``, or ``overwrite=True`` on an upload).
"""

from __future__ import annotations

import http.client
import json
import logging
import math
import os
import re
import secrets
import socket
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
    OutcomeUnknownError,
    ProtectedPathError,
    TransferError,
    UsageError,
    _unreachable,
)

__all__ = [
    "DEFAULT_HTTP_PORT",
    "DEFAULT_TIMEOUT",
    "LIST_TIMEOUT",
    "TRANSFER_TIMEOUT",
    "CHANGE_TIMEOUT",
    "SYSTEM_NAMES",
    "FAT_FORBIDDEN_CHARS",
    "MIN_TESTED_VERSION",
    "ProgressCallback",
    "DeviceStatus",
    "RemoteEntry",
    "Setting",
    "FontFile",
    "FontFamily",
    "FontList",
    "DeviceClient",
    "FONT_FILE_TYPES",
    "SLEEP_DIR",
    "SLEEP_DIRS",
    "SLEEP_ROOT_FILE",
    "font_family_problem",
    "font_file_problem",
    "bmp_problem",
    "normalize_remote_path",
    "split_remote",
    "join_remote",
    "validate_name",
    "is_protected_name",
    "is_protected_path",
]

DEFAULT_HTTP_PORT = 80
DEFAULT_TIMEOUT = 10.0          # seconds, small requests
LIST_TIMEOUT = 30.0             # directory listings, settings
TRANSFER_TIMEOUT = 60.0         # per socket operation during upload/download
CHANGE_TIMEOUT = 60.0           # least time allowed for a request that changes something
SYSTEM_NAMES = ("System Volume Information", "XTCache")
FAT_FORBIDDEN_CHARS = '\\/:*?"<>|'
MIN_TESTED_VERSION = (2, 0, 0)
FONT_FILE_TYPES = (".cpfont", ".ttf", ".otf")
SLEEP_DIR = "/sleep"                      # the sleep-image folder xpoint manages
SLEEP_DIRS = ("/.sleep", "/sleep")        # both folders the reader picks images from
SLEEP_ROOT_FILE = "/sleep.bmp"            # a single image here overrides both folders
MAX_STATUS_BYTES = 1024 * 1024            # largest /api/status reply accepted
MAX_REPLY_BYTES = 8 * 1024 * 1024         # largest listing/settings reply accepted
MAX_TEXT_BYTES = 64 * 1024                # largest plain-text or error reply read
MAX_DOWNLOAD_BYTES = 4 * 1024 ** 3        # default download cap (the FAT32 file limit)
WALK_MAX_DEPTH = 32                       # deepest folder nesting walk() follows
WALK_MAX_ENTRIES = 100000                 # most entries one walk() will report

ProgressCallback = Callable[[int, int], None]     # (bytes_done, bytes_total)

_USER_AGENT = "xpoint/" + __version__
_RETRY_PAUSES = (0.5, 1.5)
_UPLOAD_CHUNK = 16 * 1024
_DOWNLOAD_CHUNK = 64 * 1024
_DEADLINE_FACTOR = 3            # a small request may take this many timeouts in total
_MIN_PROGRESS = 16 * 1024       # bytes a transfer must move per transfer_timeout
_MAX_PATH_BYTES = 1024          # longest path walk() accepts from a listing
_MAX_SAID = 300                 # device text quoted in an error message
_READ_ONLY_METHODS = ("GET", "HEAD", "OPTIONS", "PROPFIND")
_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)")
_SYSTEM_NAMES_FOLDED = tuple(name.casefold() for name in SYSTEM_NAMES)

_log = logging.getLogger("xpoint")


# ---------------------------------------------------------------------------
# data classes
# ---------------------------------------------------------------------------

def _clean(text: str) -> str:
    """Make device-supplied text encodable (JSON can smuggle in lone surrogates)."""
    return text.encode("utf-8", errors="replace").decode("utf-8")


def _opt_str(value: Any) -> Optional[str]:
    return _clean(value) if isinstance(value, str) else None


def _opt_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value == int(value):
        return int(value)
    return None


def _parse_json(data: bytes) -> Any:
    """Decode a JSON reply; None when it is not JSON a sane device would send."""
    try:
        return json.loads(data.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError, OverflowError, MemoryError):
        return None


def _content_length(value: Optional[str]) -> Optional[int]:
    """Parse a Content-Length header strictly; None when absent or odd."""
    if value is None:
        return None
    value = value.strip()
    if not value or len(value) > 18 or not (value.isascii() and value.isdigit()):
        return None
    return int(value)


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
            version=_clean(data["version"]),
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
        elif isinstance(value, float):
            value = _opt_int(value)
        elif isinstance(value, str):
            value = _clean(value)
        elif not isinstance(value, int):
            value = None
        options = data.get("options")
        if isinstance(options, list):
            options = [_clean(str(item)) for item in options]
        else:
            options = None
        has_password = data.get("hasPassword")
        if isinstance(has_password, bool):
            value = None            # a secret is never kept, even if the device sends it
        else:
            has_password = None
        key = _clean(data["key"])
        return cls(
            key=key,
            name=_opt_str(data.get("name")) or key,
            category=_opt_str(data.get("category")),
            type=_opt_str(data.get("type")) or "string",
            value=value,
            options=options,
            min=_opt_int(data.get("min")),
            max=_opt_int(data.get("max")),
            step=_opt_int(data.get("step")),
            has_password=has_password,
        )


# ---------------------------------------------------------------------------
# remote path helpers (pure, no I/O)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class FontFile:
    """One file of an installed font family."""

    name: str
    size: int

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "size": self.size}


@dataclass(frozen=True)
class FontFamily:
    """One font family installed on the SD card."""

    name: str
    sizes: Tuple[int, ...]          # point sizes; (0,) means "any size" (vector fonts)
    files: Tuple[FontFile, ...]

    @property
    def total_size(self) -> int:
        return sum(f.size for f in self.files)

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "sizes": list(self.sizes), "size": self.total_size,
                "files": [f.to_dict() for f in self.files]}


@dataclass(frozen=True)
class FontList:
    """The reply to ``GET /api/fonts``."""

    families: Tuple[FontFamily, ...]
    max_families: Optional[int]
    vector_fonts: bool              # True when the reader also takes .ttf/.otf

    def find(self, name: str) -> Optional[FontFamily]:
        """Match a family name exactly, then case-insensitively (FAT)."""
        for family in self.families:
            if family.name == name:
                return family
        folded = name.casefold()
        for family in self.families:
            if family.name.casefold() == folded:
                return family
        return None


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
        units = len(name.encode("utf-16-le")) // 2
    except UnicodeEncodeError:
        raise InvalidPathError("The name {0!r} is not valid text.".format(name)) from None
    if units > 255:     # the card stores long names as up to 255 UTF-16 code units
        raise InvalidPathError(
            "The name {0!r}… is too long ({1} characters; the limit is 255).".format(name[:40], units)
        )


def normalize_remote_path(path: str) -> str:
    """'' or '/' -> '/'. Adds leading '/', collapses '//', strips trailing '/'.

    Raises InvalidPathError if any component is '.' or '..', contains a
    FAT-forbidden character or a control character (< 0x20), starts with a
    space, ends with '.' or space, or exceeds 255 UTF-16 code units (the
    long-name limit of the card; most characters count as one). ``..`` is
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


_FONT_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_CPFONT_MAGIC = b"CPFONT\0\0"
_VECTOR_MAGICS = (b"\x00\x01\x00\x00", b"OTTO", b"true")
_BMP_DEPTHS = (1, 2, 4, 8, 24, 32)


def font_family_problem(family: str) -> Optional[str]:
    """Why the reader would refuse this font family name, or None if it is fine.

    The firmware accepts only letters, digits, ``-`` and ``_``.
    """
    if not family:
        return "a font family name cannot be empty"
    if not _FONT_NAME_RE.match(family):
        return ("the font family name {0!r} may only contain letters, digits, '-' and '_'"
                .format(family))
    if len(family) > 64:
        return "the font family name {0!r} is longer than 64 characters".format(family)
    return None


def font_file_problem(name: str, head: bytes, *, vector_fonts: bool) -> Optional[str]:
    """Why the reader would refuse this font file, or None if it is fine.

    ``name`` is the name it will have on the reader and ``head`` the first
    bytes of the file. Mirrors the firmware: the name is letters, digits,
    ``-`` and ``_`` plus ``.cpfont`` (or ``.ttf``/``.otf`` on a reader that
    reports ``vectorFonts``), and the file must start with the right marker.
    """
    stem, dot, ext = name.rpartition(".")
    ext = (dot + ext).lower()
    if ext not in FONT_FILE_TYPES or not stem:
        return "it is not a .cpfont, .ttf or .otf file"
    if not _FONT_NAME_RE.match(stem):
        return "its name may only contain letters, digits, '-' and '_' before the extension"
    if ext == ".cpfont":
        if head[:8] != _CPFONT_MAGIC:
            return "it does not start with the CPFONT marker, so it is not a CrossPoint font file"
        return None
    if not vector_fonts:
        return ("this reader only takes .cpfont files (it has no extra memory for .ttf and "
                ".otf fonts)")
    if head[:4] not in _VECTOR_MAGICS:
        return "it does not start like a TrueType or OpenType font"
    return None


def bmp_problem(head: bytes) -> Optional[str]:
    """Why the reader could not show this file as a sleep image, or None.

    ``head`` is the first 30 bytes or more. Mirrors the firmware's reader:
    a ``BM`` file, uncompressed, with 1, 2, 4, 8, 24 or 32 bits per pixel
    (32-bit files may also use bit masks).
    """
    if len(head) < 30 or head[:2] != b"BM":
        return "it is not a BMP image (other formats must be converted to .bmp first)"
    width = int.from_bytes(head[18:22], "little", signed=True)
    height = int.from_bytes(head[22:26], "little", signed=True)
    depth = int.from_bytes(head[28:30], "little")
    compression = int.from_bytes(head[30:34], "little") if len(head) >= 34 else 0
    if width <= 0 or height == 0:
        return "its BMP header gives no usable width and height"
    if depth not in _BMP_DEPTHS:
        return "it has {0} bits per pixel; the reader reads 1, 2, 4, 8, 24 or 32".format(depth)
    if not (compression == 0 or (depth == 32 and compression == 3)):
        return "it is a compressed BMP; the reader only reads uncompressed ones"
    return None


def bmp_size(head: bytes) -> Optional[Tuple[int, int]]:
    """(width, height) in pixels from a BMP header, or None if it is not one."""
    if len(head) < 26 or head[:2] != b"BM":
        return None
    return (int.from_bytes(head[18:22], "little", signed=True),
            abs(int.from_bytes(head[22:26], "little", signed=True)))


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
    said = " (the reader said: {0})".format(text[:_MAX_SAID]) if text else ""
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
    return kind(message, status=status, method=method, path=path,
                device_message=text[:_MAX_SAID] or None)


# ---------------------------------------------------------------------------
# bounded network plumbing
# ---------------------------------------------------------------------------

class _DeadlineSocket(socket.socket):
    """A socket whose operations respect an overall deadline as well as the
    per-operation timeout, so a peer that drips one byte at a time cannot
    keep a request alive for ever."""

    op_timeout: float = DEFAULT_TIMEOUT
    deadline: Optional[float] = None        # time.monotonic() value, or None

    def _arm(self) -> None:
        limit = self.op_timeout
        if self.deadline is not None:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise socket.timeout("overall deadline exceeded")
            limit = min(limit, remaining)
        self.settimeout(limit)

    def recv(self, *args: Any, **kwargs: Any) -> bytes:
        self._arm()
        return super().recv(*args, **kwargs)

    def recv_into(self, *args: Any, **kwargs: Any) -> int:
        self._arm()
        return super().recv_into(*args, **kwargs)

    def send(self, *args: Any, **kwargs: Any) -> int:
        self._arm()
        return super().send(*args, **kwargs)

    def sendall(self, *args: Any, **kwargs: Any) -> None:
        self._arm()
        return super().sendall(*args, **kwargs)


class _Connection(http.client.HTTPConnection):
    """HTTPConnection that talks through a :class:`_DeadlineSocket`."""

    xp_deadline: Optional[float] = None
    xp_sock: Optional[_DeadlineSocket] = None

    def connect(self) -> None:
        super().connect()
        raw = self.sock
        wrapped = _DeadlineSocket(raw.family, raw.type, raw.proto, fileno=raw.detach())
        wrapped.op_timeout = self.timeout
        wrapped.deadline = self.xp_deadline
        self.sock = wrapped
        self.xp_sock = wrapped      # http.client drops self.sock once the reply starts


class _ReplyTooLarge(Exception):
    """The peer sent more than the cap for this kind of reply."""


def _read_limited(response: http.client.HTTPResponse, limit: int) -> bytes:
    """Read a reply body of at most ``limit`` bytes, one socket read at a time."""
    chunks: List[bytes] = []
    total = 0
    while True:
        chunk = response.read1(min(_DOWNLOAD_CHUNK, limit + 1 - total))
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if total > limit:
            raise _ReplyTooLarge()
        chunks.append(chunk)


# ---------------------------------------------------------------------------
# the client
# ---------------------------------------------------------------------------

class DeviceClient:
    """Client for one CrossPoint reader.

    Args:
        host: IP address or host name (for example ``crosspoint.local``).
        port: HTTP port (80 on a real device).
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
        return "DeviceClient({0!r}, port={1})".format(self.host, self.port)

    # --- low level -----------------------------------------------------------

    def _connect(self, timeout: float, deadline: Optional[float]) -> _Connection:
        """Open a TCP connection or raise DeviceUnreachableError.

        ``deadline`` (a ``time.monotonic()`` value or None) bounds everything
        sent and received on the connection; ``conn.xp_sock.deadline`` can be
        moved while a transfer makes progress.
        """
        conn = _Connection(self.host, self.port, timeout=timeout)
        conn.xp_deadline = deadline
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
        max_bytes: int = MAX_REPLY_BYTES,
    ) -> Tuple[int, Dict[str, str], bytes]:
        """One HTTP exchange, never retried.

        ``path`` is an already-encoded URL path; ``query`` values are encoded
        here. Header names in the returned dict are lower-case. The whole
        exchange must finish within three times ``timeout``, and the reply
        body may be at most ``max_bytes`` long.

        A request that changes something (any method other than GET, HEAD,
        OPTIONS, PROPFIND) is given at least CHANGE_TIMEOUT seconds, because
        the reader does slow SD-card work before it answers. If its answer
        is lost after the request was sent, OutcomeUnknownError is raised:
        the change may have been made, so it must not be blindly repeated.

        Never raises for an HTTP status. Raises DeviceUnreachableError when
        the connection cannot be opened (and for read-only requests that time
        out), TransferError when the reply was cut short or unreadable, and
        DeviceError when it is larger than ``max_bytes``.
        """
        url = _build_url(path, query)
        changing = method.upper() not in _READ_ONLY_METHODS
        timeout = self.timeout if timeout is None else timeout
        if changing:
            timeout = max(timeout, CHANGE_TIMEOUT)
        conn = self._connect(timeout, time.monotonic() + _DEADLINE_FACTOR * timeout)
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
                data = _read_limited(response, max_bytes)
                reply_headers = {name.lower(): value for name, value in response.getheaders()}
                return response.status, reply_headers, data
            except _ReplyTooLarge:
                raise DeviceError(
                    "The reply from {0} to {1} {2} is implausibly large (over {3} bytes); "
                    "it was not read.".format(self.host, method, path, max_bytes),
                    status=None, method=method, path=path,
                    hint="Check that the address belongs to a CrossPoint reader.",
                ) from None
            except http.client.InvalidURL as exc:
                raise UsageError("Invalid request path {0!r}.".format(url)) from exc
            except (OSError, http.client.HTTPException, ValueError) as exc:
                # OSError covers timeouts, resets and RemoteDisconnected;
                # ValueError covers absurd header values.
                if changing:
                    raise OutcomeUnknownError(
                        "The reader at {0} did not answer {1} {2} in time or the connection was "
                        "lost. The change may still have been made.".format(self.host, method, path)
                    ) from exc
                if isinstance(exc, OSError):
                    raise _unreachable(self.host) from exc
                if isinstance(exc, http.client.IncompleteRead):
                    raise TransferError(
                        "The reader's reply to {0} {1} was cut short.".format(method, path)
                    ) from exc
                raise TransferError(
                    "The reply from {0} to {1} {2} could not be understood.".format(self.host, method, path)
                ) from exc
        finally:
            conn.close()

    def _get(self, path: str, *, query: Optional[Mapping[str, str]] = None,
             timeout: Optional[float] = None,
             max_bytes: int = MAX_REPLY_BYTES) -> Tuple[int, Dict[str, str], bytes]:
        """Read-only GET with up to ``retries`` extra attempts on connection failure."""
        attempt = 0
        while True:
            try:
                return self.request("GET", path, query=query, timeout=timeout, max_bytes=max_bytes)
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
            max_bytes=MAX_TEXT_BYTES,
        )
        text = _text(data)
        if status >= 400:
            raise _error_for_response(status, text, method="POST", path=path, action=action)
        return text

    # --- information -----------------------------------------------------------

    def status(self) -> DeviceStatus:
        """``GET /api/status``. Raises NotCrossPointError when something else answers."""
        try:
            status, _, data = self._get("/api/status", max_bytes=MAX_STATUS_BYTES)
        except (TransferError, DeviceError) as exc:     # cut short, unreadable or oversized
            raise self._not_crosspoint() from exc
        if status != 200:
            raise self._not_crosspoint()
        parsed = _parse_json(data)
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
        parsed = _parse_json(data)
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
            if not isinstance(name, str) or not name or "/" in name or name != _clean(name):
                continue        # not a name that could be sent back to the device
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

    def walk(self, top: str = "/") -> Iterator[Tuple[str, List[RemoteEntry], List[RemoteEntry]]]:
        """Top-down like ``os.walk``: yields ``(dir_path, subdirs, files)``.

        Removing entries from ``subdirs`` in place prunes the walk. Raises
        NotFoundError if ``top`` is missing, and DeviceError when the listing
        is implausible for an SD card: nested deeper than WALK_MAX_DEPTH
        folders below ``top``, more than WALK_MAX_ENTRIES entries in total, or
        a path longer than 1024 bytes. A listing that keeps inventing
        sub-folders therefore ends in an error instead of running for ever.
        """
        norm = normalize_remote_path(top)
        pending = [(norm, 0)]
        seen = 0
        while pending:
            current, depth = pending.pop()
            entries = self.list_dir(current, check_exists=depth == 0)
            seen += len(entries)
            if seen > WALK_MAX_ENTRIES:
                raise self._implausible(norm, "more than {0} entries".format(WALK_MAX_ENTRIES))
            subdirs = [e for e in entries if e.is_dir]
            files = [e for e in entries if not e.is_dir]
            yield current, subdirs, files
            for sub in reversed(subdirs):
                if depth + 1 > WALK_MAX_DEPTH:
                    raise self._implausible(
                        norm, "folders nested more than {0} deep".format(WALK_MAX_DEPTH))
                if len(sub.path.encode("utf-8")) > _MAX_PATH_BYTES:
                    raise self._implausible(
                        norm, "a path longer than {0} bytes".format(_MAX_PATH_BYTES))
                pending.append((sub.path, depth + 1))

    @staticmethod
    def _implausible(top: str, what: str) -> DeviceError:
        return DeviceError(
            "The listing of {0} is implausible for an SD card ({1}); stopped.".format(top, what),
            status=None, method="GET", path="/api/files",
            hint="Check that the address belongs to a CrossPoint reader; list a smaller folder.",
        )

    # --- transfer --------------------------------------------------------------

    def download(
        self,
        remote_path: str,
        dest: Union[str, "os.PathLike[str]"],
        *,
        overwrite: bool = False,
        progress: Optional[ProgressCallback] = None,
        expected_size: Optional[int] = None,
        max_size: int = MAX_DOWNLOAD_BYTES,
    ) -> int:
        """Download one file (``GET /download``) and return the bytes written.

        ``dest`` is a file path, or an existing directory (then the remote
        base name is used). Data is streamed to a new, exclusively created
        temporary file next to ``dest`` (``.xpoint-<random>.part``), the byte
        count is checked against Content-Length, and only then is the file
        renamed into place. No existing local file is touched before that.

        The device must announce the size (Content-Length). Nothing is
        written when that size is above ``max_size``, or above
        ``expected_size`` (the size from the listing, when the caller has
        one). Never more than the announced size is written, and the transfer
        is abandoned when it moves less than 16 KiB per ``transfer_timeout``.

        Raises:
            LocalPathError: ``dest`` exists and ``overwrite`` is false, or its
                folder is missing.
            TransferError: the body was cut short, too long, too slow, or
                larger than ``expected_size`` (the temporary file is removed).
            NotFoundError, ProtectedPathError, DeviceError: the device refused,
                did not announce a size, or announced more than ``max_size``.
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
        url = _build_url("/download", {"path": norm})
        conn = self._connect(self.transfer_timeout, time.monotonic() + self.transfer_timeout)
        sock = conn.xp_sock
        assert sock is not None
        part: Optional[str] = None
        try:
            try:
                self._start(conn, "GET", url)
                conn.endheaders()
                response = conn.getresponse()
            except OSError as exc:
                raise _unreachable(self.host) from exc
            except (http.client.HTTPException, ValueError) as exc:
                raise TransferError(
                    "The reply from {0} to the download request could not be understood.".format(self.host)
                ) from exc
            if response.status != 200:
                try:
                    text = _text(_read_limited(response, MAX_TEXT_BYTES))
                except (OSError, http.client.HTTPException, _ReplyTooLarge):
                    text = ""
                if response.status >= 400:
                    raise _error_for_response(response.status, text, method="GET", path="/download",
                                              action="download {0}".format(norm))
                raise DeviceError(
                    "Cannot download {0}: the reader answered with status {1} instead of the file.".format(
                        norm, response.status),
                    status=response.status, method="GET", path="/download",
                    device_message=text[:_MAX_SAID] or None,
                )
            total = _content_length(response.getheader("Content-Length"))
            if total is None:
                raise DeviceError(
                    "Cannot download {0}: the reader did not say how large the file is, "
                    "so nothing was saved.".format(norm),
                    status=response.status, method="GET", path="/download",
                )
            if total > max_size:
                raise DeviceError(
                    "Cannot download {0}: the reader announced {1} bytes, more than the "
                    "limit of {2} bytes; nothing was saved.".format(norm, total, max_size),
                    status=response.status, method="GET", path="/download",
                )
            if expected_size is not None and total > expected_size:
                raise TransferError(
                    "Download of {0} refused: the reader announced {1} bytes but its listing "
                    "said {2}; nothing was saved.".format(norm, total, expected_size)
                )
            part = os.path.join(folder, ".xpoint-{0}.part".format(secrets.token_hex(8)))
            flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
                     | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
            try:
                out = os.fdopen(os.open(part, flags, 0o666), "wb")
            except OSError as exc:
                part = None         # not ours: never remove it
                raise LocalPathError(
                    "Cannot create a temporary file in {0}: {1}".format(folder, exc.strerror or exc)
                ) from exc
            done = 0
            window = 0              # bytes received since the progress deadline was last moved
            sock.deadline = time.monotonic() + self.transfer_timeout
            with out:
                if progress is not None:
                    progress(0, total)
                while True:
                    try:
                        chunk = response.read1(_DOWNLOAD_CHUNK)
                    except (OSError, http.client.HTTPException, ValueError) as exc:
                        raise TransferError(
                            "Download of {0} failed after {1} bytes: {2}.".format(
                                norm, done, _CONNECTION_LOST)
                        ) from exc
                    if not chunk:
                        break
                    done += len(chunk)
                    if done > total:
                        raise TransferError(
                            "Download of {0} stopped: the reader sent more than the {1} bytes "
                            "it announced.".format(norm, total)
                        )
                    try:
                        out.write(chunk)
                    except OSError as exc:
                        raise LocalPathError(
                            "Cannot write to {0}: {1}".format(folder, exc.strerror or exc)
                        ) from exc
                    window += len(chunk)
                    if window >= _MIN_PROGRESS:
                        window = 0
                        sock.deadline = time.monotonic() + self.transfer_timeout
                    if progress is not None:
                        progress(done, total)
            if done != total:
                raise TransferError(
                    "Download of {0} was cut short: got {1} of {2} bytes; {3}.".format(
                        norm, done, total, _CONNECTION_LOST)
                )
            os.replace(part, target)
            part = None
            return done
        finally:
            conn.close()
            if part is not None:
                try:
                    os.remove(part)
                except OSError:
                    pass

    def upload_file(
        self,
        local_path: Union[str, "os.PathLike[str]"],
        remote_dir: str,
        *,
        name: Optional[str] = None,
        overwrite: bool = False,
        verify: bool = True,
        progress: Optional[ProgressCallback] = None,
    ) -> RemoteEntry:
        """Upload one file into an existing remote folder (``POST /upload``).

        ``name`` defaults to the local base name. The target is looked up
        first: a folder there, or a file there without ``overwrite``, raises
        AlreadyExistsError before any bytes are sent. With ``verify`` the size
        on the device is compared afterwards (mismatch: TransferError). The
        upload is abandoned when it moves less than 16 KiB per
        ``transfer_timeout``.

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
        folder = normalize_remote_path(remote_dir)
        target = join_remote(folder, name)
        try:
            handle = open(local, "rb")
        except OSError as exc:
            raise LocalPathError("Cannot read {0}: {1}".format(local, exc.strerror or exc)) from exc
        with handle:
            size = os.fstat(handle.fileno()).st_size
            # A hidden folder never shows up in its parent's listing, so its
            # existence cannot be checked here; the device decides in that case.
            existing = _find(self.list_dir(folder, check_exists=not is_protected_path(folder)), name)
            if existing is not None:
                if existing.is_dir:
                    raise AlreadyExistsError(
                        "Cannot upload {0}: a folder with that name already exists on the reader.".format(
                            target),
                        status=None, method="POST", path=target,
                    )
                if not overwrite:
                    raise AlreadyExistsError(
                        "Cannot upload {0}: a file with that name already exists on the reader "
                        "(nothing was sent or replaced).".format(target),
                        status=None, method="POST", path=target,
                    )
            self._http_upload(handle, size, folder, name, overwrite, progress)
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
                     progress: Optional[ProgressCallback], *,
                     font_family: Optional[str] = None) -> bytes:
        """Multipart ``POST /upload`` with an exact Content-Length (API section 6.1).

        With ``font_family`` the same body goes to ``POST /api/fonts/upload``
        instead, with the family as a form field ahead of the file, the way
        the reader's own Fonts page sends it. Returns the reply body.
        """
        boundary = "----xpoint" + secrets.token_hex(16)
        lead = ""
        if font_family is not None:
            lead = ('--{0}\r\nContent-Disposition: form-data; name="family"\r\n\r\n{1}\r\n'
                    .format(boundary, font_family))
        preamble = (
            lead +
            "--{0}\r\n"
            'Content-Disposition: form-data; name="file"; filename="{1}"\r\n'
            "Content-Type: application/octet-stream\r\n"
            "\r\n"
        ).format(boundary, name).encode("utf-8")
        epilogue = "\r\n--{0}--\r\n".format(boundary).encode("ascii")
        if font_family is not None:
            target = "font file {0} (family {1})".format(name, font_family)
            route = "/api/fonts/upload"
            url = _build_url(route)
        else:
            target = _child_path(folder, name)
            route = "/upload"
            query = {"path": folder}
            if overwrite:
                query["overwrite"] = "1"
            url = _build_url(route, query)
        conn = self._connect(self.transfer_timeout, time.monotonic() + self.transfer_timeout)
        sock = conn.xp_sock
        assert sock is not None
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
                    # Each 16 KiB chunk must go out within one transfer_timeout.
                    sock.deadline = time.monotonic() + self.transfer_timeout
                    conn.send(chunk)
                    sent += len(chunk)
                    if progress is not None:
                        progress(sent, size)
                # The device answers only after it has stored the whole file.
                sock.deadline = time.monotonic() + 2 * self.transfer_timeout
                conn.send(epilogue)
                response = conn.getresponse()
                data = _read_limited(response, MAX_TEXT_BYTES)
            except (OSError, http.client.HTTPException, ValueError, _ReplyTooLarge) as exc:
                # The device may have answered before dropping the connection.
                data = b""
                if response is None:
                    try:
                        response = conn.getresponse()
                        data = _read_limited(response, MAX_TEXT_BYTES)
                    except (OSError, http.client.HTTPException, ValueError, _ReplyTooLarge):
                        response = None
                if response is None or response.status < 400:
                    raise TransferError(
                        "Upload of {0} failed: {1}.".format(target, _CONNECTION_LOST)
                    ) from exc
            status = response.status
        finally:
            conn.close()
        if status >= 400:
            raise _error_for_response(status, _text(data), method="POST", path=route,
                                      action="upload {0}".format(target))
        if not 200 <= status < 300:
            raise DeviceError(
                "Cannot upload {0}: the reader answered with unexpected status {1}.".format(target, status),
                status=status, method="POST", path=route,
                device_message=_text(data)[:_MAX_SAID] or None,
            )
        return data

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
        status, _, data = self.request("MOVE", url, max_bytes=MAX_TEXT_BYTES, headers={
            "Destination": urllib.parse.quote(target, safe="/"),
            "Overwrite": "F",
        })
        if status >= 400:
            raise _error_for_response(status, _text(data), method="MOVE", path=source,
                                      action="move {0} to {1}".format(source, target))

    # --- settings --------------------------------------------------------------

    # --- fonts -----------------------------------------------------------------

    def list_fonts(self) -> FontList:
        """``GET /api/fonts``: the font families installed on the SD card."""
        status, _, data = self._get("/api/fonts", timeout=LIST_TIMEOUT)
        if status >= 400:
            raise _error_for_response(status, _text(data), method="GET", path="/api/fonts",
                                      action="list the fonts")
        parsed = _parse_json(data)
        rows = parsed.get("families") if isinstance(parsed, dict) else None
        if not isinstance(rows, list):
            raise DeviceError(
                "The reader's font list could not be understood.",
                status=status, method="GET", path="/api/fonts",
                device_message=_text(data)[:200] or None,
            )
        families = []
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("name"), str):
                continue
            sizes = tuple(n for n in (_opt_int(v) for v in row.get("sizes") or []
                                      if not isinstance(v, bool)) if n is not None)
            files = tuple(
                FontFile(name=item["name"], size=max(0, _opt_int(item.get("size")) or 0))
                for item in row.get("files") or []
                if isinstance(item, dict) and isinstance(item.get("name"), str))
            families.append(FontFamily(name=row["name"], sizes=sizes, files=files))
        return FontList(families=tuple(families),
                        max_families=_opt_int(parsed.get("maxFamilies")),
                        vector_fonts=parsed.get("vectorFonts") is True)

    def upload_font(
        self,
        local_path: Union[str, "os.PathLike[str]"],
        family: str,
        *,
        name: Optional[str] = None,
        progress: Optional[ProgressCallback] = None,
    ) -> str:
        """Upload one font file into a family (``POST /api/fonts/upload``).

        The reader creates the family when it is new and REPLACES a file of
        the same name without asking, so check ``list_fonts()`` first when
        that matters. Spaces in the name become ``_``, as on the reader.
        Returns the name the file has on the reader.

        Raises:
            UsageError: the family name is not one the reader accepts.
            LocalPathError: ``local_path`` is not a readable regular file.
            DeviceError: the reader refused the file.
        """
        problem = font_family_problem(family)
        if problem:
            raise UsageError(problem[0].upper() + problem[1:] + ".")
        local = os.fspath(local_path)
        if not os.path.exists(local):
            raise LocalPathError("{0} does not exist on this computer.".format(local))
        if not os.path.isfile(local):
            raise LocalPathError("{0} is not a regular file.".format(local))
        if name is None:
            name = os.path.basename(os.path.abspath(local))
        name = name.replace(" ", "_")
        validate_name(name)
        try:
            handle = open(local, "rb")
        except OSError as exc:
            raise LocalPathError("Cannot read {0}: {1}".format(local, exc.strerror or exc)) from exc
        with handle:
            size = os.fstat(handle.fileno()).st_size
            data = self._http_upload(handle, size, "", name, False, progress, font_family=family)
        try:
            reply = _parse_json(data)
        except XPointError:
            reply = None
        if not (isinstance(reply, dict) and reply.get("ok") is True):
            raise DeviceError(
                "The reader's answer to the upload of font file {0} could not be understood."
                .format(name), status=200, method="POST", path="/api/fonts/upload",
                device_message=_text(data)[:_MAX_SAID] or None)
        return name

    def delete_font_family(self, family: str) -> None:
        """Delete one installed font family (``POST /api/fonts/delete``).

        The reader answers "ok" for a family that is not installed, so check
        ``list_fonts()`` first to tell the two apart.
        """
        problem = font_family_problem(family)
        if problem:
            raise UsageError(problem[0].upper() + problem[1:] + ".")
        status, _, data = self.request(
            "POST", "/api/fonts/delete", body=json.dumps({"family": family}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, max_bytes=MAX_TEXT_BYTES)
        if status >= 400:
            raise _error_for_response(status, _text(data), method="POST",
                                      path="/api/fonts/delete",
                                      action="delete the font family {0}".format(family))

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
        parsed = _parse_json(data)
        if not isinstance(parsed, list):
            raise DeviceError(
                "The reader's settings list could not be understood.",
                status=status, method="GET", path="/api/settings", device_message=_text(data)[:200] or None,
            )
        found = [
            Setting._from_json(item) for item in parsed
            if isinstance(item, dict) and isinstance(item.get("key"), str)
        ]
        if keys is not None:
            # Firmware before 2.1.0 ignores ?keys= and sends every setting.
            found = [setting for setting in found if setting.key in wanted]
        return found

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
            max_bytes=MAX_TEXT_BYTES,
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
