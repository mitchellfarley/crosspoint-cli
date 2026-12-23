# Security policy

`crosspoint-cli` is an unofficial community tool. It is not affiliated with or
endorsed by the [CrossPoint Reader](https://github.com/crosspoint-reader/crosspoint-reader)
project or Xteink.

## Supported versions

Only the latest release, and the `main` branch, receive fixes. The project is
at version 0.1.0 and has no long-term support branches.

## Reporting a vulnerability

Please do not open a public issue for a security problem.

1. Use GitHub's private reporting form: on the repository page choose
   **Security → Report a vulnerability**
   (<https://github.com/mitchellfarley/crosspoint-cli/security/advisories/new>).
2. If that form is not available to you, open a normal issue that says only
   "I have a security report" with no details, and a maintainer will arrange a
   private channel.

Include the version (`xpoint --version`), your operating system and Python
version, what you did, and what happened. A minimal reproduction against the
simulated device in `tests/mock_device.py` is ideal.

This is a volunteer project. There is no guaranteed response time and no bug
bounty. Reports are read and answered as soon as a maintainer is able.

## What is in scope

Problems in this tool's own code, for example:

- A device, or something pretending to be one, making `xpoint` write a file
  outside the folder the user chose (path traversal in `pull`, `backup` or
  `firmware download`).
- `xpoint` deleting or overwriting something on the reader or the computer
  that the user did not ask for, or ignoring `--dry-run`.
- `firmware download` or `firmware push` accepting an image that fails the
  size, SHA-256 or board checks, or fetching one from anywhere other than the
  upstream release page.
- The converter (`xpoint convert`, `send --epub`) producing an EPUB that
  carries active content from an untrusted HTML file.
- Leaking information to a third party. The only third-party host the tool
  contacts is `api.github.com` / `github.com`, and only for the `firmware`
  commands.

## What is out of scope

- **The reader's own web server.** Its lack of a password and of encryption is
  how the firmware works today (see below), not a flaw in this tool. Report
  firmware issues to the
  [upstream project](https://github.com/crosspoint-reader/crosspoint-reader).
- Anyone on the same network being able to read or change the reader's files.
  That follows from the device's design and is true with or without this tool.
- Problems that need an attacker who already controls your computer or your
  user account.

## The device's security model

This matters more than anything in this repository, so it is stated plainly.
While the reader is on its **File Transfer** screen:

- Its web server uses plain HTTP. **There is no password and no encryption.**
- Anyone on the same network can list, download, upload, rename and delete
  files, and change settings.
- In hotspot mode the reader creates an **open** Wi-Fi network that anyone in
  range can join.
- Nothing proves that the device answering is really your reader.

The firmware does protect a few things: saved Wi-Fi, OPDS and sync passwords
cannot be downloaded or overwritten through the web server, and passwords are
never returned by the settings API.

What follows from this:

- Use File Transfer only on a network you trust (your home network, or the
  reader's hotspot in a place where you are not worried about who is nearby).
  Avoid public, hotel and conference Wi-Fi.
- Leave the File Transfer screen when you are done. The servers stop as soon
  as you do.
- Treat files pulled from a reader on an untrusted network as untrusted.

## What this tool does to limit risk

- It deletes nothing unless you run `rm` or `sync --delete`, and overwrites
  nothing unless you ask (`--overwrite`, `sync`, `firmware push`).
- Destructive commands ask for confirmation, and every changing command
  supports `--dry-run`.
- Firmware images are downloaded only from
  `https://github.com/crosspoint-reader/crosspoint-reader/releases/download/`,
  checked against the SHA-256 that GitHub reports for the asset, and checked
  for the correct board tag before anything is copied to the reader.
- It cannot install firmware. That step always happens on the reader, with a
  person confirming it.
- It has no third-party dependencies, so there is no dependency supply chain
  beyond Python itself.
- It stores no credentials and sends no telemetry.

Details of the protocol are in [docs/device-api.md](docs/device-api.md).
