"""The ``xpoint`` command line: argument parsing, output and exit codes.

Built first for AI agents and scripts: no command ever reads stdin or
prompts, deleting needs ``--yes``, and with ``--json`` exactly one JSON object
is written to stdout for success and for failure alike. Without ``--json``
results go to stdout and a failure is two lines on stderr (``error:`` and
``hint:``). Nothing here talks to the network directly; that is the job of
``client`` and ``discovery``.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import pathlib
import re
import sys
import time
import traceback
import unicodedata
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple, Union

from . import __version__
from . import config as _config
from . import discovery as _discovery
from .client import (FAT_FORBIDDEN_CHARS, FONT_FILE_TYPES, MIN_TESTED_VERSION, SLEEP_DIR, SLEEP_DIRS,
                     SLEEP_ROOT_FILE, DeviceClient, DeviceStatus, FontFamily, RemoteEntry, Setting,
                     bmp_problem, bmp_size, font_family_problem, font_file_problem,
                     is_protected_name, is_protected_path, join_remote,
                     normalize_remote_path, split_remote, validate_name)
from .errors import (AlreadyExistsError, DeviceError, DeviceNotFoundError,
                     DeviceUnreachableError, DirectoryNotEmptyError, InvalidPathError, LocalPathError,
                     NotFoundError, OutcomeUnknownError, PartialFailureError, ProtectedPathError,
                     TransferError, UsageError, XPointError)

_HIDDEN_HINT = ("It probably contains hidden files: the reader hides names starting with '.' "
                "unless its \"Show Hidden Files\" setting is on.")

# --------------------------------------------------------------------------- small helpers

def _human_size(count: int) -> str:
    value = float(count)
    if value < 1024:
        return "%d B" % count
    for unit in ("KB", "MB", "GB", "TB"):
        value /= 1024.0
        if value < 1024 or unit == "TB":
            return "%.1f %s" % (value, unit)
    return "%d B" % count


def _plural(count: int, word: str, plural: Optional[str] = None) -> str:
    return "%d %s" % (count, word if count == 1 else (plural or word + "s"))


def _human_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return "%dd %dh %dm" % (days, hours, minutes)
    if hours:
        return "%dh %dm" % (hours, minutes)
    if minutes:
        return "%dm %ds" % (minutes, secs)
    return "%ds" % secs


_BIDI_CONTROLS = frozenset("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
_RESERVED_NAMES = frozenset(
    ["CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"]
    + ["COM%d" % n for n in range(1, 10)] + ["LPT%d" % n for n in range(1, 10)])


def _safe_local_name(name: str) -> bool:
    """True when a name reported by the device is safe to create on this computer.

    Refused: empty names, names starting with a dot (hidden here), names ending
    in a dot or a space, names Windows reserves for devices (CON, NUL, COM1 ...,
    with or without an extension), and names holding a character that is not
    allowed on the card, a control character, or a character that reverses
    the direction of the text around it.
    """
    if not name or name[0] == "." or name[-1] in ". ":
        return False
    if name.split(".", 1)[0].rstrip(" ").upper() in _RESERVED_NAMES:
        return False
    return not any(ch in FAT_FORBIDDEN_CHARS or ch in _BIDI_CONTROLS
                   or unicodedata.category(ch) in ("Cc", "Cs", "Zl", "Zp") for ch in name)


def _refuse_protected(path: str, action: str) -> None:
    """Rule 10.4.4: hidden and protected names are refused before asking the reader."""
    if is_protected_path(path):
        raise ProtectedPathError(
            "Refusing to %s %s: it is a hidden or system item (a name starting with '.', or a "
            "folder the reader protects). xpoint does not change those." % (action, path))


_MAX_MESSAGE = 300


def _show(text: str) -> str:
    """Text made safe to print on one line.

    File names, error replies and status fields come from the reader (or from
    whatever answers in its place). Control characters, terminal escapes,
    invisible and direction-changing characters and unpaired surrogates are
    replaced by a visible escape such as ``\\x1b`` so they cannot forge extra
    output lines or drive the terminal.
    """
    if text.isprintable():
        return text
    parts = []
    for ch in text:
        if ch.isprintable():
            parts.append(ch)
        else:
            code = ord(ch)
            parts.append("\\x%02x" % code if code < 0x100 else
                         "\\u%04x" % code if code < 0x10000 else "\\U%08x" % code)
    return "".join(parts)


def _brief(text: str) -> str:
    """An error message or hint: safe to print and capped in length."""
    shown = _show(text)
    if len(shown) > _MAX_MESSAGE:
        shown = shown[:_MAX_MESSAGE - 16].rstrip() + " ... (shortened)"
    return shown


def _print(line: str, stream: Any) -> None:
    """Print one line for people; nothing device-supplied reaches the terminal raw."""
    line = _show(line)
    try:
        print(line, file=stream)
    except UnicodeEncodeError:
        encoding = getattr(stream, "encoding", None) or "ascii"
        print(line.encode(encoding, "backslashreplace").decode(encoding), file=stream)


def _print_traceback() -> None:
    """The current traceback for -v, line by line through _print: the text of
    an error can quote the reader."""
    for line in traceback.format_exc().splitlines():
        _print(line, sys.stderr)


# After either of these a batch stops: the reader is not answering, or it did
# not confirm a change, so what is on the card is no longer known.
_STOPS_BATCH = (DeviceUnreachableError, OutcomeUnknownError)


def _not_attempted(stopped: XPointError) -> str:
    if isinstance(stopped, OutcomeUnknownError):
        return "Not attempted: the reader did not confirm an earlier change."
    return "Not attempted: the reader stopped answering."


class _Failed(XPointError):
    """Ends a multi-item command with the code, hint and exit code of the one
    kind of error behind it."""

    def __init__(self, message: str, cause: XPointError) -> None:
        super().__init__(message, code=cause.code, hint=cause.hint)
        self.exit_code = cause.exit_code


def _failure_item(exc: XPointError, message: Optional[str] = None, **fields: Any) -> Dict[str, Any]:
    """One entry of a ``failed`` list: the item's path fields plus error code and message."""
    item = dict(fields)
    item["error"] = exc.code
    item["message"] = _brief(message or str(exc))
    return item


def _finish_multi(ctx: "_Context", failures: Sequence[XPointError], succeeded: int) -> None:
    """Exit rule for multi-item commands: nothing worked and every failure is
    the same kind -> that error; otherwise partial failure (exit 6)."""
    if not failures:
        return
    first = failures[0]
    if succeeded == 0 and len(failures) == 1:
        raise _Failed(str(first), first)
    for failure in failures:
        ctx.error("failed: %s" % _brief(str(failure)))
    if succeeded == 0 and len({f.code for f in failures}) == 1:
        raise _Failed("All %d items failed." % len(failures), first)
    message = "%d of %d items failed." % (len(failures), len(failures) + succeeded)
    if any(isinstance(f, OutcomeUnknownError) for f in failures):
        # Repeating the command blindly is not safe: one change may have been made.
        raise PartialFailureError(
            message, hint="The reader did not confirm one change, so it may or may not have "
                          "been made. Check with xpoint ls before repeating anything; see "
                          "'failed' for each item.")
    raise PartialFailureError(message)


class _Progress:
    """A single self-overwriting progress line on stderr."""

    def __init__(self, label: str) -> None:
        label = _show(label)
        self.label = label if len(label) <= 32 else label[:29] + "..."
        self.started = time.monotonic()
        self.last = 0.0
        self.width = 0

    def __call__(self, done: int, total: int) -> None:
        now = time.monotonic()
        if done < total and now - self.last < 0.1:
            return
        self.last = now
        elapsed = max(now - self.started, 0.001)
        percent = 100 if total <= 0 else int(done * 100 / total)
        line = "%s  %3d%%  %s / %s  %s/s" % (self.label, percent, _human_size(done),
                                             _human_size(total), _human_size(int(done / elapsed)))
        pad = max(0, self.width - len(line))
        self.width = len(line)
        try:
            sys.stderr.write("\r" + line + " " * pad)
            sys.stderr.flush()
        except (OSError, ValueError):
            pass

    def finish(self) -> None:
        if self.width:
            try:
                sys.stderr.write("\r" + " " * self.width + "\r")
                sys.stderr.flush()
            except (OSError, ValueError):
                pass
            self.width = 0


class _StderrHandler(logging.Handler):
    """Writes log records to whatever sys.stderr is at the time (tests redirect it)."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            _print("[xpoint] " + record.getMessage(), sys.stderr)
        except Exception:  # noqa: BLE001 - logging must never break a command
            pass


class _Context:
    """Per-invocation state: options, output helpers and the device connection."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.json = bool(getattr(args, "json", False))
        self.quiet = bool(getattr(args, "quiet", False))
        self.verbose = bool(getattr(args, "verbose", False))
        self.command: Optional[str] = getattr(args, "command", None)
        self.result: Dict[str, Any] = {}
        self.client: Optional[DeviceClient] = None
        self.target: Optional[_config.Target] = None
        self.status: Optional[DeviceStatus] = None
        self.stdout_closed = False

    # -- output
    def out(self, line: str = "") -> None:
        """A result line for people (stdout). Silent in --json mode."""
        if self.json or self.stdout_closed:
            return
        try:
            _print(line, sys.stdout)
        except BrokenPipeError:
            # Whoever read our output has gone (for example `| head -1`). A
            # command that only reads may stop; one that changes things must
            # finish its work and exit with its real code.
            if self.command not in _CHANGING_COMMANDS:
                raise
            self.stdout_closed = True
            _silence_stdout()

    def info(self, line: str) -> None:
        """An informational line (stderr). Silent with --quiet or --json."""
        if not self.quiet and not self.json:
            _print(line, sys.stderr)

    def warn(self, line: str) -> None:
        """A warning (stderr), also in --json mode; only --quiet silences it."""
        if not self.quiet:
            _print("warning: " + line, sys.stderr)

    def error(self, line: str) -> None:
        """A line about a failure (stderr). Silent in --json mode: the JSON object says it."""
        if not self.json:
            _print(line, sys.stderr)

    def debug(self, line: str) -> None:
        if self.verbose:
            _print("[xpoint] " + line, sys.stderr)

    def progress(self, label: str) -> Optional[_Progress]:
        if self.quiet or self.json:
            return None
        try:
            if not (sys.stdout.isatty() and sys.stderr.isatty()):
                return None
        except (AttributeError, ValueError):
            return None
        return _Progress(label)

    # -- device
    def connect(self, discover_timeout: float = 3.0) -> DeviceClient:
        """Resolve the address, make first contact and warn about odd firmware."""
        if self.client is not None:
            return self.client
        args = self.args
        target = _config.resolve_target(
            host=getattr(args, "host", None), port=getattr(args, "port", None),
            timeout=getattr(args, "timeout", None),
            discover_timeout=discover_timeout)
        self.debug("using the reader at %s:%d (address from %s)"
                   % (target.host, target.port, target.source))
        client = _config.make_client(target)
        if self.verbose:
            self._trace_requests()
        status = client.status()
        self.target, self.client, self.status = target, client, status
        self._check_firmware(status)
        return client

    def _trace_requests(self) -> None:
        """-v: show every HTTP request the client library logs (logger "xpoint")."""
        logger = logging.getLogger("xpoint")
        if any(isinstance(h, _StderrHandler) for h in logger.handlers):
            return
        logger.addHandler(_StderrHandler())
        logger.setLevel(logging.DEBUG)

    def _check_firmware(self, status: DeviceStatus) -> None:
        """Warn (one line, never blocking) about firmware xpoint was not written for."""
        wanted = ".".join(str(part) for part in MIN_TESTED_VERSION)
        problems = []
        if status.firmware_family != "crosspoint":
            problems.append("it reports firmware family %r, not 'crosspoint'"
                            % (status.firmware_family or "unknown"))
        version = status.version_tuple
        if version is None:
            problems.append("its firmware version %r could not be understood" % status.version)
        elif tuple(version) < tuple(MIN_TESTED_VERSION):
            problems.append("it runs firmware %s, older than %s" % (status.version, wanted))
        if problems:
            self.warn("xpoint was written for CrossPoint %s and later, and this reader may "
                      "behave differently: %s." % (wanted, "; ".join(problems)))


class _RemoteView:
    """Caches folder listings so a multi-file command lists each folder once."""

    def __init__(self, client: DeviceClient, dry_run: bool) -> None:
        self.client = client
        self.dry_run = dry_run
        self._listings: Dict[str, Dict[str, RemoteEntry]] = {}
        self._ensured: Dict[str, Union[str, XPointError]] = {}
        self.created: List[str] = []

    def listing(self, folder: str) -> Dict[str, RemoteEntry]:
        """lower-case name -> entry, for a folder known to exist."""
        key = folder.lower()
        if key not in self._listings:
            entries = self.client.list_dir(folder, check_exists=False)
            self._listings[key] = {e.name.lower(): e for e in entries}
        return self._listings[key]

    def record(self, folder: str, entry: RemoteEntry) -> None:
        self.listing(folder)[entry.name.lower()] = entry

    def ensure_dir(self, path: str) -> str:
        """Make sure a folder exists (creating missing levels unless dry-run).
        Returns the folder's path as the reader spells it."""
        key = path.lower()
        known = self._ensured.get(key)
        if isinstance(known, XPointError):
            raise known
        if known is not None:
            return known
        try:
            actual = self._ensure(path)
        except _STOPS_BATCH:
            raise
        except XPointError as exc:
            self._ensured[key] = exc
            raise
        self._ensured[key] = actual
        return actual

    def _ensure(self, path: str) -> str:
        if path == "/":
            return "/"
        parent, name = split_remote(path)
        parent_actual = self.ensure_dir(parent)
        entry = self.listing(parent_actual).get(name.lower())
        if entry is not None:
            if not entry.is_dir:
                raise AlreadyExistsError("%s is a file on the reader, not a folder." % entry.path)
            return entry.path
        child = join_remote(parent_actual, name)
        _refuse_protected(child, "create")
        if not self.dry_run:
            self.client.mkdir(child, exist_ok=True)
        self._listings[child.lower()] = {}
        self.record(parent_actual, RemoteEntry(name=name, path=child, size=0, is_dir=True,
                                               is_epub=False))
        self.created.append(child)
        return child


# --------------------------------------------------------------------------- find / info / ls

def _cmd_find(ctx: _Context) -> None:
    timeout = getattr(ctx.args, "timeout", None)
    if timeout is not None and timeout <= 0:
        raise UsageError("--timeout must be greater than zero.")
    ctx.result["devices"] = []
    ctx.info("Looking for readers on this network...")
    seconds = timeout if timeout is not None else 3.0
    port = getattr(ctx.args, "port", None)
    if port is not None and port != 80:
        devices = _discovery.discover(timeout=seconds, http_port=port)
    else:
        devices = _discovery.discover(timeout=seconds)
    ctx.result["devices"] = [d.to_dict() for d in devices]
    if not devices:
        raise DeviceNotFoundError(
            "No reader was found on this network. Wake the reader, open File Transfer and wait "
            "until it shows an address, then try again. If it still is not found, pass the "
            "address it shows with --host.")
    for device in devices:
        status = device.status
        parts = [device.host]
        if status is not None:
            parts.append("firmware %s" % status.version)
            parts.append(status.device or "unknown model")
            mode = {"STA": "on Wi-Fi", "AP": "hotspot"}.get(status.mode or "", status.mode or "")
            if mode:
                parts.append(mode)
        if device.hostname:
            parts.append(device.hostname)
        ctx.out("  ".join(parts))


def _cmd_info(ctx: _Context) -> None:
    ctx.connect()
    target, status = ctx.target, ctx.status
    assert target is not None and status is not None
    ctx.result.update(host=target.host, port=target.port, source=target.source,
                      status=status.to_dict())
    address = target.host if target.port == 80 else "%s:%d" % (target.host, target.port)
    how = {"flag": "--host", "env": "XPOINT_HOST", "config": "config file",
           "discovery": "found on the network"}.get(target.source, target.source)
    mode = {"STA": "connected to Wi-Fi", "AP": "its own hotspot"}.get(status.mode or "",
                                                                    status.mode or "unknown")
    rows = [
        ("Address", "%s (%s)" % (address, how)),
        ("Firmware", status.version),
        ("Family", status.firmware_family or "unknown"),
        ("Model", status.device or "unknown"),
        ("Serial", status.serial or "not available"),
        ("Network", mode),
    ]
    if status.ip:
        rows.append(("IP address", status.ip))
    if status.rssi is not None and status.mode != "AP":
        rows.append(("Signal", "%d dBm" % status.rssi))
    if status.uptime is not None:
        rows.append(("Uptime", _human_duration(status.uptime)))
    if status.free_heap is not None:
        rows.append(("Free memory", "%s (working memory, not SD card space)"
                     % _human_size(status.free_heap)))
    for label, value in rows:
        ctx.out("%-12s %s" % (label + ":", value))
    ctx.out("Battery level and free SD card space are not available: the firmware does not "
            "report them.")


def _format_entry(entry: RemoteEntry, long: bool, full_path: bool) -> str:
    name = entry.path if full_path else entry.name
    if entry.is_dir:
        name = name.rstrip("/") + "/"
    if not long:
        return name
    kind = "folder" if entry.is_dir else ("epub" if entry.is_epub else "file")
    size = "-" if entry.is_dir else _human_size(entry.size)
    return "%10s  %-6s  %s" % (size, kind, name)


def _missing(path: str) -> NotFoundError:
    message = "There is no file or folder called %s on the reader." % path
    if is_protected_path(path):
        message += (" Hidden items (names starting with '.') are only listed when the reader's "
                    "\"Show Hidden Files\" setting is on.")
    return NotFoundError(message)


def _cmd_ls(ctx: _Context) -> None:
    args = ctx.args
    path = normalize_remote_path(args.path)
    client = ctx.connect()
    entry = client.stat(path)
    if entry is None:
        raise _missing(path)
    entries: List[RemoteEntry] = []
    if not entry.is_dir:
        entries = [entry]
    elif args.recursive:
        for _dir, subdirs, files in client.walk(entry.path):
            entries.extend(subdirs)
            entries.extend(files)
    else:
        entries = client.list_dir(entry.path, check_exists=False)
    ctx.result.update(path=entry.path, entries=[e.to_dict() for e in entries])
    full = bool(args.recursive) or not entry.is_dir
    for item in entries:
        ctx.out(_format_entry(item, args.long, full))
    if entry.is_dir and not entries:
        ctx.info("%s is empty." % entry.path)


# --------------------------------------------------------------------------- send

class _SendJob:
    def __init__(self, shown: str, remote_dir: str, name: str, size: int) -> None:
        self.shown = shown            # local path as given (or the file inside a given folder)
        self.remote_dir = remote_dir
        self.name = name
        self.size = size


def _name_problem(name: str) -> Optional[str]:
    """Why a local name cannot be sent, or None when it is fine."""
    if name.startswith("."):
        return "hidden"
    if is_protected_name(name):
        return "protected"
    try:
        validate_name(name)
    except InvalidPathError:
        return "invalid name"
    return None


def _join(parent: str, name: str) -> str:
    """Join without validating (the name may be one we are about to report as bad)."""
    return ("/" + name) if parent == "/" else (parent + "/" + name)


def _target_problem(name: str, target: str) -> Optional[str]:
    problem = _name_problem(name)
    if problem is None:
        try:
            normalize_remote_path(target)
        except InvalidPathError:
            problem = "invalid name"
    return problem


def _cmd_send(ctx: _Context) -> None:
    args = ctx.args
    dry = bool(args.dry_run)
    to = normalize_remote_path(args.to)
    _refuse_protected(to, "send into")
    sent: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    ctx.result.update(dry_run=dry, sent=sent, skipped=skipped, failed=failed,
                      created_dirs=[], bytes=0)
    failures: List[XPointError] = []

    def _skip(local: str, remote: Optional[str], reason: str) -> None:
        skipped.append({"local": local, "remote": remote, "reason": reason})
        ctx.out("skipped  %s (%s)" % (local, reason))

    def _fail(local: str, remote: Optional[str], exc: XPointError) -> None:
        failures.append(exc)
        failed.append(_failure_item(exc, local=local, remote=remote))

    jobs: List[_SendJob] = []
    folders: List[Tuple[str, str]] = []          # (local folder, remote folder)

    def _add_file(shown: str, remote_dir: str, name: str) -> None:
        target = _join(remote_dir, name)
        problem = _target_problem(name, target)
        if problem is not None:
            _skip(shown, target, problem)
            return
        try:
            size = os.stat(shown).st_size
        except OSError as exc:
            _fail(shown, target, LocalPathError("Could not read %s: %s." % (shown, exc.strerror or exc)))
            return
        jobs.append(_SendJob(shown, remote_dir, name, size))

    def _add_folder(top: str, remote_top: str) -> None:
        folders.append((top, remote_top))
        for current, dirnames, filenames in os.walk(top):
            rel = os.path.relpath(current, top)
            remote_dir = remote_top if rel == "." else _join(remote_top, rel.replace(os.sep, "/"))
            keep = []
            for dirname in sorted(dirnames):
                full = os.path.join(current, dirname)
                child = _join(remote_dir, dirname)
                problem = "symbolic link" if os.path.islink(full) else _target_problem(dirname, child)
                if problem is not None:
                    _skip(full, child, problem)
                    continue
                keep.append(dirname)
                folders.append((full, child))
            dirnames[:] = keep
            for filename in sorted(filenames):
                full = os.path.join(current, filename)
                if os.path.islink(full):
                    _skip(full, _join(remote_dir, filename), "symbolic link")
                elif not os.path.isfile(full):
                    _skip(full, _join(remote_dir, filename), "not a regular file")
                else:
                    _add_file(full, remote_dir, filename)

    for source in args.sources:
        path = pathlib.Path(source)
        if not path.exists():
            _fail(source, None, LocalPathError(
                "There is no file or folder called %s on this computer." % source))
            continue
        name = path.name if path.name not in ("", ".", "..") else path.resolve().name
        if path.is_dir():
            remote_top = _join(to, name)
            problem = _target_problem(name, remote_top) if name else "invalid name"
            if problem is not None:
                _skip(source, remote_top, problem)
            else:
                _add_folder(source, remote_top)
        elif path.is_file():
            _add_file(source, to, name)
        else:
            _fail(source, None, LocalPathError("%s is not a regular file or folder." % source))

    if jobs or folders:
        client = ctx.connect()
        view = _RemoteView(client, dry)
        ctx.result["created_dirs"] = view.created
        stopped: Optional[XPointError] = None
        word = "would send" if dry else "sent"

        clash = _colliding([_join(job.remote_dir, job.name) for job in jobs])
        for index, job in enumerate(jobs):
            target = _join(job.remote_dir, job.name)
            if index in clash:
                # --overwrite is for files that were there before this command started.
                _fail(job.shown, target, UsageError(
                    "Not sent: %s and at least one other item of this command would both be "
                    "sent to %s." % (job.shown, target), hint=_COLLISION_HINT))
                continue
            if stopped is not None:
                failures.append(stopped)
                failed.append(_failure_item(stopped, local=job.shown, remote=target,
                                            message=_not_attempted(stopped)))
                continue
            progress = None
            try:
                folder = view.ensure_dir(job.remote_dir)
                existing = view.listing(folder).get(job.name.lower())
                target = existing.path if existing is not None else join_remote(folder, job.name)
                if existing is not None:
                    if existing.is_dir:
                        raise AlreadyExistsError(
                            "Cannot send %s: %s is a folder on the reader." % (job.shown, target))
                    if args.skip_existing:
                        _skip(job.shown, target, "already on the reader")
                        continue
                    if not args.overwrite:
                        raise AlreadyExistsError(
                            "%s is already on the reader. Use --overwrite to replace it or "
                            "--skip-existing to leave it." % target)
                if not dry:
                    progress = ctx.progress(job.name)
                    entry = client.upload_file(
                        job.shown, folder,
                        name=existing.name if existing is not None else job.name,
                        overwrite=bool(args.overwrite), progress=progress)
                    view.record(folder, entry)
                    target = entry.path
                sent.append({"local": job.shown, "remote": target, "size": job.size})
                ctx.result["bytes"] += job.size
                if progress is not None:
                    progress.finish()
                ctx.out("%s  %s -> %s (%s)" % (word, job.shown, target, _human_size(job.size)))
            except XPointError as exc:
                if progress is not None:
                    progress.finish()
                _fail(job.shown, target, exc)
                if isinstance(exc, _STOPS_BATCH):
                    stopped = exc
            except KeyboardInterrupt:
                if progress is not None:
                    progress.finish()
                raise

        # Folders that held nothing to send still get created.
        for local_folder, remote_folder in folders:
            if stopped is not None:
                break
            try:
                view.ensure_dir(remote_folder)
            except _STOPS_BATCH as exc:
                _fail(local_folder, remote_folder, exc)
                stopped = exc
            except XPointError as exc:
                if not any(f["remote"] and f["remote"].lower().startswith(remote_folder.lower() + "/")
                           for f in failed):
                    _fail(local_folder, remote_folder, exc)

        if view.created:
            ctx.info("%s %s: %s" % ("Would create" if dry else "Created",
                                    _plural(len(view.created), "folder"),
                                    ", ".join(view.created)))

    ctx.info("%s%s, %d skipped, %d failed (%s)."
             % ("Dry run, nothing was sent: " if dry else "",
                "%d %s" % (len(sent), "to send" if dry else "sent"),
                len(skipped), len(failed), _human_size(ctx.result["bytes"])))
    _finish_multi(ctx, failures, len(sent) + len(skipped))


# --------------------------------------------------------------------------- pull

def _colliding(keys: Sequence[str]) -> Set[int]:
    """Positions of the items whose destination, ignoring letter case, is also
    the destination of another item of the same run."""
    first: Dict[str, int] = {}
    clash: Set[int] = set()
    for index, key in enumerate(keys):
        key = key.lower()
        if key in first:
            clash.update((first[key], index))
        else:
            first[key] = index
    return clash


_COLLISION_HINT = ("Transfer them in separate commands with different --to folders, or rename "
                   "one of them first.")


def _local_parts(remote_rel: str) -> Optional[List[str]]:
    parts = [p for p in remote_rel.split("/") if p]
    if not all(_safe_local_name(p) for p in parts):
        return None
    return parts


def _collect_remote_files(client: DeviceClient, top: RemoteEntry
                          ) -> Tuple[List[Tuple[RemoteEntry, List[str]]], List[List[str]], List[str]]:
    """Walk a remote folder. Returns (files with their relative local parts,
    relative folders, names skipped as unsafe)."""
    files: List[Tuple[RemoteEntry, List[str]]] = []
    folders: List[List[str]] = []
    unsafe: List[str] = []
    base = "" if top.path == "/" else top.path
    for dir_path, subdirs, dir_files in client.walk(top.path):
        rel = dir_path[len(base):].strip("/")
        parts = _local_parts(rel)
        if parts is None:
            unsafe.append(dir_path)
            subdirs[:] = []
            continue
        folders.append(parts)
        # Do not even read folders that will not be created here.
        unsafe.extend(d.path for d in subdirs if not _safe_local_name(d.name))
        subdirs[:] = [d for d in subdirs if _safe_local_name(d.name)]
        for entry in dir_files:
            if not _safe_local_name(entry.name):
                unsafe.append(entry.path)
                continue
            files.append((entry, parts + [entry.name]))
    return files, folders, unsafe


def _cmd_pull(ctx: _Context) -> None:
    args = ctx.args
    dry = bool(args.dry_run)
    dest = pathlib.Path(args.to)
    if dest.exists() and not dest.is_dir():
        raise LocalPathError("%s is a file, not a folder. Choose a folder with --to." % dest)
    remotes = [normalize_remote_path(r) for r in args.remotes]
    pulled: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    ctx.result.update(dry_run=dry, pulled=pulled, skipped=skipped, failed=failed, bytes=0)
    failures: List[XPointError] = []

    def _fail(remote: str, local: Optional[pathlib.Path], exc: XPointError) -> None:
        failures.append(exc)
        failed.append(_failure_item(exc, remote=remote,
                                    local=str(local) if local is not None else None))

    def _skip(remote: str, local: Optional[pathlib.Path], reason: str) -> None:
        skipped.append({"remote": remote, "local": str(local) if local is not None else None,
                        "reason": reason})
        ctx.out("skipped  %s (%s)" % (remote, reason))

    client = ctx.connect()
    jobs: List[Tuple[RemoteEntry, pathlib.Path]] = []
    local_dirs: List[pathlib.Path] = []
    for remote in remotes:
        try:
            entry = client.stat(remote)
            if entry is None:
                raise _missing(remote)
            if not entry.is_dir:
                if not _safe_local_name(entry.name):
                    _skip(entry.path, None, "name is not safe to create on this computer")
                    continue
                jobs.append((entry, dest / entry.name))
                continue
            if entry.path != "/" and not _safe_local_name(entry.name):
                _skip(entry.path, None, "name is not safe to create on this computer")
                continue
            base = dest if entry.path == "/" else dest / entry.name
            files, folders, unsafe = _collect_remote_files(client, entry)
            for parts in folders:
                local_dirs.append(base.joinpath(*parts))
            for item, parts in files:
                jobs.append((item, base.joinpath(*parts)))
            for path in unsafe:
                _skip(path, None, "name is not safe to create on this computer")
        except DeviceUnreachableError:
            raise
        except XPointError as exc:
            _fail(remote, None, exc)

    if not dry:
        for folder in [dest] + local_dirs:
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise LocalPathError("Could not create the folder %s: %s."
                                     % (folder, exc.strerror or exc))

    word = "would pull" if dry else "pulled"
    stopped: Optional[XPointError] = None
    clash = _colliding([os.path.normpath(str(local)) for _, local in jobs])
    for index, (entry, local) in enumerate(jobs):
        if index in clash:
            # --overwrite is for files that were here before this command started.
            _fail(entry.path, local, LocalPathError(
                "Not pulled: %s and at least one other item of this command would both be "
                "saved as %s." % (entry.path, local), hint=_COLLISION_HINT))
            continue
        if stopped is not None:
            failures.append(stopped)
            failed.append(_failure_item(stopped, remote=entry.path, local=str(local),
                                        message=_not_attempted(stopped)))
            continue
        progress = None
        try:
            if local.is_dir():
                raise LocalPathError("Cannot save %s: %s is a folder on this computer."
                                     % (entry.path, local))
            if local.exists():
                if args.skip_existing:
                    _skip(entry.path, local, "already on this computer")
                    continue
                if not args.overwrite:
                    raise LocalPathError(
                        "%s already exists on this computer. Use --overwrite to replace it or "
                        "--skip-existing to leave it." % local)
            size = entry.size
            if not dry:
                progress = ctx.progress(entry.name)
                size = client.download(entry.path, local, overwrite=bool(args.overwrite),
                                       progress=progress, expected_size=entry.size)
                if progress is not None:
                    progress.finish()
            pulled.append({"remote": entry.path, "local": str(local), "size": size})
            ctx.result["bytes"] += size
            ctx.out("%s  %s -> %s (%s)" % (word, entry.path, local, _human_size(size)))
        except XPointError as exc:
            if progress is not None:
                progress.finish()
            _fail(entry.path, local, exc)
            if isinstance(exc, _STOPS_BATCH):
                stopped = exc
        except KeyboardInterrupt:
            if progress is not None:
                progress.finish()
            raise

    ctx.info("%s%s, %d skipped, %d failed (%s)."
             % ("Dry run, nothing was downloaded: " if dry else "",
                "%d %s" % (len(pulled), "to pull" if dry else "pulled"),
                len(skipped), len(failed), _human_size(ctx.result["bytes"])))
    _finish_multi(ctx, failures, len(pulled) + len(skipped))


# --------------------------------------------------------------------------- rm / mv / mkdir

def _cmd_rm(ctx: _Context) -> None:
    args = ctx.args
    dry = bool(args.dry_run)
    paths = []
    for raw in args.paths:
        path = normalize_remote_path(raw)
        if path == "/":
            raise UsageError("Refusing to delete /: the root of the SD card can never be deleted.")
        paths.append(path)
    deleted: List[str] = []
    failed: List[Dict[str, Any]] = []
    ctx.result.update(dry_run=dry, deleted=deleted, failed=failed)
    failures: List[XPointError] = []

    def _fail(path: str, exc: XPointError) -> None:
        failures.append(exc)
        failed.append(_failure_item(exc, path=path))

    if not dry and not args.yes:
        raise UsageError(
            "Refusing to delete %s without --yes." % _plural(len(paths), "item"),
            code="confirmation_required",
            hint="Re-run with --yes, or use --dry-run to see what would be deleted.")

    client = ctx.connect()
    plans: List[Tuple[List[str], List[str]]] = []      # (files, folders deepest first)
    seen: Set[str] = set()
    found: List[Tuple[str, RemoteEntry]] = []
    for path in paths:
        try:
            _refuse_protected(path, "delete")
            entry = client.stat(path)
            if entry is None:
                raise _missing(path)
            found.append((path, entry))
        except DeviceUnreachableError:
            raise
        except XPointError as exc:
            _fail(path, exc)
    # With -r a folder takes everything inside it, so an argument that lies
    # inside another one is already covered and must not be planned twice.
    whole = [e.path.lower() + "/" for _, e in found if e.is_dir and args.recursive]
    for path, entry in found:
        try:
            if entry.path.lower() in seen or any(
                    entry.path.lower().startswith(top) for top in whole):
                continue
            seen.add(entry.path.lower())
            if not entry.is_dir:
                plans.append(([entry.path], []))
                continue
            if args.recursive:
                files: List[str] = []
                folders: List[str] = []
                for dir_path, _subdirs, dir_files in client.walk(entry.path):
                    folders.append(dir_path)
                    files.extend(f.path for f in dir_files)
                folders.sort(key=lambda p: (-p.count("/"), p.lower()))
                plans.append((files, folders))
            else:
                if client.list_dir(entry.path, check_exists=False):
                    raise DirectoryNotEmptyError(
                        "%s is a folder that is not empty. Use -r to delete it and everything "
                        "in it." % entry.path)
                plans.append(([], [entry.path]))
        except DeviceUnreachableError:
            raise
        except XPointError as exc:
            _fail(path, exc)

    file_count = sum(len(files) for files, _ in plans)
    folder_count = sum(len(folders) for _, folders in plans)
    word = "would delete" if dry else "deleted"
    stopped: Optional[XPointError] = None
    for files, folders in plans:
        broken: List[str] = []
        for path in files + folders:
            is_folder = path in folders
            if stopped is not None:
                failures.append(stopped)
                failed.append(_failure_item(
                    stopped, path=path, message=_not_attempted(stopped)))
                continue
            try:
                if is_folder and any(b.lower().startswith(path.lower() + "/") for b in broken):
                    raise DeviceError("%s was not deleted because something inside it could "
                                      "not be deleted." % path)
                if not dry:
                    try:
                        client.delete(path)
                    except DirectoryNotEmptyError:
                        raise DirectoryNotEmptyError(
                            "The reader says %s is not empty, so it was not deleted. %s"
                            % (path, _HIDDEN_HINT))
                deleted.append(path)
                ctx.out("%s  %s" % (word, path + ("/" if is_folder else "")))
            except XPointError as exc:
                broken.append(path)
                _fail(path, exc)
                if isinstance(exc, _STOPS_BATCH):
                    stopped = exc
    if dry:
        ctx.info("Dry run, nothing was deleted: %s and %s would be removed."
                 % (_plural(file_count, "file"), _plural(folder_count, "folder")))
    _finish_multi(ctx, failures, len(deleted))


def _cmd_mv(ctx: _Context) -> None:
    args = ctx.args
    dry = bool(args.dry_run)
    src = normalize_remote_path(args.src)
    dst = normalize_remote_path(args.dst)
    if src == "/":
        raise UsageError("Refusing to move /: the root of the SD card can never be moved.")
    _refuse_protected(src, "move")
    _refuse_protected(dst, "move something to")
    ctx.result.update(dry_run=dry, source=src, destination=dst)
    client = ctx.connect()
    source = client.stat(src)
    if source is None:
        raise _missing(src)
    src_parent, src_name = split_remote(source.path)

    dst_entry = client.stat(dst)
    into_folder = dst != "/" and args.dst.rstrip().endswith("/")   # "DST/" means a folder
    if into_folder and dst_entry is None:
        raise NotFoundError("Cannot move into %s/: that folder does not exist on the reader. "
                            "Create it first with: xpoint mkdir -p %s" % (dst, dst))
    if into_folder and not dst_entry.is_dir:
        raise DeviceError("Cannot move into %s/: %s is a file, not a folder."
                          % (dst, dst_entry.path))
    if dst_entry is not None and dst_entry.is_dir and dst_entry.path.lower() != source.path.lower():
        target_parent, target_name = dst_entry.path, src_name
    else:
        parent, target_name = split_remote(dst)
        parent_entry = client.stat(parent)
        if parent_entry is None:
            raise NotFoundError("Cannot move to %s: the folder %s does not exist on the reader. "
                                "Create it first with: xpoint mkdir -p %s" % (dst, parent, parent))
        if not parent_entry.is_dir:
            raise DeviceError("Cannot move to %s: %s is a file, not a folder." % (dst, parent))
        target_parent = parent_entry.path
    target = join_remote(target_parent, target_name)
    ctx.result.update(source=source.path, destination=target)

    if target.lower() == source.path.lower() and target != source.path:
        # The card ignores letter case, so the reader finds the item itself
        # under the new name and answers "already exists".
        _, middle = split_remote(source.path)
        middle = join_remote(src_parent, "tmp-" + middle)
        raise UsageError(
            "The reader cannot rename %s to %s in one step: the two names differ only in "
            "letter case, which the SD card ignores. Nothing was changed." % (source.path, target),
            hint="Rename in two steps through another name: xpoint mv %s %s, then xpoint mv %s %s."
                 % (source.path, middle, middle, target))
    elif target.lower() == source.path.lower():
        raise UsageError("%s is already there: the source and the destination are the same."
                         % source.path)
    else:
        if source.is_dir and (target.lower() + "/").startswith(source.path.lower() + "/"):
            raise UsageError("Cannot move the folder %s into itself." % source.path)
        existing = client.stat(target)
        if existing is not None:
            raise AlreadyExistsError("%s already exists on the reader. xpoint mv never "
                                     "overwrites; remove or rename it first." % existing.path)

    same_parent = target_parent.lower() == src_parent.lower()
    if not source.is_dir and same_parent:
        method = "rename"
    elif not source.is_dir and target_name == src_name:
        method = "move"
    else:
        method = "dav_move"
    ctx.result["method"] = method
    if not dry:
        if method == "rename":
            client.rename(source.path, target_name)
        elif method == "move":
            client.move(source.path, target_parent)
        else:
            client.dav_move(source.path, target)
    ctx.out("%s  %s -> %s" % ("would move" if dry else "moved", source.path, target))


def _cmd_mkdir(ctx: _Context) -> None:
    args = ctx.args
    dry = bool(args.dry_run)
    paths = [normalize_remote_path(p) for p in args.paths]
    created: List[str] = []
    existing: List[str] = []
    failed: List[Dict[str, Any]] = []
    ctx.result.update(dry_run=dry, created=created, existing=existing, failed=failed)
    failures: List[XPointError] = []
    client = ctx.connect()
    planned: Set[str] = set()         # dry-run only: folders an earlier PATH would have created

    def _would_create(path: str) -> bool:
        """Dry-run twin of client.mkdir: same answers, read requests only."""
        if path == "/" or path.lower() in planned:
            if args.parents:
                return False
            raise AlreadyExistsError("The folder %s already exists on the reader." % path)
        entry = client.stat(path)
        if entry is not None:
            if entry.is_dir and args.parents:
                return False
            raise AlreadyExistsError("%s already exists on the reader%s." % (
                entry.path, "" if entry.is_dir else " and is a file"))
        parent = split_remote(path)[0]
        while parent != "/" and parent.lower() not in planned:
            parent_entry = client.stat(parent)
            if parent_entry is not None:
                if not parent_entry.is_dir:
                    raise AlreadyExistsError("%s is a file on the reader, not a folder."
                                             % parent_entry.path)
                break
            if not args.parents:
                raise NotFoundError("Cannot create %s: the folder %s does not exist on the "
                                    "reader. Use -p to create missing parent folders."
                                    % (path, parent))
            parent = split_remote(parent)[0]
        if args.parents:
            walk = path
            while walk != "/":
                planned.add(walk.lower())
                walk = split_remote(walk)[0]
        else:
            planned.add(path.lower())
        return True

    stopped: Optional[XPointError] = None
    for path in paths:
        if stopped is not None:
            failures.append(stopped)
            failed.append(_failure_item(stopped, path=path, message=_not_attempted(stopped)))
            continue
        try:
            _refuse_protected(path, "create")
            if dry:
                made = _would_create(path)
            else:
                made = client.mkdir(path, parents=bool(args.parents), exist_ok=bool(args.parents))
            if made:
                created.append(path)
                ctx.out("%s  %s/" % ("would create" if dry else "created", path.rstrip("/")))
            else:
                existing.append(path)
                ctx.out("exists  %s/" % path.rstrip("/"))
        except DeviceUnreachableError:
            raise
        except XPointError as exc:
            failures.append(exc)
            failed.append(_failure_item(exc, path=path))
            if isinstance(exc, OutcomeUnknownError):
                stopped = exc
    _finish_multi(ctx, failures, len(created) + len(existing))


# --------------------------------------------------------------------------- settings

_TRUE_WORDS = ("on", "true", "yes", "1")
_FALSE_WORDS = ("off", "false", "no", "0")


def _is_secret(setting: Setting) -> bool:
    return setting.has_password is not None


def _allowed(setting: Setting) -> str:
    if setting.type == "toggle":
        return "on | off"
    if setting.type == "enum":
        return " | ".join(setting.options or [])
    if setting.type == "value":
        text = "%s to %s" % (setting.min, setting.max)
        if setting.step not in (None, 1):
            text += " in steps of %s" % setting.step
        return text
    return "text (secret, never shown)" if _is_secret(setting) else "text"


def _invalid_setting(message: str) -> UsageError:
    return UsageError(message, code="invalid_setting",
                      hint="Run `xpoint settings list` to see keys and allowed values.")


def _convert_setting_value(setting: Setting, raw: str) -> Union[int, str]:
    kind = setting.type
    text = raw.strip()
    if kind == "toggle":
        if text.lower() in _TRUE_WORDS:
            return 1
        if text.lower() in _FALSE_WORDS:
            return 0
        raise _invalid_setting("%s is an on/off setting: use on or off, not %r." % (setting.key, raw))
    if kind == "enum":
        options = list(setting.options or [])
        for index, label in enumerate(options):
            if label.strip().lower() == text.lower():
                return index
        if re.fullmatch(r"\d+", text) and int(text) < len(options):
            return int(text)
        raise _invalid_setting("%r is not a valid choice for %s. Choose one of: %s (or its position, "
                         "0 to %d)." % (raw, setting.key, ", ".join(options), max(len(options) - 1, 0)))
    if kind == "value":
        try:
            number = int(text)
        except ValueError:
            raise _invalid_setting("%s needs a whole number, not %r." % (setting.key, raw))
        low, high = setting.min, setting.max
        if (low is not None and number < low) or (high is not None and number > high):
            raise _invalid_setting("%s must be between %s and %s, not %d."
                             % (setting.key, low, high, number))
        return number
    if kind == "string":
        return raw
    raise _invalid_setting("xpoint does not know how to change %s (setting type %r)."
                     % (setting.key, kind))


def _print_settings(ctx: _Context, settings: Sequence[Setting], detailed: bool) -> None:
    if not detailed:
        for setting in settings:
            ctx.out("%s = %s" % (setting.key, setting.display_value()))
        return
    width = max([len(s.key) for s in settings] or [0])
    last_category: Optional[str] = "\x00"
    for setting in settings:
        if setting.category != last_category:
            last_category = setting.category
            ctx.out(setting.category or "Other")
        ctx.out("  %-*s = %s" % (width, setting.key, setting.display_value()))
        ctx.out("  %-*s   %s; %s: %s" % (width, "", setting.name, setting.type, _allowed(setting)))


def _cmd_settings(ctx: _Context) -> None:
    args = ctx.args
    action = args.settings_action
    ctx.result.update(action=action, settings=[])
    if action == "set":
        _settings_set(ctx)
        return
    keys = list(getattr(args, "keys", None) or [])
    for key in keys:
        if not key or "," in key or any(ch.isspace() for ch in key):
            raise _invalid_setting("%r is not a setting name." % key)
    client = ctx.connect()
    settings = client.get_settings(keys or None)
    ctx.result["settings"] = [s.to_dict() for s in settings]
    if keys:
        found = {s.key for s in settings}
        missing = [k for k in keys if k not in found]
        if missing:
            raise _invalid_setting("The reader has no such setting: %s." % ", ".join(missing))
        order = {key: index for index, key in enumerate(keys)}
        settings = sorted(settings, key=lambda s: order.get(s.key, len(order)))
        ctx.result["settings"] = [s.to_dict() for s in settings]
    _print_settings(ctx, settings, detailed=(action == "list"))


def _not_applied(message: str) -> DeviceError:
    return DeviceError(message, code="setting_not_applied",
                       hint="Re-read with `xpoint settings get`; the reader ignored the value.")


def _settings_set(ctx: _Context) -> None:
    args = ctx.args
    dry = bool(args.dry_run)
    ctx.result.update(changed=[], dry_run=dry)
    pairs: List[Tuple[str, str]] = []
    for item in args.assignments:
        key, sep, value = item.partition("=")
        key = key.strip()
        if not sep or not key:
            raise UsageError("%r is not in the form KEY=VALUE (for example "
                             "sleepTimeoutMinutes=15)." % item)
        if key in [k for k, _ in pairs]:
            raise UsageError("%s is given more than once." % key)
        pairs.append((key, value))

    client = ctx.connect()
    definitions = {s.key: s for s in client.get_settings()}
    unknown = [key for key, _ in pairs if key not in definitions]
    if unknown:
        raise _invalid_setting("The reader has no such setting: %s. Nothing was changed."
                               % ", ".join(unknown))
    values: Dict[str, Union[int, str]] = {}
    changed: List[Dict[str, Any]] = []
    for key, raw in pairs:
        setting = definitions[key]
        new = _convert_setting_value(setting, raw)
        values[key] = new
        if _is_secret(setting):
            changed.append({"key": key, "old": None, "new": None, "secret": True})
        else:
            changed.append({"key": key, "old": setting.value, "new": new})
    ctx.result["changed"] = changed
    ctx.result["settings"] = [definitions[key].to_dict() for key, _ in pairs]

    def _new_value(key: str, new: Union[int, str]) -> str:
        setting = definitions[key]
        if _is_secret(setting):
            return "(hidden)"
        if setting.type == "enum" and isinstance(new, int) and setting.options \
                and 0 <= new < len(setting.options):
            return setting.options[new]
        if setting.type == "toggle":
            return "on" if new else "off"
        return str(new)

    if dry:
        for key, _raw in pairs:
            ctx.out("would set  %s: %s -> %s" % (key, definitions[key].display_value(),
                                                 _new_value(key, values[key])))
        ctx.info("Dry run: nothing was changed.")
        return

    applied = client.set_settings(values)
    after = client.get_settings([key for key, _ in pairs])
    ctx.result["settings"] = [s.to_dict() for s in after]
    by_key = {s.key: s for s in after}
    wrong: List[str] = []
    for key, _raw in pairs:
        now = by_key.get(key)
        wanted = values[key]
        if now is None:
            wrong.append(key)
        elif _is_secret(now):
            continue
        elif isinstance(wanted, int):
            try:
                if now.value is None or int(now.value) != wanted:
                    wrong.append(key)
            except (TypeError, ValueError):
                wrong.append(key)
        elif now.value != wanted:
            wrong.append(key)
    for key, _raw in pairs:
        if key not in wrong:
            ctx.out("set  %s: %s -> %s" % (key, definitions[key].display_value(),
                                          by_key[key].display_value()))
    if wrong:
        raise _not_applied("The reader did not accept the new value for: %s." % ", ".join(wrong))
    if applied != len(pairs):
        raise _not_applied("The reader applied %d of %s."
                           % (applied, _plural(len(pairs), "setting")))


# --------------------------------------------------------------------------- parser

# --------------------------------------------------------------------------- fonts

_FONT_SIZE_RE = re.compile(r"^(.+)_\d+$")
_ONE_FAMILY_HINT = "Send one family per command, or leave --family out and name the files Family_SIZE.cpfont."


def _read_head(path: str, count: int = 64) -> bytes:
    try:
        with open(path, "rb") as handle:
            return handle.read(count)
    except OSError as exc:
        raise LocalPathError("Cannot read %s: %s" % (path, exc.strerror or exc))


def _family_of(name: str) -> Optional[str]:
    """Literata_12.cpfont -> Literata; None when the name does not say."""
    stem = name.rsplit(".", 1)[0].replace(" ", "_")
    match = _FONT_SIZE_RE.match(stem)
    return match.group(1) if match else None


def _sizes_text(family: FontFamily) -> str:
    if not family.sizes:
        return "no sizes"
    if family.sizes == (0,):
        return "any size"
    return ", ".join(str(size) for size in family.sizes) + " pt"


def _cmd_fonts(ctx: _Context) -> None:
    action = ctx.args.fonts_action
    ctx.result["action"] = action
    if action == "add":
        _fonts_add(ctx)
    elif action == "rm":
        _fonts_rm(ctx)
    else:
        fonts = ctx.connect().list_fonts()
        ctx.result.update(families=[f.to_dict() for f in fonts.families],
                          max_families=fonts.max_families, vector_fonts=fonts.vector_fonts)
        width = max([len(f.name) for f in fonts.families] or [0])
        for family in sorted(fonts.families, key=lambda f: f.name.lower()):
            ctx.out("%-*s  %s  (%s, %s)" % (width, family.name, _sizes_text(family),
                                            _plural(len(family.files), "file"),
                                            _human_size(family.total_size)))
        if not fonts.families:
            ctx.info("No fonts are installed on the SD card; the reader has only its built-in ones.")


def _fonts_add(ctx: _Context) -> None:
    args = ctx.args
    dry = bool(args.dry_run)
    sent: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    ctx.result.update(dry_run=dry, sent=sent, skipped=skipped, failed=failed, bytes=0)
    failures: List[XPointError] = []

    def _fail(local: str, exc: XPointError, message: Optional[str] = None) -> None:
        failures.append(exc)
        failed.append(_failure_item(exc, message, local=local))

    if args.family is not None:
        problem = font_family_problem(args.family)
        if problem:
            raise UsageError(problem[0].upper() + problem[1:] + ".")

    # (local path, family, name on the reader, size)
    jobs: List[Tuple[str, str, str, int]] = []

    def _add_file(local: str, family: Optional[str]) -> None:
        name = os.path.basename(os.path.abspath(local)).replace(" ", "_")
        family = args.family or family or _family_of(name)
        if family is None:
            raise UsageError("Cannot tell which font family %s belongs to." % local,
                             hint="Pass --family NAME, or name the file Family_SIZE.cpfont.")
        problem = font_family_problem(family)
        if problem:
            raise UsageError("Not sent: %s (%s)." % (local, problem),
                             hint="Pass --family NAME with a name the reader accepts.")
        try:
            size = os.path.getsize(local)
        except OSError as exc:
            raise LocalPathError("Cannot read %s: %s" % (local, exc.strerror or exc))
        jobs.append((local, family, name, size))

    for source in args.sources:
        try:
            if os.path.isdir(source):
                folder = os.path.basename(os.path.abspath(source))
                names = sorted(n for n in os.listdir(source)
                               if n.lower().endswith(FONT_FILE_TYPES)
                               and os.path.isfile(os.path.join(source, n)))
                if not names:
                    raise LocalPathError("%s holds no .cpfont, .ttf or .otf files." % source)
                for name in names:
                    _add_file(os.path.join(source, name), folder)
            elif os.path.isfile(source):
                _add_file(source, None)
            elif not os.path.exists(source):
                raise LocalPathError("%s does not exist on this computer." % source)
            else:
                raise LocalPathError("%s is not a regular file or folder." % source)
        except XPointError as exc:
            _fail(source, exc)

    if jobs:
        client = ctx.connect()
        fonts = client.list_fonts()
        installed = {f.name.casefold(): f for f in fonts.families}
        new_families: Set[str] = set()
        clash = _colliding(["%s/%s" % (family, name) for _, family, name, _ in jobs])
        word = "would add" if dry else "added"
        stopped: Optional[XPointError] = None
        done: List[Tuple[str, str, str, int]] = []
        for index, (local, family, name, size) in enumerate(jobs):
            if stopped is not None:
                _fail(local, stopped, _not_attempted(stopped))
                continue
            progress = None
            try:
                if index in clash:
                    raise UsageError("Not sent: %s and another file of this command would both "
                                     "become %s in the family %s." % (local, name, family))
                problem = font_file_problem(name, _read_head(local),
                                            vector_fonts=fonts.vector_fonts)
                if problem:
                    raise UsageError("Not sent: %s (%s)." % (local, problem),
                                     hint="The reader's own font files come from "
                                          "https://github.com/crosspoint-reader/crosspoint-fonts.")
                have = installed.get(family.casefold())
                if have is not None:
                    family = have.name
                    if any(f.name.casefold() == name.casefold() for f in have.files):
                        if args.skip_existing:
                            skipped.append({"local": local, "reason": "already on the reader"})
                            ctx.out("skipped  %s (already on the reader)" % local)
                            continue
                        if not args.overwrite:
                            raise AlreadyExistsError(
                                "%s is already in the font family %s on the reader. Use "
                                "--overwrite to replace it or --skip-existing to leave it."
                                % (name, family))
                elif family.casefold() not in new_families:
                    limit = fonts.max_families
                    if limit is not None and len(installed) + len(new_families) >= limit:
                        raise DeviceError("The reader already holds %d font families, the most "
                                          "it takes; remove one first." % limit,
                                          hint="See them with xpoint fonts list.")
                    new_families.add(family.casefold())
                if not dry:
                    progress = ctx.progress(name)
                    name = client.upload_font(local, family, name=name, progress=progress)
                    done.append((local, family, name, size))
                    if progress is not None:
                        progress.finish()
                sent.append({"local": local, "family": family, "name": name, "size": size})
                ctx.result["bytes"] += size
                ctx.out("%s  %s -> font family %s (%s)" % (word, local, family, _human_size(size)))
            except XPointError as exc:
                if progress is not None:
                    progress.finish()
                _fail(local, exc)
                if isinstance(exc, _STOPS_BATCH):
                    stopped = exc
        if done and stopped is None:
            # The reader answers "ok" before anyone can see the file; look for it.
            after = client.list_fonts()
            for local, family, name, size in done:
                have = after.find(family)
                on_reader = {f.name.casefold(): f.size for f in have.files} if have else {}
                if on_reader.get(name.casefold()) != size:
                    sent[:] = [item for item in sent if item["local"] != local]
                    ctx.result["bytes"] -= size
                    _fail(local, TransferError(
                        "The font file %s could not be confirmed: the reader does not list it "
                        "with %d bytes in the family %s afterwards." % (name, size, family)))
            ctx.result["families"] = [f.to_dict() for f in after.families]
    total = _human_size(ctx.result["bytes"])
    if dry:
        ctx.info("Dry run, nothing was sent: %d to add, %d skipped, %d failed (%s)."
                 % (len(sent), len(skipped), len(failed), total))
    else:
        ctx.info("%d added, %d skipped, %d failed (%s)."
                 % (len(sent), len(skipped), len(failed), total))
        if sent:
            ctx.info("Choose the font on the reader, or with: xpoint settings set fontFamily=NAME")
    _finish_multi(ctx, failures, len(sent) + len(skipped))


def _fonts_rm(ctx: _Context) -> None:
    args = ctx.args
    dry = bool(args.dry_run)
    deleted: List[str] = []
    failed: List[Dict[str, Any]] = []
    ctx.result.update(dry_run=dry, deleted=deleted, failed=failed)
    failures: List[XPointError] = []
    for name in args.families:
        problem = font_family_problem(name)
        if problem:
            raise UsageError(problem[0].upper() + problem[1:] + ".")
    if not dry and not args.yes:
        raise UsageError(
            "Refusing to delete %s without --yes." % _plural(len(args.families), "font family",
                                                             "font families"),
            code="confirmation_required",
            hint="Re-run with --yes, or use --dry-run to see what would be deleted.")
    client = ctx.connect()
    fonts = client.list_fonts()
    word = "would delete" if dry else "deleted"
    seen: Set[str] = set()
    stopped: Optional[XPointError] = None
    for name in args.families:
        if name.casefold() in seen:
            continue
        seen.add(name.casefold())
        try:
            if stopped is not None:
                raise stopped
            family = fonts.find(name)
            if family is None:
                raise NotFoundError("There is no font family called %s on the reader." % name,
                                    hint="See the installed ones with xpoint fonts list.")
            if not dry:
                client.delete_font_family(family.name)
            deleted.append(family.name)
            ctx.out("%s  font family %s (%s, %s)" % (word, family.name,
                                                    _plural(len(family.files), "file"),
                                                    _human_size(family.total_size)))
        except XPointError as exc:
            failures.append(exc)
            failed.append(_failure_item(
                exc, _not_attempted(exc) if exc is stopped and len(failures) > 1 else None,
                family=name))
            if isinstance(exc, _STOPS_BATCH):
                stopped = exc
    if deleted and not dry and stopped is None:
        left = client.list_fonts()
        for name in list(deleted):
            if left.find(name) is not None:
                deleted.remove(name)
                exc = DeviceError("The reader said it deleted the font family %s, but still "
                                  "lists it." % name)
                failures.append(exc)
                failed.append(_failure_item(exc, family=name))
    if dry:
        ctx.info("Dry run, nothing was deleted.")
    _finish_multi(ctx, failures, len(deleted))


# --------------------------------------------------------------------------- sleep images

_SLEEP_ON = ("Custom", "Cover + Custom")
_SLEEP_ON_HINT = 'xpoint settings set "sleepScreen=Custom"'


def _sleep_setting(client: DeviceClient) -> Optional[str]:
    """The reader's Sleep Screen choice as its label, or None if it does not say."""
    try:
        found = client.get_settings(["sleepScreen"])
    except DeviceUnreachableError:
        raise
    except XPointError:
        return None
    return found[0].display_value() if found else None


def _sleep_images(client: DeviceClient) -> Tuple[List[RemoteEntry], bool, bool]:
    """(images in both sleep folders, /sleep exists, /sleep.bmp exists)."""
    root = {entry.name.casefold(): entry for entry in client.list_dir("/")}
    images: List[RemoteEntry] = []
    for folder in SLEEP_DIRS:
        name = folder[1:]
        # A hidden folder is only in the root listing when the reader shows
        # hidden files, so ask for it directly; a missing one lists as empty.
        if name.casefold() not in root and not is_protected_name(name):
            continue
        try:
            entries = client.list_dir(folder, check_exists=False)
        except DeviceUnreachableError:
            raise
        except XPointError:
            continue
        images.extend(e for e in entries
                      if not e.is_dir and e.name.lower().endswith(".bmp")
                      and not e.name.startswith("."))
    folder_entry = root.get(SLEEP_DIR[1:].casefold())
    single = root.get(SLEEP_ROOT_FILE[1:].casefold())
    return (images, folder_entry is not None and folder_entry.is_dir,
            single is not None and not single.is_dir)


def _sleep_notes(ctx: _Context, setting: Optional[str], single: bool, count: int) -> None:
    if single:
        ctx.warn("%s is on the reader. The reader shows that one image and ignores the sleep "
                 "folders until it is removed (xpoint rm --yes %s)."
                 % (SLEEP_ROOT_FILE, SLEEP_ROOT_FILE))
    if setting is not None and setting not in _SLEEP_ON and (count or single):
        ctx.info("The reader's Sleep Screen setting is \"%s\", so these images are not shown. "
                 "Turn them on with: %s" % (setting, _SLEEP_ON_HINT))


def _cmd_sleep(ctx: _Context) -> None:
    action = ctx.args.sleep_action
    ctx.result["action"] = action
    if action == "add":
        _sleep_add(ctx)
    elif action == "rm":
        _sleep_rm(ctx)
    else:
        client = ctx.connect()
        images, _exists, single = _sleep_images(client)
        setting = _sleep_setting(client)
        ctx.result.update(folder=SLEEP_DIR, images=[e.to_dict() for e in images],
                          sleep_screen=setting, single_image=SLEEP_ROOT_FILE if single else None,
                          shown=bool(setting in _SLEEP_ON and (images or single)))
        for entry in sorted(images, key=lambda e: e.path.lower()):
            ctx.out("%10s  %s" % (_human_size(entry.size), entry.path))
        if not images:
            ctx.info("There are no sleep images in %s on the reader." % SLEEP_DIR)
        _sleep_notes(ctx, setting, single, len(images))


def _sleep_add(ctx: _Context) -> None:
    args = ctx.args
    dry = bool(args.dry_run)
    sent: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    ctx.result.update(dry_run=dry, folder=SLEEP_DIR, sent=sent, skipped=skipped, failed=failed,
                      bytes=0)
    failures: List[XPointError] = []

    def _fail(local: str, exc: XPointError, message: Optional[str] = None) -> None:
        failures.append(exc)
        failed.append(_failure_item(exc, message, local=local))

    jobs: List[Tuple[str, str, int, Optional[Tuple[int, int]]]] = []
    for source in args.images:
        try:
            if not os.path.exists(source):
                raise LocalPathError("%s does not exist on this computer." % source)
            if not os.path.isfile(source):
                raise LocalPathError("%s is not a regular file." % source)
            name = os.path.basename(os.path.abspath(source))
            if not name.lower().endswith(".bmp"):
                raise UsageError("Not sent: %s (the reader's sleep folder only takes .bmp "
                                 "images)." % source,
                                 hint="Convert the picture to an uncompressed .bmp first.")
            problem = _name_problem(name)
            if problem:
                raise InvalidPathError("Not sent: %s (%s)." % (source, problem))
            head = _read_head(source)
            problem = bmp_problem(head)
            if problem:
                raise UsageError("Not sent: %s (%s)." % (source, problem),
                                 hint="Convert the picture to an uncompressed .bmp first.")
            jobs.append((source, name, os.path.getsize(source), bmp_size(head)))
        except OSError as exc:
            _fail(source, LocalPathError("Cannot read %s: %s" % (source, exc.strerror or exc)))
        except XPointError as exc:
            _fail(source, exc)

    setting: Optional[str] = None
    single = False
    if jobs:
        client = ctx.connect()
        images, exists, single = _sleep_images(client)
        setting = _sleep_setting(client)
        have = {e.name.casefold(): e for e in images if e.path.lower().startswith(SLEEP_DIR + "/")}
        clash = _colliding([name for _, name, _, _ in jobs])
        word = "would add" if dry else "added"
        stopped: Optional[XPointError] = None
        for index, (local, name, size, pixels) in enumerate(jobs):
            target = join_remote(SLEEP_DIR, name)
            if stopped is not None:
                _fail(local, stopped, _not_attempted(stopped))
                continue
            progress = None
            try:
                if index in clash:
                    raise UsageError("Not sent: %s and another image of this command have the "
                                     "same name on the reader." % local, hint=_COLLISION_HINT)
                existing = have.get(name.casefold())
                if existing is not None:
                    target = existing.path
                    if args.skip_existing:
                        skipped.append({"local": local, "remote": target,
                                        "reason": "already on the reader"})
                        ctx.out("skipped  %s (already on the reader)" % local)
                        continue
                    if not args.overwrite:
                        raise AlreadyExistsError(
                            "%s is already on the reader. Use --overwrite to replace it or "
                            "--skip-existing to leave it." % target)
                if not dry:
                    if not exists:
                        client.mkdir(SLEEP_DIR, exist_ok=True)
                        exists = True
                    progress = ctx.progress(name)
                    entry = client.upload_file(
                        local, SLEEP_DIR, name=existing.name if existing is not None else name,
                        overwrite=bool(args.overwrite), progress=progress)
                    target = entry.path
                    if progress is not None:
                        progress.finish()
                item: Dict[str, Any] = {"local": local, "remote": target, "size": size}
                if pixels is not None:
                    item.update(width=pixels[0], height=pixels[1])
                sent.append(item)
                ctx.result["bytes"] += size
                ctx.out("%s  %s -> %s (%s%s)" % (
                    word, local, target, _human_size(size),
                    ", %d x %d" % pixels if pixels is not None else ""))
            except XPointError as exc:
                if progress is not None:
                    progress.finish()
                _fail(local, exc)
                if isinstance(exc, _STOPS_BATCH):
                    stopped = exc
        ctx.result.update(sleep_screen=setting, single_image=SLEEP_ROOT_FILE if single else None)
    total = _human_size(ctx.result["bytes"])
    if dry:
        ctx.info("Dry run, nothing was sent: %d to add, %d skipped, %d failed (%s)."
                 % (len(sent), len(skipped), len(failed), total))
    else:
        ctx.info("%d added, %d skipped, %d failed (%s)."
                 % (len(sent), len(skipped), len(failed), total))
    if sent or skipped:
        _sleep_notes(ctx, setting, single, 1)
    _finish_multi(ctx, failures, len(sent) + len(skipped))


def _sleep_rm(ctx: _Context) -> None:
    args = ctx.args
    dry = bool(args.dry_run)
    deleted: List[str] = []
    failed: List[Dict[str, Any]] = []
    ctx.result.update(dry_run=dry, folder=SLEEP_DIR, deleted=deleted, failed=failed)
    failures: List[XPointError] = []
    names: List[str] = []
    for raw in args.names:
        name = raw[len(SLEEP_DIR) + 1:] if raw.lower().startswith(SLEEP_DIR + "/") else raw
        if not name or "/" in name or "\\" in name or name in (".", ".."):
            raise UsageError("%r is not the name of a sleep image." % raw,
                             hint="Give the file name as xpoint sleep list shows it, "
                                  "for example beach.bmp.")
        names.append(name)
    if not dry and not args.yes:
        raise UsageError(
            "Refusing to delete %s without --yes." % _plural(len(names), "sleep image"),
            code="confirmation_required",
            hint="Re-run with --yes, or use --dry-run to see what would be deleted.")
    client = ctx.connect()
    images, _exists, _single = _sleep_images(client)
    word = "would delete" if dry else "deleted"
    seen: Set[str] = set()
    stopped: Optional[XPointError] = None
    for name in names:
        if name.casefold() in seen:
            continue
        seen.add(name.casefold())
        try:
            if stopped is not None:
                raise stopped
            entry = next((e for e in images if e.name.casefold() == name.casefold()
                          and e.path.lower().startswith(SLEEP_DIR + "/")), None)
            if entry is None:
                if any(e.name.casefold() == name.casefold() for e in images):
                    raise ProtectedPathError(
                        "%s is in the reader's hidden sleep folder, which xpoint does not "
                        "change." % name, hint="Remove it on the reader or from the SD card.")
                raise NotFoundError("There is no sleep image called %s in %s on the reader."
                                    % (name, SLEEP_DIR),
                                    hint="See the images with xpoint sleep list.")
            if not dry:
                client.delete(entry.path)
            deleted.append(entry.path)
            ctx.out("%s  %s" % (word, entry.path))
        except XPointError as exc:
            failures.append(exc)
            failed.append(_failure_item(
                exc, _not_attempted(exc) if exc is stopped and len(failures) > 1 else None,
                name=name))
            if isinstance(exc, _STOPS_BATCH):
                stopped = exc
    if dry:
        ctx.info("Dry run, nothing was deleted.")
    _finish_multi(ctx, failures, len(deleted))


def _positive_float(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("%r is not a number of seconds" % text)
    if value <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return value


def _port(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("%r is not a port number" % text)
    if not 1 <= value <= 65535:
        raise argparse.ArgumentTypeError("must be between 1 and 65535")
    return value


_COMMANDS = ("find", "info", "ls", "send", "pull", "rm", "mv", "mkdir", "settings", "fonts",
             "sleep")

_HELP = """\
usage: xpoint [global options] COMMAND [options]
Operate a CrossPoint e-reader that is awake and on its File Transfer screen.

commands:
  find      locate readers on the network
  info      reader model, software version and address
  ls        list a folder
  send      upload files and folders
  pull      download files and folders
  rm        delete files and folders (needs --yes)
  mv        rename or move
  mkdir     create folders
  settings  list, get or set reader settings
  fonts     list, add or remove fonts (rm needs --yes)
  sleep     list, add or remove sleep screen images (rm needs --yes)

global options (before or after the command):
  --host HOST   reader address (else XPOINT_HOST, config file, then a search)
  --json        one JSON object on stdout, for results and for errors
  --port N, --timeout SECONDS, -q/--quiet (no informational lines), -v/--verbose
  -h, --help    this help; 'xpoint COMMAND --help' for one command; --version

Exit codes: 0 ok, 1 internal error, 2 usage, 3 reader not found/reachable,
4 reader refused, 5 transfer failed, 6 some items failed, 130 interrupted.
"""


class _ArgumentError(Exception):
    """argparse rejected the arguments; carries the subcommand it got as far as."""

    def __init__(self, message: str, command: Optional[str]) -> None:
        super().__init__(message)
        self.command = command


class _Parser(argparse.ArgumentParser):
    """argparse that raises instead of printing usage and exiting, so bad
    arguments are reported like every other error (also as JSON)."""

    def error(self, message: str) -> Any:
        words = self.prog.split()
        raise _ArgumentError(message, words[1] if len(words) > 1 else None)


def _formatter(prog: str) -> argparse.HelpFormatter:
    # A fixed width: help must not depend on the size of the terminal.
    return argparse.HelpFormatter(prog, width=79, max_help_position=26)


def _common_parser() -> argparse.ArgumentParser:
    """Global options, accepted before and after the subcommand. They are
    described once, in the top-level help."""
    common = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    hide = argparse.SUPPRESS
    common.add_argument("--host", help=hide)
    common.add_argument("--port", type=_port, help=hide)
    common.add_argument("--timeout", type=_positive_float, help=hide)
    common.add_argument("--json", action="store_true", help=hide)
    common.add_argument("-q", "--quiet", action="store_true", help=hide)
    common.add_argument("-v", "--verbose", action="store_true", help=hide)
    return common


def build_parser() -> argparse.ArgumentParser:
    common = _common_parser()
    parser = _Parser(prog="xpoint", parents=[common], formatter_class=_formatter)
    parser.format_help = lambda: _HELP  # type: ignore[method-assign]
    parser.add_argument("--version", action="version", version="xpoint %s" % __version__)
    subs = parser.add_subparsers(dest="command", metavar="COMMAND")

    def _add(container: Any, name: str, func: Callable[[_Context], None], description: str,
             example: str) -> argparse.ArgumentParser:
        sub = container.add_parser(
            name, parents=[common], formatter_class=_formatter,
            description=description + " Global options: see 'xpoint --help'.",
            epilog="Example: " + example)
        sub.set_defaults(func=func)
        return sub

    def _dry(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--dry-run", action="store_true", dest="dry_run",
                         help="only show what would happen; change nothing")

    _add(subs, "find", _cmd_find,
         "Search the local network for readers. Ignores --host; --timeout is how long to "
         "search (default 3 seconds).", "xpoint find --json")

    _add(subs, "info", _cmd_info, "Show the reader's model, firmware version and address.",
         "xpoint info --json")

    sub = _add(subs, "ls", _cmd_ls, "List a folder on the reader's SD card.",
               "xpoint ls -l /Books")
    sub.add_argument("-l", dest="long", action="store_true", help="also show size and type")
    sub.add_argument("-R", dest="recursive", action="store_true", help="list subfolders too")
    sub.add_argument("path", nargs="?", default="/", metavar="PATH",
                     help="folder or file on the SD card (default /)")

    sub = _add(subs, "send", _cmd_send,
               "Upload files and folders (folders with everything in them). A file already on "
               "the reader is an error unless --overwrite or --skip-existing is given.",
               "xpoint send --to /Books book.epub")
    sub.add_argument("--to", metavar="DIR", default="/",
                     help="folder on the reader; created if missing (default /)")
    group = sub.add_mutually_exclusive_group()
    group.add_argument("--overwrite", action="store_true",
                       help="replace files already on the reader")
    group.add_argument("--skip-existing", action="store_true", dest="skip_existing",
                       help="leave files already on the reader alone")
    _dry(sub)
    sub.add_argument("sources", nargs="+", metavar="SRC", help="file or folder on this computer")

    sub = _add(subs, "pull", _cmd_pull,
               "Download files and folders. A file already on this computer is an error "
               "unless --overwrite or --skip-existing is given.",
               "xpoint pull --to ./books /Books/book.epub")
    sub.add_argument("--to", metavar="DIR", default=".",
                     help="folder on this computer; created if missing (default .)")
    group = sub.add_mutually_exclusive_group()
    group.add_argument("--overwrite", action="store_true",
                       help="replace files already on this computer")
    group.add_argument("--skip-existing", action="store_true", dest="skip_existing",
                       help="leave files already on this computer alone")
    _dry(sub)
    sub.add_argument("remotes", nargs="+", metavar="REMOTE", help="file or folder on the reader")

    sub = _add(subs, "rm", _cmd_rm,
               "Delete files and empty folders on the reader; -r also deletes folders with "
               "their contents. Nothing is deleted without --yes. There is no undo and no "
               "prompt.", "xpoint rm --yes /Books/old.epub")
    sub.add_argument("-r", "--recursive", action="store_true",
                     help="delete folders and everything in them")
    sub.add_argument("-y", "--yes", action="store_true",
                     help="really delete (required unless --dry-run)")
    _dry(sub)
    sub.add_argument("paths", nargs="+", metavar="PATH", help="file or folder on the reader")

    sub = _add(subs, "mv", _cmd_mv,
               "Move or rename. If DST is an existing folder the item moves into it; otherwise "
               "DST is the new full path. Never overwrites.",
               "xpoint mv /book.epub /Books")
    _dry(sub)
    sub.add_argument("src", metavar="SRC", help="file or folder on the reader")
    sub.add_argument("dst", metavar="DST", help="existing folder, or the new full path")

    sub = _add(subs, "mkdir", _cmd_mkdir, "Create folders on the reader.",
               "xpoint mkdir -p /Books/Fiction")
    sub.add_argument("-p", "--parents", action="store_true",
                     help="create missing parents; no error if the folder exists")
    _dry(sub)
    sub.add_argument("paths", nargs="+", metavar="PATH", help="folder to create")

    settings = _add(subs, "settings", _cmd_settings, "Show or change reader settings.",
                    "xpoint settings set sleepTimeoutMinutes=15")
    actions = settings.add_subparsers(dest="settings_action", metavar="ACTION",
                                      help="list, get or set")
    _add(actions, "list", _cmd_settings,
         "Show every setting with its current and allowed values.", "xpoint settings list --json")
    sub = _add(actions, "get", _cmd_settings, "Show the value of settings.",
               "xpoint settings get sleepTimeoutMinutes")
    sub.add_argument("keys", nargs="*", metavar="KEY", help="setting key (default: all)")
    sub = _add(actions, "set", _cmd_settings,
               "Change settings. On/off settings take on or off; choices take the label from "
               "'settings list' or its position; numbers must be within the listed range.",
               "xpoint settings set sleepTimeoutMinutes=15")
    _dry(sub)
    sub.add_argument("assignments", nargs="+", metavar="KEY=VALUE", help="key and new value")

    def _replace(sub: argparse.ArgumentParser) -> None:
        group = sub.add_mutually_exclusive_group()
        group.add_argument("--overwrite", action="store_true",
                           help="replace files already on the reader")
        group.add_argument("--skip-existing", action="store_true", dest="skip_existing",
                           help="leave files already on the reader alone")
        _dry(sub)

    def _yes(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("-y", "--yes", action="store_true",
                         help="really delete (required unless --dry-run)")
        _dry(sub)

    fonts = _add(subs, "fonts", _cmd_fonts,
                 "Show, add or remove the extra fonts on the reader's SD card.",
                 "xpoint fonts add ./Literata")
    actions = fonts.add_subparsers(dest="fonts_action", metavar="ACTION", help="list, add or rm")
    _add(actions, "list", _cmd_fonts, "Show the installed font families.",
         "xpoint fonts list --json")
    sub = _add(actions, "add", _cmd_fonts,
               "Install font files. A folder is one family, named after the folder. A file "
               "called Family_SIZE.cpfont goes to that family; otherwise pass --family. Most "
               "readers take only .cpfont files.", "xpoint fonts add ./Literata")
    sub.add_argument("--family", metavar="NAME",
                     help="family for every file (letters, digits, - and _)")
    _replace(sub)
    sub.add_argument("sources", nargs="+", metavar="SRC",
                     help="font file, or folder of font files, on this computer")
    sub = _add(actions, "rm", _cmd_fonts,
               "Delete whole font families from the reader. Nothing is deleted without --yes. "
               "There is no undo and no prompt.", "xpoint fonts rm --yes Literata")
    _yes(sub)
    sub.add_argument("families", nargs="+", metavar="FAMILY", help="installed font family")

    sleep = _add(subs, "sleep", _cmd_sleep,
                 "Show, add or remove the pictures the reader shows while asleep (the %s "
                 "folder)." % SLEEP_DIR, "xpoint sleep add beach.bmp")
    actions = sleep.add_subparsers(dest="sleep_action", metavar="ACTION", help="list, add or rm")
    _add(actions, "list", _cmd_sleep, "Show the sleep images and whether the reader uses them.",
         "xpoint sleep list --json")
    sub = _add(actions, "add", _cmd_sleep,
               "Send .bmp pictures to the reader's sleep folder. The reader picks one at "
               "random each time it sleeps, when its Sleep Screen setting is Custom.",
               "xpoint sleep add beach.bmp")
    _replace(sub)
    sub.add_argument("images", nargs="+", metavar="IMAGE", help=".bmp picture on this computer")
    sub = _add(actions, "rm", _cmd_sleep,
               "Delete sleep images from the reader. Nothing is deleted without --yes. There "
               "is no undo and no prompt.", "xpoint sleep rm --yes beach.bmp")
    _yes(sub)
    sub.add_argument("names", nargs="+", metavar="NAME", help="image name, as sleep list shows")
    return parser


# --------------------------------------------------------------------------- main

def _json_safe(value: Any) -> Any:
    """A copy that json.dumps can always turn into strict JSON: numbers that
    are not finite become null, keys become strings."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _emit_json(ctx: _Context, ok: bool, error: Optional[Dict[str, Any]] = None) -> Optional[int]:
    """Write the one JSON object of --json mode. Whatever the reader sent,
    exactly one valid, pure-ASCII object reaches stdout (unpaired surrogates
    and other odd characters are escaped). Returns an exit code only when the
    result could not be encoded and an internal_error object was written
    instead."""
    if not ctx.json:
        return None
    head: Dict[str, Any] = {"ok": ok, "command": ctx.command}
    head.update(error or {})
    payload = dict(head)
    for key, value in ctx.result.items():
        payload.setdefault(key, value)
    override: Optional[int] = None
    try:
        text = json.dumps(_json_safe(payload), ensure_ascii=True, allow_nan=False, default=str)
    except Exception:  # noqa: BLE001 - never leave stdout empty
        if ok:
            override = 1
            head = {"ok": False, "command": ctx.command, "error": "internal_error",
                    "message": "The result could not be written as JSON.",
                    "hint": "Re-run with -v and report the traceback.", "exit_code": 1}
        text = json.dumps(head, ensure_ascii=True, default=str)
    sys.stdout.write(text + "\n")
    sys.stdout.flush()
    return override


def _fail(ctx: _Context, code: str, message: str, hint: str, exit_code: int) -> int:
    """Report a failure: one JSON object on stdout, or two lines on stderr."""
    message, hint = _brief(message), _brief(hint)
    ctx.error("error: %s" % message)
    ctx.error("hint: %s" % hint)
    try:
        _emit_json(ctx, False, {"error": code, "message": message, "hint": hint,
                                "exit_code": exit_code})
    except BrokenPipeError:
        _silence_stdout()       # nobody is reading; the exit code still says it failed
    return exit_code


_EXISTS_HINTS = {
    "mv": "Choose another name, or remove the item that is in the way first.",
    "mkdir": "Use -p to accept a folder that is already there, or choose another name.",
}
_CHANGING_COMMANDS = frozenset(["send", "pull", "rm", "mv", "mkdir", "settings", "fonts", "sleep"])


def _silence_stdout() -> None:
    """After a broken pipe: stop Python complaining again when it exits."""
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
    except (OSError, ValueError, AttributeError):
        pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    try:
        try:
            return _run(arguments)
        finally:
            logger = logging.getLogger("xpoint")
            for handler in [h for h in logger.handlers if isinstance(h, _StderrHandler)]:
                logger.removeHandler(handler)
    except BrokenPipeError:
        _silence_stdout()
        return 0


def _run(arguments: List[str]) -> int:
    try:
        args, extra = build_parser().parse_known_args(arguments)
        if extra:
            raise _ArgumentError("unrecognized arguments: %s" % " ".join(extra),
                                 getattr(args, "command", None))
        if not getattr(args, "command", None):
            raise _ArgumentError("no command given", None)
        if args.command == "settings" and not args.settings_action:
            raise _ArgumentError("settings needs an action: list, get or set", "settings")
        for group in ("fonts", "sleep"):
            if args.command == group and not getattr(args, group + "_action"):
                raise _ArgumentError("%s needs an action: list, add or rm" % group, group)
    except _ArgumentError as exc:
        # Parsing failed, so the options are unknown: look for the flags by hand.
        ctx = _Context(argparse.Namespace(
            json="--json" in arguments, command=exc.command if exc.command in _COMMANDS else None))
        return _fail(ctx, UsageError.code, "Bad arguments: %s." % exc,
                     "Run `xpoint %s--help`." % (ctx.command + " " if ctx.command else ""),
                     UsageError.exit_code)

    ctx = _Context(args)
    try:
        args.func(ctx)
        failed = _emit_json(ctx, True)
        sys.stdout.flush()
        return failed or 0
    except XPointError as exc:
        if ctx.verbose:
            _print_traceback()
        hint = exc.hint
        if exc.code == AlreadyExistsError.code and hint == AlreadyExistsError.hint:
            # The class hint names send/pull flags that these commands do not have.
            hint = _EXISTS_HINTS.get(ctx.command or "", hint)
        return _fail(ctx, exc.code, str(exc), hint, exc.exit_code)
    except KeyboardInterrupt:
        return _fail(ctx, "interrupted", "Interrupted.",
                     "Interrupted; partial transfers were discarded.", 130)
    except BrokenPipeError:
        raise
    except (RecursionError, OverflowError) as exc:
        # Only a reply from the reader can nest this deep or hold such a number.
        if ctx.verbose:
            _print_traceback()
        return _fail(ctx, DeviceError.code,
                     "The reader sent a reply xpoint could not make sense of (%s)."
                     % type(exc).__name__,
                     "Check that the address is really the reader, then try again.",
                     DeviceError.exit_code)
    except Exception as exc:  # noqa: BLE001 - the contract asks for a catch-all
        if ctx.verbose:
            _print_traceback()
        return _fail(ctx, "internal_error", "Unexpected error: %s" % (exc or type(exc).__name__),
                     "Re-run with -v and report the traceback.", 1)
