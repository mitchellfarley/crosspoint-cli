# crosspoint-cli architecture contract (v0.1.0)

`crosspoint-cli` is an unofficial command-line client for the web server built
into CrossPoint Reader firmware. The command is `xpoint`. This document is the
contract the four build roles (core, cli, tests, docs) work from in parallel.
The wire protocol it relies on is in [device-api.md](device-api.md); section
numbers like "API §6.1" refer to that file.

If something here turns out to be wrong or impossible, do not silently
deviate: note it in the team log and tell the team lead, because other roles
are coding against the same text.

> **Read section 16 first.** It reduces the scope to nine small commands,
> makes the CLI agent-first, and overrides anything earlier that conflicts
> with it. Section 18 then adds two commands (`fonts`, `sleep`), which makes
> eleven, and records the first check on a real reader.

## 1. Ground rules

- Python **3.9+**. Every module starts with `from __future__ import annotations`.
  No `match`, no `X | Y` in runtime-evaluated positions, no `dataclass(slots=…)`.
- **Zero third-party runtime dependencies.** Standard library only. Tests use
  `unittest` only (no pytest, no requests, no websockets).
- The automated tests need no physical device. Everything must run against
  `tests/mock_device.py`. (Checks on a real reader are done by hand; see
  section 18.4.)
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
MIN_TESTED_VERSION = (2, 0, 0)        # was (2, 1, 0); see section 18.4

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

> **Removed by section 16** (scope change, 2026-12-23). Not part of the contract.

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

> **Removed by section 16** (scope change, 2026-12-23). Not part of the contract.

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

> **Removed by section 16** (scope change, 2026-12-23). Not part of the contract.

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
   version is below 2.0.0 (section 18.4) or unparseable. Never block on it.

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

> **Removed by section 16** (scope change, 2026-12-23). Not part of the contract.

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

> **Removed by section 16** (scope change, 2026-12-23). Not part of the contract.

#### `xpoint firmware download [--board BOARD] [--tag TAG] [--out DIR]`

> **Removed by section 16** (scope change, 2026-12-23). Not part of the contract.

#### `xpoint firmware push [FILE] [--board BOARD] [--tag TAG] [--force] [--dry-run] [-y]`

> **Removed by section 16** (scope change, 2026-12-23). Not part of the contract.

#### `xpoint backup [--to DIR] [--path REMOTE_DIR] [--no-settings] [--dry-run]`

> **Removed by section 16** (scope change, 2026-12-23). Not part of the contract.

#### `xpoint convert [-o OUT.epub] [--title T] [--author A] [--language LANG] FILE`

> **Removed by section 16** (scope change, 2026-12-23). Not part of the contract.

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

> **Removed by section 16** (scope change, 2026-12-23). Not part of the contract.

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
State clearly everywhere what has and has not been confirmed on hardware
(section 18.4), and that the automated tests use a simulated device.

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

## 16. Scope change: small, agent-first CLI (2026-12-23)

The owner reduced the scope. The main user is now an AI coding agent running
`xpoint`; people and shell scripts are secondary. This section overrides
everything above it.

### 16.1 What remains

Commands: `find`, `info`, `ls`, `send`, `pull`, `rm`, `mv`, `mkdir`,
`settings list|get|set`. Their arguments and success JSON are as in §10.5
except where 16.3–16.5 say otherwise.

Modules under `src/xpoint/`: `__init__`, `errors`, `client`, `discovery`
(core) and `cli`, `__main__`, `config` (cli). §4, §6 and §8 are unchanged
except for the WebSocket removal in 16.8.

### 16.2 What is removed

| Removed | Was in |
|---|---|
| `sync` command, `sync.py` | §9, §10.5 |
| `backup` command | §10.5 |
| `convert` command, `send --epub`, `convert.py` | §10.5, §11 |
| `firmware latest/download/push`, `firmware.py` | §7, §10.5 |
| WebSocket upload: `ws.py`, `send --via`, `--ws-port` and everything in 16.8 | §4, §5, §6, §8, §10, §12 |
| `FirmwareError`, `ConversionError`; exit codes 7 and 8 (retired, never reused) | §3, §10.2 |
| `tests/test_sync.py`, `test_convert.py`, `test_firmware.py`, and any fake-GitHub test support | §12.2 |
| Confirmation prompts (§10.4 rule 3) | §10.4 |
| §15 item 6 and the `board_for_device()` half of item 4 | §15 |
| The documentation list in §13 | replaced by 16.7 |

No dead code: remove flags, helpers, exceptions and fixtures that only the
removed features used. Nothing else is added in their place; the docs show
recipes built from the remaining commands and ordinary tools.

### 16.3 No prompts, ever

- No command reads from stdin or waits for input, on a terminal or not.
- `rm` deletes only when `-y/--yes` is given. Without it (and without
  `--dry-run`) it fails before any request that changes something, with exit
  code 2 and error code `confirmation_required`. This applies to every `rm`,
  recursive or not. `--yes` exists only on `rm`.
- Overwriting needs its own explicit flag as before: `send --overwrite`,
  `pull --overwrite`. `mv` never overwrites.
- `--dry-run` stays on `send`, `pull`, `rm`, `mv`, `mkdir`, `settings set`
  and makes only read requests.

### 16.4 Output rules

- **Success, `--json`:** exactly one JSON object and a newline on stdout:
  `{"ok": true, "command": "<name>", …}` with the fields from §10.5.
  `command` is one of `find`, `info`, `ls`, `send`, `pull`, `rm`, `mv`,
  `mkdir`, `settings`.
- **Failure, `--json`:** exactly one JSON object and a newline on **stdout**,
  nothing on stderr (unless `-v`, and apart from the firmware warning
  below). This replaces the nested shape in §10.3:

  ```json
  {
    "ok": false,
    "command": "rm",
    "error": "confirmation_required",
    "message": "Refusing to delete 1 item without --yes.",
    "hint": "Re-run with --yes, or use --dry-run to see what would be deleted.",
    "exit_code": 2
  }
  ```

  `error` is one of the strings in 16.5. `message` and `hint` are plain
  sentences; `hint` is always present and never empty. `command` is `null`
  when the failure happened before a subcommand was recognised. Multi-item
  commands also include their partial result lists (`sent`, `pulled`,
  `deleted`, `created`, `skipped`, `failed`, …); each `failed` entry is
  `{…the item's path fields…, "error": "<code>", "message": "…"}`.
- **Firmware warning (§10.4 rule 7) in `--json` mode:** still one line on
  stderr, on success or failure, suppressed by `--quiet`. It is never part
  of stdout, so stdout stays exactly one JSON object. Agents should parse
  stdout only.
- **Bad arguments in `--json` mode** (anything argparse rejects, when
  `--json` appears anywhere in the arguments) produce the same failure
  object with `"error": "usage"`, exit code 2, instead of argparse's usage
  text.
- **Human mode:** results on stdout; on failure two lines on stderr:
  `error: <message>` and `hint: <hint>`.
- **Quiet and predictable:** no colour, ever. A progress line is written (to
  stderr) only when stdout and stderr are both terminals and neither
  `--json` nor `--quiet` is set. Listings are sorted folders first, then
  case-insensitively by name; result lists follow argument order, then
  listing order. Consumers must not rely on JSON key order.
- **Help:** `xpoint --help` is at most 24 lines of at most 80 columns and
  names every command (eleven since section 18). Each subcommand's `--help` ends with one line
  starting `Example: `.

### 16.5 Error codes and exit codes

Exit codes 0–6 and 130 keep their §10.2 meanings.

| `error` | Exit | Raised as | Default hint |
|---|---|---|---|
| `usage` | 2 | `UsageError`, argparse errors | Run `xpoint <command> --help`. |
| `confirmation_required` | 2 | `UsageError` | Re-run with `--yes`, or use `--dry-run` first. |
| `invalid_path` | 2 | `InvalidPathError` | Use an absolute SD-card path without `..`, hidden or reserved names. |
| `local_path` | 2 | `LocalPathError` | Check the local path; use `--overwrite` to replace an existing file. |
| `invalid_setting` | 2 | `UsageError` | Run `xpoint settings list` to see keys and allowed values. |
| `device_not_found` | 3 | `DeviceNotFoundError` | Open File Transfer on the reader, or pass `--host`. |
| `multiple_devices` | 3 | `DeviceNotFoundError` | Pass `--host` with one of the listed addresses. |
| `device_unreachable` | 3 | `DeviceUnreachableError` | Wake the reader, open File Transfer, wait for an address, retry. |
| `not_crosspoint` | 3 | `NotCrossPointError` | Check the address; the device must run CrossPoint firmware. |
| `not_found` | 4 | `NotFoundError` | Check the path with `xpoint ls`. |
| `already_exists` | 4 | `AlreadyExistsError` | Use `--overwrite` or `--skip-existing`, or choose another name. |
| `protected_path` | 4 | `ProtectedPathError` | The reader does not allow changes to hidden or system items. |
| `directory_not_empty` | 4 | `DirectoryNotEmptyError` | Use `rm -r`; if it still fails the folder holds hidden files. |
| `setting_not_applied` | 4 | `DeviceError` | Re-read with `xpoint settings get`; the reader ignored the value. |
| `device_error` | 4 | `DeviceError` (any other) | See `message` for what the reader reported. |
| `transfer_failed` | 5 | `TransferError` | Retry; keep the reader awake and close to the access point. |
| `partial_failure` | 6 | `PartialFailureError` | See `failed` for each item's error; re-run for those items. |
| `internal_error` | 1 | any other exception | Re-run with `-v` and report the traceback. |
| `interrupted` | 130 | `KeyboardInterrupt` | – (hint: "Interrupted; partial transfers were discarded.") |

`settings get` with an unknown key is `invalid_setting` (exit 2), replacing
the exit-4 rule in §10.5.

Implementation contract (core, `errors.py`):

```python
class XPointError(Exception):
    exit_code: int = 1
    code: str = "internal_error"      # class default, one of the strings above
    hint: str = "…"                   # class default hint from the table
    def __init__(self, message: str, *, code: Optional[str] = None,
                 hint: Optional[str] = None) -> None: ...
        # instance values override the class defaults when given
```

Every subclass sets `code` and `hint` to its table row. `DeviceError` keeps
its extra keyword arguments. The codes without their own class
(`confirmation_required`, `invalid_setting`, `multiple_devices`,
`setting_not_applied`) are produced by passing `code=` (and `hint=`) when
raising. `cli` builds the failure object from `e.code`, `str(e)`, `e.hint`,
`e.exit_code` only; it holds no table of its own.

### 16.6 Tests

§12.1 (the mock) is unchanged apart from 16.8. In §12.2 drop the three
removed test files and `tests/test_ws.py`,
and add to `tests/test_cli.py`:

- no command reads stdin: run with `sys.stdin` replaced by an object whose
  `read`/`readline` raise;
- `rm` without `--yes` → exit 2, `confirmation_required`, no changing
  request in `mock.requests`; with `--yes` it deletes; with `--dry-run` it
  needs no `--yes`;
- every code in 16.5 that can be triggered against the mock appears with its
  exit code and a non-empty `hint`;
- bad arguments with `--json` give the JSON `usage` object;
- `--json` failures write nothing to stderr;
- `xpoint --help` is ≤ 24 lines and ≤ 80 columns; each subcommand help
  contains `Example: `;
- the removed commands (`sync`, `backup`, `convert`, `firmware`) are
  rejected as usage errors.

### 16.7 Documentation (docs role)

Replaces §13: a short `README.md`; `AGENTS.md` at the repository root
(preconditions, the commands with JSON shapes, exit codes, the 16.5
error codes, safety rules, recipes for sync, backup, firmware and sending a
web page or note using other standard tools); `skills/xpoint/SKILL.md`;
updated `CHANGELOG.md`, `CONTRIBUTING.md`, `docs/troubleshooting.md`. The
firmware recipe relies on [device-api.md](device-api.md) §10, which stays.

### 16.8 One upload path: no WebSocket client

`POST /upload` (HTTP multipart, API §6.1) is the only upload path. The
WebSocket protocol stays described in device-api.md §6.2 for reference
only. Removed, with nothing in their place:

| Where | Removed |
|---|---|
| core | `ws.py` (`WebSocketClient`, `ws_upload`, `WebSocketError`); `DEFAULT_WS_PORT`; the `ws_port` argument and attribute of `DeviceClient`; the `via` argument of `upload_file` and `upload_bytes`; `DiscoveredDevice.ws_port` (the port in the UDP reply is parsed and ignored); the WebSocket rows of the §3 mapping; the `ws_upload` part of §15 item 5 |
| cli | `send --via`; the global `--ws-port`; `XPOINT_WS_PORT`; config key `ws_port`; `Config.ws_port`, `Target.ws_port` and the `ws_port` argument of `resolve_target`; `ws_port` in `find` JSON |
| tests | `tests/test_ws.py`; `MockDevice(enable_ws=…)`, `MockDevice.ws_port`, the WebSocket server thread, `("WS", …)` request entries, §12.1 fidelity item 9; `--ws-port` in CLI tests. The mock's UDP reply keeps the literal `;81` suffix. |
| docs | any mention of `--via`, `--ws-port` or WebSocket upload as a feature |

A config file that still contains `ws_port` is not an error; the key is
ignored.


## 17. Amendments from the review fixes (core, pull request #32)

Accepted additions and changes to §3, §4, §6 and 16.5. Where they differ
from earlier text, this section wins.

### 17.1 New error code

| `error` | Exit | Raised as | Default hint |
|---|---|---|---|
| `outcome_unknown` | 5 | `OutcomeUnknownError(TransferError)` | Check the result with xpoint ls (or settings get) before repeating the command. |

Raised when the reply to a changing request (any method other than `GET`,
`HEAD`, `OPTIONS`, `PROPFIND`) is lost after the request was sent: the
reader may or may not have carried it out. This makes 20 error codes.
`CHANGE_TIMEOUT = 60.0` is the minimum timeout for those requests.

### 17.2 Limits

| Constant | Value | Applies to |
|---|---|---|
| `MAX_STATUS_BYTES` | 1 MiB | `/api/status` reply |
| `MAX_REPLY_BYTES` | 8 MiB | any buffered reply (`request(max_bytes=…)` default) |
| `MAX_TEXT_BYTES` | 64 KiB | plain-text replies and error bodies |
| `MAX_DOWNLOAD_BYTES` | 4 GiB | `download(max_size=…)` default |
| `WALK_MAX_DEPTH` | 32 | `walk()` folder depth |
| `WALK_MAX_ENTRIES` | 100000 | `walk()` total entries |

Small requests end within three times `timeout` overall. A transfer must
move at least 16 KiB per `transfer_timeout` or it fails. Discovery probes at
most 8 UDP responders.

### 17.3 Signatures and behaviour

- `request(..., max_bytes: int = MAX_REPLY_BYTES)`.
- `download(..., expected_size: Optional[int] = None, max_size: int = MAX_DOWNLOAD_BYTES)`.
  A reply without `Content-Length` is refused (`DeviceError`). The temporary
  file is `.xpoint-<random>.part` in the destination folder (was
  `<dest>.part`) and is removed on failure.
- `DeviceClient.exists` and `DeviceClient.upload_bytes` are removed.
- `validate_name` limits a name to 255 UTF-16 code units (was 255 UTF-8
  bytes).
- `Setting.value` is `None` whenever the device sends `hasPassword`.
- `DiscoveredDevice.hostname` is `None` unless the UDP name matches
  `[A-Za-z0-9._-]{1,63}`.


## 18. Amendments: fonts, sleep images and the first hardware check

Added on 2026-12-28. Where this differs from earlier text, this section
wins.

### 18.1 Two more commands

The tool is eleven commands: the nine of section 16 plus `fonts` and
`sleep`. Both follow every rule of section 16: no prompts, `--json`,
`--dry-run` on the actions that change something, `--yes` to delete, an
explicit flag to replace. `--yes` now exists on `rm`, `fonts rm` and
`sleep rm`. `command` in JSON output may also be `fonts` or `sleep`; both
carry an `action` field (`list`, `add` or `rm`), as `settings` does.

They are commands and not recipes because neither can be composed from the
other nine: fonts live behind the firmware's own font API (and in a hidden
folder that `send` refuses), and using the sleep folder correctly needs the
reader's rules (which folder, which setting, which image format).

```text
xpoint fonts list
xpoint fonts add [--family NAME] [--overwrite | --skip-existing] [--dry-run] SRC...
xpoint fonts rm [-y] [--dry-run] FAMILY...
xpoint sleep list
xpoint sleep add [--overwrite | --skip-existing] [--dry-run] IMAGE...
xpoint sleep rm [-y] [--dry-run] NAME...
```

### 18.2 `fonts`

Device API: [device-api.md](device-api.md) section 16.

Core (`client.py`): `FontFile`, `FontFamily`, `FontList` (with `find()`,
which matches a family name exactly and then ignoring case);
`DeviceClient.list_fonts()`, `upload_font(local_path, family, *, name=None,
progress=None)` and `delete_font_family(family)`; the pure checks
`font_family_problem(family)` and `font_file_problem(name, head, *,
vector_fonts)`; `FONT_FILE_TYPES`. The upload reuses the multipart writer of
`POST /upload` with the `family` field ahead of the file part.

CLI rules:

- The family of a file is `--family`, else the folder it was found in when
  `SRC` is a folder, else the part of its name before `_<digits>`
  (`Literata_12.cpfont` is `Literata`). Otherwise the item fails (`usage`).
  A folder is not searched recursively; only `.cpfont`, `.ttf` and `.otf`
  files in it are taken.
- Before anything is sent, each file is checked the way the firmware checks
  it: family and file names of letters, digits, `-` and `_`; extension
  `.cpfont`, or `.ttf`/`.otf` only when the reader reports `vectorFonts`;
  the marker at the start of the file. A failed check is `usage`.
- The device replaces a same-named file silently, so the CLI reads the font
  list first: a file already in the family is `already_exists` unless
  `--overwrite` or `--skip-existing` is given. A new family beyond
  `maxFamilies` is `device_error`.
- After the uploads the font list is read once more. A file the reader does
  not list with the right size is `transfer_failed`.
- `fonts rm` reads the list first, because the device answers "ok" for a
  family that is not installed: an unknown name is `not_found`. After
  deleting, a family that is still listed is `device_error`.

### 18.3 `sleep`

Device rules: [device-api.md](device-api.md) section 17.

Core: `SLEEP_DIR = "/sleep"`, `SLEEP_DIRS = ("/.sleep", "/sleep")`,
`SLEEP_ROOT_FILE = "/sleep.bmp"`, and the pure check `bmp_problem(head)`.
No new requests: listing, upload, mkdir and delete are the existing ones.

CLI rules:

- `xpoint` writes to and deletes from `/sleep` only, and creates it when
  missing. The hidden `/.sleep` is read for `list` but never changed
  (section 10.4 rule 4 still holds): `sleep rm` of a picture that is only
  there is `protected_path`.
- `sleep add` takes `.bmp` names only and checks the header first: `BM`,
  uncompressed (or bit masks with 32 bits), 1, 2, 4, 8, 24 or 32 bits per
  pixel. A failed check is `usage`. There is no image conversion.
- `list` and `add` read the `sleepScreen` setting and report its label as
  `sleep_screen`. When it is not `Custom` or `Cover + Custom`, a line on
  stderr says the pictures are not shown and how to turn them on. The
  setting is never changed by these commands.
- `/sleep.bmp` in the top folder overrides both folders on the reader. It is
  reported as `single_image`, with a warning on stderr.
- `sleep rm` takes a file name or its `/sleep/...` path; anything with
  another folder in it is `usage`.

### 18.4 First check on a real reader

On 2026-12-28 every command (`find`, `info`, `ls`, `send`, `pull`, `rm`,
`mv`, `mkdir`, `settings list`/`get`/`set`, `fonts`, `sleep`) was run by
hand against a physical Xteink X4 running CrossPoint 2.0.0, joined to a
Wi-Fi network (`STA` mode), and worked. The same reader was then updated to
2.1.0 and every command was run again, and worked. Two differences from the simulated
device were found and fixed:

- Firmware 2.0.0 ignores `GET /api/settings?keys=` (added in 2.1.0) and
  sends every setting. `get_settings(keys)` now filters the reply itself.
  The mock does the same when its `version` is below 2.1.0.
- `mv` and `mkdir` ended an `already_exists` error with the class hint,
  which names `--overwrite` and `--skip-existing`. Those two commands now
  get their own hints.

`MIN_TESTED_VERSION` is `(2, 0, 0)`: the warning of section 10.4 rule 7 is
for firmware older than 2.0.0.

Not yet checked on hardware: the reader's own hotspot (`AP` mode), the X3 and other models, and macOS and Windows as the computer. The
automated suite still runs against `tests/mock_device.py` only.

### 18.5 Mock device

`tests/mock_device.py` serves `GET /api/fonts`, `POST /api/fonts/upload`
and `POST /api/fonts/delete` with the firmware's rules (families under
`/.fonts` and `/fonts`, name and marker checks, silent replace, "ok" for an
unknown family on delete). `MockDevice.vector_fonts` and
`MockDevice.max_font_families` set what it reports.
