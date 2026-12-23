"""The ``xpoint`` command line: argument parsing, output and exit codes.

Human-readable results go to stdout, everything else (progress, warnings,
errors) to stderr. With ``--json`` exactly one JSON object is written to
stdout. Nothing here talks to the network directly; that is the job of
``client``, ``discovery`` and ``firmware``.
"""
from __future__ import annotations

import argparse
import datetime
import json
import logging
import os
import pathlib
import re
import sys
import tempfile
import time
import traceback
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple, Union

from . import __version__
from . import config as _config
from . import convert as _convert
from . import discovery as _discovery
from . import firmware as _firmware
from . import sync as _sync
from .client import (FAT_FORBIDDEN_CHARS, LIST_TIMEOUT, MIN_TESTED_VERSION, DeviceClient,
                     DeviceStatus, RemoteEntry, Setting, is_protected_path, join_remote,
                     normalize_remote_path, split_remote)
from .errors import (AlreadyExistsError, DeviceError, DeviceNotFoundError,
                     DeviceUnreachableError, DirectoryNotEmptyError, LocalPathError,
                     NotFoundError, PartialFailureError, ProtectedPathError, TransferError,
                     UsageError, XPointError)

_HIDDEN_HINT = ("It probably contains hidden files: the reader hides names starting with '.' "
                "unless its \"Show Hidden Files\" setting is on.")

_FIRMWARE_STEPS = [
    "On the reader, leave File Transfer and open Settings > System > SD Card Firmware Update.",
    "Choose firmware.bin and confirm the update.",
    "Keep the reader charged and do not power it off until it has restarted.",
]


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


def _safe_local_name(name: str) -> bool:
    """True when a name reported by the device is safe to create on this computer."""
    if not name or name in (".", ".."):
        return False
    return not any(ch in FAT_FORBIDDEN_CHARS or ord(ch) < 0x20 for ch in name)


def _refuse_protected(path: str, action: str) -> None:
    """Rule 10.4.4: hidden and protected names are refused before asking the reader."""
    if is_protected_path(path):
        raise ProtectedPathError(
            "Refusing to %s %s: it is a hidden or system item (a name starting with '.', or a "
            "folder the reader protects). xpoint does not change those." % (action, path))


class _Failed(XPointError):
    """Ends a multi-item command with the exit code of the errors behind it.

    The individual errors have already been printed, so ``main`` prints this
    one only when it adds something (``shown`` is False).
    """

    def __init__(self, message: str, exit_code: int, type_name: str, shown: bool = False) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.type_name = type_name
        self.shown = shown


def _common_class_name(errors: Sequence[XPointError]) -> str:
    for klass in type(errors[0]).__mro__:
        if klass is _Failed:
            continue
        if all(isinstance(e, klass) for e in errors):
            return klass.__name__
    return "XPointError"


def _finish_multi(failures: Sequence[XPointError], succeeded: int) -> None:
    """Exit-code rule for multi-item commands (contract 10.2)."""
    if not failures:
        return
    codes = {e.exit_code for e in failures}
    total = len(failures) + succeeded
    if succeeded == 0 and len(codes) == 1:
        first = failures[0]
        if len(failures) == 1:
            raise _Failed(str(first), first.exit_code, type(first).__name__, shown=True)
        raise _Failed("All %d items failed." % len(failures), first.exit_code,
                      _common_class_name(failures))
    raise PartialFailureError("%d of %d items failed; the others were handled."
                              % (len(failures), total))


class _Progress:
    """A single self-overwriting progress line on stderr."""

    def __init__(self, label: str) -> None:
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
            print("[xpoint] " + record.getMessage(), file=sys.stderr)
        except Exception:  # noqa: BLE001 - logging must never break a command
            pass


class _Context:
    """Per-invocation state: options, output helpers and the device connection."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.json = bool(getattr(args, "json", False))
        self.quiet = bool(getattr(args, "quiet", False))
        self.verbose = bool(getattr(args, "verbose", False))
        self.command = str(getattr(args, "command_name", "") or "")
        self.result: Dict[str, Any] = {}
        self.client: Optional[DeviceClient] = None
        self.target: Optional[_config.Target] = None
        self.status: Optional[DeviceStatus] = None

    # -- output
    def out(self, line: str = "") -> None:
        """A result line for people (stdout). Silent in --json mode."""
        if not self.json:
            print(line, file=sys.stdout)

    def info(self, line: str) -> None:
        """An informational line (stderr). Silent with --quiet or --json."""
        if not self.quiet and not self.json:
            print(line, file=sys.stderr)

    def warn(self, line: str) -> None:
        if not self.quiet:
            print("Warning: " + line, file=sys.stderr)

    def error(self, line: str) -> None:
        print(line, file=sys.stderr)

    def debug(self, line: str) -> None:
        if self.verbose:
            print("[xpoint] " + line, file=sys.stderr)

    def progress(self, label: str) -> Optional[_Progress]:
        if self.quiet or self.json:
            return None
        try:
            if not sys.stderr.isatty():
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
            ws_port=getattr(args, "ws_port", None), timeout=getattr(args, "timeout", None),
            discover_timeout=discover_timeout)
        self.debug("using the reader at %s:%d (WebSocket port %d, address from %s)"
                   % (target.host, target.port, target.ws_port, target.source))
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
        wanted = ".".join(str(part) for part in MIN_TESTED_VERSION)
        if status.firmware_family != "crosspoint":
            self.warn("this reader reports firmware family %r, not 'crosspoint'. It may be a "
                      "fork, and some commands may behave differently."
                      % (status.firmware_family or "unknown"))
        version = status.version_tuple
        if version is None:
            self.warn("could not understand the reader's firmware version %r. xpoint was written "
                      "for CrossPoint %s and later." % (status.version, wanted))
        elif tuple(version) < tuple(MIN_TESTED_VERSION):
            self.warn("the reader runs firmware %s, older than %s which xpoint was written for. "
                      "Some commands may not work." % (status.version, wanted))

    def _interactive(self) -> bool:
        if self.json:
            return False
        try:
            return bool(sys.stdin is not None and sys.stdin.isatty())
        except (AttributeError, ValueError):
            return False

    def check_can_confirm(self, question: str) -> None:
        """Fail early (before slow work) when nobody could answer the prompt."""
        if not getattr(self.args, "yes", False) and not self._interactive():
            raise UsageError("%s This needs confirmation: run it again with --yes to go ahead. "
                             "Nothing was changed." % question)

    def confirm(self, question: str) -> None:
        """Rule 10.4.3. Raises UsageError unless the person agrees (or gave --yes)."""
        if getattr(self.args, "yes", False):
            return
        self.check_can_confirm(question)
        sys.stderr.write("%s\nProceed? [y/N] " % question)
        sys.stderr.flush()
        answer = sys.stdin.readline().strip().lower()
        if answer not in ("y", "yes"):
            raise UsageError("Cancelled. Nothing was changed.")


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
        except DeviceUnreachableError:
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
        entries.sort(key=lambda e: e.path.lower())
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
    def __init__(self, shown: str, path: pathlib.Path, remote_dir: str, name: str, size: int) -> None:
        self.shown = shown            # what the person gave us (or the file inside their folder)
        self.path = path              # the file actually sent (may be a converted EPUB)
        self.remote_dir = remote_dir
        self.name = name
        self.size = size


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
        failed.append({"local": local, "remote": remote, "error": str(exc)})
        ctx.error(str(exc))

    with tempfile.TemporaryDirectory(prefix="xpoint-") as tmp:
        jobs: List[_SendJob] = []
        folders: List[Tuple[str, str]] = []          # (local folder, remote folder)
        converted = 0

        def _add_file(shown: str, path: pathlib.Path, remote_dir: str, name: str) -> None:
            nonlocal converted
            problem = _sync._name_problem(name)
            if problem is None and args.epub and path.suffix.lower() in _convert.SUPPORTED_SOURCE_SUFFIXES:
                converted += 1
                out_dir = pathlib.Path(tmp) / ("c%04d" % converted)
                out_dir.mkdir()
                name = pathlib.PurePosixPath(name).stem + ".epub"
                try:
                    path = _convert.convert_to_epub(path, out_dir / name)
                except XPointError as exc:
                    _fail(shown, _sync._join(remote_dir, name), exc)
                    return
                problem = _sync._name_problem(name)
            target = _sync._join(remote_dir, name)
            if problem is None:
                try:
                    normalize_remote_path(target)
                except XPointError:
                    problem = "invalid name"
            if problem is not None:
                _skip(shown, target, problem)
                return
            try:
                size = path.stat().st_size
            except OSError as exc:
                _fail(shown, target, LocalPathError("Could not read %s: %s." % (shown, exc.strerror or exc)))
                return
            jobs.append(_SendJob(shown, path, remote_dir, name, size))

        def _add_folder(top: pathlib.Path, remote_top: str) -> None:
            folders.append((str(top), remote_top))
            for current, dirnames, filenames in os.walk(str(top)):
                rel = os.path.relpath(current, str(top))
                remote_dir = remote_top if rel == "." else _sync._join(
                    remote_top, rel.replace(os.sep, "/"))
                keep = []
                for dirname in sorted(dirnames):
                    full = os.path.join(current, dirname)
                    problem = "symbolic link" if os.path.islink(full) else _sync._name_problem(dirname)
                    child = _sync._join(remote_dir, dirname)
                    if problem is None:
                        try:
                            normalize_remote_path(child)
                        except XPointError:
                            problem = "invalid name"
                    if problem is not None:
                        _skip(full, child, problem)
                        continue
                    keep.append(dirname)
                    folders.append((full, child))
                dirnames[:] = keep
                for filename in sorted(filenames):
                    full = os.path.join(current, filename)
                    if os.path.islink(full):
                        _skip(full, _sync._join(remote_dir, filename), "symbolic link")
                    elif not os.path.isfile(full):
                        _skip(full, _sync._join(remote_dir, filename), "not a regular file")
                    else:
                        _add_file(full, pathlib.Path(full), remote_dir, filename)

        for source in args.sources:
            path = pathlib.Path(source)
            if not path.exists():
                _fail(source, None, LocalPathError(
                    "There is no file or folder called %s on this computer." % source))
                continue
            name = path.name if path.name not in ("", ".", "..") else path.resolve().name
            if path.is_dir():
                problem = _sync._name_problem(name) if name else "invalid name"
                remote_top = _sync._join(to, name)
                if problem is None:
                    try:
                        normalize_remote_path(remote_top)
                    except XPointError:
                        problem = "invalid name"
                if problem is not None:
                    _skip(source, remote_top, problem)
                    continue
                _add_folder(path, remote_top)
            elif path.is_file():
                _add_file(source, path, to, name)
            else:
                _fail(source, None, LocalPathError("%s is not a regular file or folder." % source))

        if jobs or folders or not (failed or skipped):
            client = ctx.connect()
            view = _RemoteView(client, dry)
            ctx.result["created_dirs"] = view.created
            stopped: Optional[XPointError] = None
            word = "would send" if dry else "sent"

            try:
                view.ensure_dir(to)
            except DeviceUnreachableError:
                raise
            except XPointError:
                if not jobs and not folders:
                    raise

            for job in jobs:
                target = _sync._join(job.remote_dir, job.name)
                if stopped is not None:
                    failures.append(stopped)
                    failed.append({"local": job.shown, "remote": target,
                                   "error": "Not attempted: the reader stopped answering."})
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
                            job.path, folder,
                            name=existing.name if existing is not None else job.name,
                            overwrite=bool(args.overwrite), via=args.via, progress=progress)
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
                    if isinstance(exc, DeviceUnreachableError):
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
                except DeviceUnreachableError as exc:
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
    _finish_multi(failures, len(sent) + len(skipped))


# --------------------------------------------------------------------------- pull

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
    for dir_path, _subdirs, dir_files in client.walk(top.path):
        rel = dir_path[len(base):].strip("/")
        parts = _local_parts(rel)
        if parts is None:
            unsafe.append(dir_path)
            continue
        folders.append(parts)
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
        failed.append({"remote": remote, "local": str(local) if local is not None else None,
                       "error": str(exc)})
        ctx.error(str(exc))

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
    for entry, local in jobs:
        if stopped is not None:
            failures.append(stopped)
            failed.append({"remote": entry.path, "local": str(local),
                           "error": "Not attempted: the reader stopped answering."})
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
                                       progress=progress)
                if progress is not None:
                    progress.finish()
            pulled.append({"remote": entry.path, "local": str(local), "size": size})
            ctx.result["bytes"] += size
            ctx.out("%s  %s -> %s (%s)" % (word, entry.path, local, _human_size(size)))
        except XPointError as exc:
            if progress is not None:
                progress.finish()
            _fail(entry.path, local, exc)
            if isinstance(exc, DeviceUnreachableError):
                stopped = exc
        except KeyboardInterrupt:
            if progress is not None:
                progress.finish()
            raise

    ctx.info("%s%s, %d skipped, %d failed (%s)."
             % ("Dry run, nothing was downloaded: " if dry else "",
                "%d %s" % (len(pulled), "to pull" if dry else "pulled"),
                len(skipped), len(failed), _human_size(ctx.result["bytes"])))
    _finish_multi(failures, len(pulled) + len(skipped))


# --------------------------------------------------------------------------- rm / mv / mkdir

def _cmd_rm(ctx: _Context) -> None:
    args = ctx.args
    dry = bool(args.dry_run)
    paths = []
    for raw in args.paths:
        path = normalize_remote_path(raw)
        if path == "/":
            raise UsageError("Refusing to delete /: the root of the SD card can never be deleted.")
        _refuse_protected(path, "delete")
        paths.append(path)
    deleted: List[str] = []
    failed: List[Dict[str, Any]] = []
    ctx.result.update(dry_run=dry, deleted=deleted, failed=failed)
    failures: List[XPointError] = []

    def _fail(path: str, exc: XPointError) -> None:
        failures.append(exc)
        failed.append({"path": path, "error": str(exc)})
        ctx.error(str(exc))

    client = ctx.connect()
    plans: List[Tuple[List[str], List[str]]] = []      # (files, folders deepest first)
    seen: Set[str] = set()
    for path in paths:
        try:
            entry = client.stat(path)
            if entry is None:
                raise _missing(path)
            if entry.path.lower() in seen:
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
    if args.recursive and not dry and (file_count or folder_count):
        try:
            ctx.confirm("This will permanently delete %s and %s from the reader (%s)."
                        % (_plural(file_count, "file"), _plural(folder_count, "folder"),
                           ", ".join(paths)))
        except UsageError:
            ctx.result["deleted"] = []
            raise

    word = "would delete" if dry else "deleted"
    stopped = False
    for files, folders in plans:
        broken: List[str] = []
        for path in files + folders:
            is_folder = path in folders
            if stopped:
                break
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
                if isinstance(exc, DeviceUnreachableError):
                    stopped = True
    if dry:
        ctx.info("Dry run, nothing was deleted: %s and %s would be removed."
                 % (_plural(file_count, "file"), _plural(folder_count, "folder")))
    _finish_multi(failures, len(deleted))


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

    if target.lower() == source.path.lower() and target != source.path and not source.is_dir:
        pass        # only the letter case changes: let the reader decide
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
    for path in paths:
        _refuse_protected(path, "create")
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

    for path in paths:
        try:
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
            failed.append({"path": path, "error": str(exc)})
            ctx.error(str(exc))
    _finish_multi(failures, len(created) + len(existing))


# --------------------------------------------------------------------------- sync

_SYNC_WORDS = {
    "mkdir": ("create folder", "created folder"),
    "upload": ("upload", "uploaded"),
    "replace": ("replace", "replaced"),
    "delete_file": ("delete", "deleted"),
    "delete_dir": ("delete folder", "deleted folder"),
    "skip": ("skip", "skipped"),
    "conflict": ("conflict", "conflict"),
}


def _cmd_sync(ctx: _Context) -> None:
    args = ctx.args
    dry = bool(args.dry_run)
    local_root = pathlib.Path(args.local_dir)
    if not local_root.exists():
        raise LocalPathError("There is no folder called %s on this computer." % local_root)
    if not local_root.is_dir():
        raise LocalPathError("%s is a file. sync needs a folder to mirror." % local_root)
    root = normalize_remote_path(args.remote_dir)
    _refuse_protected(root, "sync into")
    ctx.result.update(dry_run=dry, plan=[], done=[], failed=[], bytes=0)

    client = ctx.connect()
    root_entry = client.stat(root)
    if root_entry is not None and not root_entry.is_dir:
        raise AlreadyExistsError("%s is a file on the reader, not a folder. Choose another "
                                 "folder to sync into." % root_entry.path)
    if root_entry is not None:
        root = root_entry.path
    local_map = _sync.scan_local(local_root, excludes=list(args.exclude or []))
    remote_map = _sync.scan_remote(client, root) if root_entry is not None else {}
    plan = _sync.plan_sync(local_map, remote_map, remote_root=root,
                           delete=bool(args.delete), force=bool(args.force))
    if root_entry is None:
        plan.insert(0, _sync.SyncAction("mkdir", root, str(local_root), 0, "new"))
    ctx.result["plan"] = [a.to_dict() for a in plan]

    def _count(*ops: str) -> int:
        return sum(1 for a in plan if a.op in ops)

    upload_bytes = sum(a.size for a in plan if a.op in ("upload", "replace"))
    deletions = [a for a in plan if a.op in ("delete_file", "delete_dir")]
    conflicts = [a for a in plan if a.op == "conflict"]
    summary = "%d to upload, %d to replace, %d to delete, %d skipped" % (
        _count("upload"), _count("replace"), len(deletions), _count("skip"))
    if _count("mkdir"):
        summary += ", %s to create" % _plural(_count("mkdir"), "folder")
    if conflicts:
        summary += ", %s" % _plural(len(conflicts), "conflict")
    ctx.out("%s: %s (%s to send)." % ("Dry run" if dry else "Plan", summary,
                                      _human_size(upload_bytes)))

    def _describe(action: _sync.SyncAction, tense: int) -> str:
        text = "%s  %s" % (_SYNC_WORDS[action.op][tense], action.remote)
        details = []
        if action.op in ("upload", "replace"):
            details.append(_human_size(action.size))
        if action.reason and action.reason != "new":
            details.append(action.reason)
        if action.op in ("skip", "conflict") and action.local:
            details.append(action.local)
        return text + (" (%s)" % ", ".join(details) if details else "")

    for action in conflicts:
        ctx.error("Conflict: %s is a %s on the reader but a %s on this computer (%s). Neither "
                  "was changed; rename or remove one of them."
                  % (action.remote,
                     "file" if action.local and os.path.isdir(action.local) else "folder",
                     "folder" if action.local and os.path.isdir(action.local) else "file",
                     action.local))

    conflict_error = PartialFailureError(
        "%s could not be synced because a file on one side is a folder on the other."
        % _plural(len(conflicts), "item"))

    if dry:
        for action in plan:
            if action.op != "conflict":
                ctx.out("would " + _describe(action, 0))
        if conflicts:
            raise conflict_error
        return

    if deletions:
        if not getattr(args, "yes", False) or ctx.verbose:
            for action in deletions:
                ctx.info("will " + _describe(action, 0))
        ctx.confirm("This sync will permanently delete %s from the reader under %s."
                    % (_plural(len(deletions), "item"), root))
    if ctx.verbose:
        for action in plan:
            if action.op == "skip":
                ctx.debug(_describe(action, 1))

    work = [a for a in plan if a.op not in ("skip", "conflict")]
    position = [0]                                  # index in ``work`` of the action in flight
    current: List[Optional[_Progress]] = [None]
    show_progress = ctx.progress("") is not None

    def _progress(done: int, total: int) -> None:
        if current[0] is None:
            label = "upload"
            if position[0] < len(work):
                label = split_remote(work[position[0]].remote)[1]
            current[0] = _Progress(label)
        current[0](done, total)

    def _on_action(action: _sync.SyncAction, error: Optional[str]) -> None:
        position[0] += 1
        if current[0] is not None:
            current[0].finish()
            current[0] = None
        if error is None:
            ctx.out(_describe(action, 1))
        else:
            ctx.error(error)

    result = _sync.SyncResult(done=[], failed=[], bytes_sent=0)
    try:
        result = _sync.apply_plan(client, plan, via=args.via, on_action=_on_action,
                                  progress=_progress if show_progress else None)
    finally:
        if current[0] is not None:
            current[0].finish()
        ctx.result.update(done=[a.to_dict() for a in result.done],
                          failed=[{"action": a.to_dict(), "error": msg} for a, msg in result.failed],
                          bytes=result.bytes_sent)

    if not work and not conflicts:
        ctx.info("Nothing to do: the reader already has everything.")
    else:
        ctx.info("%d done, %d failed (%s sent)." % (len(result.done), len(result.failed),
                                                    _human_size(result.bytes_sent)))
    if result.failed:
        codes = set(result.failed_exit_codes)
        if not result.done and not conflicts and len(codes) == 1:
            code = codes.pop()
            names = {3: "DeviceUnreachableError", 4: "DeviceError", 5: "TransferError"}
            if len(result.failed) == 1:
                raise _Failed(result.failed[0][1], code, names.get(code, "XPointError"), shown=True)
            raise _Failed("All %d sync actions failed." % len(result.failed), code,
                          names.get(code, "XPointError"))
        raise PartialFailureError("%d of %d sync actions failed."
                                  % (len(result.failed), len(work)))
    if conflicts:
        raise conflict_error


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


def _convert_setting_value(setting: Setting, raw: str) -> Union[int, str]:
    kind = setting.type
    text = raw.strip()
    if kind == "toggle":
        if text.lower() in _TRUE_WORDS:
            return 1
        if text.lower() in _FALSE_WORDS:
            return 0
        raise UsageError("%s is an on/off setting: use on or off, not %r." % (setting.key, raw))
    if kind == "enum":
        options = list(setting.options or [])
        for index, label in enumerate(options):
            if label.strip().lower() == text.lower():
                return index
        if re.fullmatch(r"\d+", text) and int(text) < len(options):
            return int(text)
        raise UsageError("%r is not a valid choice for %s. Choose one of: %s (or its position, "
                         "0 to %d)." % (raw, setting.key, ", ".join(options), max(len(options) - 1, 0)))
    if kind == "value":
        try:
            number = int(text)
        except ValueError:
            raise UsageError("%s needs a whole number, not %r." % (setting.key, raw))
        low, high = setting.min, setting.max
        if (low is not None and number < low) or (high is not None and number > high):
            raise UsageError("%s must be between %s and %s, not %d."
                             % (setting.key, low, high, number))
        return number
    if kind == "string":
        return raw
    raise UsageError("xpoint does not know how to change %s (setting type %r)."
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
            raise UsageError("%r is not a setting name. Run: xpoint settings list" % key)
    client = ctx.connect()
    settings = client.get_settings(keys or None)
    ctx.result["settings"] = [s.to_dict() for s in settings]
    if keys:
        found = {s.key for s in settings}
        missing = [k for k in keys if k not in found]
        if missing:
            raise NotFoundError("The reader has no such setting: %s. Run 'xpoint settings list' "
                                "to see the names." % ", ".join(missing))
        order = {key: index for index, key in enumerate(keys)}
        settings = sorted(settings, key=lambda s: order.get(s.key, len(order)))
        ctx.result["settings"] = [s.to_dict() for s in settings]
    _print_settings(ctx, settings, detailed=(action == "list"))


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
        raise UsageError("The reader has no such setting: %s. Run 'xpoint settings list' to see "
                         "the names. Nothing was changed." % ", ".join(unknown))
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

    def _show(key: str, new: Union[int, str]) -> str:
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
                                                 _show(key, values[key])))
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
        raise DeviceError("The reader did not accept the new value for: %s. Check the allowed "
                          "values with 'xpoint settings list'." % ", ".join(wrong))
    if applied != len(pairs):
        raise DeviceError("The reader applied %d of %s. Check the current values with "
                          "'xpoint settings get'." % (applied, _plural(len(pairs), "setting")))


# --------------------------------------------------------------------------- firmware

def _optional_device(ctx: _Context) -> Optional[DeviceStatus]:
    """The reader's status if one is configured or discoverable and reachable, else None."""
    try:
        ctx.connect(discover_timeout=2.0)
    except UsageError:
        raise
    except XPointError as exc:
        ctx.debug("no reader available: %s" % exc)
        return None
    return ctx.status


def _resolve_board(ctx: _Context, status: Optional[DeviceStatus]) -> str:
    board = getattr(ctx.args, "board", None)
    if board:
        return str(board)
    if status is not None:
        guessed = _firmware.board_for_device(status.device)
        if guessed:
            return guessed
        raise UsageError("Could not tell which firmware image fits this reader (it reports "
                         "model %r). Choose one with --board: %s."
                         % (status.device, ", ".join(_firmware.BOARDS)))
    raise UsageError("No reader is reachable to tell which firmware image is needed. Choose "
                     "one with --board: %s." % ", ".join(_firmware.BOARDS))


def _cmd_firmware_latest(ctx: _Context) -> None:
    args = ctx.args
    ctx.result.update(release=None, device=None, update_available=None)
    release = _firmware.fetch_release(getattr(args, "tag", None))
    ctx.result["release"] = release.to_dict()
    assets = list(release.assets)
    board = getattr(args, "board", None)
    if board:
        assets = [release.asset_for(board)]
    status = _optional_device(ctx)
    available: Optional[bool] = None
    if status is not None:
        ctx.result["device"] = status.to_dict()
        available = _firmware.is_newer(release.tag, status.version)
    ctx.result["update_available"] = available

    date = (release.published_at or "")[:10]
    ctx.out("Release %s%s%s" % (release.tag, " (published %s)" % date if date else "",
                                ", pre-release" if release.prerelease else ""))
    for asset in assets:
        ctx.out("  %-14s %s  %s  sha256 %s" % (asset.board, asset.name, _human_size(asset.size),
                                                asset.sha256 or "not published"))
    if status is None:
        ctx.out("No reader is reachable, so the installed version was not compared.")
    elif available is True:
        ctx.out("The reader runs %s: an update to %s is available. To put it on the SD card, "
                "run: xpoint firmware push" % (status.version, release.tag))
    elif available is False:
        ctx.out("The reader runs %s: it is up to date." % status.version)
    else:
        ctx.out("The reader runs %s; could not compare that with %s."
                % (status.version, release.tag))


def _download_progress(ctx: _Context, label: str) -> Optional[_Progress]:
    return ctx.progress(label)


def _cmd_firmware_download(ctx: _Context) -> None:
    args = ctx.args
    out_dir = pathlib.Path(getattr(args, "out", None) or ".")
    if out_dir.exists() and not out_dir.is_dir():
        raise LocalPathError("%s is a file, not a folder. Choose a folder with --out." % out_dir)
    status = None if getattr(args, "board", None) else _optional_device(ctx)
    board = _resolve_board(ctx, status)
    release = _firmware.fetch_release(getattr(args, "tag", None))
    asset = release.asset_for(board)
    ctx.result["asset"] = asset.to_dict()
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise LocalPathError("Could not create the folder %s: %s." % (out_dir, exc.strerror or exc))
    progress = _download_progress(ctx, asset.name)
    try:
        path = _firmware.download_asset(asset, out_dir, progress=progress)
    finally:
        if progress is not None:
            progress.finish()
    image = _firmware.verify_image(path, board=board, sha256=asset.sha256)
    ctx.result["image"] = image.to_dict()
    ctx.out("Downloaded %s (%s) to %s" % (asset.name, _human_size(image.size), path))
    ctx.out("Checked: SHA-256 %s, image is for board %s." % (image.sha256, board))


_FIRMWARE_NAME = re.compile(r"^crosspoint-(\d+\.\d+\.\d+.*?)-[A-Za-z0-9_]+(?:-[A-Za-z0-9_]+)?\.bin$")


def _cmd_firmware_push(ctx: _Context) -> None:
    args = ctx.args
    dry = bool(args.dry_run)
    remote = _firmware.SD_FIRMWARE_PATH
    ctx.result.update(dry_run=dry, image=None, remote=remote, next_steps=list(_FIRMWARE_STEPS))
    local_file: Optional[pathlib.Path] = None
    if args.file:
        local_file = pathlib.Path(args.file)
        if not local_file.exists():
            raise LocalPathError("There is no file called %s." % local_file)
        if not local_file.is_file():
            raise LocalPathError("%s is not a file." % local_file)

    client = ctx.connect()
    status = ctx.status
    assert status is not None
    board = _resolve_board(ctx, status)
    if board in _firmware.NO_SD_UPDATE_BOARDS and not args.force:
        raise UsageError("The %s cannot install firmware from the SD card, so there is nothing "
                         "useful xpoint can do for it. (--force copies the file anyway.)" % board)

    def _check_newer(version: Optional[str]) -> None:
        newer = _firmware.is_newer(version, status.version) if version else None
        if newer is False and not args.force:
            raise UsageError("The reader already runs %s, and this image is %s, which is not "
                             "newer. Use --force to copy it anyway. Nothing was changed."
                             % (status.version, version))
        if newer is None:
            ctx.warn("could not tell whether this image is newer than the installed firmware "
                     "(%s); going ahead." % status.version)

    if not dry:
        ctx.check_can_confirm("This would copy a firmware image to %s on the reader's SD card, "
                              "replacing any file of that name." % remote)

    with tempfile.TemporaryDirectory(prefix="xpoint-fw-") as tmp:
        sha256: Optional[str] = None
        if local_file is None:
            release = _firmware.fetch_release(getattr(args, "tag", None))
            _check_newer(release.tag)
            asset = release.asset_for(board)
            sha256 = asset.sha256
            progress = _download_progress(ctx, asset.name)
            ctx.info("Downloading %s (%s)..." % (asset.name, _human_size(asset.size)))
            try:
                image_path = pathlib.Path(_firmware.download_asset(asset, tmp, progress=progress))
            finally:
                if progress is not None:
                    progress.finish()
            version: Optional[str] = release.tag
        else:
            image_path = local_file
            match = _FIRMWARE_NAME.match(local_file.name)
            version = match.group(1) if match else None
            _check_newer(version)

        image = _firmware.verify_image(image_path, board=board, sha256=sha256)
        ctx.result["image"] = image.to_dict()
        description = "%s (%s%s, for board %s)" % (
            image_path.name, _human_size(image.size),
            ", version %s" % version if version else "", board)

        if dry:
            ctx.out("Dry run: would copy %s to %s on the reader, replacing any file of that "
                    "name. Nothing was changed." % (description, remote))
        else:
            ctx.confirm("This will copy %s to %s on the reader's SD card, replacing any file of "
                        "that name. The reader now runs %s." % (description, remote, status.version))
            parent, name = split_remote(remote)
            progress = ctx.progress(name)
            try:
                entry = client.upload_file(image_path, parent, name=name, overwrite=True,
                                           via="http", verify=True, progress=progress)
            finally:
                if progress is not None:
                    progress.finish()
            if entry.size != image.size:
                raise TransferError("The copy on the reader is %d bytes but the image is %d "
                                    "bytes. Do not install it; run the command again."
                                    % (entry.size, image.size))
            ctx.out("Copied %s to %s on the reader." % (description, remote))

    ctx.out("xpoint cannot start the installation. To finish, on the reader:"
            if not dry else "After a real run you would finish on the reader:")
    for number, step in enumerate(_FIRMWARE_STEPS, 1):
        ctx.out("  %d. %s" % (number, step))


# --------------------------------------------------------------------------- backup / convert

def _cmd_backup(ctx: _Context) -> None:
    args = ctx.args
    dry = bool(args.dry_run)
    remote_root = normalize_remote_path(args.path)
    base = pathlib.Path(args.to)
    if base.exists() and not base.is_dir():
        raise LocalPathError("%s is a file, not a folder. Choose a folder with --to." % base)
    now = datetime.datetime.now()
    directory = base / ("crosspoint-backup-%s" % now.strftime("%Y%m%d-%H%M%S"))
    if directory.exists():
        raise LocalPathError("%s already exists. Wait a second and try again, or choose another "
                             "folder with --to." % directory)
    skipped: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    ctx.result.update(dry_run=dry, directory=str(directory), files=0, bytes=0,
                      skipped=skipped, failed=failed)
    failures: List[XPointError] = []

    client = ctx.connect()
    status, target = ctx.status, ctx.target
    assert status is not None and target is not None
    top = client.stat(remote_root)
    if top is None:
        raise _missing(remote_root)
    if not top.is_dir:
        raise UsageError("%s is a file. backup --path needs a folder; to copy one file use: "
                         "xpoint pull %s" % (top.path, top.path))

    files: List[Tuple[RemoteEntry, List[str]]] = []
    folders: List[List[str]] = []
    for dir_path, _subdirs, dir_files in client.walk(top.path):
        parts = _local_parts(dir_path)
        if parts is None:
            skipped.append({"path": dir_path, "reason": "name is not safe to create on this computer"})
            continue
        folders.append(parts)
        for entry in dir_files:
            if not _safe_local_name(entry.name):
                skipped.append({"path": entry.path,
                                "reason": "name is not safe to create on this computer"})
                continue
            files.append((entry, parts + [entry.name]))

    total = sum(entry.size for entry, _ in files)
    note = ("Hidden files, saved Wi-Fi and OPDS passwords, and reading caches are not included: "
            "the reader does not hand them out.")
    if dry:
        ctx.result.update(files=len(files), bytes=total)
        ctx.out("Dry run: would back up %s (%s) from %s into %s%s."
                % (_plural(len(files), "file"), _human_size(total), top.path, directory,
                   "" if args.no_settings else ", plus the reader's settings"))
        ctx.out(note)
        return

    sd_root = directory / "sdcard"
    try:
        directory.mkdir(parents=True)
        sd_root.mkdir()
        for parts in folders:
            sd_root.joinpath(*parts).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise LocalPathError("Could not create the backup folder %s: %s."
                             % (directory, exc.strerror or exc))

    saved: List[Dict[str, Any]] = []
    stopped = False
    for index, (entry, parts) in enumerate(files, 1):
        if stopped:
            failed.append({"path": entry.path,
                           "error": "Not attempted: the reader stopped answering."})
            continue
        progress = ctx.progress("%d/%d %s" % (index, len(files), entry.name))
        try:
            size = client.download(entry.path, sd_root.joinpath(*parts), progress=progress)
            saved.append({"path": entry.path, "size": size})
            ctx.result["bytes"] += size
        except ProtectedPathError as exc:
            skipped.append({"path": entry.path, "reason": "the reader refused: %s" % exc})
        except XPointError as exc:
            failures.append(exc)
            failed.append({"path": entry.path, "error": str(exc)})
            if progress is not None:
                progress.finish()
            ctx.error(str(exc))
            if isinstance(exc, DeviceUnreachableError):
                stopped = True
        finally:
            if progress is not None:
                progress.finish()
    ctx.result["files"] = len(saved)

    def _write(name: str, data: bytes) -> None:
        try:
            (directory / name).write_bytes(data)
        except OSError as exc:
            raise LocalPathError("Could not write %s: %s." % (directory / name, exc.strerror or exc))

    _write("status.json", (json.dumps(status.raw, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    if not args.no_settings and not stopped:
        try:
            code, _headers, body = client.request("GET", "/api/settings", timeout=LIST_TIMEOUT)
            if code != 200:
                raise DeviceError("The reader would not hand out its settings (HTTP %d)." % code)
            _write("settings.json", body)
        except LocalPathError:
            raise
        except XPointError as exc:
            failures.append(exc)
            failed.append({"path": "settings.json", "error": str(exc)})
            ctx.error(str(exc))
    manifest = {
        "created": now.astimezone().isoformat(timespec="seconds"),
        "host": target.host,
        "firmware": status.version,
        "files": saved,
        "skipped": skipped,
    }
    _write("manifest.json", (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))

    ctx.out("Backed up %s (%s) to %s" % (_plural(len(saved), "file"),
                                         _human_size(ctx.result["bytes"]), directory))
    if skipped:
        ctx.out("%s skipped because the reader would not hand them out (see manifest.json)."
                % _plural(len(skipped), "item"))
    ctx.out(note)
    _finish_multi(failures, len(saved))


def _cmd_convert(ctx: _Context) -> None:
    args = ctx.args
    source = pathlib.Path(args.file)
    ctx.result.update(source=str(source), output=None, chapters=0)
    output, chapters = _convert._convert_with_info(
        source, args.output, title=args.title, author=args.author, language=args.language)
    ctx.result.update(output=str(output), chapters=chapters)
    ctx.out("Wrote %s (%s, %s)." % (output, _plural(chapters, "chapter"),
                                    _human_size(output.stat().st_size)))


# --------------------------------------------------------------------------- parser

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


def _common_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    group = common.add_argument_group("global options")
    group.add_argument("--host", metavar="HOST", default=argparse.SUPPRESS,
                       help="address of the reader, e.g. 192.168.1.50 or crosspoint.local "
                            "(otherwise XPOINT_HOST, the config file, then a network search)")
    group.add_argument("--port", metavar="N", type=_port, default=argparse.SUPPRESS,
                       help="HTTP port of the reader (default 80)")
    group.add_argument("--ws-port", metavar="N", dest="ws_port", type=_port,
                       default=argparse.SUPPRESS, help="WebSocket port of the reader (default 81)")
    group.add_argument("--timeout", metavar="SECONDS", type=_positive_float,
                       default=argparse.SUPPRESS,
                       help="how long to wait for the reader to answer (default 10)")
    group.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                       help="print one JSON object instead of text")
    group.add_argument("-q", "--quiet", action="store_true", default=argparse.SUPPRESS,
                       help="no progress or informational lines")
    group.add_argument("-v", "--verbose", action="store_true", default=argparse.SUPPRESS,
                       help="extra detail on stderr")
    return common


def build_parser() -> argparse.ArgumentParser:
    common = _common_parser()
    parser = argparse.ArgumentParser(
        prog="xpoint", parents=[common],
        description="Unofficial command-line client for e-readers running CrossPoint Reader "
                    "firmware. The reader must be awake and on its File Transfer screen.",
        epilog="Run 'xpoint COMMAND --help' for the options of one command. Exit codes: "
               "0 ok, 2 bad usage or refused, 3 reader not found or not reachable, 4 the reader "
               "said no, 5 transfer failed, 6 some items failed, 7 firmware problem, "
               "8 conversion failed.")
    parser.add_argument("--version", action="version", version="xpoint %s" % __version__)
    subs = parser.add_subparsers(dest="command", metavar="COMMAND")

    def _add(container: Any, name: str, func: Callable[[_Context], None], command_name: str,
             help_text: str, description: Optional[str] = None) -> argparse.ArgumentParser:
        sub = container.add_parser(name, parents=[common], help=help_text,
                                   description=description or help_text)
        sub.set_defaults(func=func, command_name=command_name)
        return sub

    def _dry(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--dry-run", action="store_true", dest="dry_run",
                         help="only show what would happen; change nothing")

    def _yes(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("-y", "--yes", action="store_true",
                         help="do not ask for confirmation")

    _add(subs, "find", _cmd_find, "find", "search the network for readers",
         "Search the local network for readers and list them. Ignores --host. Here --timeout "
         "is how long to search (default 3 seconds).")

    _add(subs, "info", _cmd_info, "info", "show the reader's firmware, model and network status")

    sub = _add(subs, "ls", _cmd_ls, "ls", "list a folder on the reader")
    sub.add_argument("-l", dest="long", action="store_true", help="also show size and type")
    sub.add_argument("-R", dest="recursive", action="store_true", help="list subfolders too")
    sub.add_argument("path", nargs="?", default="/", metavar="PATH",
                     help="folder or file on the SD card (default /)")

    sub = _add(subs, "send", _cmd_send, "send", "upload files and folders to the reader",
               "Upload files and folders. Folders are copied with everything in them. An "
               "existing file on the reader is never replaced unless you pass --overwrite.")
    sub.add_argument("--to", metavar="DIR", default="/",
                     help="folder on the reader to upload into; created if missing (default /)")
    group = sub.add_mutually_exclusive_group()
    group.add_argument("--overwrite", action="store_true",
                       help="replace files that are already on the reader")
    group.add_argument("--skip-existing", action="store_true", dest="skip_existing",
                       help="leave files that are already on the reader alone")
    sub.add_argument("--via", choices=("http", "ws"), default="http",
                     help="upload method (default http)")
    sub.add_argument("--epub", action="store_true",
                     help="convert .txt, .md and .html files to EPUB first and send that")
    _dry(sub)
    sub.add_argument("sources", nargs="+", metavar="SRC", help="file or folder on this computer")

    sub = _add(subs, "pull", _cmd_pull, "pull", "download files and folders from the reader")
    sub.add_argument("--to", metavar="DIR", default=".",
                     help="folder on this computer to download into (default: current folder)")
    group = sub.add_mutually_exclusive_group()
    group.add_argument("--overwrite", action="store_true",
                       help="replace files that already exist on this computer")
    group.add_argument("--skip-existing", action="store_true", dest="skip_existing",
                       help="leave files that already exist on this computer alone")
    _dry(sub)
    sub.add_argument("remotes", nargs="+", metavar="REMOTE", help="file or folder on the reader")

    sub = _add(subs, "rm", _cmd_rm, "rm", "delete files and folders on the reader",
               "Delete files and empty folders on the reader. A folder with something in it "
               "needs -r, which asks for confirmation first. There is no undo.")
    sub.add_argument("-r", "--recursive", action="store_true",
                     help="delete folders and everything in them")
    _yes(sub)
    _dry(sub)
    sub.add_argument("paths", nargs="+", metavar="PATH", help="file or folder on the reader")

    sub = _add(subs, "mv", _cmd_mv, "mv", "move or rename a file or folder on the reader",
               "Move or rename. If DST is an existing folder the item is moved into it; "
               "otherwise DST is the new full path. Never overwrites.")
    _dry(sub)
    sub.add_argument("src", metavar="SRC", help="file or folder on the reader")
    sub.add_argument("dst", metavar="DST", help="existing folder, or the new full path")

    sub = _add(subs, "mkdir", _cmd_mkdir, "mkdir", "create folders on the reader")
    sub.add_argument("-p", "--parents", action="store_true",
                     help="create missing parent folders; no error if the folder exists")
    _dry(sub)
    sub.add_argument("paths", nargs="+", metavar="PATH", help="folder to create")

    sub = _add(subs, "sync", _cmd_sync, "sync", "mirror a local folder onto the reader",
               "One-way mirror of the contents of LOCAL_DIR into REMOTE_DIR. The reader reports "
               "no dates, so a file counts as changed when its size differs. Nothing is removed "
               "from the reader unless you pass --delete.")
    sub.add_argument("--delete", action="store_true",
                     help="also delete items on the reader that are not in LOCAL_DIR "
                          "(shown first, asks for confirmation)")
    sub.add_argument("--force", action="store_true",
                     help="upload every file again, even when the size matches")
    sub.add_argument("--exclude", action="append", metavar="PATTERN", default=[],
                     help="skip local items matching this pattern, e.g. '*.tmp' (repeatable)")
    sub.add_argument("--via", choices=("http", "ws"), default="http",
                     help="upload method (default http)")
    _dry(sub)
    _yes(sub)
    sub.add_argument("local_dir", metavar="LOCAL_DIR", help="folder on this computer")
    sub.add_argument("remote_dir", metavar="REMOTE_DIR", help="folder on the reader")

    settings = _add(subs, "settings", _cmd_settings, "settings", "show or change reader settings")
    settings_subs = settings.add_subparsers(dest="settings_action", metavar="ACTION")
    _add(settings_subs, "list", _cmd_settings, "settings",
         "show every setting with its allowed values")
    sub = _add(settings_subs, "get", _cmd_settings, "settings", "show the value of settings")
    sub.add_argument("keys", nargs="*", metavar="KEY", help="setting name (default: all)")
    sub = _add(settings_subs, "set", _cmd_settings, "settings", "change settings",
               "Change settings. On/off settings take on or off; choices take the label shown "
               "by 'settings list' or its position; numbers must be within the listed range.")
    _dry(sub)
    sub.add_argument("assignments", nargs="+", metavar="KEY=VALUE", help="setting and new value")

    firmware = _add(subs, "firmware", _cmd_firmware_latest, "firmware",
                    "look up, download or copy official firmware",
                    "Official CrossPoint firmware. xpoint can only place an image on the SD "
                    "card; the installation itself is started and confirmed on the reader.")
    firmware_subs = firmware.add_subparsers(dest="firmware_action", metavar="ACTION")

    def _board(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--board", choices=tuple(_firmware.BOARDS), metavar="BOARD",
                         help="which image: %s (default: the connected reader's)"
                              % ", ".join(_firmware.BOARDS))
        sub.add_argument("--tag", metavar="TAG", help="release to use (default: the latest)")

    sub = _add(firmware_subs, "latest", _cmd_firmware_latest, "firmware latest",
               "show the newest official release")
    _board(sub)
    sub = _add(firmware_subs, "download", _cmd_firmware_download, "firmware download",
               "download and check a firmware image")
    _board(sub)
    sub.add_argument("--out", metavar="DIR", default=".",
                     help="folder to save into (default: current folder)")
    sub = _add(firmware_subs, "push", _cmd_firmware_push, "firmware push",
               "copy a checked firmware image to the reader's SD card",
               "Copy a verified image to the SD card as /firmware.bin and print the steps to "
               "finish on the reader. Without FILE the official release image is downloaded "
               "first. This does not install anything by itself.")
    sub.add_argument("file", nargs="?", metavar="FILE", help="a firmware .bin on this computer")
    _board(sub)
    sub.add_argument("--force", action="store_true",
                     help="copy even if the image is not newer than the installed firmware")
    _dry(sub)
    _yes(sub)

    sub = _add(subs, "backup", _cmd_backup, "backup", "copy the reader's files to this computer",
               "Copy everything the reader will hand out into a new dated folder. Reads only; "
               "nothing on the reader is changed.")
    sub.add_argument("--to", metavar="DIR", default=".",
                     help="where to create the backup folder (default: current folder)")
    sub.add_argument("--path", metavar="REMOTE_DIR", default="/",
                     help="folder on the reader to back up (default /)")
    sub.add_argument("--no-settings", action="store_true", dest="no_settings",
                     help="do not save the reader's settings")
    _dry(sub)

    sub = _add(subs, "convert", _cmd_convert, "convert",
               "turn a text, Markdown or HTML file into an EPUB",
               "Turn a .txt, .md, .markdown, .html or .htm file into a simple EPUB. Works "
               "without a reader.")
    sub.add_argument("-o", "--output", metavar="OUT.epub",
                     help="file to write (default: FILE with the ending .epub)")
    sub.add_argument("--title", metavar="T", help="book title (default: first heading or file name)")
    sub.add_argument("--author", metavar="A", help="author name")
    sub.add_argument("--language", metavar="LANG", default="en", help="language code (default en)")
    sub.add_argument("file", metavar="FILE", help="file to convert")

    parser._xpoint_sections = {"settings": settings, "firmware": firmware}  # type: ignore[attr-defined]
    return parser


# --------------------------------------------------------------------------- main

def _emit_json(ctx: _Context, ok: bool, error: Optional[Dict[str, Any]] = None) -> None:
    if not ctx.json:
        return
    payload: Dict[str, Any] = {"ok": ok, "command": ctx.command}
    if error is not None:
        payload["error"] = error
    for key, value in ctx.result.items():
        if key not in payload:
            payload[key] = value
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
    sys.stdout.flush()


def _silence_stdout() -> None:
    """After a broken pipe: stop Python complaining again when it exits."""
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
    except (OSError, ValueError, AttributeError):
        pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    ctx = _Context(args)

    command = getattr(args, "command", None)
    section = parser._xpoint_sections.get(command or "")  # type: ignore[attr-defined]
    missing_action = (command == "settings" and not getattr(args, "settings_action", None)) or \
                     (command == "firmware" and not getattr(args, "firmware_action", None))
    if not command or missing_action:
        (section if (command and section is not None) else parser).print_help(sys.stderr)
        return 2

    try:
        try:
            return _run(ctx, args)
        finally:
            logger = logging.getLogger("xpoint")
            for handler in [h for h in logger.handlers if isinstance(h, _StderrHandler)]:
                logger.removeHandler(handler)
    except BrokenPipeError:
        _silence_stdout()
        return 0


def _run(ctx: _Context, args: argparse.Namespace) -> int:
    try:
        args.func(ctx)
        _emit_json(ctx, True)
        sys.stdout.flush()
        return 0
    except XPointError as exc:
        if not getattr(exc, "shown", False):
            ctx.error(str(exc))
        if ctx.verbose and not isinstance(exc, _Failed):
            traceback.print_exc(file=sys.stderr)
        _emit_json(ctx, False, {"type": getattr(exc, "type_name", type(exc).__name__),
                                "message": str(exc), "exit_code": exc.exit_code})
        sys.stdout.flush()
        return exc.exit_code
    except KeyboardInterrupt:
        ctx.error("\nInterrupted.")
        _emit_json(ctx, False, {"type": "KeyboardInterrupt", "message": "Interrupted.",
                                "exit_code": 130})
        return 130
    except BrokenPipeError:
        raise
    except Exception as exc:  # noqa: BLE001 - the contract asks for a catch-all
        ctx.error("Unexpected error: %s" % (exc or type(exc).__name__))
        if ctx.verbose:
            traceback.print_exc(file=sys.stderr)
        else:
            ctx.error("Run the command again with -v for details.")
        _emit_json(ctx, False, {"type": type(exc).__name__, "message": str(exc),
                                "exit_code": 1})
        return 1
