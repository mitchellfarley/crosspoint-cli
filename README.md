# crosspoint-cli

[![CI](https://github.com/mitchellfarley/crosspoint-cli/actions/workflows/ci.yml/badge.svg)](https://github.com/mitchellfarley/crosspoint-cli/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

`xpoint` is a command-line client for e-readers running the CrossPoint Reader
firmware: send and fetch books, manage files, change settings, and back up the
SD card over Wi-Fi, from a terminal or a script.

> **Unofficial community tool.** This project is not affiliated with, endorsed
> by, or supported by the CrossPoint Reader project or Xteink. All credit for
> the firmware, and for the File Transfer feature this tool talks to, belongs
> to the CrossPoint Reader contributors.
>
> - Firmware project: <https://github.com/crosspoint-reader/crosspoint-reader>
> - Firmware website: <https://crosspointreader.com>
>
> Please report problems with this tool [here](https://github.com/mitchellfarley/crosspoint-cli/issues),
> not to the firmware project.

## Status

**Version 0.1.0. Early, and not yet verified on real hardware.**

- It was written by reading the
  [CrossPoint Reader firmware source](https://github.com/crosspoint-reader/crosspoint-reader)
  at tag 2.1.0.
- It is tested against a simulated reader that was written from that same
  source. No physical device was available during development.
- So it should work with firmware 2.1.0, but nobody has confirmed that yet.
  Where the simulator and a real reader differ, this tool will be wrong.
- The one part that has been run against the real thing is the firmware
  lookup: `firmware latest` and `firmware download` were run against the
  upstream 2.1.0 release on GitHub, and the downloaded image passed the
  checksum and board checks. Copying it to a real reader has not been tried.
- It is not published on PyPI. Install it from source (below).
- Most of the code and documentation was written with an AI coding assistant
  (Claude), working from the firmware source.

If you try it on a reader, please
[open an issue](https://github.com/mitchellfarley/crosspoint-cli/issues) and
say what worked and what did not, including your model and firmware version.
Until it has been confirmed on hardware, start with read-only commands
(`find`, `info`, `ls`), use `--dry-run`, and keep a copy of anything you would
not want to lose.

## What it does, and why

CrossPoint Reader has a File Transfer screen that starts a small web server on
the reader. The official ways to use it are the web page it serves, the
CrossPoint Calibre plugin, and WebDAV. For the command line, the firmware's
documentation points to `curl` and generic WebDAV or WebSocket clients. There
is no official command-line client, which makes File Transfer awkward to
script, to automate, or to use from a machine with no screen, such as a home
server.

`xpoint` is one community answer to that. It is not the only one, and some of the
others say they were tested on real readers, which this one has not been; see
[Related projects](#related-projects). What `xpoint` offers:

- **Find** the reader on the network and show its firmware version and model.
- **List, send, fetch, move, rename and delete** files and folders.
- **Sync** a folder on the computer to the reader.
- **Back up** the SD card to a dated folder.
- **Read and change settings.**
- **Check for firmware releases**, download and verify an image, and copy it
  to the SD card ready to install on the reader.
- **Convert** a text, Markdown or HTML file to EPUB.
- **Script it**: every command has `--json` output and documented exit codes.

It is a single Python package with no dependencies.

## Requirements

- Python 3.9 or newer. No third-party packages.
- A reader running [CrossPoint Reader](https://github.com/crosspoint-reader/crosspoint-reader)
  firmware. This tool was written against version 2.1.0.
- The reader's **File Transfer** screen must be open. The reader only answers
  while that screen is showing.
- The computer on the same network as the reader, or joined to the reader's
  own hotspot.
- Internet access for the `firmware latest` and `firmware download` commands
  only.

The test suite runs on Linux, on Python 3.9, 3.11 and 3.13, in continuous
integration. The code is written to work on macOS and Windows too, but it has
not been run there.

## Install

From source, with [pipx](https://pipx.pypa.io/) (recommended; keeps it in its
own environment):

```sh
pipx install git+https://github.com/mitchellfarley/crosspoint-cli
```

Or from a clone:

```sh
git clone https://github.com/mitchellfarley/crosspoint-cli
cd crosspoint-cli
pip install .
```

Either way the command is `xpoint`. This project is not on PyPI, and the
PyPI package that happens to be called `xpoint` is unrelated, so do not
`pip install xpoint`.

To run it without installing:

```sh
PYTHONPATH=src python3 -m xpoint --help
```

To remove it: `pipx uninstall crosspoint-cli` or `pip uninstall crosspoint-cli`.

## Quick start

1. **On the reader, open File Transfer** and choose *Join a Network* (or
   *Create Hotspot* and join the `CrossPoint-Reader` network from your
   computer). Wait for the reader to show an address. Leave that screen open.

2. **Find the reader.**

   ```console
   $ xpoint find
   Looking for readers on this network...
   192.168.1.50  firmware 2.1.0  X4  on Wi-Fi  CrossPoint-Reader-A1B2C3D4E5F6
   ```

3. **Tell `xpoint` where it is**, so later commands skip the search. Use the
   address from step 2, or the one on the reader's screen.

   ```sh
   export XPOINT_HOST=192.168.1.50
   ```

4. **Look around.** `xpoint info` shows the firmware version and model;
   `xpoint ls` lists files.

   ```console
   $ xpoint ls -l /Books
            -  folder  Short Stories/
       1.8 MB  epub    Dracula.epub
     891.0 KB  epub    Frankenstein.epub
   ```

5. **Send a book.**

   ```console
   $ xpoint send --to /Books "Moby Dick.epub"
   sent  Moby Dick.epub -> /Books/Moby Dick.epub (1.2 MB)
   1 sent, 0 skipped, 0 failed (1.2 MB).
   ```

When you are done, leave the File Transfer screen on the reader. The web
server stops and the reader goes back to normal.

## Command reference

```text
xpoint [global options] <command> [options]
```

| Command | What it does | Changes the reader |
|---|---|---|
| [`find`](#xpoint-find) | Search the network for readers | no |
| [`info`](#xpoint-info) | Show firmware version, model and network details | no |
| [`ls`](#xpoint-ls) | List files and folders | no |
| [`send`](#xpoint-send) | Upload files and folders | yes |
| [`pull`](#xpoint-pull) | Download files and folders | no |
| [`rm`](#xpoint-rm) | Delete files and folders | yes |
| [`mv`](#xpoint-mv) | Move or rename a file or folder | yes |
| [`mkdir`](#xpoint-mkdir) | Create folders | yes |
| [`sync`](#xpoint-sync) | Mirror a local folder to the reader | yes |
| [`settings`](#xpoint-settings) | List, read and change settings | `set` only |
| [`firmware`](#xpoint-firmware) | Look up, download and stage firmware | `push` only |
| [`backup`](#xpoint-backup) | Download the SD card, status and settings | no |
| [`convert`](#xpoint-convert) | Make an EPUB from text, Markdown or HTML | no (local only) |

Paths on the reader are absolute paths on its SD card, such as
`/Books/My Book.epub`. A missing leading `/` is added for you. `.` and `..`
are not accepted. Names on the card are not case-sensitive.

Run `xpoint <command> --help` for the built-in help.

**About the examples.** The sample output in this section was captured from
the real `xpoint` command talking to the simulated device in
`tests/mock_device.py`, with the address changed to a typical home one. It
shows what the tool prints, not what any particular reader contains. Wording
may change between versions; scripts should rely on
[exit codes and `--json`](#scripting), not on this text.

### Global options

These work before or after the command name.

| Option | Meaning |
|---|---|
| `--host HOST` | Address of the reader: an IP address, `crosspoint.local`, `host:port`, or `http://host:port/`. See [Configuration](#configuration). |
| `--port N` | HTTP port, if not 80 |
| `--ws-port N` | WebSocket upload port, if not 81 |
| `--timeout SECONDS` | How long to wait for the reader to answer a small request (default 10). For `find`, how long to search (default 3). |
| `--json` | Print one JSON object instead of text. See [Scripting](#scripting). |
| `-q`, `--quiet` | No progress or informational lines |
| `-v`, `--verbose` | Extra detail on stderr, including the requests made |
| `--version` | Print the version and exit |

### `xpoint find`

```text
xpoint find [--timeout SECONDS]
```

Searches the local network and lists every reader that answers. It ignores
`--host`. Exit code 3 if none is found.

| Option | Meaning |
|---|---|
| `--timeout SECONDS` | How long to search (default 3) |

```console
$ xpoint find
Looking for readers on this network...
192.168.1.50  firmware 2.1.0  X4  on Wi-Fi  CrossPoint-Reader-A1B2C3D4E5F6
```

Notes:

- The search uses a UDP broadcast on port 8134, then the name
  `crosspoint.local`, then the hotspot address `192.168.4.1`. Firewalls and
  some routers block the first two; if `find` sees nothing, use the address
  on the reader's screen with `--host`.
- Only readers with File Transfer open can be found.

### `xpoint info`

```text
xpoint info
```

Shows what the reader reports about itself.

```console
$ xpoint info
Address:     192.168.1.50 (XPOINT_HOST)
Firmware:    2.1.0
Family:      crosspoint
Model:       X4
Serial:      not available
Network:     connected to Wi-Fi
IP address:  192.168.1.50
Signal:      -52 dBm
Uptime:      12m 14s
Free memory: 139.9 KB (working memory, not SD card space)
Battery level and free SD card space are not available: the firmware does not report them.
```

Notes:

- **Battery level and free storage are not shown** because the firmware does
  not make them available over the network. "Free memory" is the reader's
  working memory (RAM), not space on the SD card.
- The serial number shows as unavailable on readers that do not report one.

### `xpoint ls`

```text
xpoint ls [-l] [-R] [PATH]
```

| Option | Meaning |
|---|---|
| `PATH` | Folder or file to list (default `/`) |
| `-l` | Long format: size and type |
| `-R` | Include everything in sub-folders |

```console
$ xpoint ls
Books/
Notes/
Old/

$ xpoint ls -l /Books
         -  folder  Short Stories/
    1.8 MB  epub    Dracula.epub
  891.0 KB  epub    Frankenstein.epub

$ xpoint ls -lR /Books
    1.8 MB  epub    /Books/Dracula.epub
  891.0 KB  epub    /Books/Frankenstein.epub
         -  folder  /Books/Short Stories/
  200.0 KB  epub    /Books/Short Stories/The Signal-Man.epub
```

Notes:

- The firmware provides names and sizes only. There are no dates.
- Names starting with a dot are hidden unless the reader's *Show Hidden
  Files* setting is on (`xpoint settings set showHiddenFiles=on`). The system
  folders `System Volume Information` and `XTCache` are always hidden.

### `xpoint send`

```text
xpoint send [--to DIR] [--overwrite | --skip-existing] [--via {http,ws}]
            [--epub] [--dry-run] SRC [SRC ...]
```

| Option | Meaning |
|---|---|
| `SRC` | Files or folders on the computer. A folder is sent with everything in it, as `DIR/<folder name>/…`. |
| `--to DIR` | Folder on the reader (default `/`). Created if missing. |
| `--overwrite` | Replace files that already exist on the reader |
| `--skip-existing` | Leave files that already exist and carry on |
| `--via {http,ws}` | Upload method (default `http`). `ws` uses the WebSocket protocol the reader's own web page uses. |
| `--epub` | Convert `.txt`, `.md`, `.markdown`, `.html` and `.htm` sources to EPUB first, and send the EPUB |
| `--dry-run` | Show what would be sent without changing anything |

```console
$ xpoint send --to /Books "Moby Dick.epub"
sent  Moby Dick.epub -> /Books/Moby Dick.epub (1.2 MB)
1 sent, 0 skipped, 0 failed (1.2 MB).

$ xpoint send --to /Books "Moby Dick.epub"
/Books/Moby Dick.epub is already on the reader. Use --overwrite to replace it or --skip-existing to leave it.
0 sent, 0 skipped, 1 failed (0 B).

$ xpoint send --to /Library --dry-run library
skipped  library/.DS_Store (hidden)
would send  library/Dracula.epub -> /Library/library/Dracula.epub (1.8 MB)
would send  library/Frankenstein.epub -> /Library/library/Frankenstein.epub (893.6 KB)
would send  library/Poetry/Leaves of Grass.epub -> /Library/library/Poetry/Leaves of Grass.epub (640.0 KB)
Would create 3 folders: /Library, /Library/library, /Library/library/Poetry
Dry run, nothing was sent: 3 to send, 1 skipped, 0 failed (3.3 MB).

$ xpoint send --to /Essays --epub essay.md
sent  essay.md -> /Essays/essay.epub (2.7 KB)
Created 1 folder: /Essays
1 sent, 0 skipped, 0 failed (2.7 KB).
```

The second command above ends with exit code 4.

Notes:

- Without `--overwrite` or `--skip-existing`, a file that already exists on
  the reader is an error for that file, and nothing is replaced.
- Hidden local files (names starting with a dot) and names the SD card cannot
  store are skipped and reported.
- The reader accepts **one upload at a time**. Files are sent one after
  another, and nothing else should be talking to the reader meanwhile.
- After each upload the size on the reader is compared with the local file.
- Replacing a file needs room on the card for both copies until the upload
  finishes. The firmware does not report free space, so a full card is only
  discovered when a write fails.
- `--via ws` cannot replace a file, so with `--overwrite` an existing file is
  replaced over HTTP instead.
- The firmware reads `.txt` and `.md` directly, so `--epub` is optional.

### `xpoint pull`

```text
xpoint pull [--to DIR] [--overwrite | --skip-existing] [--dry-run] REMOTE [REMOTE ...]
```

| Option | Meaning |
|---|---|
| `REMOTE` | Files or folders on the reader. A folder is fetched with everything in it, as `DIR/<folder name>/…`. |
| `--to DIR` | Folder on the computer (default: the current folder). Created if missing. |
| `--overwrite` | Replace local files that already exist |
| `--skip-existing` | Leave local files that already exist and carry on |
| `--dry-run` | Show what would be downloaded |

```console
$ xpoint pull --to downloads /Books/Dracula.epub /Notes
pulled  /Books/Dracula.epub -> downloads/Dracula.epub (1.8 MB)
pulled  /Notes/reading-list.txt -> downloads/Notes/reading-list.txt (1.5 KB)
2 pulled, 0 skipped, 0 failed (1.8 MB).

$ xpoint pull --to downloads /Books/Dracula.epub
downloads/Dracula.epub already exists on this computer. Use --overwrite to replace it or --skip-existing to leave it.
0 pulled, 0 skipped, 1 failed (0 B).
```

The second command above ends with exit code 2.

Notes:

- Each download is written to a temporary `.part` file and only renamed when
  the full size has arrived, so an interrupted download never leaves a
  truncated file under the real name.
- Downloads cannot be resumed; the firmware has no support for it.
- Hidden files cannot be downloaded.

### `xpoint rm`

```text
xpoint rm [-r] [-y] [--dry-run] PATH [PATH ...]
```

| Option | Meaning |
|---|---|
| `PATH` | Files or folders on the reader |
| `-r`, `--recursive` | Delete a folder and everything in it |
| `-y`, `--yes` | Do not ask for confirmation |
| `--dry-run` | Show what would be deleted |

```console
$ xpoint rm /Notes/reading-list.txt
deleted  /Notes/reading-list.txt

$ xpoint rm /Old
/Old is a folder that is not empty. Use -r to delete it and everything in it.

$ xpoint rm -r --dry-run /Old
would delete  /Old/a.epub
would delete  /Old/b.epub
would delete  /Old/more/c.txt
would delete  /Old/Empty/
would delete  /Old/more/
would delete  /Old/
Dry run, nothing was deleted: 3 files and 3 folders would be removed.

$ xpoint rm -r /Old
This will permanently delete 3 files and 3 folders from the reader (/Old).
Proceed? [y/N] y
deleted  /Old/a.epub
deleted  /Old/b.epub
deleted  /Old/more/c.txt
deleted  /Old/Empty/
deleted  /Old/more/
deleted  /Old/
```

Notes:

- **Deleted files are gone.** The reader has no recycle bin.
- Without `-r`, only files and empty folders are deleted.
- `-r` always asks for confirmation first, even for a single file, and shows
  how many files and folders are affected. In a script, pass `--yes`; without it, and without a terminal to
  ask on, the command stops with exit code 2 and deletes nothing.
- The reader has no "delete folder and contents" request, so `-r` deletes
  items one at a time. If it is interrupted, some items will already be gone.
- A folder that still "is not empty" after `-r` probably contains hidden
  files. See [Troubleshooting](docs/troubleshooting.md).
- `/` can never be deleted, and hidden or protected names are refused.

### `xpoint mv`

```text
xpoint mv [--dry-run] SRC DST
```

| Option | Meaning |
|---|---|
| `SRC` | File or folder on the reader |
| `DST` | An existing folder (the item moves into it, keeping its name), or the new full path |
| `--dry-run` | Show what would happen |

```console
$ xpoint mv /Books/Frankenstein.epub "/Books/Frankenstein (1818).epub"
moved  /Books/Frankenstein.epub -> /Books/Frankenstein (1818).epub

$ xpoint mv "/Books/Frankenstein (1818).epub" /Comics
moved  /Books/Frankenstein (1818).epub -> /Comics/Frankenstein (1818).epub

$ xpoint mv "/Books/Short Stories" /Books/Stories
moved  /Books/Short Stories -> /Books/Stories

$ xpoint mv /Books/Dracula.epub "/Books/Moby Dick.epub"
/Books/Moby Dick.epub already exists on the reader. xpoint mv never overwrites; remove or rename it first.
```

Notes:

- Never overwrites. If the destination exists, the command fails with exit
  code 4 and nothing changes.
- When `DST` is a new path, its parent folder must already exist.
- Folders, and moves that also rename, go through the reader's WebDAV
  interface, because its simpler file API handles files only.

### `xpoint mkdir`

```text
xpoint mkdir [-p] [--dry-run] PATH [PATH ...]
```

| Option | Meaning |
|---|---|
| `PATH` | Folders to create on the reader |
| `-p`, `--parents` | Create missing parent folders, and do not complain if the folder exists |
| `--dry-run` | Show what would be created |

```console
$ xpoint mkdir /Comics
created  /Comics/

$ xpoint mkdir -p /Comics/2026/December
created  /Comics/2026/December/

$ xpoint mkdir /A/B
Cannot create /A/B: the folder /A does not exist on the reader.
```

Notes:

- Folder names starting with a dot cannot be created; the firmware refuses
  them.

### `xpoint sync`

```text
xpoint sync [--delete] [--force] [--exclude PATTERN]... [--via {http,ws}]
            [--dry-run] [-y] LOCAL_DIR REMOTE_DIR
```

Makes `REMOTE_DIR` on the reader match the *contents* of `LOCAL_DIR` on the
computer. One way only: computer to reader.

| Option | Meaning |
|---|---|
| `LOCAL_DIR` | Folder on the computer |
| `REMOTE_DIR` | Folder on the reader. Created if missing. |
| `--delete` | Also delete files and folders on the reader that are not in `LOCAL_DIR` |
| `--force` | Upload every file again, even if it looks unchanged |
| `--exclude PATTERN` | Skip local paths matching a shell-style pattern, such as `*.pdf`. May be repeated. |
| `--via {http,ws}` | Upload method (default `http`) |
| `--dry-run` | Print the plan and change nothing |
| `-y`, `--yes` | Do not ask before deleting |

```console
$ xpoint sync --delete --dry-run library /Library
Dry run: 1 to upload, 1 to replace, 1 to delete, 1 skipped, 1 folder to create (1.5 MB to send).
would create folder  /Library/Poetry
would upload  /Library/Poetry/Leaves of Grass.epub (640.0 KB)
would replace  /Library/Frankenstein.epub (893.6 KB, size differs)
would delete  /Library/Old Notes.txt (not on computer)
would skip  /Library/.DS_Store (hidden, library/.DS_Store)

$ xpoint sync library /Library
Plan: 1 to upload, 1 to replace, 0 to delete, 1 skipped, 1 folder to create (1.5 MB to send).
created folder  /Library/Poetry
uploaded  /Library/Poetry/Leaves of Grass.epub (640.0 KB)
replaced  /Library/Frankenstein.epub (893.6 KB, size differs)
3 done, 0 failed (1.5 MB sent).

$ xpoint sync library /Library
Plan: 0 to upload, 0 to replace, 0 to delete, 1 skipped (0 B to send).
Nothing to do: the reader already has everything.

$ xpoint sync --delete library /Library
Plan: 0 to upload, 0 to replace, 1 to delete, 1 skipped (0 B to send).
will delete  /Library/Old Notes.txt (not on computer)
This sync will permanently delete 1 item from the reader under /Library.
Proceed? [y/N] y
deleted  /Library/Old Notes.txt (not on computer)
1 done, 0 failed (0 B sent).
```

Notes:

- **Sync compares file sizes only.** The firmware reports no dates and no
  checksums, so a file counts as changed only if its size is different. An
  edit that leaves the size the same is not detected; use `--force` when that
  matters.
- Without `--delete`, nothing is ever removed from the reader.
- With `--delete`, the plan is shown and you are asked to confirm before
  anything is deleted. Run with `--dry-run` first.
- Hidden local files, and names the SD card cannot store, are skipped.
  Hidden and protected items on the reader are never deleted by `sync`.
- If a name is a file on one side and a folder on the other, neither is
  touched, and the command ends with exit code 6.
- Local symbolic links are skipped.

### `xpoint settings`

```text
xpoint settings list
xpoint settings get [KEY ...]
xpoint settings set [--dry-run] KEY=VALUE [KEY=VALUE ...]
```

| Sub-command | Meaning |
|---|---|
| `list` | Every setting with its key, current value, type and allowed values |
| `get` | Current value of the named settings, or of all of them |
| `set` | Change one or more settings |

Values for `set`:

| Setting type | Accepted values |
|---|---|
| toggle | `on`, `off`, `true`, `false`, `yes`, `no`, `1`, `0` |
| enum | one of the option labels shown by `list` (not case-sensitive), or its position counting from 0 |
| value | a whole number inside the range shown by `list` |
| string | any text |

```console
$ xpoint settings list
Display
  sleepScreen         = Dark
                        Sleep Screen; enum: Dark | Light | Custom | Cover
System
  showHiddenFiles     = off
                        Show Hidden Files; toggle: on | off
  sleepTimeoutMinutes = 10
                        Time to Auto-Sleep; value: 1 to 30
CrossPoint Sync
  koServerUrl         = https://example.org
                        Sync Server URL; string: text
  koPassword          = (set)
                        CrossPoint Password; string: text (secret, never shown)
Other
  invertButtons       = on
                        Invert Buttons; toggle: on | off

$ xpoint settings get sleepScreen sleepTimeoutMinutes
sleepScreen = Dark
sleepTimeoutMinutes = 10

$ xpoint settings set sleepScreen=Cover sleepTimeoutMinutes=15 showHiddenFiles=on
set  sleepScreen: Dark -> Cover
set  sleepTimeoutMinutes: 10 -> 15
set  showHiddenFiles: off -> on

$ xpoint settings set sleepTimeoutMinutes=99
sleepTimeoutMinutes must be between 1 and 30, not 99.
```

The list above is the simulated device's short sample. A real reader on
firmware 2.1.0 has about 80 settings, and their option labels and ranges may
differ from the ones shown here.

Notes:

- The list of settings comes from the reader, so it depends on the firmware
  version and the model. Names and option labels appear in the reader's
  display language.
- The firmware silently ignores values it does not accept. `set` checks each
  value before sending anything, then reads the settings back to confirm.
- Passwords stored in settings can be set but are never shown; they appear as
  "(set)" or "(not set)".
- Some settings may only take visible effect after you leave File Transfer.
- Saved Wi-Fi networks, OPDS servers, fonts and plugins are not managed by
  this version.

### `xpoint firmware`

```text
xpoint firmware latest   [--board BOARD] [--tag TAG]
xpoint firmware download [--board BOARD] [--tag TAG] [--out DIR]
xpoint firmware push     [FILE] [--board BOARD] [--tag TAG] [--force] [--dry-run] [-y]
```

**`xpoint` cannot install firmware.** The firmware has no way to start an
update over the network. `firmware push` copies a verified image to the SD
card; you then finish the installation on the reader itself.

| Sub-command | Meaning |
|---|---|
| `latest` | Show the newest official release, and whether it is newer than what the reader runs. Needs internet; the reader is optional. |
| `download` | Download the image for a board and verify it |
| `push` | Verify an image and copy it to the reader as `/firmware.bin` |

| Option | Meaning |
|---|---|
| `--board BOARD` | Which build: `x3-x4`, `sticky`, `x4pro`, `x4c`, `papermono`, `metalio_eink4`, `eego_a4`, `picco`, `onepage`, `ws397`. Detected automatically for the X3 and X4 only. |
| `--tag TAG` | A specific release, such as `2.1.0` (default: the latest) |
| `--out DIR` | `download`: where to save the image (default: the current folder) |
| `FILE` | `push`: an image already on the computer. Without it, the release image is downloaded first. |
| `--force` | `push`: copy the image even if it is not newer than the installed version, or the board cannot update from the SD card |
| `--dry-run` | `push`: download and verify, but do not upload |
| `-y`, `--yes` | `push`: do not ask for confirmation |

```console
$ xpoint firmware latest --board x3-x4
Release 2.1.0 (published 2026-12-15)
  x3-x4          crosspoint-2.1.0-x3-x4.bin  5.2 MB  sha256 84a98c7ec30b6577f15c9fa8dd83304b46952bff47e941ff794d428dc3021cb0
The reader runs 2.1.0: it is up to date.

$ xpoint firmware download --out fw
Downloaded crosspoint-2.1.0-x3-x4.bin (5.2 MB) to fw/crosspoint-2.1.0-x3-x4.bin
Checked: SHA-256 84a98c7ec30b6577f15c9fa8dd83304b46952bff47e941ff794d428dc3021cb0, image is for board x3-x4.

$ xpoint firmware push
The reader already runs 2.1.0, and this image is 2.1.0, which is not newer. Use --force to copy it anyway. Nothing was changed.

$ xpoint firmware push --force fw/crosspoint-2.1.0-x3-x4.bin
This will copy crosspoint-2.1.0-x3-x4.bin (5.2 MB, version 2.1.0, for board x3-x4) to /firmware.bin on the reader's SD card, replacing any file of that name. The reader now runs 2.1.0.
Proceed? [y/N] y
Copied crosspoint-2.1.0-x3-x4.bin (5.2 MB, version 2.1.0, for board x3-x4) to /firmware.bin on the reader.
xpoint cannot start the installation. To finish, on the reader:
  1. On the reader, leave File Transfer and open Settings > System > SD Card Firmware Update.
  2. Choose firmware.bin and confirm the update.
  3. Keep the reader charged and do not power it off until it has restarted.
```

The release details in this example are real: they came from the upstream
2.1.0 release on 2026-12-23. The reader in the example is the simulated one.
Without `--board`, `firmware latest` lists the image for every board.

Where images come from and how they are checked:

- Images are downloaded only from the upstream project's release page,
  <https://github.com/crosspoint-reader/crosspoint-reader/releases>. No other
  source is accepted.
- Each download is checked against the size and SHA-256 checksum that GitHub
  reports for that file.
- The image must carry the board tag that matches your reader. An image for a
  different board is refused and nothing is uploaded.
- The reader checks the image again before it installs anything.

Notes:

- `push` replaces any existing `/firmware.bin` on the SD card.
- For boards other than the X3 and X4, pass `--board`. This tool does not
  know how those boards identify themselves.
- The BOOX Picco build cannot update from the SD card, so `push` refuses it
  unless `--force` is given.
- `push --dry-run` still downloads and verifies the image; it only skips the
  upload.
- GitHub limits anonymous lookups per hour. If you see a rate-limit error,
  wait and try again.
- Firmware updates carry risk. Read the upstream
  [release notes](https://github.com/crosspoint-reader/crosspoint-reader/releases)
  first, keep the reader charged, and do not power it off during the update.

### `xpoint backup`

```text
xpoint backup [--to DIR] [--path REMOTE_DIR] [--no-settings] [--dry-run]
```

| Option | Meaning |
|---|---|
| `--to DIR` | Where to create the backup folder (default: the current folder) |
| `--path REMOTE_DIR` | Back up only this folder on the reader (default `/`) |
| `--no-settings` | Do not save the settings |
| `--dry-run` | Show what would be downloaded |

Creates `DIR/crosspoint-backup-YYYYMMDD-HHMMSS/` containing:

| Item | Contents |
|---|---|
| `sdcard/` | The files from the reader |
| `status.json` | Firmware version, model and network details at the time |
| `settings.json` | The settings, as the reader reports them |
| `manifest.json` | What was saved and what was skipped, with sizes |

```console
$ xpoint backup --to backups
Backed up 9 files (7.3 MB) to backups/crosspoint-backup-20261223-142349
Hidden files, saved Wi-Fi and OPDS passwords, and reading caches are not included: the reader does not hand them out.
```

Notes:

- `backup` only reads from the reader. It changes nothing on it.
- **It is not a complete image of the card.** Hidden files, saved Wi-Fi and
  OPDS passwords, and reading caches are not included, because the firmware
  does not hand them out. Skipped items are listed in `manifest.json`.
- There is no `restore` command. To put files back, use
  `xpoint send` or `xpoint sync` from the `sdcard/` folder.
- A large library takes a long time over the reader's Wi-Fi.

### `xpoint convert`

```text
xpoint convert [-o OUT.epub] [--title T] [--author A] [--language LANG] FILE
```

| Option | Meaning |
|---|---|
| `FILE` | A `.txt`, `.md`, `.markdown`, `.html` or `.htm` file |
| `-o`, `--output OUT.epub` | Output file (default: `FILE` with the extension `.epub`) |
| `--title T` | Book title (default: the first heading, or the file name) |
| `--author A` | Author |
| `--language LANG` | Language code (default `en`) |

```console
$ xpoint convert essay.md
Wrote essay.epub (2 chapters, 2.7 KB).

$ xpoint convert essay.md
essay.epub already exists. Choose another name with -o, or remove it first.
```

Notes:

- Runs on the computer only. No reader is needed.
- Will not overwrite an existing output file.
- This is a small, basic converter. Markdown support covers headings,
  paragraphs, emphasis, code, lists, block quotes, rules and links; anything
  else is kept as plain text. Images are dropped. Each top-level heading
  starts a new chapter. For anything complex, use a dedicated tool such as
  Calibre or Pandoc and send the result with `xpoint send`.

## Configuration

`xpoint` needs to know the reader's address. It looks in this order and uses
the first one it finds:

1. The `--host` option
2. The `XPOINT_HOST` environment variable
3. The config file
4. A search of the network (the same one `xpoint find` does). If exactly one
   reader answers, it is used. If none or several answer, the command stops
   with exit code 3.

Giving the address is faster and more dependable than searching every time.

### Config file

| System | Location |
|---|---|
| Linux, macOS | `$XDG_CONFIG_HOME/xpoint/config.ini`, or `~/.config/xpoint/config.ini` |
| Windows | `%APPDATA%\xpoint\config.ini` |
| Any | the path in the `XPOINT_CONFIG` environment variable, if set |

```ini
[device]
host = 192.168.1.50
port = 80
ws_port = 81
timeout = 10
```

Every key is optional. `xpoint` reads this file and never writes it. A
missing file is fine; a file that cannot be parsed is an error (exit code 2).

### Environment variables

| Variable | Meaning |
|---|---|
| `XPOINT_HOST` | Reader address, in any form `--host` accepts |
| `XPOINT_WS_PORT` | WebSocket upload port |
| `XPOINT_CONFIG` | Path of the config file |

## Scripting

### JSON output

With `--json`, a command prints exactly one JSON object on standard output
and nothing else there. Progress and human-readable messages go to standard
error.

Success:

```console
$ xpoint ls --json /Notes
{"ok": true, "command": "ls", "path": "/Notes", "entries": [{"name": "reading-list.txt", "path": "/Notes/reading-list.txt", "size": 1536, "is_dir": false, "is_epub": false}]}
```

Failure:

```console
$ xpoint ls --json /Nope
{"ok": false, "command": "ls", "error": {"type": "NotFoundError", "message": "There is no file or folder called /Nope on the reader.", "exit_code": 4}}
```

The same message is also printed on standard error, and the exit code is 4.

In `--json` mode `xpoint` never asks a question. A command that would need
confirmation (`rm -r`, `sync --delete`, `firmware push`) stops with exit code
2 unless `--yes` is given.

The fields for each command are listed in
[docs/architecture.md](docs/architecture.md), section 10.5. While the version
is below 1.0 they may still change; changes are recorded in the
[changelog](CHANGELOG.md).

### Exit codes

| Code | Meaning |
|---|---|
| 0 | Success, including "nothing to do" |
| 1 | Unexpected internal error |
| 2 | Bad usage, invalid path, a problem with a local file, or confirmation not given |
| 3 | Reader not found or not reachable |
| 4 | The reader refused the request (not found, already exists, protected, and so on) |
| 5 | A transfer failed or was cut short |
| 6 | Partial failure: some items worked and some did not |
| 7 | Firmware lookup, download or verification failed |
| 8 | Conversion to EPUB failed |
| 130 | Interrupted with Ctrl-C |

### Example

Send new books from a folder each night, only if the reader happens to be on
File Transfer:

```sh
#!/bin/sh
export XPOINT_HOST=192.168.1.50

xpoint info --quiet >/dev/null 2>&1
case $? in
  0) ;;
  3) echo "Reader is not on File Transfer; nothing to do."; exit 0 ;;
  *) echo "Unexpected problem talking to the reader." >&2; exit 1 ;;
esac

xpoint sync --quiet ~/Books/to-reader /Books
status=$?
if [ "$status" -ne 0 ]; then
  echo "Sync finished with exit code $status" >&2
fi
exit "$status"
```

List every EPUB on the reader, one path per line (this one needs
[`jq`](https://jqlang.github.io/jq/)):

```sh
xpoint ls -R --json / | jq -r '.entries[] | select(.is_epub) | .path'
```

## Safety and security

### What `xpoint` will and will not do to your files

- **Nothing on the reader is deleted** except by `xpoint rm`, or by
  `xpoint sync` with `--delete`.
- **Nothing on the reader is overwritten** unless you ask: `--overwrite` on
  `send`; `sync`, whose job is to replace changed files; and `firmware push`,
  which replaces `/firmware.bin`.
- **Nothing on the computer is overwritten** by `pull` without `--overwrite`.
  `backup` and `convert` refuse to write over existing output.
- **`--dry-run`** is available on every command that changes anything. It
  sends read requests only and prints what would happen.
- **Confirmation** is asked before `rm -r`, before `sync --delete` removes
  anything, and before `firmware push`. The default answer is no.
- Failed writes are never retried automatically.

### The reader's web server has no password and no encryption

This is how the firmware's File Transfer feature works, and it applies to the
reader's own web page just as much as to this tool:

- Traffic is plain HTTP. Anyone on the same network can see it.
- Anyone on the same network can list, download, upload and delete files on
  the reader, and change its settings, while File Transfer is open.
- In hotspot mode the reader's Wi-Fi network is open, with no password.

So: **use File Transfer only on networks you trust**, such as your home
network, and close the File Transfer screen when you are done. Avoid public
Wi-Fi.

### Firmware

- Images are downloaded only from the
  [upstream releases](https://github.com/crosspoint-reader/crosspoint-reader/releases)
  and are verified by size, SHA-256 checksum and board tag before they are
  copied anywhere.
- `xpoint` cannot start an installation. A person has to choose the file and
  confirm on the reader.

### Privacy

`xpoint` sends no telemetry and stores no credentials. It contacts only your
reader, and, for the `firmware` commands, GitHub.

To report a security problem, see [SECURITY.md](SECURITY.md).

## Troubleshooting

The common cases. More detail is in
[docs/troubleshooting.md](docs/troubleshooting.md).

| Symptom | Likely cause and fix |
|---|---|
| "Could not reach the reader" (exit 3) | The reader is asleep or not on the File Transfer screen. Wake it, open File Transfer, wait for the address to appear, try again. |
| The reader cannot see your Wi-Fi | Readers such as the Xteink X4 use 2.4 GHz Wi-Fi only. Connect it to a 2.4 GHz network. |
| `xpoint find` finds nothing | A firewall or router is blocking the search. Use the address on the reader's screen: `--host 192.168.1.50`. |
| Using the reader's hotspot | Join the open `CrossPoint-Reader` network; the reader is normally at `192.168.4.1`. There is no internet on that network, so download firmware beforehand. |
| "Upload already in progress", or things hang | The reader handles one request and one upload at a time. Run one `xpoint` command at a time and close the reader's web page in your browser. |
| Timeouts | The reader is slow while writing to its SD card. Move closer to the router, or raise the limit: `--timeout 30`. |
| A folder will not delete | It holds hidden files. Turn on *Show Hidden Files*: `xpoint settings set showHiddenFiles=on`. |
| `sync` ignored an edited file | The size did not change. Use `--force`. |

## How it works

`xpoint` speaks to the web server that the
[CrossPoint Reader firmware](https://github.com/crosspoint-reader/crosspoint-reader)
runs during File Transfer:

- **HTTP on port 80** for status, listings, downloads, uploads, folder and
  file changes, and settings.
- **WebDAV on the same port** for moving and renaming folders.
- **WebSocket on port 81** for uploads when you choose `--via ws`.
- **UDP port 8134** and the name `crosspoint.local` to find the reader.

The reader handles one request at a time, so `xpoint` never works in
parallel. Everything `xpoint` knows about the protocol is written down, with
references into the firmware source, in
[docs/device-api.md](docs/device-api.md). A shorter tour is in
[docs/how-it-works.md](docs/how-it-works.md).

## Compatibility

| Firmware | Status |
|---|---|
| [CrossPoint Reader](https://github.com/crosspoint-reader/crosspoint-reader) 2.1.0 | Tested against the simulated device only. **Not yet confirmed on hardware.** |
| CrossPoint Reader newer than 2.1.0 | Untested |
| CrossPoint Reader older than 2.1.0 | Untested. `xpoint` prints a warning and continues. Some requests may not exist in older versions. |
| Forks and other firmware based on CrossPoint | Untested. `xpoint` prints a warning when the reader reports a different firmware family. |
| Stock Xteink firmware | Not supported |

| Reader | Status |
|---|---|
| Xteink X4, X3 | Not yet confirmed on hardware. Board is detected automatically for firmware commands. |
| Other boards with a CrossPoint build | Not yet confirmed on hardware. Pass `--board` to firmware commands. |

If you can confirm or correct any row, please
[open an issue](https://github.com/mitchellfarley/crosspoint-cli/issues).

## Roadmap

Nothing here is promised. In rough order:

1. Confirm behaviour on real hardware and fix whatever differs. This comes
   before any new feature.
2. Publish to PyPI once that is done.
3. Manage saved Wi-Fi networks and OPDS servers (the firmware has requests
   for both).
4. Manage fonts on the SD card.
5. Track firmware changes after 2.1.0.

Not planned, because the firmware does not allow it: battery and storage
readouts, remote firmware installation, and sync by date or checksum.

## Contributing

Contributions are welcome, and reports from people with a real reader are the
most useful thing right now. See [CONTRIBUTING.md](CONTRIBUTING.md) for how to
run the tests against the simulated device, the standard-library-only rule,
and how to report behaviour that differs from the simulator.

## Acknowledgements

- The **[CrossPoint Reader](https://github.com/crosspoint-reader/crosspoint-reader)
  contributors**, who wrote the firmware and its File Transfer server. This
  tool exists only because their work is open source and clearly written.
  Project site: <https://crosspointreader.com>.
- The **CrossPoint Calibre plugin**
  ([crosspoint-reader/calibre-plugins](https://github.com/crosspoint-reader/calibre-plugins)),
  the reference client for the discovery and WebSocket upload protocols.

### Related projects

This is not the first or the only command-line client for CrossPoint's File
Transfer server. If `xpoint` is not what you need, or you want something whose
author has used it on a real reader, look at these community projects. None of
them, and nothing here, is official.

| Project | Language | Notes |
|---|---|---|
| [x4m](https://github.com/LowFlowIO/x4m) | Go | Upload, sync, list and delete |
| [x4-cli](https://github.com/0xPD33/x4-cli) | Rust | Find, list, add, sync, delete, download, move |
| [crossload](https://github.com/eelcoh/crossload) | Rust | Command line and full-screen library manager across computer and readers |
| [happyjake/crosspoint-cli](https://github.com/happyjake/crosspoint-cli) | Python | Send, list, delete, download; a different project with the same name as this one |
| [jwoos/crosspoint-cli](https://github.com/jwoos/crosspoint-cli) | Rust | File and folder commands; also the same name |
| [jordanmessina/crosspoint-cli](https://github.com/jordanmessina/crosspoint-cli) | TypeScript | File commands with JSON output; also the same name |
| [crosspoint-api](https://github.com/NoelleStern/crosspoint-api) | Rust | A library for the same HTTP API |
| [crosspoint-reader-mcp](https://github.com/eamonliu/crosspoint-reader-mcp) | Rust | An MCP server and tray app, including settings and firmware workflows |

These descriptions come from each project's own README as read on 2026-12-23;
none of them was installed or run. There are also many apps, browser
extensions and integrations that send books to a CrossPoint reader; the
[`crosspoint` topic on GitHub](https://github.com/topics/crosspoint) is a good
place to browse.

Because several projects share the name `crosspoint-cli`, check that you are
looking at the one you meant. This one installs a command called `xpoint`.

CrossPoint Reader and Xteink are names of their respective owners. They are
used here only to say what this tool works with.

## Licence

[MIT](LICENSE). Copyright 2026 crosspoint-cli contributors.

The CrossPoint Reader firmware is a separate project under its own licence.
This repository contains none of its code.
