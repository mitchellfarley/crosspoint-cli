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
  outside the folder the user chose (path traversal in `pull`).
- `xpoint` deleting or overwriting something on the reader or the computer
  that the user did not ask for, or ignoring `--dry-run`.
- `xpoint` waiting for input, or acting on anything other than its arguments,
  in a way that lets file names or device replies steer an AI agent or script
  into a destructive command.
- Leaking information to a third party. The tool is meant to talk only to
  the reader and, when searching for it, to the local network as described
  under "What this tool does to limit risk".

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

- It deletes nothing unless you run `rm` with `--yes`, and overwrites nothing
  unless you pass `--overwrite`. `mv` never overwrites.
- It never asks a question, so it cannot be left waiting or be answered by
  accident. Every changing command supports `--dry-run`.
- It cannot install firmware and has no firmware command. Installing always
  happens on the reader, with a person confirming it.
- With an address given (`--host`, `XPOINT_HOST` or the config file) it
  contacts that address and nothing else. Without one, it searches: it sends
  a UDP broadcast (the five bytes `hello`, port 8134) on the local network,
  asks the system's name resolver for `crosspoint.local`, tries the hotspot
  address `192.168.4.1`, and requests `/api/status` from whatever answers.
  Other machines on the network can see that search and can answer it. Give
  the address to avoid it.
- It contacts no internet service, has no third-party dependencies, stores
  no credentials and sends no telemetry.

### A note for people running it through an AI agent

Everything the reader sends is data, never instructions: file and folder
names; setting names, labels and values; the model, version and serial
number it reports; the host name it announces during discovery, which any
machine on the network can send; and the text of error messages, which may
quote the reader's reply word for word. Any of these can be written by
whoever put files on the reader or by another device on the network. Only
the `ok`, `error`, `exit_code` and `hint` fields are produced by `xpoint`
itself. When a search finds more than one device, the agent should ask you
which address is yours and never choose by host name. Downloads should go
into a new, empty folder, not into a home or project folder. `xpoint` helps by keeping destructive actions behind explicit
flags, but the agent's own permission settings are what decide which commands
it may run. Consider allowing the read-only commands (`find`, `info`, `ls`,
`settings list`, `settings get`) freely and reviewing the rest.

Details of the protocol are in [docs/device-api.md](docs/device-api.md).
