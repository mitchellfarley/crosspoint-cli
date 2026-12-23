# CrossPoint Reader device API (as implemented by firmware 2.1.0)

This is the contract `xpoint` is built against. It was written by reading the
firmware source at tag `2.1.0` of
<https://github.com/crosspoint-reader/crosspoint-reader> (MIT). **No physical
device was available**, so nothing here has been confirmed on hardware.

How to read this document:

- **VERIFIED** means the behaviour is stated directly by the firmware source at
  the file and line range given (line numbers are for tag `2.1.0`).
- **INFERRED** means it follows from a library the firmware uses (Arduino-ESP32
  `WebServer`, `links2004/WebSockets` 2.7.3, SdFat) or from reasoning, and the
  library source was not read. Treat these as likely but unconfirmed.
- Paths under `src/…`, `lib/…`, `docs/…` refer to the firmware repository.

Upstream also ships its own endpoint reference, `docs/webserver-endpoints.md`.
This document agrees with it everywhere except where noted in
[section 14](#14-where-this-differs-from-the-upstream-endpoint-doc).

---

## 1. Overview

| Service | Transport | Port | Source |
|---|---|---|---|
| HTTP API, web UI, WebDAV | TCP | 80 | `src/network/CrossPointWebServer.h:81` |
| WebSocket upload | TCP | 81 | `src/network/CrossPointWebServer.h:82` |
| Discovery responder | UDP | 8134 | `src/network/CrossPointWebServer.cpp:126` |
| mDNS hostname `crosspoint.local` | UDP 5353 | – | `src/activities/network/CrossPointWebServerActivity.cpp:28,46-53` |

VERIFIED facts that shape the whole client:

- **The servers only exist while the device is on the File Transfer screen**
  (Join a Network, Create Hotspot, or Calibre Wireless). They are created in
  `CrossPointWebServer::begin()` and destroyed in `stop()`
  (`CrossPointWebServer.cpp:374-484`, `539-582`). When the device is asleep,
  reading, or on any other screen, connections are refused or time out.
- **No authentication, no TLS.** Plain HTTP on the local network. Every
  response carries permissive CORS headers (`enableCORS(true)`, line 425).
- **Single-threaded server.** One request is processed at a time
  (`handleClient()` loop, lines 584-617). A client must never issue requests in
  parallel.
- **No battery level, no free/total SD space, no file timestamps** are exposed
  by any endpoint. `GET /api/status` (section 3) is everything there is.
  WebDAV reports a constant fake date for every item
  (`WebDAVHandler.cpp:18`).
- **Route precedence.** A fixed route table is consulted first
  (`CrossPointWebServer.cpp:296-364`, registered at line 444); any request it
  does not match falls through to the WebDAV handler (registered at line 454),
  which claims every `OPTIONS, PROPFIND, GET, HEAD, PUT, DELETE, MKCOL, MOVE,
  COPY, LOCK, UNLOCK` request (`WebDAVHandler.cpp:23-42`). Anything left
  (for example `POST` to an unknown path) gets `404 text/plain`
  `404 Not Found\n\nURI: <uri>\n` (lines 710-721).
- Two network modes (`CrossPointWebServerActivity.cpp:195-304`):
  - **STA** – device joins existing Wi-Fi. Wi-Fi hostname is
    `CrossPoint-Reader-<12 hex MAC>` (`WifiSelectionActivity.cpp:478-485`).
  - **AP** – device creates an **open** hotspot, SSID `CrossPoint-Reader`,
    channel 1, max 4 clients (`CrossPointWebServerActivity.cpp:26-30`), IP
    normally `192.168.4.1` (INFERRED: ESP32 soft-AP default). A wildcard DNS
    server answers every name with the device IP (lines 294-297). In AP mode a
    `GET`/`HEAD` whose `Host` header is a "foreign" domain is answered
    `302 Location: http://<AP IP>/` (`CrossPointWebServer.cpp:432-440`); a Host
    that is an IP address, a `.local` name or a single-label name is not
    redirected (`src/util/UrlUtils.cpp:107-`). Always connect by IP or
    `crosspoint.local`.

### 1.1 Path handling common to all HTTP API endpoints

VERIFIED (`CrossPointWebServer.cpp:169-185`, `lib/FsHelpers/FsHelpers.cpp:42-`):
`normalizeWebPath` is applied to every `path`/`dest` parameter:

- empty or `/` → `/`
- split on `/`, drop empty components, resolve `..` by popping (never above root)
- result always starts with `/` and has no trailing `/`

Paths are UTF-8 byte strings. The SD card is FAT, so names are
case-insensitive (VERIFIED as an assumption the firmware itself makes:
`ProtectedPaths.h:61`). INFERRED: FAT-illegal characters
(`\ / : * ? " < > |`, control characters) and names ending in `.` or space
cannot be created; the client must reject them before sending.

### 1.2 Hidden and protected names

| Rule | Where applied | Source |
|---|---|---|
| **Credential stores**: any path that canonicalises (case-insensitively, prefix match) to `/.crosspoint/wifi.json`, `/.crosspoint/opds.json`, `/.crosspoint/koreader.json`, or uses an 8.3 short alias (`NAME~1`) in its first two components | download, upload, rename, move, delete, WebSocket upload, all WebDAV | `src/network/ProtectedPaths.h:15-65` |
| **System items**: exact names `System Volume Information`, `XTCache` | hidden from listings; cannot be downloaded, created, renamed, moved, deleted | `lib/FsHelpers/HiddenItems.h:5` |
| **Dot names** (start with `.`) | see per-endpoint table below | `CrossPointWebServer.cpp:187-197` |

Dot-name behaviour per operation (VERIFIED):

| Operation | Dot-named item |
|---|---|
| `GET /api/files` | omitted unless device setting `showHiddenFiles` is on (lines 808-819) |
| `GET /download` | `403` if the **last** path component starts with `.` (line 926). Files inside a dot-folder are downloadable. |
| `POST /upload`, WebSocket upload | **allowed** (only credential stores are refused; lines 1064, 3136) |
| `POST /mkdir` | `403` (line 1239) |
| `POST /rename` | `403` for a dot source or dot new name (lines 1296-1305) |
| `POST /move` | `403` for a dot source or dot destination folder (lines 1381-1391) |
| `POST /delete` | **allowed** (lines 1515-1534) |
| WebDAV (all methods) | `403` if **any** path component starts with `.` (after skipping leading spaces) or is a system item (`WebDAVHandler.cpp:788-820`) |

---

## 2. Discovery

### 2.1 UDP "hello" (preferred)

VERIFIED (`CrossPointWebServer.cpp:126`, `621-661`):

- Device binds UDP `0.0.0.0:8134` while the web server runs.
- Request: a datagram whose payload is **exactly** the 5 bytes `hello`
  (no newline, no NUL; the receive buffer is 16 bytes and the compare is
  `strcmp`). Anything else is silently ignored.
- Reply, sent to the sender's address and port:

  ```text
  crosspoint (on <hostname>);<wsPort>
  ```

  Example in STA mode: `crosspoint (on CrossPoint-Reader-A1B2C3D4E5F6);81`.
  `<hostname>` is `WiFi.getHostname()`, falling back to `crosspoint`.
  `<wsPort>` is the WebSocket port (81). The HTTP port is not in the reply;
  it is always 80.
- The device's IP is the **source address of the reply datagram**.
- The responder is closed temporarily while a plugin `/api/fetch` download
  runs (`suspendTransferServices`, lines 486-496), so a missing reply does not
  prove the device is absent.

Client recipe: send `hello` to `255.255.255.255:8134` (socket option
`SO_BROADCAST`), collect replies for ~2–3 s, parse with
`^crosspoint \(on (.*)\);(\d+)$`.

### 2.2 mDNS

VERIFIED: `MDNS.begin("crosspoint")` in both modes
(`CrossPointWebServerActivity.cpp:28,46-53,234,290`;
`CalibreConnectActivity.cpp:16,79`). The device therefore answers
`crosspoint.local` → its IP. **No DNS-SD service is advertised** (there is no
`MDNS.addService` call anywhere in `src/network` or
`src/activities/network`), so browsing for `_http._tcp` finds nothing; only
hostname resolution works. Two readers on one network would both claim
`crosspoint.local` (INFERRED: the mDNS library may rename one).

### 2.3 Hotspot fallback

In AP mode the device is at the soft-AP gateway address, normally
`192.168.4.1` (INFERRED default; the device prints the real IP on screen).

### 2.4 Confirming a candidate

`GET http://<ip>/api/status` and require HTTP 200 with a JSON object
containing a string `version`. Stock firmware also has
`"firmwareFamily": "crosspoint"`.

---

## 3. `GET /api/status`

VERIFIED: `CrossPointWebServer.cpp:723-785`. No parameters needed.

Response `200 application/json` (one JSON object, built in memory, has
`Content-Length`):

```json
{
  "version": "2.1.0",
  "firmwareFamily": "crosspoint",
  "pluginApi": 1,
  "pluginCapabilities": "catalog.lists,catalog.notices",
  "ip": "192.168.1.50",
  "mode": "STA",
  "rssi": -52,
  "freeHeap": 143212,
  "uptime": 734,
  "embeddedFonts": false,
  "device": "X4",
  "serial": "Not found"
}
```

| Field | Type | Notes |
|---|---|---|
| `version` | string | `CROSSPOINT_VERSION`. Release: `2.1.0`. Release candidate: `2.1.0-rc+<7 hex>`. Other builds: `2.1.0-slim`, or a dev string containing branch and short SHA (`platformio.ini:321-360`). Parse leniently: `^(\d+)\.(\d+)\.(\d+)`. |
| `firmwareFamily` | string | `crosspoint` on stock firmware (`src/util/FirmwareIdentity.h`). Forks may differ. |
| `pluginApi`, `pluginCapabilities` | number, string | Plugin compatibility; not used by the CLI. |
| `ip` | string | Soft-AP IP in AP mode, station IP otherwise. |
| `mode` | string | `"STA"` or `"AP"`. |
| `rssi` | number | dBm; `0` in AP mode. |
| `freeHeap` | number | Free RAM in bytes. **Not** SD-card space. |
| `uptime` | number | Seconds since boot. |
| `embeddedFonts` | boolean | True on boards that can render fonts embedded in EPUBs. |
| `device` | string | `"X3"` or `"X4"` on the combined X3/X4 build; on other boards the board's display name from the hardware SDK (`BoardConfig::ACTIVE.name`). **The exact strings for non-X3/X4 boards could not be verified** (they live in a git submodule that was not read). |
| `serial` | string | Factory serial from eFuse, or the literal `"Not found"`. |
| `deviceId` | string | Only when called as `/api/status?plugin=<name>`; 64 hex chars. Not used. |

Not available anywhere: battery, SD free/total space, clock, current book.

---

## 4. File listing: `GET /api/files`

VERIFIED: `CrossPointWebServer.cpp:787-882`.

| Query parameter | Required | Default | Meaning |
|---|---|---|---|
| `path` | no | `/` | Directory to list (normalised per 1.1) |

The web UI adds a cache-buster `&_=<ms>`; it is ignored by the device.

Response: **always `200 application/json`**, chunked transfer encoding
(no `Content-Length`), a JSON array in directory order (unsorted):

```json
[
  {"name":"MyBook.epub","size":1234567,"isDirectory":false,"isEpub":true},
  {"name":"Notes","size":0,"isDirectory":true,"isEpub":false}
]
```

- `size` is bytes for files, `0` for directories. `isEpub` is true for a
  case-insensitive `.epub` extension.
- **A path that does not exist, or that is a file, also returns `200` with
  `[]`** (the scan logs and returns, lines 788-798, after the `200` has been
  sent at line 859). A client cannot tell "empty folder" from "no such
  folder" from this call alone; check the parent listing.
- Not recursive. No pagination. An entry whose JSON cannot be built (out of
  memory) is silently skipped (lines 871-874).
- Names longer than 499 bytes are truncated (buffer at line 803).
- Hidden rules: section 1.2.

---

## 5. Download: `GET /download`

VERIFIED: `CrossPointWebServer.cpp:884-969`.

| Query parameter | Required | Meaning |
|---|---|---|
| `path` | yes | File to download |

Success: `200`, `Content-Length: <file size>`,
`Content-Disposition: attachment; filename="<name>"`,
`Content-Type: application/epub+zip` for `.epub`, otherwise
`application/octet-stream`. Body is the raw file, streamed in 4096-byte
chunks. No `Range` support (INFERRED: the handler never reads a Range
header), so interrupted downloads restart from zero.

| Status | Body (`text/plain`) | Cause |
|---|---|---|
| 400 | `Missing path` | no `path` |
| 400 | `Invalid path` | path is `/` or empty |
| 403 | `Cannot access system files` | last component starts with `.`, or credential store |
| 403 | `Cannot access protected items` | system item |
| 404 | `Item not found` | does not exist |
| 400 | `Path is a directory` | directories cannot be downloaded |
| 500 | `Failed to open file` | SD error |

If the SD read or the socket fails mid-stream the device just stops sending;
the client sees a short body. **Always compare bytes received with
`Content-Length`.**

Alternative: WebDAV `GET /<path>` (section 9) returns the same bytes, but
cannot reach SD paths that collide with a route-table path (`/files`,
`/settings`, `/fonts`, `/plugins`, `/download`, `/plugin`, `/plugins-run`,
`/api/...`, `/js/...`, `/assets/...`, and `/` itself). Use `/download`.

---

## 6. Upload

Three upload methods exist. All write into an **existing** directory
(INFERRED: none of them creates missing parent folders; WebDAV PUT checks
this explicitly and fails).

| Method | Overwrite | Atomic replace | Rejects before body is sent |
|---|---|---|---|
| `POST /upload` (multipart) | opt-in `overwrite=1` | yes (`<name>.part`) | no |
| WebSocket port 81 | never | n/a | yes (`ERROR:` reply to `START`) |
| WebDAV `PUT` | always | yes (`<name>.davtmp`) | no |

No size limit is enforced by the firmware. Practical limits: FAT32's 4 GiB
file limit (INFERRED), and for WebSocket the size is parsed with a 32-bit
`toInt()` (line 3127), so keep files under 2 GiB.

After a successful upload by any method the device clears that book's reading
cache and, for `.epub/.txt/.md/.xtc`, marks the Library index stale
(lines 1186-1192, 3235-3240; `WebDAVHandler.cpp:406-408`).

### 6.1 `POST /upload` (HTTP multipart)

VERIFIED: `CrossPointWebServer.cpp:327`, `1013-1218`; header
`CrossPointWebServer.h:36-50`.

Query parameters (they **must** be in the URL, not in the form body, because
form fields are not available until the file part has been consumed; comment
at lines 1049-1051):

| Parameter | Required | Default | Meaning |
|---|---|---|---|
| `path` | no | `/` | Destination directory |
| `overwrite` | no | off | Exactly `1` or `true` replaces an existing file (line 1073) |

Request body: `multipart/form-data` with one file part. The web UI names the
part `file` (`FilesPage.html:3466-3472`). The file name comes from the part's
`filename`. Wire format to send:

```http
POST /upload?path=%2FBooks&overwrite=1 HTTP/1.1
Host: 192.168.1.50
Content-Type: multipart/form-data; boundary=----xpoint7MA4YWxkTrZu0gW
Content-Length: <exact total body length>
Connection: close

------xpoint7MA4YWxkTrZu0gW\r\n
Content-Disposition: form-data; name="file"; filename="My Book.epub"\r\n
Content-Type: application/octet-stream\r\n
\r\n
<file bytes>\r\n
------xpoint7MA4YWxkTrZu0gW--\r\n
```

INFERRED (Arduino `WebServer` multipart parser): `Content-Length` is
required, chunked request bodies are not supported, `Expect: 100-continue`
must not be sent, and the `filename` is taken as raw UTF-8 bytes between the
quotes (so a `"` in a name cannot be represented; reject such names).

File-name rule (VERIFIED, `FsHelpers.cpp:207-209`): non-empty, contains no
`/` or `\`, and is not `.` or `..`.

Device behaviour (VERIFIED):

1. If the target exists and `overwrite` is not set → error
   `File already exists: <name>`; nothing is written.
2. If the target exists, `overwrite` is set, and the target is a folder →
   error `A folder with this name already exists: <name>`.
3. With `overwrite`, data goes to `<dest>.part`; on completion the original
   is replaced (`Storage.replaceFile`). A failed upload leaves the original
   untouched. The card needs room for both copies.
4. Without a collision, data is written straight to the destination and the
   partial file is removed on failure or abort.
5. Pressing Back on the device during an upload drops the TCP connection
   (lines 516-521, `CrossPointWebServerActivity.cpp:311-321`).

**The response is only sent after the whole body has been received**, even
when the device rejected the file at the first byte. Check for collisions
with `GET /api/files` *before* uploading large files.

| Status | Body (`text/plain`) | Cause |
|---|---|---|
| 200 | `File uploaded successfully: <name>` | success |
| 400 | `Invalid file name` | unsafe filename |
| 400 | `Cannot write protected items` | credential store |
| 400 | `File already exists: <name>` | collision without `overwrite` |
| 400 | `A folder with this name already exists: <name>` | collision with a folder |
| 400 | `Failed to create file on SD card` | cannot open (missing parent folder, bad name, card error) |
| 400 | `Failed to write to SD card - disk may be full` | write error |
| 400 | `Failed to write final data to SD card` | flush/close error |
| 400 | `Failed to replace the existing file` | replace failed, original kept |
| 400 | `Replace failed; the new file is kept as <name>.part` | replace failed after original was removed |
| 400 | `Upload aborted` | connection lost mid-body |
| 400 | `Unknown error during upload` | POST without a file part |
| 400 | a translated "memory error" string | out of memory for the 4 KB buffer |

Note every failure is **400**, never 409/507.

### 6.2 WebSocket upload (port 81)

VERIFIED: `CrossPointWebServer.cpp:128-167`, `459-466`, `523-537`,
`3061-3251`; client side `FilesPage.html:2694-2700`, `3349-3462`;
`platformio.ini:49-51,193`.

Connect to `ws://<host>:81/` (the web UI uses path `/` and no subprotocol).
INFERRED (RFC 6455 and the `links2004/WebSockets` library): standard
handshake with `Sec-WebSocket-Version: 13`; client frames must be masked;
no extensions.

Message sequence:

```text
C→S  TEXT    START:<filename>:<size>:<path>
S→C  TEXT    READY                         (or ERROR:<message>, or DONE if size is 0)
C→S  BINARY  <chunk>                       (repeat; web UI uses 4096-byte chunks)
S→C  TEXT    PROGRESS:<received>:<total>   (each time ≥ 65536 new bytes arrived, and at the end)
S→C  TEXT    DONE                          (after exactly <size> bytes)
```

`START` parsing (lines 3104-3128):

- `<filename>` is everything between `START:` and the next `:` – so the file
  name **must not contain `:`**. It must pass the same safe-name rule as 6.1.
- `<size>` is decimal digits, optional leading `+`.
- `<path>` is everything after the second colon (may itself contain `:`),
  normalised per 1.1. It is the destination **directory**.

Rules:

- **Never overwrites.** An existing target gives
  `ERROR:File already exists: <name>` in reply to `START`.
- **One upload at a time for the whole device** (global state). A `START`
  while any upload is active gives `ERROR:Upload already in progress`.
- Size 0: the device creates the empty file and replies `DONE` directly,
  with no `READY`.
- The device writes each binary frame straight to the SD card. Sending more
  than `<size>` bytes aborts and deletes the file (`ERROR:Upload overflow`).
- On disconnect, error, or server stop the partial file is deleted.
- At most **2** WebSocket connections; a third is closed without reply.
- A connection that sends nothing for **120 s** is closed (which also
  deletes its unfinished upload).
- After `ERROR:` the connection stays open; the client should close it.
- Text messages that do not start with `START:` are ignored.

| Server message | Cause |
|---|---|
| `ERROR:Upload already in progress` | another upload is active |
| `ERROR:Invalid file name` | unsafe filename |
| `ERROR:Invalid START format` | fewer than two colons after `START:`, or bad size token |
| `ERROR:Cannot write protected items` | credential store |
| `ERROR:File already exists: <name>` | collision |
| `ERROR:Failed to create file` | cannot open (missing folder, card error) |
| `ERROR:No upload in progress` | binary frame without an accepted `START` |
| `ERROR:Upload overflow` | more bytes than declared |
| `ERROR:Write failed - disk full?` | SD write error |

The web UI tries WebSocket first and falls back to `POST /upload` only when
the WebSocket connection cannot be opened (`FilesPage.html:3546`,
`3757-3777`). The WebSocket server is briefly shut down while a plugin
`/api/fetch` download runs (lines 486-496).

INFERRED: maximum frame payload is limited by the WebSockets library
(16 KiB on ESP32 by default). Stay at 4096 bytes like the web UI.

### 6.3 WebDAV `PUT`

See section 9. `PUT /<url-encoded path>` with a raw body and
`Content-Length`. Always overwrites.

---

## 7. Create, rename, move, delete (HTTP API)

All four are `POST`. Parameters may be sent as
`application/x-www-form-urlencoded` (what upstream's curl examples and the
web UI's delete use) or `multipart/form-data` fields (what the web UI uses
for mkdir/rename/move; `FilesPage.html:2522-2527`, `3886-3891`, `3943-3948`,
`4053-4058`). All replies are `text/plain`.

### 7.1 `POST /mkdir`

VERIFIED: `CrossPointWebServer.cpp:1220-1272`.

| Field | Required | Default | Meaning |
|---|---|---|---|
| `name` | yes | – | New folder name: one path component |
| `path` | no | `/` | Parent folder |

| Status | Body | Cause |
|---|---|---|
| 200 | `Folder created: <name>` | success |
| 400 | `Missing folder name` | no `name` |
| 400 | `Folder name cannot be empty` | |
| 400 | `Invalid folder name` | contains `/` or `\`, or is `.`/`..` |
| 403 | `Cannot create protected item` | dot name or system item |
| 400 | `Folder already exists` | **any** item (file or folder) has that path |
| 500 | `Failed to create folder` | SD error |

INFERRED: `Storage.mkdir` is called with its default `pFlag = true`
(`lib/hal/HalStorage.h:58`), which in SdFat creates missing parents. Do not
rely on it; create parents one level at a time.

### 7.2 `POST /rename` (files only)

VERIFIED: `CrossPointWebServer.cpp:1274-1360`.

| Field | Required | Meaning |
|---|---|---|
| `path` | yes | Existing file |
| `name` | yes | New name in the same folder (whitespace-trimmed) |

| Status | Body | Cause |
|---|---|---|
| 200 | `Renamed successfully` | success |
| 200 | `Name unchanged` | new name equals old name |
| 400 | `Missing path or new name` / `Invalid path` / `New name cannot be empty` / `Invalid file name` | bad input (`Invalid file name` = contains `/` or `\`) |
| 403 | `Cannot rename to protected name` / `Cannot rename protected item` / `Cannot move protected item` | dot names, system items, credential stores |
| 404 | `Item not found` | |
| 400 | `Only files can be renamed` | source is a folder |
| 409 | `Target already exists` | never overwrites |
| 500 | `Failed to open file` / `Failed to rename file` | SD error |

The device also moves the book's cache, clippings and bookmarks
(`ClippingStore::moveBook`).

### 7.3 `POST /move` (files only)

VERIFIED: `CrossPointWebServer.cpp:1362-1459`.

| Field | Required | Meaning |
|---|---|---|
| `path` | yes | Existing file |
| `dest` | yes | Existing destination **folder**; the file keeps its name |

| Status | Body | Cause |
|---|---|---|
| 200 | `Moved successfully` | success |
| 200 | `Already in destination` | |
| 400 | `Missing path or destination` / `Invalid path` / `Invalid destination` | bad input |
| 403 | `Cannot move protected item` / `Cannot move into protected folder` | protected names |
| 404 | `Item not found` / `Destination not found` | |
| 400 | `Only files can be moved` / `Destination is not a folder` | |
| 409 | `Target already exists` | never overwrites |
| 500 | `Failed to open file` / `Failed to move file` | SD error |

There is no HTTP-API way to rename or move a **folder**, or to move and
rename in one step. WebDAV `MOVE` (section 9) does both.

### 7.4 `POST /delete`

VERIFIED: `CrossPointWebServer.cpp:1461-1575`.

| Field | Meaning |
|---|---|
| `path` | One path to delete, **or** |
| `paths` | A JSON array of path strings, e.g. `["/Books/a.epub","/Old"]` |

Exactly one of the two must be present.

- Files are deleted together with their reading cache and clippings.
- **Folders must be empty** (there is no recursive delete). A folder that
  only contains hidden items the listing does not show is still "not empty".
- Root, credential stores and system items are refused. Dot-named items
  *can* be deleted.

| Status | Body | Cause |
|---|---|---|
| 200 | `All items deleted successfully` | every path deleted |
| 400 | ``Missing `path` or `paths` argument`` | |
| 400 | `Provide either 'path' or 'paths', not both` | |
| 400 | `Invalid paths format` | `paths` is not valid JSON |
| 400 | `No paths provided` | not an array, or empty |
| 500 | `Failed to delete some items: <path> (<reason>); <path> (<reason>); ` | one or more failed; **the others were deleted** |

`<reason>` is one of `cannot delete root`, `protected file`, `not found`,
`folder not empty`, `deletion failed`. Note "not found" is reported as 500,
not 404.

---

## 8. Settings

### 8.1 `GET /api/settings`

VERIFIED: `CrossPointWebServer.cpp:1582-1687`; setting definitions in
`src/SettingsList.cpp`.

Optional query `keys=a,b,c` (comma-separated, no spaces) returns only those
keys; unknown keys are ignored.

Response `200 application/json`, chunked, a JSON array:

```json
[
  {"key":"sleepScreen","name":"Sleep Screen","category":"Display","type":"enum","value":0,"options":["Dark","Light","Custom","Cover"]},
  {"key":"showHiddenFiles","name":"Show Hidden Files","category":"System","type":"toggle","value":0},
  {"key":"sleepTimeoutMinutes","name":"Time to Auto-Sleep","category":"System","type":"value","value":10,"min":1,"max":30,"step":1},
  {"key":"koServerUrl","name":"Sync Server URL","category":"CrossPoint Sync","type":"string","value":"https://example.org"},
  {"key":"koPassword","name":"CrossPoint Password","category":"CrossPoint Sync","type":"string","value":null,"hasPassword":true}
]
```

(The keys above exist in 2.1.0 (`src/SettingsList.cpp:94-97,209-213,247-268`),
but the option labels, ranges and category labels shown are illustrative;
the real ones come from the device at run time. `name`, `category` and
option labels are translated into the device's UI language.)

| `type` | Fields | Meaning of `value` |
|---|---|---|
| `toggle` | `value` | `0` or `1` |
| `enum` | `value`, `options` (array of labels) | zero-based **index** into `options` |
| `value` | `value`, `min`, `max`, `step` | integer |
| `string` | `value`; secret strings have `value: null` plus `hasPassword` | text |

`category` is absent for settings that have no group. Settings for hardware
the board lacks are not listed. About 80 settings exist in 2.1.0.

### 8.2 `POST /api/settings`

VERIFIED: `CrossPointWebServer.cpp:1689-1779`.

Body: a JSON object mapping keys to new values, sent with
`Content-Type: application/json` (`SettingsPage.html:349-351`). Partial
updates are fine.

```json
{"sleepTimeoutMinutes": 15, "showHiddenFiles": 1}
```

- `toggle`: any truthy integer → 1, else 0.
- `enum`: integer index; **out-of-range values are silently ignored**.
- `value`: integer; values outside `min..max` are silently ignored
  (`step` is not enforced).
- `string`: text; too long → whole request rejected before anything changes.
- Unknown keys are silently ignored.

| Status | Body (`text/plain`) | Cause |
|---|---|---|
| 200 | `Applied <n> setting(s)` | `<n>` = number of keys actually applied |
| 400 | `Missing JSON body` | no body |
| 400 | `Invalid JSON: <reason>` | parse error |
| 400 | `<setting name>: at most <n> bytes, no NUL` | string too long |

Because bad values are dropped silently, a client must compare `<n>` with
the number of keys it sent, and/or re-read the settings.

Settings are saved to the SD card immediately. INFERRED: some settings only
take visible effect after leaving the File Transfer screen.

---

## 9. WebDAV (port 80, rooted at `/`)

VERIFIED: `src/network/WebDAVHandler.cpp` (whole file, 852 lines);
registration and collected headers `CrossPointWebServer.cpp:448-455`.

The DAV namespace root is the SD-card root: URL path `/Books/a.epub` is SD
path `/Books/a.epub`. The request URI is URL-decoded then normalised
(lines 711-728). INFERRED: Arduino's `urlDecode` turns `+` into a space, so
a literal `+` in a name must be sent as `%2B`.

Protection: every method returns `403` (`Forbidden`) if any path component
starts with `.`, is a system item, or the path is a credential store
(lines 788-820).

| Method | Behaviour | Success | Errors |
|---|---|---|---|
| `OPTIONS` | Headers `DAV: 1`, `Allow: OPTIONS, GET, HEAD, PUT, DELETE, PROPFIND, MKCOL, MOVE, COPY, LOCK, UNLOCK`, `MS-Author-Via: DAV` (lines 156-164) | 200 | – |
| `PROPFIND` | `Depth: 0` or `1` (missing or `infinity` is treated as 1). Body ignored. Lists dot/system children never (regardless of `showHiddenFiles`). (lines 168-296) | 207 `application/xml; charset="utf-8"`, chunked | 403; 404 `Not Found`; 500 `Failed to open` |
| `GET` | File bytes with `Content-Length` and a MIME type by extension (lines 300-350, 836-852). Only reached for paths not in the route table. | 200 | 403; 404 `Not Found`; 405 `Method Not Allowed` for a folder; 500 |
| `HEAD` | `Content-Length` for files; folders give 200 `text/html` (lines 354-384). **Not shadowed by the route table**, which only has GET/POST entries. | 200 | 403; 404; 500 (empty bodies) |
| `PUT` | Streams body to `<path>.davtmp`, then replaces `<path>`. Parent folder must exist. Target must not be a folder. **Always overwrites.** (lines 49-111, 388-411) | 201 created / 204 replaced | 403; 500 `Write failed - incomplete upload or disk full` (also used for missing parent and folder target) |
| `DELETE` | File, or **empty** folder (lines 415-463) | 204 | 403 (`Cannot delete root` or `Forbidden`); 404; 409 `Directory not empty`; 500 |
| `MKCOL` | Parent must exist; request must have no body (lines 467-503) | 201 | 403; 415; 405 `Already exists`; 409 `Parent directory does not exist`; 500 |
| `MOVE` | Header `Destination: <absolute URL or path>`, optional `Overwrite: T|F` (**default T**). Works for files **and folders** (it calls `ClippingStore::moveBook`, which handles directory trees: `src/ClippingStore.cpp:666-691`). Destination parent must exist. (lines 507-576) | 201 new / 204 replaced or same path | 400 `Missing Destination header`; 403; 404 `Source not found`; 409 `Destination parent does not exist`; 412 `Destination exists and Overwrite is F`; 500 |
| `COPY` | Files only; same headers as MOVE (lines 580-677) | 201 / 204 | 403 `Cannot copy directories`; 404; 409; 412; 500 `Copy failed - disk full?` |
| `LOCK` / `UNLOCK` | Dummy: fixed token `urn:uuid:dummy-lock-token`; nothing is locked (lines 681-707) | 200 / 204 | – |

PROPFIND response shape (one `<D:response>` per item; the first is the
requested resource itself):

```xml
<?xml version="1.0" encoding="utf-8"?>
<D:multistatus xmlns:D="DAV:">
<D:response><D:href>/Books/</D:href><D:propstat><D:prop><D:resourcetype><D:collection/></D:resourcetype><D:getlastmodified>Thu, 01 Jan 2024 00:00:00 GMT</D:getlastmodified></D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>
<D:response><D:href>/Books/My%20Book.epub</D:href><D:propstat><D:prop><D:resourcetype/><D:getcontentlength>1234567</D:getcontentlength><D:getcontenttype>application/epub+zip</D:getcontenttype><D:getlastmodified>Thu, 01 Jan 2024 00:00:00 GMT</D:getlastmodified></D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>
</D:multistatus>
```

`href` encoding is partial: only space, `%`, `#`, `?`, `&` and bytes > 127
are percent-encoded (lines 761-786); XML special characters (`<`, `>`, `'`,
`"`) in names are **not** escaped, so the XML can be malformed for unusual
file names. Prefer `GET /api/files` for listings.

Cautions:

- With MOVE, `Overwrite` defaults to **T**: an existing destination file is
  deleted first. A safe client always sends `Overwrite: F`.
- INFERRED (Arduino `WebServer` raw-body handling): `PUT` needs a
  `Content-Length`; chunked request bodies are not supported, and the
  `Content-Type` must not be `multipart/form-data`.

---

## 10. Firmware update

### 10.1 What the device can do

VERIFIED:

- **No HTTP endpoint flashes firmware or triggers an update.** The route
  table (`CrossPointWebServer.cpp:296-364`) has none.
- **Over-the-air** (Settings → System → Check for updates): the device itself
  fetches `https://api.github.com/repos/crosspoint-reader/crosspoint-reader/releases/latest`
  and looks for the asset `crosspoint-<tag>-<suffix>.bin`
  (`src/network/OtaUpdater.cpp:22,41-58`). A computer cannot trigger this.
- **From the SD card** (Settings → System → "SD Card Firmware Update";
  `src/activities/settings/SettingsActivity.cpp:208-213,473-474`;
  `lib/I18n/translations/english.yaml:608`):
  1. A file picker opens at the SD root showing **only `.bin` files**; the
     user may browse into folders
     (`SdFirmwareUpdateActivity.cpp:26-31`, `FileBrowserActivity.cpp:130-132`).
     **Any name ending in `.bin`, in any folder, is selectable.** The user
     guide and recovery screen suggest `firmware.bin` in the SD root
     (`USER_GUIDE.md:376`, `english.yaml:621`).
  2. The device validates the file: size ≥ 64 KiB and ≤ the update
     partition, first byte `0xE9`, matching chip, valid segment table,
     checksum and appended SHA-256, and no board tag naming a different
     board (`SdFirmwareUpdateActivity.cpp:69-115`,
     `src/network/FirmwareFlasher.cpp:21-22,120-222`,
     `src/network/FirmwareBoardTag.h:6-16`).
  3. The user confirms "Update firmware?" on the device; it flashes and
     restarts (`SdFirmwareUpdateActivity.cpp:117-193`).
- Neither path exists on the BOOX Picco build (single app slot;
  `SettingsActivity.cpp:208-213`).
- Holding a recovery button at boot opens the same SD picker in "Recovery
  Mode" (`src/main.cpp:757-759,943`).

So the most a network client can do is **put a verified `.bin` on the SD
card**; a person must then start and confirm the install on the device.

### 10.2 Official release assets

VERIFIED from `.github/workflows/release.yml:19-49,121-123,174-180` and from
the live `releases/latest` API response on 2026-12-23:

- Release tag has no `v` prefix: `2.1.0` (published 2026-12-15).
- Assets: `crosspoint-<version>-<device>.bin` for `<device>` in
  `x3-x4, sticky, x4pro, x4c, papermono, metalio_eink4, eego_a4, picco,
  onepage, ws397`, plus `LICENSE`. About 5.2–5.7 MB each.
- Download URL:
  `https://github.com/crosspoint-reader/crosspoint-reader/releases/download/<tag>/<asset>`.
- No checksum files are published, but the GitHub API returns a per-asset
  `digest` field of the form `sha256:<64 hex>`; use it to verify downloads.
- Every image contains the ASCII tag `CROSSPOINT-BOARD-V1:<board>;` exactly
  once (`src/network/FirmwareBoardTag.cpp:59-103`). The combined X3/X4 image
  is tagged `x4`; every other asset's tag equals its `<device>` suffix
  (`OtaUpdater.cpp:41-48`).

Mapping from `/api/status.device` to asset suffix: `X3` and `X4` → `x3-x4`
(VERIFIED). For other boards the status string is unverified (section 3), so
a client must let the user name the board explicitly.

---

## 11. Other endpoints (not used by `xpoint` 0.1)

VERIFIED to exist in the route table (`CrossPointWebServer.cpp:296-364`);
see upstream `docs/webserver-endpoints.md` for their contracts.

| Area | Endpoints | Handler lines |
|---|---|---|
| Web UI pages and assets | `GET /`, `/files`, `/settings`, `/fonts`, `/plugins`, `/plugins-run`, `/js/jszip.min.js`, `/js/epub-optimizer.js`, `/js/plugin-host.js`, `/assets/web.css`, `/assets/icons.svg`, `/assets/crosspoint-icon.svg` (gzip-encoded, ETag, `304` support) | 675-708 |
| SD fonts | `GET /api/fonts`, `POST /api/fonts/upload` (multipart: `family`, `file`), `POST /api/fonts/delete` (JSON `{"family":…}`) | 3255-3530 |
| OPDS servers | `GET /api/opds`, `POST /api/opds`, `POST /api/opds/delete` (passwords never returned) | 1783-1948 |
| Saved Wi-Fi | `GET /api/wifi`, `POST /api/wifi`, `POST /api/wifi/delete` (passwords never returned) | 1951-2090 |
| Plugins | `GET /api/plugins`, `GET /plugin`, `POST /api/relay`, `/api/crypto`, `/api/fetch`, `/api/book-key`, `/api/plugin-fs`, `POST /api/plugin-jobs`, `GET /api/plugin-jobs/claim`, `POST /api/plugin-jobs/complete`, `GET /api/plugin-jobs/status` | 2144-3058 |

The OPDS *client* in the firmware (browsing catalogs from the device) is not
reachable over the network; only the saved-server list above is.

---

## 12. Timing and robustness notes for clients

- Open a **new TCP connection per request** and send `Connection: close`
  (INFERRED: keep-alive support in Arduino `WebServer` is limited).
- A stalled reply makes the device close the client after ~10 s without
  write progress (`CrossPointWebServer.cpp:100-119`).
- In STA mode, if Wi-Fi drops for longer than a grace period the device
  leaves the File Transfer screen and the servers stop
  (`CrossPointWebServerActivity.cpp:356-378`).
- Large directory listings and SD writes can pause the server for seconds;
  use generous read timeouts (≥ 30 s for listings, ≥ 60 s per socket
  operation during transfers).
- UNVERIFIED: whether the device's auto-sleep timer runs while File Transfer
  is open.

---

## 13. Version differences and checks

Compared on 2026-12-23: `develop` versus tag `2.1.0` for
`CrossPointWebServer.cpp`, `WebDAVHandler.cpp`, `ProtectedPaths.h`,
`OtaUpdater.cpp`, `docs/webserver-endpoints.md`, `platformio.ini`.

- `docs/webserver-endpoints.md`: identical. `platformio.ini` version: still
  `2.1.0`. Route table: unchanged.
- Refactors only (shared `ChunkedReply`, `normalizeWebPath`, JSON-body
  helper, `protectedpaths::isProtectedName/isProtectedPath`).
- Small behaviour tightening on `develop`: name checks for download, delete
  and WebDAV now use "the name SdFat would actually open" (leading spaces
  and trailing dots/spaces ignored), so e.g. `" .hidden"` or `"XTCache."`
  are treated as protected in more places. A client that already refuses
  such names is unaffected.

What a client should check on connect:

1. `GET /api/status` returns 200 JSON with a string `version` → it is a
   CrossPoint-style device.
2. If `firmwareFamily` is present and not `crosspoint` → a fork; warn that
   behaviour may differ.
3. Parse `version` leniently. If below `2.1.0`, warn that the device is
   older than the firmware this tool was written against (older releases
   may lack `/rename`, `/move`, `overwrite`, `firmwareFamily`; this was not
   audited). Never refuse to run solely because of the version.

---

## 14. Where this differs from the upstream endpoint doc

- `/api/status` also returns `serial` (source lines 761-780); upstream's
  field table omits it.
- `/api/files` returns `200 []` for a missing path (not documented upstream).
- Upload failures are all `400`; delete failures (including "not found") are
  `500` with a per-item reason list.
- WebDAV `MOVE` works on folders and defaults to overwriting.
- mDNS advertises a hostname only, not a browsable service.

## 15. Not verified

- Anything marked INFERRED above (Arduino `WebServer`, WebSockets library
  and SdFat internals were not read).
- `/api/status.device` strings for boards other than X3/X4.
- Whether upload methods create missing parent folders (assumed not).
- Real-world throughput, timeouts and behaviour under weak Wi-Fi.
- Behaviour of firmware older than 2.1.0 and of forks.
