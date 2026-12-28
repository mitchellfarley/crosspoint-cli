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
The automated tests exercise it against a simulated device. Every command
has also been run by hand on one real reader, an Xteink X4 with firmware
2.0.0 on a Wi-Fi network; firmware 2.1.0, the reader's hotspot and other
models have not been checked on hardware.

## What the reader offers

While the File Transfer screen is open, and only then, the reader runs:

| Service | Port | Used by `xpoint` for |
|---|---|---|
| HTTP API | TCP 80 | everything by default |
| WebDAV (same server) | TCP 80 | moving and renaming folders |
| WebSocket upload | TCP 81 | not used (the reader's web page and the Calibre plugin use it) |
| Discovery responder | UDP 8134 | `xpoint find` and automatic discovery |
| mDNS name `crosspoint.local` | UDP 5353 | discovery fallback |

There is no password and no encryption on any of these. See
[SECURITY.md](../SECURITY.md).

## Finding the reader

1. `xpoint` broadcasts the five bytes `hello` to UDP port 8134. A reader
   answers `crosspoint (on <hostname>);81`, and the address the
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
| `pull` | `GET /api/files` to walk folders, `GET /download?path=…` per file |
| `send` | `GET /api/files` to check what exists, `POST /mkdir`, `POST /upload?path=…` (multipart) per file |
| `mkdir` | `POST /mkdir`, one level at a time |
| `rm` | `POST /delete`, one item at a time |
| `mv` | `POST /rename` or `POST /move` for files; WebDAV `MOVE` with `Overwrite: F` for folders, or when both folder and name change |
| `settings` | `GET /api/settings`, `POST /api/settings` |

`xpoint` contacts no internet service. With an address given it talks only
to that address; the search described above is the one time it sends
anything else, and that stays on the local network.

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
  gives names and sizes only. This is why `info` cannot show battery or storage, and
  why a script that mirrors a folder can only compare sizes.
- **Bad settings are ignored silently.** The reader answers "Applied N
  setting(s)". `settings set` validates against the definitions the reader
  publishes, compares N with what it sent, and reads the values back.
- **Hidden and protected names.** Names starting with a dot are hidden from
  listings unless the reader's Show Hidden Files setting is on. Saved
  passwords and two system folders cannot be read or changed at all.
- **Writes are never retried.** Only read requests (`status`, listings,
  settings) are retried after a connection error. A failed upload, delete or
  move is reported, not repeated.

## What was left out on purpose

`xpoint` is deliberately small: eleven commands that each do one thing,
meant to be driven by an AI agent or a script. Mirroring a folder, backing
up the card, converting documents, fonts or pictures, and fetching firmware
are not commands. They are short [recipes](recipes.md) built from the
eleven commands and ordinary tools.

Fonts and sleep images do have commands (`xpoint fonts`, `xpoint sleep`).
Fonts go through the firmware's own font requests and live in a hidden
folder the file commands will not touch. Sleep images are ordinary `.bmp`
files in `/sleep`, but the reader only shows them under rules (which
folder, which setting, which kind of BMP) that the command checks for you.

No network request can install firmware or start an update. The firmware
installs a `.bin` file from the SD card only when a person starts and
confirms it on the reader (**Settings → System → SD Card Firmware Update**).
The most any client can do is put the file there.

## The simulated device

`tests/mock_device.py` is a stand-in for the reader, written from the same
reading of the firmware source: the HTTP API, WebDAV and the UDP responder, with the same status codes and messages. The
whole test suite runs against it on `127.0.0.1`.

It is only as accurate as that reading. Where a real reader behaves
differently, the simulator and the client are both wrong in the same way and
the tests will not notice. The first run on a real reader found one such
difference (firmware 2.0.0 ignores the filter on the settings list). That
is why reports from real hardware matter; see
[CONTRIBUTING.md](../CONTRIBUTING.md).
