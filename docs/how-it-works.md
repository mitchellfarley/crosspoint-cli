# How it works

`xpoint` is a client for the small web server built into the
[CrossPoint Reader](https://github.com/crosspoint-reader/crosspoint-reader)
firmware. It talks to the same server that the reader's own web page (the one
you open in a browser during File Transfer) and the CrossPoint Calibre plugin
use. It adds nothing to the reader and needs nothing installed on it.

This page is a short overview. The full protocol notes, with references into
the firmware source, are in [device-api.md](device-api.md). The internal
structure of the tool is in [architecture.md](architecture.md).

Everything here was worked out by reading the firmware source at tag 2.1.0.
It has been exercised against a simulated device, not yet against hardware.

## What the reader offers

While the File Transfer screen is open, and only then, the reader runs:

| Service | Port | Used by `xpoint` for |
|---|---|---|
| HTTP API | TCP 80 | everything by default |
| WebDAV (same server) | TCP 80 | moving and renaming folders |
| WebSocket upload | TCP 81 | uploads with `--via ws` |
| Discovery responder | UDP 8134 | `xpoint find` and automatic discovery |
| mDNS name `crosspoint.local` | UDP 5353 | discovery fallback |

There is no password and no encryption on any of these. See
[SECURITY.md](../SECURITY.md).

## Finding the reader

1. `xpoint` broadcasts the five bytes `hello` to UDP port 8134. A reader
   answers `crosspoint (on <hostname>);<websocket port>`, and the address the
   answer came from is the reader's address.
2. If nothing answers, it tries to resolve `crosspoint.local`.
3. If that fails too, it tries `192.168.4.1`, the usual address of the
   reader's own hotspot.

Each candidate is confirmed by requesting `/api/status` and checking that the
reply is JSON with a firmware version in it. When you give an address with
`--host`, `XPOINT_HOST` or the config file, discovery is skipped.

## Which request each command makes

| Command | Requests |
|---|---|
| `info` | `GET /api/status` |
| `ls` | `GET /api/files?path=…` |
| `pull`, `backup` | `GET /api/files` to walk folders, `GET /download?path=…` per file |
| `send`, `sync` | `GET /api/files` to check what exists, `POST /mkdir`, `POST /upload?path=…` (multipart) per file; or the WebSocket protocol on port 81 with `--via ws` |
| `mkdir` | `POST /mkdir`, one level at a time |
| `rm` | `POST /delete`, one item at a time |
| `mv` | `POST /rename` or `POST /move` for files; WebDAV `MOVE` with `Overwrite: F` for folders, or when both folder and name change |
| `settings` | `GET /api/settings`, `POST /api/settings` |
| `firmware latest`, `firmware download` | GitHub's releases API and release downloads for `crosspoint-reader/crosspoint-reader`; the reader is only asked for its version and model |
| `firmware push` | the above, then an upload of `/firmware.bin` |
| `convert` | none |

## Things the client has to work around

The firmware is small and its API is shaped around its own web page. A few
behaviours need care, and they explain some of what `xpoint` does:

- **One request at a time.** The server is single-threaded. `xpoint` opens a
  new connection for each request, waits for it to finish, and never works
  in parallel.
- **A missing folder looks like an empty one.** `GET /api/files` answers
  `200 []` for a path that does not exist. To tell the two apart `xpoint`
  looks the name up in the parent folder.
- **Uploads are judged after the fact.** With an HTTP upload the reader only
  replies once the whole file has been sent, even if it rejected it at the
  first byte. `xpoint` therefore checks for a name collision before sending,
  and checks the size in the listing afterwards.
- **No recursive delete.** The reader deletes files and empty folders only.
  `rm -r` lists the folder and deletes its contents one by one, deepest
  first.
- **Folders cannot be renamed through the HTTP API.** WebDAV can, so `mv`
  uses it for folders, always with `Overwrite: F` because the firmware's
  default is to replace the destination.
- **No dates, no checksums, no free space, no battery level.** The listing
  gives names and sizes only. This is why `sync` compares sizes, and why
  `info` cannot show battery or storage.
- **Bad settings are ignored silently.** The reader answers "Applied N
  setting(s)". `settings set` validates against the definitions the reader
  publishes, compares N with what it sent, and reads the values back.
- **Hidden and protected names.** Names starting with a dot are hidden from
  listings unless the reader's Show Hidden Files setting is on. Saved
  passwords and two system folders cannot be read or changed at all.
- **Writes are never retried.** Only read requests (`status`, listings,
  settings) are retried after a connection error. A failed upload, delete or
  move is reported, not repeated.

## Firmware

No network request can install firmware or start an update. What the
firmware does support is installing a `.bin` file from the SD card, started
and confirmed by a person on the reader (**Settings → System → SD Card
Firmware Update**).

`xpoint firmware push` prepares that step:

1. Looks up the release on GitHub and picks the asset for the reader's board.
2. Downloads it, only from
   `https://github.com/crosspoint-reader/crosspoint-reader/releases/download/`.
3. Checks the size, the SHA-256 that GitHub reports for the asset, the image
   header, and the board tag embedded in the image.
4. Uploads it as `/firmware.bin` and checks the size on the reader.
5. Prints the steps to finish on the reader.

The reader runs its own validation again before it flashes anything.

## Converting to EPUB

`xpoint convert` runs entirely on the computer. It reads a text, Markdown or
HTML file and writes an EPUB 3 file (with an EPUB 2 table of contents for
compatibility). The Markdown support is deliberately small: headings,
paragraphs, emphasis, code, lists, block quotes, rules and links. Scripts,
styles and images in HTML input are dropped. The same input always produces
the same output file, byte for byte.

The firmware reads `.txt` and `.md` files directly, so converting is
optional.

## The simulated device

`tests/mock_device.py` is a stand-in for the reader, written from the same
reading of the firmware source: the HTTP API, WebDAV, the WebSocket upload
protocol and the UDP responder, with the same status codes and messages. The
whole test suite runs against it on `127.0.0.1`.

It is only as accurate as that reading. Where a real reader behaves
differently, the simulator and the client are both wrong in the same way and
the tests will not notice. That is why reports from real hardware matter; see
[CONTRIBUTING.md](../CONTRIBUTING.md).
