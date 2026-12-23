# Changelog

All notable changes to this project are recorded in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the project uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
While the version is below 1.0.0, commands, flags and JSON output may still
change between minor versions.

## [Unreleased]

Everything below is planned for the first release, 0.1.0. It was written from
the [CrossPoint Reader](https://github.com/crosspoint-reader/crosspoint-reader)
firmware source at tag 2.1.0 and tested against a simulated device only. It
has not yet been confirmed on a physical reader.

### Added

- Nine small commands, designed to be run by an AI agent or a script:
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
- Agent-first behaviour:
  - No command ever waits for input. `rm` needs `--yes`; overwriting needs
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
  staging a firmware update and sending a web page or note, built from the
  nine commands and ordinary tools.
- A simulated device (`tests/mock_device.py`) and a test suite that runs
  without hardware and without network access, on Python 3.9, 3.11 and 3.13
  in continuous integration.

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

- Not verified on real hardware.
- No battery level or free-space figures: the firmware does not expose them.
- No file dates or checksums: the firmware reports names and sizes only.
- Firmware cannot be installed remotely.
- Wi-Fi, OPDS, font and plugin management are not covered.

[Unreleased]: https://github.com/mitchellfarley/crosspoint-cli/commits/main
