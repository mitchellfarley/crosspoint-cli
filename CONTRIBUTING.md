# Contributing

Thank you for your interest. `crosspoint-cli` is an unofficial community tool
for the [CrossPoint Reader](https://github.com/crosspoint-reader/crosspoint-reader)
firmware. It is not part of that project; please send firmware bugs and
feature requests upstream, not here.

## The most useful contribution right now

**Tell us how it behaves on a real reader.** Version 0.1.0 was written by
reading the firmware source. Its automated tests use a simulated device, and
it has been checked by hand on one Xteink X4 with firmware 2.0.0 over Wi-Fi.
Firmware 2.1.0, the reader's hotspot and every other model are unconfirmed.
Every confirmation, and every difference, is valuable. See
[Reporting device behaviour](#reporting-device-behaviour) below.

## Getting set up

You need Python 3.9 or newer and nothing else.

```sh
git clone https://github.com/mitchellfarley/crosspoint-cli
cd crosspoint-cli
PYTHONPATH=src python3 -m xpoint --help
```

No install step is required to work on the code. If you prefer an editable
install, use a virtual environment:

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -e .
xpoint --help
```

## Running the tests

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -t . -v
```

The tests need no reader and no internet connection. They start
`tests/mock_device.py`, a simulated reader, on `127.0.0.1` with temporary
ports, and point the client at it. Calls to GitHub are replaced with local
stand-ins.

Run one file or one test:

```sh
PYTHONPATH=src python3 -m unittest tests.test_client -v
PYTHONPATH=src python3 -m unittest tests.test_cli -k dry_run -v
```

The same command runs in continuous integration
(`.github/workflows/ci.yml`) on every push and pull request.

### Trying commands against the simulated device

You can drive the real command line against the simulator from a Python
prompt, which is handy when changing output:

```python
# run with: PYTHONPATH=src python3
from tests.mock_device import MockDevice
from xpoint.cli import main

with MockDevice() as dev:
    dev.add_file("/Books/Example.epub", b"not really an epub")
    target = ["--host", dev.host, "--port", str(dev.port)]
    main(["ls", "-l", "/Books"] + target)
```

`MockDevice` also has fault-injection helpers (`fail_next`,
`truncate_next_download`, `drop_next_upload`, `set_disk_full`) for testing
error handling. They are described in
[docs/architecture.md](docs/architecture.md), section 12.

## Rules for code

### Standard library only

The package has **no third-party dependencies**, at run time or in tests, and
that is a firm rule. It keeps installation trivial, keeps the tool usable on
locked-down machines, and removes dependency supply-chain risk for something
that can write to your device.

- No `requests`, `websockets`, `click`, `rich`, `pytest` and so on.
- Tests use `unittest` and `unittest.mock`.
- A pull request that adds a dependency will be asked to remove it.

### Python 3.9 compatibility

- Start every module with `from __future__ import annotations`.
- No `match` statements, no `X | Y` type unions evaluated at run time, no
  `dataclass(slots=True)`.

### Keep it small

The tool is eleven commands: `find`, `info`, `ls`, `send`, `pull`, `rm`,
`mv`, `mkdir`, `settings`, `fonts` and `sleep`. Its main user is an AI agent, then scripts, then
people at a terminal. Anything that can be composed from those commands and
ordinary tools belongs in [docs/recipes.md](docs/recipes.md), not in the
code. Proposals for new commands will usually be declined; prefer deleting
code to adding it.

### Behaviour that must not change by accident

- **Never wait for input.** No command reads from standard input or asks a
  question. Deleting needs `--yes`; overwriting needs `--overwrite`.
- **`--json` is a public interface**, and so are the `error` codes and the
  exit codes. Agents and scripts depend on them. Changing any of them needs a
  changelog entry and a good reason. Human wording can change freely.
- **Every failure carries a `hint`** that says what to do next, in a plain
  sentence.
- **One request at a time.** The reader's server is single-threaded. No
  threads or parallel requests in the client.
- **`--dry-run` sends read requests only.**
- **Writes are never retried automatically.** Only read requests are.
- **Every network call has a timeout.**
- **Quiet and predictable output.** No colour, no progress line unless a
  person is watching a terminal, and a stable order for listings.

### Tests

- New behaviour comes with tests. Bug fixes come with a test that fails
  before the fix.
- Tests assert on exit codes, `--json` output, and the requests the
  simulator received, not on human-readable wording.
- Tests must not touch the real network or a real device.

## File layout

```text
src/xpoint/
  __init__.py      version and public names
  __main__.py      python -m xpoint
  cli.py           argument parsing, output, exit codes
  config.py        config file and device address resolution
  client.py        DeviceClient: every request the tool makes to the reader
  discovery.py     UDP, mDNS and hotspot discovery
  errors.py        exception classes, error codes, hints and exit codes
tests/
  mock_device.py   the simulated reader
  test_*.py        unit and end-to-end tests
docs/
  device-api.md    what the firmware's web server does, with source references
  architecture.md  module contracts, exit codes, JSON shapes
  how-it-works.md  short protocol overview
  recipes.md       sync, backup, firmware and "send a page" built from the commands
  troubleshooting.md
AGENTS.md          the guide an AI agent needs to use xpoint
skills/xpoint/     the same guide as an installable agent skill
```

`docs/device-api.md` is the reference for device behaviour, and
`tests/mock_device.py` implements it. If you change one, change the other in
the same pull request.

## Reporting device behaviour

If you have a reader running CrossPoint, any of these helps:

- **It works.** Open an issue titled "Works on <model>, firmware <version>"
  and say which commands you tried. This is how the compatibility table in
  the README gets filled in.
- **It behaves differently from the simulator.** Open an issue with:
  - the reader model and the output of `xpoint info --json` (remove the
    serial number if you prefer)
  - the command you ran with `-v` added, and all of its output
  - what you expected, and what happened
  - if you can, the raw exchange, for example
    `curl -i "http://<reader address>/api/files?path=/"`
- **Something in `docs/device-api.md` marked INFERRED or "not verified" is
  right or wrong.** Section 15 of that file lists the open questions. A
  one-line confirmation is welcome.

Please do not paste Wi-Fi names, passwords, or book files you do not have the
right to share.

When a difference is confirmed, the fix goes in three places together: the
note in `docs/device-api.md`, the simulator, and the client.

## Pull requests

Every change reaches `main` through a branch and a pull request. Nobody
pushes to `main` directly, maintainers included.

1. For anything larger than a small fix, open an issue first so the approach
   can be agreed.
2. Create a branch for your change (from a fork, if you do not have write
   access) and keep each pull request to one change.
3. Run the full test suite before you push.
4. Open a pull request against `main`. Say what it changes, how you checked
   it, and what you could not check. Open it as a draft if it is not ready.
5. Continuous integration (`.github/workflows/ci.yml`) runs the test suite on
   Python 3.9, 3.11 and 3.13 for every push and pull request. A pull request
   is merged only when those checks pass and a maintainer has reviewed it.
6. When a command, flag, exit code, error code or JSON field changes, update
   `README.md`, `AGENTS.md` and `skills/xpoint/SKILL.md` in the same pull
   request, and add a line under "Unreleased" in `CHANGELOG.md`.
7. Do not add features the firmware cannot support. If the reader does not
   expose something (battery level, free space, remote firmware install), the
   tool says so and does not guess.
8. If you used an AI coding assistant, say so in the pull request. This
   project was largely written with one, and openness about it is expected.

## Security issues

Please report them privately. See [SECURITY.md](SECURITY.md).

## Licence

By contributing you agree that your work is released under the
[MIT licence](LICENSE).
