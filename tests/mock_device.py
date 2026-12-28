"""An in-process fake CrossPoint Reader device for the test suite.

It follows docs/device-api.md (firmware 2.1.0 as read from source), including
the quirks a client has to cope with:

* ``GET /api/files`` answers ``200 []`` for a missing folder or a file
* every upload failure is ``400`` and is only sent after the whole body
* ``POST /delete`` answers ``500`` with a per-item reason list
* WebDAV ``MOVE`` overwrites unless ``Overwrite: F`` is sent
* ``POST /api/settings`` silently ignores unknown keys and bad values
* names are matched case-insensitively, like FAT

Standard library only. Everything binds to 127.0.0.1 on ephemeral ports.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import socket
import struct
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple, Union

SYSTEM_NAMES = ("System Volume Information", "XTCache")
CREDENTIAL_STORES = (
    "/.crosspoint/wifi.json",
    "/.crosspoint/opds.json",
    "/.crosspoint/koreader.json",
)
FAKE_DATE = "Thu, 01 Jan 2024 00:00:00 GMT"
DAV_METHODS = (
    "OPTIONS", "PROPFIND", "GET", "HEAD", "PUT", "DELETE", "MKCOL", "MOVE",
    "COPY", "LOCK", "UNLOCK",
)
DAV_ALLOW = "OPTIONS, GET, HEAD, PUT, DELETE, PROPFIND, MKCOL, MOVE, COPY, LOCK, UNLOCK"

# GET entries of the firmware route table that the mock serves as stubs.
UI_ROUTES = (
    "/", "/files", "/settings", "/fonts", "/plugins", "/plugins-run", "/plugin",
    "/js/jszip.min.js", "/js/epub-optimizer.js", "/js/plugin-host.js",
    "/assets/web.css", "/assets/icons.svg", "/assets/crosspoint-icon.svg",
)
# Route-table entries that exist on the device but are outside xpoint 0.1.
UNIMPLEMENTED_ROUTES = {
    "GET": ("/api/opds", "/api/wifi", "/api/plugins",
            "/api/plugin-jobs/claim", "/api/plugin-jobs/status"),
    "POST": ("/api/opds",
             "/api/opds/delete", "/api/wifi", "/api/wifi/delete", "/api/relay",
             "/api/crypto", "/api/fetch", "/api/book-key", "/api/plugin-fs",
             "/api/plugin-jobs", "/api/plugin-jobs/complete"),
}


FONT_ROOTS = (".fonts", "fonts")
FONT_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def seen_families(root: pathlib.Path) -> List[str]:
    names = set()
    for base in FONT_ROOTS:
        if (root / base).is_dir():
            names.update(n.lower() for n in os.listdir(root / base) if (root / base / n).is_dir())
    return sorted(names)


def default_settings() -> List[Dict[str, Any]]:
    """One setting of every type, plus showHiddenFiles (API section 8)."""
    return [
        {"key": "sleepScreen", "name": "Sleep Screen", "category": "Display",
         "type": "enum", "value": 0, "options": ["Dark", "Light", "Custom", "Cover"]},
        {"key": "showHiddenFiles", "name": "Show Hidden Files", "category": "System",
         "type": "toggle", "value": 0},
        {"key": "sleepTimeoutMinutes", "name": "Time to Auto-Sleep", "category": "System",
         "type": "value", "value": 10, "min": 1, "max": 30, "step": 1},
        {"key": "koServerUrl", "name": "Sync Server URL", "category": "CrossPoint Sync",
         "type": "string", "value": "https://example.org", "_maxLen": 64},
        {"key": "koPassword", "name": "CrossPoint Password", "category": "CrossPoint Sync",
         "type": "string", "value": None, "hasPassword": True, "_maxLen": 32},
        {"key": "invertButtons", "name": "Invert Buttons", "type": "toggle", "value": 1},
    ]


def normalize_web_path(path: str) -> str:
    """The firmware's normalizeWebPath (API section 1.1)."""
    parts: List[str] = []
    for comp in path.split("/"):
        if comp == "" or comp == ".":
            continue
        if comp == "..":
            if parts:
                parts.pop()
            continue
        parts.append(comp)
    return "/" + "/".join(parts)


def _components(norm: str) -> List[str]:
    return [c for c in norm.split("/") if c]


def _basename(norm: str) -> str:
    comps = _components(norm)
    return comps[-1] if comps else ""


def _parent(norm: str) -> str:
    comps = _components(norm)
    return "/" + "/".join(comps[:-1])


def is_credential_store(norm: str) -> bool:
    low = norm.lower()
    for store in CREDENTIAL_STORES:
        if low.startswith(store):
            return True
    for comp in _components(norm)[:2]:
        if re.search(r"~\d", comp):
            return True
    return False


def is_system_name(name: str) -> bool:
    return name in SYSTEM_NAMES


def is_dot_name(name: str) -> bool:
    return name.startswith(".")


def dav_protected(norm: str) -> bool:
    if is_credential_store(norm):
        return True
    for comp in _components(norm):
        if comp.lstrip(" ").startswith(".") or is_system_name(comp):
            return True
    return False


def safe_file_name(name: str) -> bool:
    return bool(name) and "/" not in name and "\\" not in name and name not in (".", "..")


def _href_encode(path: str) -> str:
    out = []
    for byte in path.encode("utf-8"):
        if byte > 127 or chr(byte) in " %#?&":
            out.append("%%%02X" % byte)
        else:
            out.append(chr(byte))
    return "".join(out)


def _mime_for(name: str) -> str:
    low = name.lower()
    if low.endswith(".epub"):
        return "application/epub+zip"
    if low.endswith((".txt", ".md")):
        return "text/plain"
    if low.endswith((".html", ".htm")):
        return "text/html"
    if low.endswith(".json"):
        return "application/json"
    return "application/octet-stream"


def parse_multipart(content_type: str, body: bytes) -> Tuple[Dict[str, str], List[Tuple[str, str, bytes]]]:
    """Return (fields, files) where files are (field name, filename, data)."""
    fields: Dict[str, str] = {}
    files: List[Tuple[str, str, bytes]] = []
    match = re.search(r'boundary="?([^";]+)"?', content_type)
    if not match:
        return fields, files
    delim = b"--" + match.group(1).encode("latin-1")
    sections = body.split(delim)
    for section in sections[1:]:
        if section.startswith(b"--"):
            break
        if section.startswith(b"\r\n"):
            section = section[2:]
        head, sep, data = section.partition(b"\r\n\r\n")
        if not sep:
            continue
        if data.endswith(b"\r\n"):
            data = data[:-2]
        disposition = ""
        for line in head.split(b"\r\n"):
            text = line.decode("utf-8", "replace")
            if text.lower().startswith("content-disposition:"):
                disposition = text
        name_match = re.search(r'[; ]name="([^"]*)"', disposition)
        file_match = re.search(r'filename="([^"]*)"', disposition)
        name = name_match.group(1) if name_match else ""
        if file_match is not None:
            files.append((name, file_match.group(1), data))
        else:
            fields[name] = data.decode("utf-8", "replace")
    return fields, files


class _Abort(Exception):
    """Raised inside a handler to drop the connection without a reply."""


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "CrossPointMock/2.1.0"
    sys_version = ""
    timeout = 10
    device: "MockDevice"

    # ---- plumbing ---------------------------------------------------------
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _dispatch(self) -> None:
        dev = self.device
        self.close_connection = True
        self._counted = True
        dev._enter_request()
        try:
            with dev._http_lock:
                dev.requests.append((self.command, self.path))
                dev.request_headers.append(
                    (self.command, self.path, {k.lower(): v for k, v in self.headers.items()})
                )
                self._check_request_shape()
                try:
                    self._route()
                except _Abort:
                    self._done()
                    self._hard_close()
                except (ConnectionError, socket.timeout, OSError):
                    pass
                except ValueError:
                    try:
                        self._send(500, "Internal error")
                    except OSError:
                        pass
        finally:
            self._done()

    def _done(self) -> None:
        """End this request's "in flight" interval.

        Called just BEFORE the last bytes of the reply are written: a client
        that works strictly one request at a time cannot have sent its next
        request by then, so any overlap the mock counts is real, never a
        scheduling artefact of the handler threads.
        """
        if getattr(self, "_counted", False):
            self._counted = False
            self.device._leave_request()

    def _check_request_shape(self) -> None:
        """Record request shapes the firmware's HTTP server cannot handle
        (API sections 6.1, 9 and 12, all INFERRED from Arduino WebServer)."""
        dev = self.device
        where = "%s %s" % (self.command, self.path)
        headers = self.headers
        if "chunked" in headers.get("Transfer-Encoding", "").lower():
            dev.protocol_violations.append("chunked request body: " + where)
        if headers.get("Expect"):
            dev.protocol_violations.append("Expect header sent: " + where)
        if headers.get("Host") is None:
            dev.protocol_violations.append("no Host header: " + where)
        if self.command in ("POST", "PUT") and headers.get("Content-Length") is None:
            dev.protocol_violations.append("no Content-Length: " + where)
        if self.command == "PUT" and headers.get("Content-Type", "").lower().startswith("multipart/form-data"):
            dev.protocol_violations.append("multipart PUT: " + where)
        if not self.path.startswith("/"):
            dev.protocol_violations.append("request target is not a path: " + where)

    def _hard_close(self) -> None:
        try:
            self.wfile.flush()
        except OSError:
            pass
        try:
            # SO_LINGER 0 makes the close an immediate reset, like a device
            # whose user pressed Back mid-transfer.
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        except OSError:
            pass
        try:
            self.connection.close()
        except OSError:
            pass

    def _send(self, status: int, body: Union[str, bytes] = b"", ctype: str = "text/plain",
              headers: Optional[Dict[str, str]] = None, head_only: bool = False,
              length: Optional[int] = None) -> None:
        data = body.encode("utf-8") if isinstance(body, str) else body
        delay = getattr(self, "_reply_delay", 0.0)
        if delay:
            # The work is done; only the answer is late (delay_reply_next).
            self._reply_delay = 0.0
            self._done()
            self.device._stop.wait(delay)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data) if length is None else length))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Connection", "close")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self._done()
        self.end_headers()
        if not head_only and self.command != "HEAD":
            self.wfile.write(data)
        self.wfile.flush()

    def _send_raw(self, head: bytes, body: Any, delay: float, limit: int, seconds: float) -> None:
        """A reply no real reader would send (see MockDevice.raw_reply_next)."""
        dev = self.device
        self._done()
        self.connection.settimeout(seconds)
        deadline = time.monotonic() + seconds
        chunks = body() if callable(body) else body
        try:
            self.wfile.write(head)
            self.wfile.flush()
            dev.raw_bytes_sent += len(head)
            for chunk in chunks:
                if dev._stop.is_set() or dev.raw_bytes_sent >= limit or time.monotonic() >= deadline:
                    break
                if delay:
                    dev._stop.wait(delay)
                self.wfile.write(chunk)
                self.wfile.flush()
                dev.raw_bytes_sent += len(chunk)
            else:
                dev.raw_replies_completed += 1
        except OSError:
            dev.raw_hangups += 1

    def _send_chunked(self, status: int, data: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Connection", "close")
        self.end_headers()
        step = 97  # deliberately odd so chunk boundaries fall mid-token
        for start in range(0, len(data), step):
            piece = data[start:start + step]
            self.wfile.write(b"%x\r\n" % len(piece) + piece + b"\r\n")
        self._done()
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def _content_length(self) -> int:
        try:
            return max(0, int(self.headers.get("Content-Length", "0")))
        except ValueError:
            return 0

    def _read_body(self, upload: bool = False) -> Optional[bytes]:
        """Read the request body. None means the client went away mid-body."""
        length = self._content_length()
        dev = self.device
        if upload:
            drop = dev._take_drop_upload()
            if drop is not None:
                want = min(drop, length)
                got = 0
                while got < want:
                    piece = self.rfile.read(min(65536, want - got))
                    if not piece:
                        break
                    got += len(piece)
                raise _Abort()
        chunks: List[bytes] = []
        got = 0
        while got < length:
            piece = self.rfile.read(min(65536, length - got))
            if not piece:
                return None
            chunks.append(piece)
            got += len(piece)
        return b"".join(chunks)

    def _query(self) -> Dict[str, str]:
        raw = urllib.parse.urlsplit(self.path).query
        parsed = urllib.parse.parse_qs(raw, keep_blank_values=True)
        return {k: v[0] for k, v in parsed.items()}

    def _args(self, body: Optional[bytes]) -> Dict[str, str]:
        """Query string plus urlencoded or multipart form fields."""
        args = self._query()
        ctype = self.headers.get("Content-Type", "")
        if body:
            if ctype.lower().startswith("multipart/form-data"):
                fields, _files = parse_multipart(ctype, body)
                args.update(fields)
            elif ctype.lower().startswith("application/x-www-form-urlencoded"):
                parsed = urllib.parse.parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)
                args.update({k: v[0] for k, v in parsed.items()})
        return args

    # ---- routing ----------------------------------------------------------
    def _route(self) -> None:
        dev = self.device
        method = self.command
        self._reply_delay = dev._take_delay(method, self.path)
        raw = dev._take_raw(method, self.path)
        if raw is not None:
            self._read_body()
            self._send_raw(*raw)
            return
        fault = dev._take_fault(method, self.path)
        if fault is not None:
            status, body = fault
            if status == 0:
                raise _Abort()
            self._read_body()
            self._send(status, body)
            return

        url_path = urllib.parse.urlsplit(self.path).path
        route = urllib.parse.unquote(url_path)

        if method == "GET":
            table = {
                "/api/status": self._api_status,
                "/api/files": self._api_files,
                "/download": self._download,
                "/api/settings": self._settings_get,
                "/api/fonts": self._fonts_get,
            }
            if route in table:
                table[route]()
                return
            if route in UI_ROUTES:
                self._send(200, "<!doctype html><title>CrossPoint mock</title>", "text/html")
                return
        if method == "POST":
            table = {
                "/upload": self._upload,
                "/mkdir": self._mkdir,
                "/rename": self._rename,
                "/move": self._move,
                "/delete": self._delete,
                "/api/settings": self._settings_post,
                "/api/fonts/upload": self._fonts_upload,
                "/api/fonts/delete": self._fonts_delete,
            }
            if route in table:
                table[route]()
                return
        if route in UNIMPLEMENTED_ROUTES.get(method, ()):
            self._read_body()
            self._send(501, "Not implemented by the mock device")
            return
        if method in DAV_METHODS:
            self._dav(method, url_path)
            return
        self._read_body()
        self._send(404, "404 Not Found\n\nURI: %s\n" % route)

    # ---- /api/status ------------------------------------------------------
    def _api_status(self) -> None:
        dev = self.device
        doc = {
            "version": dev.version,
            "firmwareFamily": dev.firmware_family,
            "pluginApi": 1,
            "pluginCapabilities": "catalog.lists,catalog.notices",
            "ip": "192.168.4.1" if dev.mode == "AP" else dev.host,
            "mode": dev.mode,
            "rssi": 0 if dev.mode == "AP" else -52,
            "freeHeap": 143212,
            "uptime": 734,
            "embeddedFonts": False,
            "device": dev.device,
            "serial": dev.serial,
        }
        if dev.status_override is not None:
            doc = dev.status_override
        self._send(200, json.dumps(doc), "application/json")

    # ---- /api/files -------------------------------------------------------
    def _api_files(self) -> None:
        dev = self.device
        norm = normalize_web_path(self._query().get("path", "/"))
        real, exists = dev._locate(norm)
        entries: List[Dict[str, Any]] = []
        if exists and real.is_dir():
            show_hidden = dev._show_hidden()
            # Reverse-sorted on purpose: the device returns raw directory
            # order, and a client must not rely on any ordering.
            for name in sorted(os.listdir(real), reverse=True):
                if is_system_name(name):
                    continue
                if is_dot_name(name) and not show_hidden:
                    continue
                child = real / name
                is_dir = child.is_dir()
                entries.append({
                    "name": name,
                    "size": 0 if is_dir else child.stat().st_size,
                    "isDirectory": is_dir,
                    "isEpub": (not is_dir) and name.lower().endswith(".epub"),
                })
        self._send_chunked(200, json.dumps(entries, separators=(",", ":")).encode("utf-8"),
                           "application/json")

    # ---- /download --------------------------------------------------------
    def _download(self) -> None:
        dev = self.device
        query = self._query()
        if "path" not in query:
            self._send(400, "Missing path")
            return
        norm = normalize_web_path(query["path"])
        if norm == "/":
            self._send(400, "Invalid path")
            return
        name = _basename(norm)
        if is_dot_name(name) or is_credential_store(norm):
            self._send(403, "Cannot access system files")
            return
        if is_system_name(name):
            self._send(403, "Cannot access protected items")
            return
        real, exists = dev._locate(norm)
        if not exists:
            self._send(404, "Item not found")
            return
        if real.is_dir():
            self._send(400, "Path is a directory")
            return
        try:
            data = real.read_bytes()
        except OSError:
            self._send(500, "Failed to open file")
            return
        ctype = "application/epub+zip" if real.name.lower().endswith(".epub") else "application/octet-stream"
        truncate = dev._take_truncate()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        # The device sends the name as raw UTF-8 bytes.
        raw_name = real.name.encode("utf-8").decode("latin-1")
        self.send_header("Content-Disposition", 'attachment; filename="%s"' % raw_name)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Connection", "close")
        if truncate is not None or len(data) <= 4096:
            self._done()
        self.end_headers()
        if truncate is not None:
            self.wfile.write(data[:truncate])
            self.wfile.flush()
            # A plain close (FIN): the device "just stops sending".
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            return
        for start in range(0, len(data), 4096):
            if start + 4096 >= len(data):
                self._done()
            self.wfile.write(data[start:start + 4096])
        self.wfile.flush()

    # ---- /upload ----------------------------------------------------------
    def _upload(self) -> None:
        dev = self.device
        query = self._query()
        body = self._read_body(upload=True)
        if body is None:
            # Connection lost mid-body: "Upload aborted"; nobody is listening.
            try:
                self._send(400, "Upload aborted")
            except OSError:
                pass
            return
        ctype = self.headers.get("Content-Type", "")
        files: List[Tuple[str, str, bytes]] = []
        if ctype.lower().startswith("multipart/form-data"):
            _fields, files = parse_multipart(ctype, body)
            boundary = re.search(r'boundary="?([^";]+)"?', ctype)
            if boundary is not None:
                delim = b"--" + boundary.group(1).encode("latin-1")
                if not body.startswith(delim + b"\r\n"):
                    dev.protocol_violations.append("multipart body does not start with the boundary")
                if not body.endswith(b"\r\n" + delim + b"--\r\n"):
                    dev.protocol_violations.append(
                        "multipart body does not end with the closing boundary (wrong Content-Length?)")
                if len(files) != 1:
                    dev.protocol_violations.append("upload has %d file parts, expected 1" % len(files))
        if not files:
            self._send(400, "Unknown error during upload")
            return
        _field, filename, data = files[0]
        if not safe_file_name(filename):
            self._send(400, "Invalid file name")
            return
        folder = normalize_web_path(query.get("path", "/"))
        target = normalize_web_path(folder + "/" + filename)
        if is_credential_store(target):
            self._send(400, "Cannot write protected items")
            return
        overwrite = query.get("overwrite", "") in ("1", "true")
        real, exists = dev._locate(target)
        if exists and not overwrite:
            self._send(400, "File already exists: %s" % filename)
            return
        if exists and real.is_dir():
            self._send(400, "A folder with this name already exists: %s" % filename)
            return
        parent_real, parent_exists = dev._locate(folder)
        if not parent_exists or not parent_real.is_dir():
            self._send(400, "Failed to create file on SD card")
            return
        if dev._disk_full and data:
            self._send(400, "Failed to write to SD card - disk may be full")
            return
        try:
            if exists:
                staging = real.with_name(real.name + ".part")
                staging.write_bytes(data)
                dev.staged_paths.append(staging.name)
                os.replace(staging, real)
            else:
                real.write_bytes(data)
        except OSError:
            self._send(400, "Failed to create file on SD card")
            return
        self._send(200, "File uploaded successfully: %s" % filename)

    # ---- /mkdir -----------------------------------------------------------
    def _mkdir(self) -> None:
        dev = self.device
        args = self._args(self._read_body())
        if "name" not in args:
            self._send(400, "Missing folder name")
            return
        name = args["name"]
        if name == "":
            self._send(400, "Folder name cannot be empty")
            return
        if not safe_file_name(name):
            self._send(400, "Invalid folder name")
            return
        if is_dot_name(name) or is_system_name(name):
            self._send(403, "Cannot create protected item")
            return
        parent = normalize_web_path(args.get("path", "/"))
        target = normalize_web_path(parent + "/" + name)
        real, exists = dev._locate(target)
        if exists:
            self._send(400, "Folder already exists")
            return
        if dev._disk_full:
            self._send(500, "Failed to create folder")
            return
        try:
            # SdFat mkdir with pFlag=true creates missing parents (INFERRED).
            os.makedirs(real)
        except OSError:
            self._send(500, "Failed to create folder")
            return
        self._send(200, "Folder created: %s" % name)

    # ---- /rename ----------------------------------------------------------
    def _rename(self) -> None:
        dev = self.device
        args = self._args(self._read_body())
        if "path" not in args or "name" not in args:
            self._send(400, "Missing path or new name")
            return
        norm = normalize_web_path(args["path"])
        if norm == "/":
            self._send(400, "Invalid path")
            return
        new_name = args["name"].strip()
        if new_name == "":
            self._send(400, "New name cannot be empty")
            return
        if "/" in new_name or "\\" in new_name:
            self._send(400, "Invalid file name")
            return
        if is_dot_name(new_name) or is_system_name(new_name):
            self._send(403, "Cannot rename to protected name")
            return
        old_name = _basename(norm)
        if is_dot_name(old_name) or is_system_name(old_name):
            self._send(403, "Cannot rename protected item")
            return
        target = normalize_web_path(_parent(norm) + "/" + new_name)
        if is_credential_store(norm) or is_credential_store(target):
            self._send(403, "Cannot move protected item")
            return
        real, exists = dev._locate(norm)
        if not exists:
            self._send(404, "Item not found")
            return
        if real.is_dir():
            self._send(400, "Only files can be renamed")
            return
        if new_name == real.name:
            self._send(200, "Name unchanged")
            return
        # The firmware compares the names exactly and then asks the card, which
        # ignores letter case: a rename that only changes case finds the file
        # itself and is refused (issue #26).
        _target_real, target_exists = dev._locate(target)
        if target_exists:
            self._send(409, "Target already exists")
            return
        try:
            os.rename(real, real.with_name(new_name))
        except OSError:
            self._send(500, "Failed to rename file")
            return
        self._send(200, "Renamed successfully")

    # ---- /move ------------------------------------------------------------
    def _move(self) -> None:
        dev = self.device
        args = self._args(self._read_body())
        if "path" not in args or "dest" not in args:
            self._send(400, "Missing path or destination")
            return
        norm = normalize_web_path(args["path"])
        if norm == "/":
            self._send(400, "Invalid path")
            return
        if args["dest"] == "":
            self._send(400, "Invalid destination")
            return
        dest = normalize_web_path(args["dest"])
        name = _basename(norm)
        if is_dot_name(name) or is_system_name(name) or is_credential_store(norm):
            self._send(403, "Cannot move protected item")
            return
        dest_name = _basename(dest)
        target = normalize_web_path(dest + "/" + name)
        if is_dot_name(dest_name) or is_system_name(dest_name) or is_credential_store(target):
            self._send(403, "Cannot move into protected folder")
            return
        real, exists = dev._locate(norm)
        if not exists:
            self._send(404, "Item not found")
            return
        if real.is_dir():
            self._send(400, "Only files can be moved")
            return
        dest_real, dest_exists = dev._locate(dest)
        if not dest_exists:
            self._send(404, "Destination not found")
            return
        if not dest_real.is_dir():
            self._send(400, "Destination is not a folder")
            return
        if dest_real == real.parent:
            self._send(200, "Already in destination")
            return
        target_real, target_exists = dev._locate(target)
        if target_exists:
            self._send(409, "Target already exists")
            return
        try:
            os.rename(real, dest_real / real.name)
        except OSError:
            self._send(500, "Failed to move file")
            return
        self._send(200, "Moved successfully")

    # ---- /delete ----------------------------------------------------------
    def _delete(self) -> None:
        dev = self.device
        args = self._args(self._read_body())
        has_path = "path" in args
        has_paths = "paths" in args
        if not has_path and not has_paths:
            self._send(400, "Missing `path` or `paths` argument")
            return
        if has_path and has_paths:
            self._send(400, "Provide either 'path' or 'paths', not both")
            return
        if has_path:
            targets = [args["path"]]
        else:
            try:
                parsed = json.loads(args["paths"])
            except ValueError:
                self._send(400, "Invalid paths format")
                return
            if not isinstance(parsed, list) or not parsed:
                self._send(400, "No paths provided")
                return
            targets = [str(item) for item in parsed]
        failures: List[str] = []
        for raw in targets:
            norm = normalize_web_path(raw)
            reason = self._delete_one(norm)
            if reason:
                failures.append("%s (%s); " % (norm, reason))
        if failures:
            self._send(500, "Failed to delete some items: " + "".join(failures))
        else:
            self._send(200, "All items deleted successfully")

    def _delete_one(self, norm: str) -> Optional[str]:
        dev = self.device
        if norm == "/":
            return "cannot delete root"
        if is_credential_store(norm) or is_system_name(_basename(norm)):
            return "protected file"
        real, exists = dev._locate(norm)
        if not exists:
            return "not found"
        try:
            if real.is_dir():
                if os.listdir(real):
                    return "folder not empty"
                os.rmdir(real)
            else:
                os.unlink(real)
        except OSError:
            return "deletion failed"
        return None

    # ---- /api/fonts --------------------------------------------------------
    def _font_dirs(self, family: str) -> List[pathlib.Path]:
        return [self.device.root / root / family for root in FONT_ROOTS
                if (self.device.root / root / family).is_dir()]

    def _fonts_get(self) -> None:
        dev = self.device
        families: List[Dict[str, Any]] = []
        seen = set()
        for root in FONT_ROOTS:
            base = dev.root / root
            if not base.is_dir():
                continue
            for name in sorted(os.listdir(base)):
                folder = base / name
                if not folder.is_dir() or name.lower() in seen:
                    continue
                files = [f for f in sorted(os.listdir(folder))
                         if f.lower().endswith((".cpfont", ".ttf", ".otf"))]
                if not files:
                    continue
                seen.add(name.lower())
                sizes = sorted({int(m.group(1)) for m in
                                (re.search(r"_(\d+)\.cpfont$", f) for f in files) if m})
                families.append({
                    "name": name, "sizes": sizes or [0],
                    "files": [{"name": f, "size": (folder / f).stat().st_size} for f in files]})
        body = {"maxFamilies": dev.max_font_families, "vectorFonts": dev.vector_fonts,
                "families": families}
        self._send_chunked(200, json.dumps(body, separators=(",", ":")).encode("utf-8"),
                           "application/json")

    def _fonts_upload(self) -> None:
        dev = self.device
        body = self._read_body(upload=True)
        if body is None:
            return
        ctype = self.headers.get("Content-Type", "")
        fields: Dict[str, str] = {}
        files: List[Tuple[str, str, bytes]] = []
        if ctype.lower().startswith("multipart/form-data"):
            fields, files = parse_multipart(ctype, body)
            if body.find(b'name="family"') > body.find(b'name="file"') >= 0:
                dev.protocol_violations.append("font upload: the family field must come before the file")
        bad = lambda: self._send(400, '{"error":"Invalid font file"}', "application/json")  # noqa: E731
        if len(files) != 1:
            bad()
            return
        _field, filename, data = files[0]
        family = fields.get("family", "")
        filename = filename.replace(" ", "_")
        stem, _, ext = filename.rpartition(".")
        ext = ext.lower()
        vector = dev.vector_fonts and ext in ("ttf", "otf")
        if not FONT_NAME_RE.match(family) or not FONT_NAME_RE.match(stem) \
                or not (ext == "cpfont" or vector):
            bad()
            return
        if len(seen_families(dev.root)) >= dev.max_font_families and not self._font_dirs(family):
            bad()
            return
        magic_ok = (data[:4] in (b"\x00\x01\x00\x00", b"OTTO", b"true") if vector
                    else data[:8] == b"CPFONT\0\0")
        if not magic_ok or dev._disk_full:
            bad()
            return
        existing = self._font_dirs(family)
        folder = existing[0] if existing else dev.root / FONT_ROOTS[0] / family
        folder.mkdir(parents=True, exist_ok=True)
        (folder / filename).write_bytes(data)       # replaces without asking, like the device
        self._send(200, '{"ok":true}', "application/json")

    def _fonts_delete(self) -> None:
        body = self._read_body() or b""
        try:
            family = json.loads(body.decode("utf-8")).get("family")
        except (ValueError, AttributeError):
            family = None
        if not isinstance(family, str):
            self._send(400, '{"error":"Invalid request"}', "application/json")
            return
        if not FONT_NAME_RE.match(family):
            self._send(500, '{"error":"Delete failed"}', "application/json")
            return
        for folder in self._font_dirs(family):
            shutil.rmtree(folder)
        self._send(200, '{"ok":true}', "application/json")      # also when it was not installed

    # ---- /api/settings ----------------------------------------------------
    def _settings_get(self) -> None:
        dev = self.device
        query = self._query()
        wanted = None
        # Firmware before 2.1.0 ignores ?keys= and sends every setting.
        old = tuple(int(n) for n in re.findall(r"\d+", dev.version)[:3]) < (2, 1, 0)
        if "keys" in query and not old:
            wanted = set(query["keys"].split(","))
        out = []
        for setting in dev.settings:
            if wanted is not None and setting.get("key") not in wanted:
                continue
            out.append({k: v for k, v in setting.items() if not k.startswith("_")})
        self._send_chunked(200, json.dumps(out, separators=(",", ":")).encode("utf-8"),
                           "application/json")

    def _settings_post(self) -> None:
        dev = self.device
        body = self._read_body()
        if not body:
            self._send(400, "Missing JSON body")
            return
        try:
            doc = json.loads(body.decode("utf-8"))
        except ValueError as exc:
            self._send(400, "Invalid JSON: %s" % exc)
            return
        if not isinstance(doc, dict):
            self._send(400, "Invalid JSON: not an object")
            return
        dev.settings_posts.append(doc)
        by_key = {s.get("key"): s for s in dev.settings}
        # Strings are validated first: one bad string rejects the whole request.
        for key, value in doc.items():
            setting = by_key.get(key)
            if setting is None or setting.get("type") != "string" or not isinstance(value, str):
                continue
            limit = int(setting.get("_maxLen", 128))
            if len(value.encode("utf-8")) > limit or "\x00" in value:
                self._send(400, "%s: at most %d bytes, no NUL" % (setting.get("name"), limit))
                return
        applied = 0
        for key, value in doc.items():
            setting = by_key.get(key)
            if setting is None:
                continue
            kind = setting.get("type")
            if kind == "string":
                if not isinstance(value, str):
                    continue
                if "hasPassword" in setting:
                    dev.secrets[key] = value
                    setting["hasPassword"] = bool(value)
                else:
                    setting["value"] = value
                applied += 1
                continue
            if isinstance(value, bool):
                value = int(value)
            if not isinstance(value, int):
                continue
            if kind == "toggle":
                setting["value"] = 1 if value else 0
                applied += 1
            elif kind == "enum":
                if 0 <= value < len(setting.get("options", [])):
                    setting["value"] = value
                    applied += 1
            elif kind == "value":
                if setting.get("min", value) <= value <= setting.get("max", value):
                    setting["value"] = value
                    applied += 1
        self._send(200, "Applied %d setting(s)" % applied)

    # ---- WebDAV -----------------------------------------------------------
    def _dav_path(self, raw: str) -> str:
        # Arduino urlDecode: '+' becomes a space (INFERRED, API section 9).
        return normalize_web_path(urllib.parse.unquote_plus(raw))

    def _dav(self, method: str, url_path: str) -> None:
        dev = self.device
        norm = self._dav_path(url_path)
        if method == "OPTIONS":
            self._read_body()
            self._send(200, "", headers={"DAV": "1", "Allow": DAV_ALLOW, "MS-Author-Via": "DAV"})
            return
        if dav_protected(norm):
            self._read_body()
            self._send(403, "Forbidden")
            return
        handler = getattr(self, "_dav_" + method.lower())
        handler(norm)

    def _dav_propfind(self, norm: str) -> None:
        dev = self.device
        self._read_body()
        real, exists = dev._locate(norm)
        if not exists:
            self._send(404, "Not Found")
            return
        depth = self.headers.get("Depth", "1").strip()
        rows = [self._dav_row(norm, real)]
        if real.is_dir() and depth != "0":
            for name in sorted(os.listdir(real), reverse=True):
                if name.lstrip(" ").startswith(".") or is_system_name(name):
                    continue
                rows.append(self._dav_row(normalize_web_path(norm + "/" + name), real / name))
        xml = ('<?xml version="1.0" encoding="utf-8"?>\n<D:multistatus xmlns:D="DAV:">\n'
               + "".join(rows) + "</D:multistatus>\n")
        self._send_chunked(207, xml.encode("utf-8"), 'application/xml; charset="utf-8"')

    def _dav_row(self, norm: str, real: pathlib.Path) -> str:
        href = _href_encode(norm)
        if real.is_dir():
            if not href.endswith("/"):
                href += "/"
            props = "<D:resourcetype><D:collection/></D:resourcetype>"
        else:
            props = ("<D:resourcetype/><D:getcontentlength>%d</D:getcontentlength>"
                     "<D:getcontenttype>%s</D:getcontenttype>" % (real.stat().st_size, _mime_for(real.name)))
        return ("<D:response><D:href>%s</D:href><D:propstat><D:prop>%s"
                "<D:getlastmodified>%s</D:getlastmodified></D:prop>"
                "<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>\n"
                % (href, props, FAKE_DATE))

    def _dav_get(self, norm: str) -> None:
        dev = self.device
        real, exists = dev._locate(norm)
        if not exists:
            self._send(404, "Not Found")
            return
        if real.is_dir():
            self._send(405, "Method Not Allowed")
            return
        self._send(200, real.read_bytes(), _mime_for(real.name))

    def _dav_head(self, norm: str) -> None:
        dev = self.device
        real, exists = dev._locate(norm)
        if not exists:
            self._send(404, "", head_only=True)
            return
        if real.is_dir():
            self._send(200, "", "text/html", head_only=True)
            return
        self._send(200, "", _mime_for(real.name), head_only=True, length=real.stat().st_size)

    def _dav_put(self, norm: str) -> None:
        dev = self.device
        body = self._read_body(upload=True)
        fail = "Write failed - incomplete upload or disk full"
        if body is None:
            return
        if norm == "/":
            self._send(500, fail)
            return
        real, exists = dev._locate(norm)
        parent_real, parent_exists = dev._locate(_parent(norm))
        if not parent_exists or not parent_real.is_dir() or (exists and real.is_dir()) or dev._disk_full:
            self._send(500, fail)
            return
        staging = real.with_name(real.name + ".davtmp")
        try:
            staging.write_bytes(body)
            dev.staged_paths.append(staging.name)
            os.replace(staging, real)
        except OSError:
            self._send(500, fail)
            return
        self._send(204 if exists else 201, "")

    def _dav_delete(self, norm: str) -> None:
        dev = self.device
        self._read_body()
        if norm == "/":
            self._send(403, "Cannot delete root")
            return
        real, exists = dev._locate(norm)
        if not exists:
            self._send(404, "Not Found")
            return
        try:
            if real.is_dir():
                if os.listdir(real):
                    self._send(409, "Directory not empty")
                    return
                os.rmdir(real)
            else:
                os.unlink(real)
        except OSError:
            self._send(500, "Delete failed")
            return
        self._send(204, "")

    def _dav_mkcol(self, norm: str) -> None:
        dev = self.device
        body = self._read_body()
        if body:
            self._send(415, "Unsupported Media Type")
            return
        real, exists = dev._locate(norm)
        if exists:
            self._send(405, "Already exists")
            return
        parent_real, parent_exists = dev._locate(_parent(norm))
        if not parent_exists or not parent_real.is_dir():
            self._send(409, "Parent directory does not exist")
            return
        if dev._disk_full:
            self._send(500, "Failed to create directory")
            return
        try:
            os.mkdir(real)
        except OSError:
            self._send(500, "Failed to create directory")
            return
        self._send(201, "")

    def _dav_destination(self) -> Optional[str]:
        raw = self.headers.get("Destination")
        if raw is None or raw.strip() == "":
            return None
        raw = raw.strip()
        if "://" in raw:
            raw = urllib.parse.urlsplit(raw).path
        return self._dav_path(raw)

    def _dav_move(self, norm: str) -> None:
        self._dav_move_or_copy(norm, copy=False)

    def _dav_copy(self, norm: str) -> None:
        self._dav_move_or_copy(norm, copy=True)

    def _dav_move_or_copy(self, norm: str, copy: bool) -> None:
        dev = self.device
        self._read_body()
        dest = self._dav_destination()
        if dest is None:
            self._send(400, "Missing Destination header")
            return
        if dav_protected(dest) or dest == "/" or norm == "/":
            self._send(403, "Forbidden")
            return
        real, exists = dev._locate(norm)
        if not exists:
            self._send(404, "Source not found")
            return
        if copy and real.is_dir():
            self._send(403, "Cannot copy directories")
            return
        parent_real, parent_exists = dev._locate(_parent(dest))
        if not parent_exists or not parent_real.is_dir():
            self._send(409, "Destination parent does not exist")
            return
        dest_real, dest_exists = dev._locate(dest)
        if dest_exists and dest_real == real and _basename(dest) == real.name:
            self._send(204, "")
            return
        replaced = False
        if dest_exists:
            # Also when the destination is the source under another letter case:
            # the firmware only recognises an exactly equal path (issue #26), so
            # with Overwrite T it removes the "destination", which is the source.
            overwrite = self.headers.get("Overwrite", "T").strip().upper() != "F"
            if not overwrite:
                self._send(412, "Destination exists and Overwrite is F")
                return
            try:
                if dest_real.is_dir():
                    os.rmdir(dest_real)
                else:
                    os.unlink(dest_real)
            except OSError:
                self._send(500, "Failed to remove destination")
                return
            replaced = True
        final = parent_real / _basename(dest)
        try:
            if copy:
                if dev._disk_full:
                    self._send(500, "Copy failed - disk full?")
                    return
                shutil.copyfile(real, final)
            else:
                os.rename(real, final)
        except OSError:
            self._send(500, "Copy failed - disk full?" if copy else "Move failed")
            return
        self._send(204 if replaced else 201, "")

    def _dav_lock(self, norm: str) -> None:
        self._read_body()
        token = "urn:uuid:dummy-lock-token"
        xml = ('<?xml version="1.0" encoding="utf-8"?>\n<D:prop xmlns:D="DAV:"><D:lockdiscovery>'
               "<D:activelock><D:locktype><D:write/></D:locktype><D:lockscope><D:exclusive/></D:lockscope>"
               "<D:depth>0</D:depth><D:locktoken><D:href>%s</D:href></D:locktoken>"
               "</D:activelock></D:lockdiscovery></D:prop>\n" % token)
        self._send(200, xml, 'application/xml; charset="utf-8"', headers={"Lock-Token": "<%s>" % token})

    def _dav_unlock(self, norm: str) -> None:
        self._read_body()
        self._send(204, "")


for _method in ("GET", "POST", "PATCH", "PROPPATCH") + DAV_METHODS:
    setattr(_Handler, "do_" + _method, _Handler._dispatch)


class _HttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        return


class MockDevice:
    """A fake CrossPoint Reader on 127.0.0.1 (see module docstring)."""

    host = "127.0.0.1"

    def __init__(self, root: Optional[Union[str, "os.PathLike[str]"]] = None, *,
                 version: str = "2.1.0", device: str = "X4",
                 firmware_family: str = "crosspoint", mode: str = "STA",
                 show_hidden: bool = False,
                 settings: Optional[List[Dict[str, Any]]] = None,
                 enable_udp: bool = True,
                 hostname: str = "CrossPoint-Reader-A1B2C3D4E5F6",
                 serial: str = "Not found") -> None:
        self._owns_root = root is None
        self._root_arg = root
        self.root = pathlib.Path(root) if root is not None else pathlib.Path()
        self.version = version
        self.device = device
        self.firmware_family = firmware_family
        self.mode = mode
        self.hostname = hostname
        self.serial = serial
        self.settings: List[Dict[str, Any]] = settings if settings is not None else default_settings()
        if show_hidden:
            for setting in self.settings:
                if setting.get("key") == "showHiddenFiles":
                    setting["value"] = 1
        self._force_show_hidden = show_hidden
        self.secrets: Dict[str, str] = {}
        #: font API: whether .ttf/.otf uploads are taken, and the family limit
        self.vector_fonts = False
        self.max_font_families = 128
        self.enable_udp = enable_udp
        self.port = 0
        self.udp_port = 0

        # Observability for tests.
        self.requests: List[Tuple[str, str]] = []
        self.request_headers: List[Tuple[str, str, Dict[str, str]]] = []
        self.settings_posts: List[Dict[str, Any]] = []
        self.staged_paths: List[str] = []
        self.udp_datagrams: List[bytes] = []
        self.max_concurrency = 0
        self.status_override: Optional[Any] = None
        #: things a real device (Arduino WebServer) would
        #: choke on, noticed while serving; a well-behaved client leaves it empty
        self.protocol_violations: List[str] = []
        #: bookkeeping for raw_reply_next(): bytes written, replies sent to the
        #: end, and replies the client stopped reading (it closed the socket)
        self.raw_bytes_sent = 0
        self.raw_replies_completed = 0
        self.raw_hangups = 0

        # Internal state.
        self._http_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._in_flight = 0
        self._faults: List[Dict[str, Any]] = []
        self._raw: List[Dict[str, Any]] = []
        self._delays: List[Dict[str, Any]] = []
        self._truncate_after: Optional[int] = None
        self._drop_upload_after: Optional[int] = None
        self._disk_full = False
        self._httpd: Optional[_HttpServer] = None
        self._threads: List[threading.Thread] = []
        self._stop = threading.Event()
        self._udp_sock: Optional[socket.socket] = None
        self._started = False

    # ---- lifecycle ----------------------------------------------------------
    def start(self) -> "MockDevice":
        if self._started:
            return self
        if self._owns_root:
            self.root = pathlib.Path(tempfile.mkdtemp(prefix="xpoint-mock-sd-"))
        self.root = pathlib.Path(os.path.realpath(self.root))
        self._stop.clear()
        handler = type("MockHandler", (_Handler,), {"device": self})
        self._httpd = _HttpServer((self.host, 0), handler)
        self.port = self._httpd.server_address[1]
        thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.01},
                                  name="mock-http", daemon=True)
        thread.start()
        self._threads.append(thread)
        if self.enable_udp:
            self._udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._udp_sock.bind((self.host, 0))
            self._udp_sock.settimeout(0.03)
            self.udp_port = self._udp_sock.getsockname()[1]
            thread = threading.Thread(target=self._udp_loop, name="mock-udp", daemon=True)
            thread.start()
            self._threads.append(thread)
        self._started = True
        return self

    def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        self._stop.set()
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        self._wake_listeners()
        for thread in self._threads:
            thread.join(timeout=3)
        self._threads = []
        if self._udp_sock is not None:
            self._udp_sock.close()
            self._udp_sock = None
        if self._owns_root:
            shutil.rmtree(self.root, ignore_errors=True)

    def _wake_listeners(self) -> None:
        """Nudge the UDP loop so stop() does not wait for a timeout."""
        if self._udp_sock is not None:
            waker = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                waker.sendto(b"", (self.host, self.udp_port))
            except OSError:
                pass
            finally:
                waker.close()

    def __enter__(self) -> "MockDevice":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    # ---- fault injection ------------------------------------------------------
    def fail_next(self, method: str, path_prefix: str, status: int, body: str = "", *, times: int = 1) -> None:
        """Answer the next matching request(s) with status/body.

        status 0 means: accept the connection and reset it without a reply.
        """
        with self._state_lock:
            self._faults.append({"method": method.upper(), "prefix": path_prefix,
                                 "status": status, "body": body, "times": times})

    def clear_faults(self) -> None:
        """Forget every fault from fail_next() and raw_reply_next() not used up."""
        with self._state_lock:
            del self._faults[:]
            del self._raw[:]
            del self._delays[:]

    def delay_reply_next(self, method: str, path_prefix: str, seconds: float, *, times: int = 1) -> None:
        """Do what the next matching request(s) ask, but answer ``seconds`` late.

        Like a reader busy with its SD card: the change is made, the reply
        takes its time. stop() cuts the wait short.
        """
        with self._state_lock:
            self._delays.append({"method": method.upper(), "prefix": path_prefix,
                                 "times": times, "seconds": seconds})

    def raw_reply_next(self, method: str, path_prefix: str, head: bytes, body: Any = (), *,
                       times: int = 1, delay: float = 0.0, limit: int = 64 * 1024 * 1024,
                       seconds: float = 20.0) -> None:
        """Answer the next matching request(s) the way a hostile responder would.

        ``head`` is written as is (status line and headers, ending in a blank
        line). ``body`` is an iterable of byte chunks, or a function returning
        one (needed with ``times`` > 1); it may never end. ``delay`` seconds
        pass before each chunk. For the safety of the test run the mock stops
        on its own after ``limit`` bytes or ``seconds`` seconds. Afterwards
        ``raw_bytes_sent``, ``raw_replies_completed`` and ``raw_hangups`` say
        how much of it the client was willing to take.
        """
        with self._state_lock:
            self._raw.append({"method": method.upper(), "prefix": path_prefix, "times": times,
                              "reply": (head, body, delay, limit, seconds)})

    def truncate_next_download(self, after_bytes: int) -> None:
        with self._state_lock:
            self._truncate_after = after_bytes

    def drop_next_upload(self, after_bytes: int) -> None:
        with self._state_lock:
            self._drop_upload_after = after_bytes

    def set_disk_full(self, full: bool) -> None:
        self._disk_full = bool(full)

    def add_file(self, remote_path: str, data: bytes = b"") -> pathlib.Path:
        real, _exists = self._locate(normalize_web_path(remote_path))
        real.parent.mkdir(parents=True, exist_ok=True)
        real.write_bytes(data)
        return real

    def add_dir(self, remote_path: str) -> pathlib.Path:
        real, _exists = self._locate(normalize_web_path(remote_path))
        real.mkdir(parents=True, exist_ok=True)
        return real

    def read_file(self, remote_path: str) -> bytes:
        real, exists = self._locate(normalize_web_path(remote_path))
        if not exists:
            raise FileNotFoundError(remote_path)
        return real.read_bytes()

    def exists(self, remote_path: str) -> bool:
        return self._locate(normalize_web_path(remote_path))[1]

    def tree(self) -> List[str]:
        """Every path on the fake card, sorted; folders end with '/'."""
        out: List[str] = []
        for base, dirs, files in os.walk(self.root):
            rel = pathlib.Path(base).relative_to(self.root).as_posix()
            prefix = "/" if rel == "." else "/" + rel + "/"
            out.extend(prefix + d + "/" for d in dirs)
            out.extend(prefix + f for f in files)
        return sorted(out)

    def changing_requests(self) -> List[Tuple[str, str]]:
        """Requests that could change the device (anything but reads)."""
        read_only = ("GET", "HEAD", "OPTIONS", "PROPFIND")
        return [(m, p) for (m, p) in self.requests if m not in read_only]

    def clear_requests(self) -> None:
        del self.requests[:]
        del self.request_headers[:]
        self.max_concurrency = 0

    # ---- helpers used by the handlers ---------------------------------------
    def _enter_request(self) -> None:
        with self._state_lock:
            self._in_flight += 1
            self.max_concurrency = max(self.max_concurrency, self._in_flight)

    def _leave_request(self) -> None:
        with self._state_lock:
            self._in_flight -= 1

    def _take_delay(self, method: str, raw_path: str) -> float:
        with self._state_lock:
            for entry in self._delays:
                if entry["method"] == method and raw_path.startswith(entry["prefix"]):
                    entry["times"] -= 1
                    if entry["times"] <= 0:
                        self._delays.remove(entry)
                    return float(entry["seconds"])
        return 0.0

    def _take_raw(self, method: str, raw_path: str) -> Optional[Tuple[Any, ...]]:
        with self._state_lock:
            for entry in self._raw:
                if entry["method"] == method and raw_path.startswith(entry["prefix"]):
                    entry["times"] -= 1
                    if entry["times"] <= 0:
                        self._raw.remove(entry)
                    return entry["reply"]
        return None

    def _take_fault(self, method: str, raw_path: str) -> Optional[Tuple[int, str]]:
        with self._state_lock:
            for fault in self._faults:
                if fault["method"] == method and raw_path.startswith(fault["prefix"]):
                    fault["times"] -= 1
                    if fault["times"] <= 0:
                        self._faults.remove(fault)
                    return fault["status"], fault["body"]
        return None

    def _take_truncate(self) -> Optional[int]:
        with self._state_lock:
            value, self._truncate_after = self._truncate_after, None
            return value

    def _take_drop_upload(self) -> Optional[int]:
        with self._state_lock:
            value, self._drop_upload_after = self._drop_upload_after, None
            return value

    def _show_hidden(self) -> bool:
        for setting in self.settings:
            if setting.get("key") == "showHiddenFiles":
                return bool(setting.get("value"))
        return self._force_show_hidden

    def _locate(self, norm: str) -> Tuple[pathlib.Path, bool]:
        """Map a normalised SD path to a real path, matching names like FAT.

        Never returns a path outside root.
        """
        cur = self.root
        missing = False
        for comp in _components(norm):
            if "\x00" in comp or "/" in comp or comp in ("..", "."):
                raise ValueError("bad component")
            if missing:
                cur = cur / comp
                continue
            try:
                names = os.listdir(cur)
            except OSError:
                names = []
            match = None
            if comp in names:
                match = comp
            else:
                low = comp.lower()
                for name in names:
                    if name.lower() == low:
                        match = name
                        break
            if match is None:
                missing = True
                cur = cur / comp
            else:
                cur = cur / match
        if not missing:
            resolved = os.path.realpath(cur)
            root = str(self.root)
            if resolved != root and not resolved.startswith(root + os.sep):
                return cur, False
        return cur, not missing

    # ---- UDP discovery --------------------------------------------------------
    def _udp_loop(self) -> None:
        sock = self._udp_sock
        assert sock is not None
        while not self._stop.is_set():
            try:
                data, addr = sock.recvfrom(64)
            except socket.timeout:
                continue
            except OSError:
                return
            if self._stop.is_set():
                return
            self.udp_datagrams.append(data)
            if data == b"hello":
                # 81 is the reader's WebSocket port; xpoint parses and ignores it
                reply = "crosspoint (on %s);81" % self.hostname
                try:
                    sock.sendto(reply.encode("utf-8"), addr)
                except OSError:
                    pass


if __name__ == "__main__":  # manual poking: python tests/mock_device.py
    with MockDevice() as mock:
        mock.add_file("/Books/Example.epub", b"not really an epub")
        print("HTTP  http://%s:%d/api/status" % (mock.host, mock.port))
        print("UDP   %s:%d" % (mock.host, mock.udp_port))
        print("SD    %s" % mock.root)
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
