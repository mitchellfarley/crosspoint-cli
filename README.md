# crosspoint-cli

[![CI](https://github.com/mitchellfarley/crosspoint-cli/actions/workflows/ci.yml/badge.svg)](https://github.com/mitchellfarley/crosspoint-cli/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

`xpoint` is a small command-line tool that lets AI agents and scripts operate
an e-reader running the CrossPoint Reader firmware: list, send, fetch, move
and delete files, manage fonts and sleep screen images, and read or change
settings, over Wi-Fi.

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

**Version 0.1.0. Early. Checked on one real reader so far.**

- It was written by reading the
  [firmware source](https://github.com/crosspoint-reader/crosspoint-reader)
  at tag 2.1.0. Its automated tests run against a simulated reader written
  from that same source.
- On 2026-12-28 every command was run by hand against a physical Xteink X4
  joined to a Wi-Fi network, first with CrossPoint 2.0.0 and then with
  2.1.0, and worked.
- Not yet checked on hardware: the reader's own hotspot, the X3 and other
  models. Where the simulator and a real reader differ there,
  this tool will be wrong.
- It has been used by one AI agent (Claude Code) on real tasks: sending
  files, installing a font, and changing settings on the X4 above. Other
  agents have not been tried.
- Most of the code and documentation was written with an AI coding assistant
  (Claude), working from the firmware source.
- It is not published on PyPI.

If you try it on a reader, please
[open an issue](https://github.com/mitchellfarley/crosspoint-cli/issues) and
say what worked and what did not, with your model and firmware version.

## Why

CrossPoint Reader's File Transfer screen starts a small web server on the
reader. People use it through the web page it serves, the CrossPoint Calibre
plugin, or WebDAV. There is no official command-line client.

`xpoint` exists so that you can ask an AI agent, such as Claude Code or
Google Antigravity, to "put this book on my reader" or "tidy up the Books
folder", and have it do so safely. It is built for that user first:

- **Eleven small commands** that each do one thing, and nothing else.
- **It never asks a question**, so an agent is never left waiting. Deleting
  needs `--yes`; replacing a file needs `--overwrite`.
- **`--json` everywhere**: one JSON object for success or failure, with a
  stable error code and a hint that says what to do next.
- **`--dry-run`** on every command that changes something.
- **No dependencies**: one Python package, standard library only.

It works just as well from a shell script or by hand.

## Requirements

- Python 3.9 or newer.
- A reader running [CrossPoint Reader](https://github.com/crosspoint-reader/crosspoint-reader)
  firmware (written against 2.1.0, checked on a reader running 2.0.0 and 2.1.0),
  **awake and showing its File Transfer
  screen**. The reader only answers while that screen is open.
- The computer on the same network as the reader, or joined to the reader's
  own hotspot.

The test suite runs on Linux in continuous integration. The code is written
to work on macOS and Windows too, but has not been run there.

## Install

```sh
pipx install git+https://github.com/mitchellfarley/crosspoint-cli
```

or, from a clone, `pip install .`. The command is `xpoint`. This project is
not on PyPI, and the PyPI package that happens to be called `xpoint` is
unrelated, so do not `pip install xpoint`.

## Use it with an AI agent

1. Install `xpoint` as above.
2. Give the agent the instructions:
   - **Claude Code:** copy the [`skills/xpoint`](skills/xpoint) folder into
     `~/.claude/skills/` (for all your projects) or into `.claude/skills/`
     inside one project.
   - **Other agents that use `SKILL.md` skills**, such as Google
     Antigravity: copy the same folder into that agent's skills folder; see
     its documentation for where that is.
   - **Any other agent:** point it at [AGENTS.md](AGENTS.md), or paste that
     file into its instructions.
3. On the reader, open **File Transfer** and wait for it to show an address.
4. Ask for what you want, for example: *"Send `Moby Dick.epub` to the Books
   folder on my reader at 192.168.1.50."*

Agents decide for themselves which commands they may run without asking you.
A sensible setup allows the read-only commands (`find`, `info`, `ls`,
`settings list`, `settings get`, `fonts list`, `sleep list`) freely and has
the agent check with you before anything with `--yes` or `--overwrite`, and
before `settings set`.

## Use it yourself

```console
$ xpoint find
Looking for readers on this network...
192.168.1.50  firmware 2.1.0  X4  on Wi-Fi  CrossPoint-Reader-A1B2C3D4E5F6

$ export XPOINT_HOST=192.168.1.50

$ xpoint ls -l /Books
         -  folder  Short Stories/
    1.8 MB  epub    Dracula.epub
  891.0 KB  epub    Frankenstein.epub

$ xpoint send --to /Books "Moby Dick.epub"
sent  Moby Dick.epub -> /Books/Moby Dick.epub (1.2 MB)
1 sent, 0 skipped, 0 failed (1.2 MB).

$ xpoint rm /Books/Frankenstein.epub
error: Refusing to delete 1 item without --yes.
hint: Re-run with --yes, or use --dry-run to see what would be deleted.

$ xpoint fonts add ./Literata
added  ./Literata/Literata_12.cpfont -> font family Literata (390.6 KB)
added  ./Literata/Literata_14.cpfont -> font family Literata (390.6 KB)
2 added, 0 skipped, 0 failed (781.3 KB).
Choose the font on the reader, or with: xpoint settings set fontFamily=NAME

$ xpoint fonts list
Literata  12, 14 pt  (2 files, 781.3 KB)

$ xpoint sleep add beach.bmp
added  beach.bmp -> /sleep/beach.bmp (46.9 KB, 480 x 800)
1 added, 0 skipped, 0 failed (46.9 KB).

$ xpoint sleep list
   46.9 KB  /sleep/beach.bmp
```

(Sample output captured from the real command talking to the simulated
reader, with the address changed to a typical home one.)

## Commands

| Command | What it does |
|---|---|
| `xpoint find` | Search the network for readers |
| `xpoint info` | Firmware version, model, address and network details |
| `xpoint ls [-l] [-R] [PATH]` | List a folder |
| `xpoint send [--to DIR] [--overwrite \| --skip-existing] SRC...` | Upload files and folders |
| `xpoint pull [--to DIR] [--overwrite \| --skip-existing] REMOTE...` | Download files and folders |
| `xpoint rm [-r] --yes PATH...` | Delete files and folders |
| `xpoint mv SRC DST` | Move or rename; never overwrites |
| `xpoint mkdir [-p] PATH...` | Create folders |
| `xpoint settings list \| get [KEY...] \| set KEY=VALUE...` | Read and change settings |
| `xpoint fonts list \| add [--family NAME] SRC... \| rm --yes FAMILY...` | Show, install and delete the extra fonts on the SD card |
| `xpoint sleep list \| add IMAGE.bmp... \| rm --yes NAME...` | Show, add and delete the pictures shown while the reader sleeps |

Global options: `--host HOST`, `--port N`, `--timeout SECONDS`, `--json`,
`-q/--quiet`, `-v/--verbose`. `send`, `pull`, `rm`, `mv`, `mkdir`,
`settings set`, and the `add` and `rm` actions of `fonts` and `sleep` also
take `--dry-run`. Run `xpoint COMMAND --help` for each
command's options and an example.

The full reference, with the JSON output of every command, the error codes
and the exit codes, is [AGENTS.md](AGENTS.md).

`xpoint` finds the reader's address from, in order: `--host`, the
`XPOINT_HOST` environment variable, a config file
(`~/.config/xpoint/config.ini`, or `%APPDATA%\xpoint\config.ini` on Windows,
with a `[device]` section containing `host = 192.168.1.50`), and finally a
search of the network.

### JSON and exit codes

```console
$ xpoint ls --json /Notes
{"ok": true, "command": "ls", "path": "/Notes", "entries": [{"name": "reading-list.txt", "path": "/Notes/reading-list.txt", "size": 1536, "is_dir": false, "is_epub": false}]}

$ xpoint ls --json /Nope
{"ok": false, "command": "ls", "error": "not_found", "message": "There is no file or folder called /Nope on the reader.", "hint": "Check the path with xpoint ls.", "exit_code": 4}
```

| Exit code | Meaning |
|---|---|
| 0 | Success |
| 1 | Internal error |
| 2 | Bad usage, invalid path, local file problem, or a delete without `--yes` |
| 3 | Reader not found or not reachable |
| 4 | The reader refused the request (not found, already exists, protected) |
| 5 | A transfer failed or was cut short, or the reply to a change was lost so its result is unknown |
| 6 | Some items worked and some did not |
| 130 | Interrupted |

## What it does not do

There is no `sync`, `backup`, `convert` or `firmware` command. Each is a few
lines built from the commands above and ordinary tools; see
[docs/recipes.md](docs/recipes.md) for mirroring a folder, backing up the SD
card, sending a web page or note, installing an official font, and staging
a firmware update.

Limits that come from the firmware, not from this tool:

- **No battery level and no free-space figure.** The reader does not report
  them.
- **No file dates or checksums**, only names and sizes.
- **Firmware cannot be installed over the network.** A file can be copied to
  the SD card; a person then installs it on the reader.
- **One request at a time.** Do not run two `xpoint` commands at once.
- Hidden files (names starting with a dot) cannot be downloaded or changed.
- **Fonts must be in the reader's own format.** The X3 and X4 take only
  `.cpfont` files; `xpoint` does not convert fonts. Sleep images must be
  uncompressed `.bmp` files; `xpoint` does not convert pictures.

## Safety and security

- Nothing on the reader is deleted without `--yes` (`rm`, `fonts rm`,
  `sleep rm`). Nothing is
  overwritten, on the reader or the computer, without `--overwrite`.
  Deleted files are gone; the reader has no recycle bin.
- With an address given, `xpoint` contacts only that address. Without one
  it searches the local network (a UDP broadcast, a lookup of
  `crosspoint.local`, and a request to whatever answers); pass `--host` to
  avoid the search. It contacts no internet service, sends no telemetry and
  stores no credentials.
- `pull` writes the file names the reader reports. Download into a new,
  empty folder (`--to`), not into your home or a project folder.
- **The reader's web server has no password and no encryption.** That is how
  the firmware's File Transfer feature works. While that screen is open,
  anyone on the same network can read, change and delete the reader's files,
  and the reader's own hotspot is an open network. Use File Transfer only on
  networks you trust, and close the screen when you are done.

To report a security problem, see [SECURITY.md](SECURITY.md).

## Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| `device_unreachable` (exit 3) | The reader is asleep or not on File Transfer. Wake it, open File Transfer, wait for the address, try again. |
| The reader cannot see your Wi-Fi | Readers such as the Xteink X4 use 2.4 GHz Wi-Fi only. |
| `xpoint find` finds nothing | A firewall or router is blocking the search. Use the address on the reader's screen with `--host`. |
| Using the reader's hotspot | Join the open `CrossPoint-Reader` network; the reader is normally at `192.168.4.1`. |
| Commands hang or collide | The reader handles one request at a time. Run one command at a time and close the reader's web page in your browser. |
| Timeouts | The reader is slow while writing to its SD card. Move closer to the router, or pass `--timeout 30`. |

More in [docs/troubleshooting.md](docs/troubleshooting.md). How the tool
talks to the reader: [docs/how-it-works.md](docs/how-it-works.md) and
[docs/device-api.md](docs/device-api.md).

## Compatibility

| Firmware | Status |
|---|---|
| [CrossPoint Reader](https://github.com/crosspoint-reader/crosspoint-reader) 2.0.0 | Every command checked by hand on a physical Xteink X4 over Wi-Fi (2026-12-28). |
| CrossPoint Reader 2.1.0 | The version the tool was written against. Every command checked by hand on the same X4 over Wi-Fi (2026-12-28). |
| Other CrossPoint Reader versions | Untested. `xpoint` warns when the version is older than 2.0.0. |
| Forks | Untested. `xpoint` warns when the reader reports a different firmware family. |
| Stock Xteink firmware | Not supported |

## Contributing

Reports from people with a real reader, above all other models and firmware
versions, are the most useful thing right now.
See [CONTRIBUTING.md](CONTRIBUTING.md). The tool is meant to stay small:
new commands will usually be declined in favour of a recipe.

## Acknowledgements and related projects

- The **[CrossPoint Reader](https://github.com/crosspoint-reader/crosspoint-reader)
  contributors**, who wrote the firmware and its File Transfer server.
  Project site: <https://crosspointreader.com>.
- The **CrossPoint Calibre plugin**
  ([crosspoint-reader/calibre-plugins](https://github.com/crosspoint-reader/calibre-plugins)),
  the upstream project's own client for the same server.

This is not the first or the only command-line client for CrossPoint's File
Transfer server, and some of the others say they were tested on real readers.
None of them, and nothing here, is official.

| Project | Language | Notes |
|---|---|---|
| [x4m](https://github.com/LowFlowIO/x4m) | Go | Upload, sync, list and delete |
| [x4-cli](https://github.com/0xPD33/x4-cli) | Rust | Find, list, add, sync, delete, download, move |
| [crossload](https://github.com/eelcoh/crossload) | Rust | Command line and full-screen library manager |
| [happyjake/crosspoint-cli](https://github.com/happyjake/crosspoint-cli) | Python | Send, list, delete, download; same name as this project |
| [jwoos/crosspoint-cli](https://github.com/jwoos/crosspoint-cli) | Rust | File and folder commands; same name |
| [jordanmessina/crosspoint-cli](https://github.com/jordanmessina/crosspoint-cli) | TypeScript | File commands with JSON output; same name |
| [crosspoint-api](https://github.com/NoelleStern/crosspoint-api) | Rust | A library for the same HTTP API |
| [crosspoint-reader-mcp](https://github.com/eamonliu/crosspoint-reader-mcp) | Rust | An MCP server for AI assistants, including settings and firmware workflows |

These descriptions come from each project's own README as read on
2026-12-23; none was installed or run. Several projects share the name
`crosspoint-cli`; this one installs a command called `xpoint`.

CrossPoint Reader and Xteink are names of their respective owners, used here
only to say what this tool works with.

## Licence

[MIT](LICENSE). Copyright 2026 crosspoint-cli contributors. The CrossPoint
Reader firmware is a separate project under its own licence; this repository
contains none of its code.
