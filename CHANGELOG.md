# Changelog

All notable changes to this project are recorded in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the project uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
While the version is below 1.0.0, commands, flags and JSON output may still
change between minor versions.

## [Unreleased]

### Added

Everything below is planned for the first release, 0.1.0. It was written from
the [CrossPoint Reader](https://github.com/crosspoint-reader/crosspoint-reader)
firmware source at tag 2.1.0 and tested against a simulated device only. It
has not yet been confirmed on a physical reader.

- `xpoint find`: discover readers on the local network (UDP broadcast, then
  `crosspoint.local`, then the hotspot address).
- `xpoint info`: firmware version, model, network mode, signal, uptime and
  free memory.
- `xpoint ls`: list files and folders, with long (`-l`) and recursive (`-R`)
  modes.
- `xpoint send` and `xpoint pull`: upload and download files and whole
  folders, with `--overwrite`, `--skip-existing` and `--dry-run`. Uploads use
  HTTP by default; the WebSocket upload path is available with `--via ws`.
- `xpoint rm`, `xpoint mv`, `xpoint mkdir`: manage files and folders,
  including recursive delete (with confirmation) and folder moves.
- `xpoint sync`: one-way mirror of a local folder to the reader, comparing
  file sizes, with optional `--delete`.
- `xpoint settings list`, `get` and `set`: read and change device settings.
- `xpoint firmware latest`, `download` and `push`: look up the official
  release, download and verify an image (size, SHA-256, board tag), and copy
  it to the SD card as `/firmware.bin`. The installation itself is finished
  on the reader.
- `xpoint backup`: download the SD card contents, status and settings into a
  dated folder.
- `xpoint convert`: turn a text, Markdown or HTML file into an EPUB, locally.
  Also available as `send --epub`.
- `--json` output and documented exit codes for every command.
- Device address from `--host`, `XPOINT_HOST`, a config file, or discovery.
- A simulated device (`tests/mock_device.py`) and a test suite that runs
  without hardware and without network access.
- Documentation: README, device API notes, architecture notes,
  troubleshooting guide.

### Known limitations

- Not verified on real hardware.
- No battery level or free-space figures: the firmware does not expose them.
- `sync` cannot detect an edit that leaves the file size unchanged.
- Firmware cannot be installed remotely.
- Wi-Fi, OPDS, font and plugin management are not covered.

[Unreleased]: https://github.com/mitchellfarley/crosspoint-cli/commits/main
