# Changelog

All notable changes to this project are recorded in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the project uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
While the version is below 1.0.0, commands, flags and JSON output may still
change between minor versions.

## [Unreleased]

Nothing yet.

## [0.1.0] - 2026-12-28

The first release. It was written from
the [CrossPoint Reader](https://github.com/crosspoint-reader/crosspoint-reader)
firmware source at tag 2.1.0. The automated tests use a simulated device. On
2026-12-28 every command was run by hand against a physical Xteink X4 over
Wi-Fi, first with firmware 2.0.0 and then with 2.1.0, and worked.

### Added

- Eleven small commands, designed to be run by an AI agent or a script:
  - `xpoint find`: discover readers on the local network (UDP broadcast, then
    `crosspoint.local`, then the hotspot address).
  - `xpoint info`: firmware version, model, network mode, signal, uptime and
    free memory.
  - `xpoint ls`: list files and folders, with long (`-l`) and recursive
    (`-R`) modes.
  - `xpoint send` and `xpoint pull`: upload and download files and whole
    folders, with `--overwrite`, `--skip-existing` and `--dry-run`.
  - `xpoint rm`, `xpoint mv`, `xpoint mkdir`: delete, move, rename and create,
    including recursive delete and folder moves.
  - `xpoint settings list`, `get` and `set`: read and change device settings.
  - `xpoint fonts list`, `add` and `rm`: show, install and delete the extra
    font families on the SD card, through the firmware's font API. A folder
    is one family; a file named `Family_SIZE.cpfont` goes to that family;
    `--family` names it otherwise. Files are checked before they are sent,
    an existing file is not replaced without `--overwrite`, and the result
    is read back from the reader. `rm` needs `--yes`.
  - `xpoint sleep list`, `add` and `rm`: show, add and delete the `.bmp`
    pictures the reader shows while asleep (the `/sleep` folder). `add`
    checks the BMP header first, and `list` and `add` say when the reader's
    Sleep Screen setting means the pictures are not shown. `rm` needs
    `--yes`.
- Agent-first behaviour:
  - No command ever waits for input. Deleting needs `--yes`; overwriting needs
    `--overwrite`; `mv` never overwrites.
  - `--json` on every command: one JSON object on standard output, for
    success and for failure.
  - Failures carry a stable `error` code, a plain `message`, a `hint` saying
    what to do next, and a documented exit code.
  - `--dry-run` on every command that changes something.
  - No colour, and no progress line unless a person is watching a terminal.
- Device address from `--host`, `XPOINT_HOST`, a config file, or discovery.
- `AGENTS.md`, and an installable agent skill in `skills/xpoint/`.
- Recipes (`docs/recipes.md`) for mirroring a folder, backing up the card,
  staging a firmware update, installing an official font and sending a web
  page or note, built from the eleven commands and ordinary tools.
- A simulated device (`tests/mock_device.py`) and a test suite that runs
  without hardware and without network access, on Python 3.9, 3.11 and 3.13
  in continuous integration.

### Fixed

- `xpoint settings get KEY` returned every setting on firmware 2.0.0, which
  ignores the `?keys=` filter that 2.1.0 added. `xpoint` now filters the
  reply itself, so only the keys asked for come back on either version.
- `mv` and `mkdir` no longer end an "already exists" error with a hint that
  names `--overwrite` and `--skip-existing`, flags those commands do not
  have. The hint now says what those commands can do.
- The firmware warning now appears for versions older than 2.0.0, the oldest
  version checked on a real reader (it was 2.1.0).

### Removed before the first release

Earlier development versions had more commands. They were removed to keep the
tool small; none of them was ever released.

- `sync`, `backup`, `convert` (and `send --epub`) and the `firmware` command
  group. Use the recipes instead.
- The WebSocket upload path (`send --via ws`, `--ws-port`, `XPOINT_WS_PORT`).
  Uploads use HTTP only.
- Confirmation prompts. Exit codes 7 and 8 are retired and will not be
  reused.

### Known limitations

- Checked on real hardware with one reader only: an Xteink X4 on firmware
  2.0.0, joined to a Wi-Fi network. Firmware 2.1.0, the reader's own
  hotspot, the X3 and other models, and macOS and Windows are unconfirmed.
- Fonts and pictures are sent as they are: no font or image conversion.
- No battery level or free-space figures: the firmware does not expose them.
- No file dates or checksums: the firmware reports names and sizes only.
- Firmware cannot be installed remotely.
- Wi-Fi, OPDS and plugin management are not covered.

[Unreleased]: https://github.com/mitchellfarley/crosspoint-cli/compare/v0.1.0...main
[0.1.0]: https://github.com/mitchellfarley/crosspoint-cli/releases/tag/v0.1.0
