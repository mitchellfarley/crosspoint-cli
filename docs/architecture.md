# crosspoint-cli architecture contract (v0.1.0)

`crosspoint-cli` is an unofficial command-line client for the web server built
into CrossPoint Reader firmware. The command is `xpoint`. This document is the
contract the four build roles (core, cli, tests, docs) work from in parallel.
The wire protocol it relies on is in [device-api.md](device-api.md); section
numbers like "API §6.1" refer to that file.

If something here turns out to be wrong or impossible, do not silently
deviate: note it in the team log and tell the team lead, because other roles
are coding against the same text.

## 1. Ground rules

- Python **3.9+**. Every module starts with `from __future__ import annotations`.
  No `match`, no `X | Y` in runtime-evaluated positions, no `dataclass(slots=…)`.
- **Zero third-party runtime dependencies.** Standard library only. Tests use
  `unittest` only (no pytest, no requests, no websockets).
- No physical device exists for testing. Everything must run against
  `tests/mock_device.py`.
- One request at a time to the device; a new TCP connection per request with
  `Connection: close` (API §12). No threads in the client.
- Type hints on every public function. Public names listed here are the API;
  anything else is private (`_name`).
- Licence MIT. Name on PyPI/GitHub: `crosspoint-cli`. Import package: `xpoint`.

## 2. Repository layout and file ownership

No two roles edit the same file. "architect" files are frozen; request changes
through the team lead.

| Path | Owner | Purpose |
|---|---|---|
| `docs/device-api.md`, `docs/architecture.md` | architect | this contract |
| `pyproject.toml` | core | packaging (setuptools, `src` layout, script `xpoint = "xpoint.cli:main"`, `requires-python = ">=3.9"`, no dependencies) |
| `src/xpoint/__init__.py` | core | `__version__ = "0.1.0"`; re-exports `DeviceClient`, `DeviceStatus`, `RemoteEntry`, `Setting`, and everything in `errors` |
| `src/xpoint/errors.py` | core | exception hierarchy (§3) |
| `src/xpoint/client.py` | core | `DeviceClient`, data classes, remote-path helpers (§4) |
| `src/xpoint/ws.py` | core | minimal WebSocket client used only for `--via ws` uploads (§5) |
| `src/xpoint/discovery.py` | core | UDP/mDNS/hotspot discovery (§6) |
| `src/xpoint/firmware.py` | core | GitHub release lookup, download, image verification (§7) |
| `src/xpoint/cli.py` | cli | argparse front end, output, exit codes (§10) |
| `src/xpoint/__main__.py` | cli | `from xpoint.cli import main; raise SystemExit(main())` |
| `src/xpoint/config.py` | cli | config file and device address resolution (§8) |
| `src/xpoint/sync.py` | cli | sync planning and execution (§9) |
| `src/xpoint/convert.py` | cli | text/Markdown/HTML → EPUB (§11) |
| `tests/__init__.py`, `tests/mock_device.py`, `tests/test_*.py` | tests | fake device and all tests (§12) |
| `README.md`, `LICENSE`, `CHANGELOG.md`, `CONTRIBUTING.md`, `.gitignore`, `docs/*.md` other than the two architect files | docs | user documentation |

Import direction (no cycles): `errors` ← `ws` ← `client` ← `discovery`,
`firmware` ← `config`, `sync`, `convert` ← `cli`. `convert` and `firmware`
import nothing device-related except `errors`.

## 3. `errors.py`

```python
class XPointError(Exception):
    """Base class. str(e) is a complete, plain-language message for the user."""
    exit_code: int = 1

class UsageError(XPointError):               exit_code = 2   # bad arguments, refused for safety
class InvalidPathError(UsageError): ...                      # remote path/name the device could never accept
class LocalPathError(UsageError): ...                        # local file missing / already exists / not a file

class DeviceNotFoundError(XPointError):      exit_code = 3   # no address given and discovery found nothing (or several)
class DeviceUnreachableError(XPointError):   exit_code = 3   # refused, timed out, no route
class NotCrossPointError(XPointError):       exit_code = 3   # something answered, but not CrossPoint

class DeviceError(XPointError):              exit_code = 4   # the device answered with an error
    def __init__(self, message: str, *, status: int | None = None,
                 method: str | None = None, path: str | None = None,
                 device_message: str | None = None) -> None: ...
    status: int | None            # HTTP status, None for WebSocket errors
    device_message: str | None    # raw text the device sent
class NotFoundError(DeviceError): ...
class AlreadyExistsError(DeviceError): ...
class ProtectedPathError(DeviceError): ...
class DirectoryNotEmptyError(DeviceError): ...

class TransferError(XPointError):            exit_code = 5   # upload/download cut short, size mismatch, WS protocol failure
class PartialFailureError(XPointError):      exit_code = 6   # raised by cli only: some items of a multi-item command failed
class FirmwareError(XPointError):            exit_code = 7   # GitHub lookup/download/verification problem
class ConversionError(XPointError):          exit_code = 8   # convert.py could not produce an EPUB
```

Required wording for `DeviceUnreachableError` (core produces it, cli prints
it unchanged):

> Could not reach the reader at {host}. It is probably asleep or not on the
> File Transfer screen. Wake it, open File Transfer, wait until it shows an
> address, then try again.

Mapping from device responses to exceptions (core, one private function):

| Condition | Exception |
|---|---|
| `ConnectionRefusedError`, `socket.timeout` on connect, `OSError` no route/host unreachable, DNS failure | `DeviceUnreachableError` |
| Timeout or reset **after** a transfer body started | `TransferError` ("connection lost; the transfer may have been cancelled on the device") |
| HTTP 403 | `ProtectedPathError` |
| HTTP 404 | `NotFoundError` |
| HTTP 409 with `Directory not empty` | `DirectoryNotEmptyError` |
| HTTP 409 (other), 412, or 400 whose body starts with `File already exists`, `A folder with this name already exists`, `Folder already exists` | `AlreadyExistsError` |
| `/delete` 500: reason `not found` / `folder not empty` / `protected file` / `cannot delete root` | `NotFoundError` / `DirectoryNotEmptyError` / `ProtectedPathError` / `ProtectedPathError` |
| any other status ≥ 400 | `DeviceError` |
| `/api/status` is not 200 JSON with a string `version` | `NotCrossPointError` |
| WS `ERROR:File already exists…` | `AlreadyExistsError`; other WS `ERROR:` → `DeviceError(status=None)` |

## 4. `client.py`

### 4.1 Constants and data classes

```python
DEFAULT_HTTP_PORT = 80
DEFAULT_WS_PORT = 81
DEFAULT_TIMEOUT = 10.0          # seconds, small requests
LIST_TIMEOUT = 30.0             # directory listings, settings
TRANSFER_TIMEOUT = 60.0         # per socket operation during upload/download
SYSTEM_NAMES = ("System Volume Information", "XTCache")
FAT_FORBIDDEN_CHARS = '\\/:*?"<>|'
MIN_TESTED_VERSION = (2, 1, 0)

ProgressCallback = Callable[[int, int], None]     # (bytes_done, bytes_total)

@dataclass(frozen=True)
class DeviceStatus:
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
    def version_tuple(self) -> Optional[Tuple[int, int, int]]: ...   # None if unparseable
    def to_dict(self) -> Dict[str, Any]: ...    # snake_case keys above, without "raw"

@dataclass(frozen=True)
class RemoteEntry:
    name: str
    path: str                      # absolute, normalised
    size: int                      # 0 for directories
    is_dir: bool
    is_epub: bool
    def to_dict(self) -> Dict[str, Any]: ...    # keys: name, path, size, is_dir, is_epub

@dataclass(frozen=True)
class Setting:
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
    def to_dict(self) -> Dict[str, Any]: ...
    def display_value(self) -> str: ...   # enum → option label, toggle → "on"/"off", secret → "(set)"/"(not set)"
```

### 4.2 Remote path helpers (module-level, pure, no I/O)

```python
def normalize_remote_path(path: str) -> str
    """'' or '/' -> '/'. Adds leading '/', collapses '//', strips trailing '/'.
    Raises InvalidPathError if any component is '.' or '..', contains a
    FAT-forbidden character or a control character (< 0x20), starts with a
    space, ends with '.' or space, or exceeds 255 UTF-8 bytes."""
def split_remote(path: str) -> Tuple[str, str]        # ('/Books', 'a.epub'); root -> ('/', '')
def join_remote(parent: str, name: str) -> str        # validates name, returns normalised path
def validate_name(name: str) -> None                  # one component; raises InvalidPathError
def is_protected_name(name: str) -> bool              # starts with '.' or in SYSTEM_NAMES
def is_protected_path(path: str) -> bool              # any component protected
```

Note `..` is rejected, not resolved: the client never guesses.

### 4.3 `DeviceClient`

```python
class DeviceClient:
    def __init__(self, host: str, *, port: int = DEFAULT_HTTP_PORT,
                 ws_port: Optional[int] = None,          # None -> 81 if port == 80 else port + 1
                 timeout: float = DEFAULT_TIMEOUT,
                 transfer_timeout: float = TRANSFER_TIMEOUT,
                 retries: int = 2) -> None
    host: str; port: int; ws_port: int
    def __enter__(self) -> "DeviceClient"; def __exit__(self, *exc) -> None; def close(self) -> None   # no-ops today

    # --- information -------------------------------------------------------
    def status(self) -> DeviceStatus                       # GET /api/status      (API §3)

    # --- listing -----------------------------------------------------------
    def list_dir(self, path: str = "/", *, check_exists: bool = True) -> List[RemoteEntry]
        """GET /api/files. Sorted: directories first, then case-insensitive name.
        The device returns [] for a missing folder, so when the result is empty,
        path != '/', and check_exists is true, stat() the path and raise
        NotFoundError if it is missing, or DeviceError('…is a file, not a folder')."""
    def stat(self, path: str) -> Optional[RemoteEntry]
        """Entry for path, or None. Implemented by listing the parent and matching
        the name exactly, then case-insensitively (FAT). '/' returns a synthetic
        directory entry. Never raises NotFoundError."""
    def exists(self, path: str) -> bool
    def walk(self, top: str = "/") -> Iterator[Tuple[str, List[RemoteEntry], List[RemoteEntry]]]
        """Top-down like os.walk: (dir_path, subdirs, files). Raises NotFoundError if top is missing."""

    # --- transfer ----------------------------------------------------------
    def download(self, remote_path: str, dest: Union[str, os.PathLike], *,
                 overwrite: bool = False,
                 progress: Optional[ProgressCallback] = None) -> int
        """GET /download (API §5). dest is a file path, or an existing directory
        (then the remote basename is used). Streams to '<dest>.part', checks the
        byte count against Content-Length, then os.replace(). Returns bytes
        written. Raises LocalPathError if dest exists and not overwrite;
        TransferError on short body (the .part file is removed)."""
    def upload_file(self, local_path: Union[str, os.PathLike], remote_dir: str, *,
                    name: Optional[str] = None, overwrite: bool = False,
                    via: str = "http", verify: bool = True,
                    progress: Optional[ProgressCallback] = None) -> RemoteEntry
        """Upload one file into an existing remote folder. name defaults to the
        local basename. via: 'http' (POST /upload, API §6.1) or 'ws' (API §6.2).
        Steps: validate name -> stat target (folder there -> AlreadyExistsError;
        file there and not overwrite -> AlreadyExistsError, raised BEFORE any
        bytes are sent) -> transfer -> if verify, stat again and compare size
        (mismatch -> TransferError). 'ws' cannot overwrite: when the target
        exists and overwrite is true the upload silently uses 'http' instead.
        Raises NotFoundError if remote_dir is missing, LocalPathError if
        local_path is not a readable regular file."""
    def upload_bytes(self, data: bytes, remote_dir: str, name: str, *,
                     overwrite: bool = False, via: str = "http",
                     verify: bool = True) -> RemoteEntry

    # --- changes -----------------------------------------------------------
    def mkdir(self, path: str, *, parents: bool = False, exist_ok: bool = False) -> bool
        """POST /mkdir (API §7.1), one level per request. Returns True if anything
        was created. Existing folder: False if exist_ok else AlreadyExistsError.
        Existing *file* at any level: AlreadyExistsError always. Missing parent
        without parents=True: NotFoundError (checked client-side with stat)."""
    def delete(self, path: str) -> None
        """POST /delete with a single 'path' (API §7.4). File or EMPTY folder.
        Refuses '/' client-side (UsageError). Not recursive, by design."""
    def rename(self, path: str, new_name: str) -> str          # POST /rename, files only; returns new path
    def move(self, path: str, dest_dir: str) -> str            # POST /move, files only; returns new path
    def dav_move(self, src: str, dst: str) -> None
        """WebDAV MOVE with 'Overwrite: F' always (API §9). Works for folders and
        for move+rename in one step. dst is the full new path. 412 -> AlreadyExistsError."""

    # --- settings ----------------------------------------------------------
    def get_settings(self, keys: Optional[Sequence[str]] = None) -> List[Setting]   # GET /api/settings[?keys=]
    def set_settings(self, values: Mapping[str, Union[int, str]]) -> int
        """POST /api/settings with a JSON object; returns the device's 'Applied N'
        count. Does no validation or label mapping (that is cli's job)."""

    # --- low level (used by tests and by firmware push) ----------------------
    def request(self, method: str, path: str, *, query: Optional[Mapping[str, str]] = None,
                body: Optional[bytes] = None, headers: Optional[Mapping[str, str]] = None,
                timeout: Optional[float] = None) -> Tuple[int, Dict[str, str], bytes]
        """One HTTP exchange. path is an already-encoded URL path. Header names in
        the returned dict are lower-case. Raises only connection-level errors
        (DeviceUnreachableError/TransferError); never raises for HTTP status."""
```

Implementation rules for core:

- Use `http.client.HTTPConnection(host, port, timeout=…)`; one connection per
  request; always send `Connection: close`, `User-Agent: xpoint/<version>`,
  and never `Expect`.
- Encode query values with `urllib.parse.quote(value, safe="")`, form bodies
  with `urllib.parse.urlencode`, WebDAV URL paths with
  `urllib.parse.quote(path, safe="/")`.
- Multipart upload: build preamble and epilogue as bytes, compute the exact
  `Content-Length`, then stream the file in 16 KiB reads via
  `putrequest/putheader/endheaders/send`. Part name `file`. Random boundary
  from `secrets.token_hex(16)`. Reject names containing `"`, CR or LF
  (already covered by `validate_name`).
- Text responses are decoded as UTF-8 with `errors="replace"` and stripped.
- **Retries**: only for `GET` (status, list, settings) – up to `retries`
  extra attempts with 0.5 s then 1.5 s pauses, only on connection errors or
  timeouts. Uploads, downloads and all `POST`/WebDAV calls are never retried
  automatically.
- Timeouts: `timeout` for small calls, `LIST_TIMEOUT` for `list_dir` and
  settings, `transfer_timeout` as the per-socket-operation timeout during
  transfers. There is no overall transfer deadline.
- `status()` does not enforce a firmware version; cli decides what to warn
  about (API §13).

## 5. `ws.py`

A deliberately tiny RFC 6455 client: enough for the upload protocol only.

```python
class WebSocketError(TransferError): ...

class WebSocketClient:
    def __init__(self, host: str, port: int, path: str = "/", *, timeout: float = 60.0) -> None
        """Connects and performs the opening handshake (Sec-WebSocket-Version 13,
        random 16-byte key, no subprotocol, no extensions). Verifies the 101
        status and Sec-WebSocket-Accept. Raises DeviceUnreachableError if the TCP
        connect fails, WebSocketError on a bad handshake."""
    def send_text(self, text: str) -> None
    def send_binary(self, data: bytes) -> None         # single masked frame, FIN set
    def recv(self, timeout: Optional[float] = None) -> Optional[Tuple[int, bytes]]
        """Next data message as (opcode, payload); opcode 1 = text, 2 = binary.
        Answers ping with pong transparently, reassembles continuation frames.
        Returns None if no complete message arrives within timeout (timeout=0 polls).
        Raises WebSocketError if the peer closed or sent a close frame."""
    def close(self) -> None                            # sends close frame, closes socket; idempotent

def ws_upload(host: str, ws_port: int, fileobj: BinaryIO, size: int, name: str, remote_dir: str, *,
              timeout: float = 60.0, chunk_size: int = 4096,
              progress: Optional[ProgressCallback] = None) -> None
```

`ws_upload` sequence (API §6.2): reject names containing `:` with
`InvalidPathError`; send `START:<name>:<size>:<remote_dir>`; wait for `READY`
(or `DONE` when `size == 0`); send `chunk_size`-byte binary frames; after each
frame poll `recv(timeout=0)` so an early `ERROR:` stops the upload; ignore
`PROGRESS:`; after the last byte wait up to `timeout` for `DONE`; always
`close()`. `ERROR:<msg>` → exception per §3. `DeviceClient.upload_file`
calls this for `via="ws"`.

## 6. `discovery.py`

```python
UDP_DISCOVERY_PORT = 8134
MDNS_NAME = "crosspoint.local"
HOTSPOT_IP = "192.168.4.1"

@dataclass(frozen=True)
class DiscoveredDevice:
    host: str                       # IP address to connect to
    hostname: Optional[str]         # name from the UDP reply, if any
    ws_port: int                    # from the UDP reply, else 81
    source: str                     # "udp" | "mdns" | "hotspot"
    status: Optional[DeviceStatus]  # filled when verify=True
    def to_dict(self) -> Dict[str, Any]: ...

def udp_discover(timeout: float = 2.5, *, port: int = UDP_DISCOVERY_PORT,
                 addresses: Optional[Sequence[str]] = None) -> List[DiscoveredDevice]
    """Send b'hello' to each address (default: '255.255.255.255' plus the /24
    broadcast address of the default-route interface, found with the
    connect-a-UDP-socket trick; failures to determine it are ignored) and collect
    replies matching ^crosspoint \(on (.*)\);(\d+)$ until timeout. The device IP
    is the reply's source address. De-duplicated by IP. Never raises for network
    errors; returns []."""
def resolve_mdns(name: str = MDNS_NAME, timeout: float = 2.0) -> Optional[str]
    """socket.getaddrinfo in a daemon thread with a timeout; IPv4 only; None on failure."""
def probe(host: str, *, port: int = 80, timeout: float = 2.0) -> Optional[DeviceStatus]
    """DeviceClient(host, port=port, timeout=timeout, retries=0).status(), or None on any XPointError."""
def discover(timeout: float = 3.0, *, verify: bool = True, udp_port: int = UDP_DISCOVERY_PORT,
             udp_addresses: Optional[Sequence[str]] = None,
             try_mdns: bool = True, try_hotspot: bool = True) -> List[DiscoveredDevice]
    """UDP first; then crosspoint.local if not already found; then 192.168.4.1 only
    if nothing was found so far. With verify=True each candidate must pass probe()
    (candidates that fail are dropped). Result is de-duplicated by IP, UDP hits first."""
```

The `port`/`addresses`/`try_*` parameters exist so tests can aim discovery at
the mock on `127.0.0.1` and keep real network traffic out of the test suite.

## 7. `firmware.py`

The device cannot be told to install firmware (API §10). This module finds,
downloads and checks an official image; `cli` uploads it to the SD card and
prints the on-device steps.

```python
GITHUB_REPO = "crosspoint-reader/crosspoint-reader"
GITHUB_API = "https://api.github.com"
DOWNLOAD_PREFIX = "https://github.com/crosspoint-reader/crosspoint-reader/releases/download/"
BOARDS = ("x3-x4", "sticky", "x4pro", "x4c", "papermono", "metalio_eink4",
          "eego_a4", "picco", "onepage", "ws397")
NO_SD_UPDATE_BOARDS = ("picco",)
SD_FIRMWARE_PATH = "/firmware.bin"
MIN_IMAGE_SIZE = 64 * 1024
BOARD_TAG_PREFIX = b"CROSSPOINT-BOARD-V1:"

@dataclass(frozen=True)
class ReleaseAsset:
    name: str; board: str; size: int; sha256: Optional[str]; url: str
    def to_dict(self) -> Dict[str, Any]: ...
@dataclass(frozen=True)
class Release:
    tag: str; name: str; published_at: str; prerelease: bool; assets: List[ReleaseAsset]
    def asset_for(self, board: str) -> ReleaseAsset       # FirmwareError if the release has none
    def to_dict(self) -> Dict[str, Any]: ...
@dataclass(frozen=True)
class ImageInfo:
    path: str; size: int; sha256: str; board_tag: Optional[str]
    appended_hash_ok: Optional[bool]     # None when the image has no appended hash
    def to_dict(self) -> Dict[str, Any]: ...

def board_for_device(device: Optional[str]) -> Optional[str]
    """'X3'/'X4' -> 'x3-x4'. Otherwise lower-case, replace spaces and '-' with '_',
    and return it only if it is in BOARDS; else None (caller must ask for --board)."""
def board_tag_for(board: str) -> str                      # 'x3-x4' -> 'x4'; otherwise the board itself
def fetch_release(tag: Optional[str] = None, *, timeout: float = 15.0,
                  api_base: str = GITHUB_API) -> Release
    """GET {api_base}/repos/{GITHUB_REPO}/releases/latest (or /releases/tags/<tag>).
    Headers: Accept: application/vnd.github+json, User-Agent: xpoint/<version>.
    No token, no personal data. Keeps only assets named crosspoint-<tag>-<board>.bin.
    sha256 comes from the asset's 'digest' field ('sha256:<hex>') when present.
    HTTP 403/429 -> FirmwareError mentioning GitHub's rate limit."""
def download_asset(asset: ReleaseAsset, dest_dir: Union[str, os.PathLike], *, timeout: float = 30.0,
                   progress: Optional[ProgressCallback] = None,
                   allowed_prefix: str = DOWNLOAD_PREFIX) -> pathlib.Path
    """Refuses URLs not starting with allowed_prefix. Streams to '<name>.part',
    checks size and sha256 (when known), renames, returns the path. Any mismatch
    removes the partial file and raises FirmwareError."""
def verify_image(path: Union[str, os.PathLike], *, board: Optional[str] = None,
                 sha256: Optional[str] = None) -> ImageInfo
    """Raises FirmwareError unless: size >= MIN_IMAGE_SIZE; first byte is 0xE9;
    sha256 matches when given; and, when board is given, the image contains
    BOARD_TAG_PREFIX + board_tag_for(board) + b';'. An image with a tag for a
    DIFFERENT board is always an error; an image with no tag is an error only
    when board is given. appended_hash_ok is informational (byte 23 == 1 means
    the last 32 bytes should equal sha256 of everything before them)."""
def parse_version(text: str) -> Optional[Tuple[int, int, int]]      # leading 'v' allowed; '2.1.0-rc+abc' -> (2,1,0)
def is_newer(candidate: str, current: str) -> Optional[bool]        # None if either cannot be parsed
```

## 8. `config.py` (address resolution)

Resolution order, first hit wins:

1. `--host` flag
2. `XPOINT_HOST` environment variable
3. config file `[device] host`
4. discovery (`discovery.discover()`): exactly one device → use it; none →
   `DeviceNotFoundError`; several → `DeviceNotFoundError` listing them and
   asking for `--host`.

A host value may be `192.168.1.50`, `crosspoint.local`, `host:port`, or a URL
like `http://host:port/` (scheme and path are stripped; `https` is rejected
with `UsageError`). Port: `--port` → port inside the host value → config
`port` → 80. WebSocket port: `--ws-port` → `XPOINT_WS_PORT` → config
`ws_port` → (81 if port is 80, else port + 1).

Config file: path from `XPOINT_CONFIG`, else `%APPDATA%\xpoint\config.ini` on
Windows, else `$XDG_CONFIG_HOME/xpoint/config.ini`, else
`~/.config/xpoint/config.ini`. Format (`configparser`), all keys optional:

```ini
[device]
host = 192.168.1.50
port = 80
ws_port = 81
timeout = 10
```

A missing file is not an error; an unreadable or malformed one is a
`UsageError` naming the file. The CLI never writes this file.

```python
@dataclass(frozen=True)
class Config:
    host: Optional[str] = None; port: Optional[int] = None
    ws_port: Optional[int] = None; timeout: Optional[float] = None
@dataclass(frozen=True)
class Target:
    host: str; port: int; ws_port: int; timeout: float
    source: str                               # "flag" | "env" | "config" | "discovery"

def config_path(env: Optional[Mapping[str, str]] = None) -> pathlib.Path
def load_config(path: Optional[pathlib.Path] = None, env: Optional[Mapping[str, str]] = None) -> Config
def parse_host(value: str) -> Tuple[str, Optional[int]]
def resolve_target(*, host: Optional[str] = None, port: Optional[int] = None,
                   ws_port: Optional[int] = None, timeout: Optional[float] = None,
                   env: Optional[Mapping[str, str]] = None, config: Optional[Config] = None,
                   discover_timeout: float = 3.0) -> Target
def make_client(target: Target) -> DeviceClient
```

## 9. `sync.py` (one-way mirror, computer → device)

The device exposes only names and sizes (no dates, no hashes; API §4), so
"changed" means **different size**. Same-size edits are not detected; `--force`
re-uploads everything. Names are compared case-insensitively (FAT).

```python
@dataclass(frozen=True)
class SyncAction:
    op: str            # "mkdir" | "upload" | "replace" | "delete_file" | "delete_dir" | "skip" | "conflict"
    remote: str        # absolute remote path
    local: Optional[str]
    size: int
    reason: str        # e.g. "new", "size differs", "not on computer", "hidden", "invalid name", "file/folder mismatch"
    def to_dict(self) -> Dict[str, Any]: ...
@dataclass
class SyncResult:
    done: List[SyncAction]; failed: List[Tuple[SyncAction, str]]; bytes_sent: int
    def to_dict(self) -> Dict[str, Any]: ...

def scan_local(root: pathlib.Path, *, excludes: Sequence[str] = ()) -> Dict[str, Tuple[pathlib.Path, bool, int]]
    """relative POSIX path -> (path, is_dir, size). Does not follow symlinks (they are skipped).
    excludes are fnmatch patterns tested against the relative path and the basename."""
def scan_remote(client: DeviceClient, root: str) -> Dict[str, RemoteEntry]      # {} if root is missing
def plan_sync(local: Mapping[str, Tuple[pathlib.Path, bool, int]], remote: Mapping[str, RemoteEntry], *,
              remote_root: str, delete: bool = False, force: bool = False) -> List[SyncAction]
def apply_plan(client: DeviceClient, plan: Sequence[SyncAction], *, via: str = "http",
               on_action: Optional[Callable[[SyncAction, Optional[str]], None]] = None,
               progress: Optional[ProgressCallback] = None) -> SyncResult
```

Planning rules:

- Order of the plan: `mkdir` (shallowest first) → `upload` → `replace` →
  `delete_file` → `delete_dir` (deepest first). `skip`/`conflict` entries are
  informational and listed last.
- Local items that are hidden (any component starts with `.`), protected, or
  have a name the device cannot store → `skip`. They are never uploaded.
- Local file vs remote folder of the same name (or the reverse) → `conflict`;
  nothing is done to either, and the run ends with exit code 6.
- Delete actions are only planned when `delete=True`, and only for items the
  remote listing shows (hidden/protected items on the device are invisible
  and therefore never deleted).
- `apply_plan` continues after a failed action and records it; it never
  deletes a folder whose contents failed to delete.

## 10. `cli.py`

```python
def build_parser() -> argparse.ArgumentParser
def main(argv: Optional[Sequence[str]] = None) -> int
```

`main` returns the exit code and never calls `sys.exit` itself (argparse's own
exit on bad usage is the one exception, code 2). It writes through
`sys.stdout`/`sys.stderr` looked up at call time so tests can redirect them.
It catches `XPointError` (prints `str(e)`, returns `e.exit_code`),
`KeyboardInterrupt` (returns 130) and `BrokenPipeError` (returns 0). Any other
exception prints "Unexpected error: …" (traceback only with `-v`) and
returns 1.

### 10.1 Global options

Accepted both before and after the subcommand (define them on a parent parser
with `default=argparse.SUPPRESS` and add it to every subparser).

| Option | Meaning |
|---|---|
| `--host HOST` | device address (see §8) |
| `--port N`, `--ws-port N` | non-default ports (mainly for tests) |
| `--timeout SECONDS` | small-request timeout (default 10) |
| `--json` | machine-readable output (see 10.3) |
| `-q, --quiet` | no progress or informational lines |
| `-v, --verbose` | extra detail on stderr (requests made, tracebacks) |
| `--version` | print `xpoint <version>` and exit 0 (top level only) |

### 10.2 Exit codes

| Code | Meaning |
|---|---|
| 0 | success (including "nothing to do") |
| 1 | unexpected internal error |
| 2 | bad usage, invalid path, local file problem, or refused for safety (confirmation not given) |
| 3 | device not found or not reachable |
| 4 | the device rejected the request (not found, already exists, protected, …) |
| 5 | a transfer failed or was cut short |
| 6 | partial failure: some items worked, some did not |
| 7 | firmware release lookup, download or verification failed |
| 8 | conversion to EPUB failed |
| 130 | interrupted with Ctrl-C |

For single-item commands the specific code (4 or 5) is returned. For
multi-item commands (`send`, `pull`, `rm`, `mkdir`, `sync`, `backup`): all
items failed with the same error class → that class's code; a mix of success
and failure → 6.

### 10.3 Output

- **Human mode** (default): results on stdout, one line per item; warnings,
  progress and errors on stderr. Progress (a single self-overwriting line with
  percent, bytes, rate) only when stderr is a TTY and neither `--quiet` nor
  `--json` is set. Sizes are shown human-readable (`1.2 MB`). Exact human
  wording is cli's choice; **tests assert on exit codes and `--json` output,
  not on human text**, except for the unreachable-device message in §3.
- **JSON mode**: exactly one JSON object on stdout, followed by a newline,
  nothing else on stdout. Success: `{"ok": true, "command": "<name>", …}`.
  Failure: `{"ok": false, "command": "<name>", "error": {"type":
  "<ExceptionClassName>", "message": "…", "exit_code": N}}` plus any partial
  results. Human-readable error text still goes to stderr. JSON mode never
  prompts: a command that needs confirmation fails with exit 2 unless
  `--yes` was given.

### 10.4 Safety rules (binding)

1. Nothing on the device is deleted except by `rm`, or by `sync --delete`.
   No other command deletes, and nothing overwrites a remote file without
   `--overwrite` (or `sync`, whose purpose is to replace changed files, or
   `firmware push`, which replaces `/firmware.bin`).
2. Every command that changes anything on the device or computer has
   `--dry-run`, which performs only read requests and prints what would
   happen (`"dry_run": true` in JSON).
3. Confirmation prompt (`Proceed? [y/N]`, default no) before: `rm -r`,
   `sync --delete` when the plan contains deletions, and `firmware push`.
   `-y/--yes` skips it. If stdin is not a TTY (or in `--json` mode) and
   `--yes` is absent → `UsageError`, exit 2, nothing done.
4. `/` can never be deleted or moved. Protected and hidden names are
   refused client-side with a clear message.
5. Every network call has a timeout. Nothing retries a write.
6. Interrupted downloads leave no file with the final name (only `.part`,
   which is removed). The device removes its own partial uploads (API §6).
7. On first contact in any device command, call `status()`; warn on stderr
   (once, not in `--quiet`) when `firmware_family` is not `crosspoint` or the
   version is below 2.1.0 or unparseable. Never block on it.

### 10.5 Subcommands

Remote paths are absolute SD-card paths; a missing leading `/` is added.

#### `xpoint find [--timeout SECONDS]`

Runs discovery (ignores `--host`). Lists every verified device: address,
firmware version, model, mode. Exit 3 when none is found.
JSON: `{"ok":true,"command":"find","devices":[{"host","hostname","ws_port","source","status":{…}}]}`.

#### `xpoint info`

Shows status: address, firmware version, family, model, serial, network mode,
signal, uptime, free memory. States plainly that battery level and free
storage are not available from the firmware.
JSON: `{"ok":true,"command":"info","host":…,"port":…,"source":…,"status":{…}}`.

#### `xpoint ls [-l] [-R] [PATH]` (default `/`)

Lists a folder (or prints the single entry when PATH is a file). `-l` adds
size and type columns; `-R` recurses. Folders are shown with a trailing `/`.
JSON: `{"ok":true,"command":"ls","path":…,"entries":[{name,path,size,is_dir,is_epub}, …]}`
(with `-R`, a flat list of every entry below PATH).

#### `xpoint send [--to DIR] [--overwrite | --skip-existing] [--via {http,ws}] [--epub] [--dry-run] SRC [SRC …]`

Uploads files and folders. `--to` defaults to `/` and is created (with
parents) if missing. A file goes to `DIR/<name>`; a folder is copied
recursively as `DIR/<folder name>/…`. Hidden local files and names the
device cannot store are skipped and reported. An existing remote file is an
error for that item unless `--overwrite` (replace) or `--skip-existing`
(leave it, count as skipped). `--epub` first converts `.txt`, `.md`,
`.markdown`, `.html`, `.htm` sources to EPUB (§11) in a temporary folder and
sends the EPUB instead (the firmware reads `.txt` and `.md` natively, so this
is optional). Default `--via http`.
JSON: `{"ok":…,"command":"send","dry_run":bool,"sent":[{local,remote,size}],"skipped":[{local,remote,reason}],"failed":[{local,remote,error}],"created_dirs":[…],"bytes":N}`.

#### `xpoint pull [--to DIR] [--overwrite | --skip-existing] [--dry-run] REMOTE [REMOTE …]`

Downloads files and folders (folders recursively, as `DIR/<folder name>/…`).
`--to` defaults to the current directory and is created if missing. Existing
local files are an error for that item unless `--overwrite` or
`--skip-existing`.
JSON: `{"ok":…,"command":"pull","dry_run":bool,"pulled":[{remote,local,size}],"skipped":[…],"failed":[…],"bytes":N}`.

#### `xpoint rm [-r] [-y] [--dry-run] PATH [PATH …]`

Deletes files and empty folders. A non-empty folder needs `-r`, which deletes
its visible contents depth-first, one request per item, and asks for
confirmation first (rule 3) showing the number of files and folders. If a
folder still cannot be removed because the device reports it is not empty,
explain that it probably contains hidden files (the device hides names
starting with `.` unless "Show Hidden Files" is on).
JSON: `{"ok":…,"command":"rm","dry_run":bool,"deleted":[paths],"failed":[{path,error}]}`.

#### `xpoint mv [--dry-run] SRC DST`

If DST is an existing folder the item is moved into it keeping its name;
otherwise DST is the new full path (its parent must exist). Never
overwrites: an existing target is exit 4. Request used:

| Case | Call |
|---|---|
| source is a file, same folder, new name | `client.rename` |
| source is a file, different folder, same name | `client.move` |
| source is a folder, or folder and name both change | `client.dav_move` |

JSON: `{"ok":true,"command":"mv","dry_run":bool,"source":…,"destination":…,"method":"rename"|"move"|"dav_move"}`.

#### `xpoint mkdir [-p] [--dry-run] PATH [PATH …]`

Creates folders. `-p` creates parents and accepts existing folders.
JSON: `{"ok":…,"command":"mkdir","dry_run":bool,"created":[paths],"existing":[paths],"failed":[{path,error}]}`.

#### `xpoint sync [--delete] [--force] [--exclude PATTERN]… [--via {http,ws}] [--dry-run] [-y] LOCAL_DIR REMOTE_DIR`

One-way mirror of LOCAL_DIR's *contents* into REMOTE_DIR (created if
missing). See §9 for the rules. Without `--delete` nothing is removed from
the device. Prints the plan summary (N to upload, N to replace, N to delete,
N skipped) and, with `--dry-run`, every planned action.
JSON: `{"ok":…,"command":"sync","dry_run":bool,"plan":[SyncAction…],"done":[…],"failed":[{action,error}],"bytes":N}`.

#### `xpoint settings list` / `get [KEY …]` / `set [--dry-run] KEY=VALUE [KEY=VALUE …]`

- `list` and `get` with no keys show every setting: key, current value
  (label for enums), type, and for `list` also the allowed values/range.
  `get KEY…` uses `?keys=`; an unknown key is exit 4 with a "no such setting"
  message.
- `set` reads the current definitions first, then converts each VALUE:
  toggle accepts `on/off/true/false/yes/no/1/0`; enum accepts the zero-based
  index or an option label (case-insensitive, exact); value accepts an
  integer within `min..max`; string is sent as is (a secret string may be
  set but is never displayed). Any invalid key or value → `UsageError`
  before anything is sent. After sending, compare the device's applied count
  with the number of keys and re-read the keys; a mismatch is exit 4.
JSON: `{"ok":true,"command":"settings","action":"list"|"get"|"set","settings":[Setting…]}`
and for `set` also `"changed":[{key,old,new}],"dry_run":bool`.

#### `xpoint firmware latest [--board BOARD] [--tag TAG]`

Shows the newest official release (tag, date, assets, SHA-256). Needs
internet, not the device. If a device address is configured or discoverable
*and reachable*, also shows the installed version and whether the release is
newer; an unreachable device is not an error here.
JSON: `{"ok":true,"command":"firmware latest","release":{…},"device":{…}|null,"update_available":true|false|null}`.

#### `xpoint firmware download [--board BOARD] [--tag TAG] [--out DIR]`

Downloads and verifies the image for BOARD into DIR (default: current
directory). BOARD defaults to the connected device's model (`X3`/`X4` →
`x3-x4`); if it cannot be determined, exit 2 asking for `--board` and listing
`firmware.BOARDS`.
JSON: `{"ok":true,"command":"firmware download","asset":{…},"image":{…}}`.

#### `xpoint firmware push [FILE] [--board BOARD] [--tag TAG] [--force] [--dry-run] [-y]`

Places a verified image on the SD card as `/firmware.bin`
(`firmware.SD_FIRMWARE_PATH`, replacing any file of that name) and prints the
steps to finish **on the device**: *Settings → System → SD Card Firmware
Update → choose `firmware.bin` → confirm; keep it charged and do not power
off.* It cannot start the installation itself (API §10).

- Without FILE: downloads the release image for the device's board to a
  temporary folder first.
- Always runs `verify_image` with the resolved board; a board mismatch is
  exit 7 and nothing is uploaded.
- Refuses (exit 2) when the board is in `NO_SD_UPDATE_BOARDS`, or when the
  image is not newer than the installed version, unless `--force` (the
  version of a local FILE is taken from its `crosspoint-<version>-…` name;
  if unknown, proceed with a warning).
- Asks for confirmation (rule 3). After upload, checks the remote size.
JSON: `{"ok":true,"command":"firmware push","dry_run":bool,"image":{…},"remote":"/firmware.bin","next_steps":[…]}`.

#### `xpoint backup [--to DIR] [--path REMOTE_DIR] [--no-settings] [--dry-run]`

Read-only on the device. Creates `DIR/crosspoint-backup-YYYYMMDD-HHMMSS/`
(DIR defaults to the current directory; an existing target folder is exit 2)
containing `sdcard/…` (recursive download of REMOTE_DIR, default `/`),
`status.json`, `settings.json` (raw `GET /api/settings`, unless
`--no-settings`) and `manifest.json` (`{"created","host","firmware","files":[{path,size}],"skipped":[{path,reason}]}`).
Items the device refuses (hidden or protected files) are recorded as skipped,
not failures; the summary says that hidden files, saved Wi-Fi/OPDS passwords
and reading caches are not included.
JSON: `{"ok":…,"command":"backup","dry_run":bool,"directory":…,"files":N,"bytes":N,"skipped":[…],"failed":[…]}`.

#### `xpoint convert [-o OUT.epub] [--title T] [--author A] [--language LANG] FILE`

Local only; no device needed. See §11.
JSON: `{"ok":true,"command":"convert","source":…,"output":…,"chapters":N}`.

### 10.6 What was changed from the planned command list

| Planned | Outcome |
|---|---|
| `find`, `info`, `ls`, `send`, `pull`, `rm`, `mv`, `mkdir`, `sync`, `backup` | kept |
| `settings get/set` | kept; `settings list` added (the firmware has a full settings API) |
| `firmware latest/download/push` | kept; `push` only copies the image to the SD card – the firmware offers no remote install |
| battery / free space in `info` | dropped – not exposed by the firmware |
| `sync` by modification time or checksum | dropped – the device exposes neither; size comparison plus `--force` |
| folder rename/move | provided through WebDAV `MOVE` because the HTTP API is files-only |
| recursive delete | emulated client-side; the firmware only deletes files and empty folders |
| `convert` | added as a small local command; also `send --epub` |
| Wi-Fi/OPDS credential, font and plugin management | out of scope for 0.1 (endpoints exist; see API §11) |

## 11. `convert.py`

```python
SUPPORTED_SOURCE_SUFFIXES = (".txt", ".md", ".markdown", ".html", ".htm")

def convert_to_epub(source: Union[str, os.PathLike], dest: Optional[Union[str, os.PathLike]] = None, *,
                    title: Optional[str] = None, author: Optional[str] = None,
                    language: str = "en") -> pathlib.Path
    """dest defaults to source with suffix .epub. Refuses to overwrite an existing dest
    (LocalPathError). Unsupported suffix or undecodable input -> ConversionError."""
def text_to_chapters(text: str) -> List[Tuple[str, str]]          # [(title, xhtml_body)]
def markdown_to_chapters(text: str) -> List[Tuple[str, str]]
def html_to_chapters(text: str) -> List[Tuple[str, str]]
def build_epub(dest: Union[str, os.PathLike], *, title: str, author: Optional[str],
               chapters: Sequence[Tuple[str, str]], language: str = "en",
               identifier: Optional[str] = None) -> pathlib.Path
```

Requirements:

- Input decoded as UTF-8 (BOM tolerated), falling back to cp1252.
- Text: blank-line-separated paragraphs, one chapter.
- Markdown (deliberately minimal): `#`–`######` headings, paragraphs,
  `*`/`_` emphasis and `**` strong, inline code, fenced code blocks,
  unordered/ordered lists, block quotes, horizontal rules, `[text](url)`
  links; a new chapter starts at each level-1 heading. Unsupported syntax is
  kept as literal text. Everything is escaped with `html.escape`.
- HTML: parsed with `html.parser`; `script`, `style`, `head` contents,
  comments and event attributes are dropped; output is well-formed XHTML
  limited to common block/inline tags; images are dropped (alt text kept);
  a new chapter starts at each `h1`.
- EPUB structure (valid EPUB 3 with an EPUB 2 NCX for older readers; the
  firmware parses both nav and NCX): `mimetype` first and stored
  uncompressed with no extra field; `META-INF/container.xml`;
  `OEBPS/content.opf`; `OEBPS/nav.xhtml`; `OEBPS/toc.ncx`;
  `OEBPS/chapter-NNN.xhtml`; a small `OEBPS/style.css`.
- Deterministic output: fixed ZIP timestamps (1980-01-01) and an identifier
  derived with `uuid.uuid5` from title, author and content, so the same
  input always produces the same bytes.
- Title defaults to the first heading, else the file stem.

## 12. Tests and `tests/mock_device.py`

Run with: `PYTHONPATH=src python -m unittest discover -s tests -t . -v`.
All tests bind to `127.0.0.1` on ephemeral ports and never touch the real
network (GitHub calls are patched with `unittest.mock` or pointed at a local
server through `api_base` / `allowed_prefix`).

### 12.1 `MockDevice`

```python
class MockDevice:
    def __init__(self, root: Optional[Union[str, os.PathLike]] = None, *,
                 version: str = "2.1.0", device: str = "X4", firmware_family: str = "crosspoint",
                 mode: str = "STA", show_hidden: bool = False,
                 settings: Optional[List[Dict[str, Any]]] = None,
                 enable_ws: bool = True, enable_udp: bool = True) -> None
        """root is the fake SD card (a temp dir is created and removed on stop() when None)."""
    host: str                    # "127.0.0.1"
    port: int; ws_port: int; udp_port: int       # valid after start()
    root: pathlib.Path
    requests: List[Tuple[str, str]]              # (method, raw request target) in arrival order; WS: ("WS", "START:…")
    settings: List[Dict[str, Any]]               # live list served by /api/settings
    def start(self) -> "MockDevice"; def stop(self) -> None
    def __enter__(self) -> "MockDevice"; def __exit__(self, *exc) -> None
    # fault injection
    def fail_next(self, method: str, path_prefix: str, status: int, body: str = "", *, times: int = 1) -> None
    def truncate_next_download(self, after_bytes: int) -> None      # send full Content-Length, then close early
    def drop_next_upload(self, after_bytes: int) -> None            # close the socket mid-body (HTTP and WS)
    def set_disk_full(self, full: bool) -> None                     # writes fail as on a full card
    def add_file(self, remote_path: str, data: bytes = b"") -> pathlib.Path      # creates parents
    def read_file(self, remote_path: str) -> bytes
```

Built on `http.server.ThreadingHTTPServer` plus a hand-written WebSocket
server thread and a UDP responder thread; standard library only.

Fidelity requirements – the mock must reproduce these exactly as specified
in device-api.md (status codes **and** body texts):

1. Route precedence: route table first, then WebDAV for its eleven methods,
   then the `404 Not Found\n\nURI: …\n` fallback (API §1).
2. `GET /api/status` with all twelve fields of API §3.
3. `GET /api/files`: chunked JSON array, unsorted directory order,
   `200 []` for missing paths and for files, dot names hidden unless
   `show_hidden` (or the `showHiddenFiles` setting is 1), system names always
   hidden.
4. `GET /download`: every status/body in API §5, `Content-Length`,
   `Content-Disposition`, EPUB content type.
5. `POST /upload`: multipart parsing; `path`/`overwrite` from the query
   string; collision, folder-collision, protected-path and missing-parent
   errors as 400 with the exact texts; `.part` staging on overwrite; the
   reply is sent only after the full body is read.
6. `POST /mkdir`, `/rename`, `/move`, `/delete`: accept both urlencoded and
   multipart fields; every status/body in API §7 including the per-item
   failure list for `/delete` and the 200 "Name unchanged"/"Already in
   destination" cases.
7. `GET`/`POST /api/settings`: the four types, `?keys=`, silent ignoring of
   unknown keys and out-of-range values, `Applied N setting(s)`, the string
   length error. Default settings must include at least one of each type and
   `showHiddenFiles`.
8. WebDAV: `OPTIONS`, `PROPFIND` (Depth 0/1, 207 XML in the documented
   shape), `GET`, `HEAD`, `PUT` (`.davtmp`, 201/204, 500 on missing parent),
   `DELETE` (409 non-empty), `MKCOL`, `MOVE` and `COPY` (Destination,
   `Overwrite` default T, 412), dummy `LOCK`/`UNLOCK`; 403 for any protected
   component.
9. WebSocket upload: handshake, masked client frames, the full message
   sequence and every `ERROR:` text in API §6.2, one upload at a time,
   zero-byte `DONE` without `READY`, partial file removed on disconnect,
   `PROGRESS` every 65536 bytes and at the end.
10. UDP: reply `crosspoint (on <hostname>);<ws_port>` only to the exact
    payload `hello`.
11. Protection rules of API §1.2, including the credential-store check
    (case-insensitive, prefix match).
12. Path names are matched case-insensitively (emulating FAT) even when the
    host file system is case-sensitive.

The mock should refuse to serve anything outside `root` regardless of input.

### 12.2 Test files (minimum)

| File | Covers |
|---|---|
| `tests/test_paths.py` | `normalize_remote_path`, `validate_name`, protected-name helpers |
| `tests/test_client.py` | every `DeviceClient` method against the mock, including each error mapping in §3, truncated download, dropped upload, retries on GET only |
| `tests/test_ws.py` | handshake, framing (payload lengths 0, 125, 126, 65535, 65536), `ws_upload` happy path and each `ERROR:` |
| `tests/test_discovery.py` | UDP reply parsing, `discover()` against the mock's UDP port, nothing-found case |
| `tests/test_config.py` | resolution order flag → env → file → discovery, `parse_host` forms, bad config file |
| `tests/test_sync.py` | `plan_sync` rules (new, changed size, unchanged, delete, conflict, hidden skip, case-insensitive match), `apply_plan` |
| `tests/test_convert.py` | EPUB structure (mimetype first and stored, XML well-formed via `xml.dom.minidom`), determinism, each input type |
| `tests/test_firmware.py` | release JSON parsing (fixture modelled on the real 2.1.0 response), board mapping, `verify_image` accept/reject cases, download size/SHA mismatch, URL prefix refusal |
| `tests/test_cli.py` | every subcommand end-to-end through `main([...])` with `--host 127.0.0.1 --port … --ws-port …`: exit codes, `--json` shapes, `--dry-run` makes no changing request (assert on `mock.requests`), confirmation refusal without `--yes`, unreachable device → exit 3 with the required message |

## 13. Documentation deliverables (docs role)

`README.md` (what it is, "unofficial" notice, install, quick start, command
reference, safety notes, limitations, credits and prior art), `LICENSE`
(MIT), `CHANGELOG.md`, `CONTRIBUTING.md` (how to run tests, the
no-dependencies rule, how to report behaviour seen on real hardware),
`docs/troubleshooting.md` (device asleep, `.local` not resolving on
Linux/Windows, hotspot mode, firewall blocking UDP 8134, hidden files).
State clearly everywhere that the tool has been tested against a simulated
device only until someone confirms it on hardware.

Limitations that must be documented: no battery or storage readout; no
timestamps, so `sync` compares sizes; hidden files are invisible unless the
device's "Show Hidden Files" setting is on; firmware install must be
finished on the device; one transfer at a time; plain HTTP with no password
(only use on networks you trust).

## 14. Prior art and naming

- **CrossPoint's own Calibre plugin** (`crosspoint-reader/calibre-plugins`)
  – uses the same UDP discovery and WebSocket upload; the reference client
  for that protocol. Credit it.
- **`xteink` on PyPI** (agentculture/xteink) – a server/web-UI/CLI/MCP suite
  for Xteink readers; different scope. Avoid the names `xteink` and
  `crosspoint`.
- **`xteink-sync`** – Obsidian plugin that sends notes to a CrossPoint reader
  using `/upload` and `/api/files`.
- **CrossPoint Sync** – iOS app; **`crosspoint-reader/crosspoint-tools`** –
  upstream tooling repository (contents not reviewed).

No dedicated command-line client for the CrossPoint web server was found
(two web searches, 2026-12-23). Before publishing, check that the names
`crosspoint-cli` (PyPI/GitHub) and `xpoint` (command) are still free.

## 15. Accepted amendments (2026-12-23)

Additive refinements proposed by core and accepted by the architect. Where
they differ from the text above, this section wins.

1. `discovery.discover()` takes an extra keyword `http_port: int = 80`, the
   port `probe()` checks. With `verify=False` the `192.168.4.1` hotspot guess
   is not returned.
2. Error mapping: HTTP 409 whose body contains `does not exist` →
   `NotFoundError`. Upload 400 `Cannot write protected items` and WebSocket
   `ERROR:Cannot write protected items` → `ProtectedPathError`.
3. `DeviceClient.request()` never retries; the GET retries live in
   `status()`, `list_dir()` and `get_settings()`. A cut-short or unparseable
   HTTP reply raises `TransferError` from `request()`; `status()` converts
   that to `NotCrossPointError`.
4. `is_protected_name()` compares `SYSTEM_NAMES` case-insensitively.
   `board_for_device()` also accepts a value that is already in `BOARDS`.
5. `ws_upload` raises `UsageError` for sizes of 2 GiB or more. Upload
   verification is skipped for dot-named files (the device hides them from
   listings). `set_settings({})` returns 0 and `get_settings([])` returns `[]`
   without a request. `dav_move(src, src)` is a no-op; moving a folder into
   itself is `UsageError`.
6. `firmware.download_asset` creates `dest_dir` if missing and replaces a
   same-named local file only after size and SHA-256 verification.
   `verify_image` also rejects an image carrying tags for more than one board.
