"""One-way mirror, computer -> reader.

The reader only reports names and sizes (no dates, no checksums), so a file
counts as changed when its size differs. Names are compared without regard to
case because the SD card is FAT.
"""
from __future__ import annotations

import fnmatch
import os
import pathlib
import stat as stat_module
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .client import (DeviceClient, ProgressCallback, RemoteEntry, is_protected_name,
                     normalize_remote_path, split_remote, validate_name)
from .errors import DeviceUnreachableError, InvalidPathError, NotFoundError, XPointError

LocalItem = Tuple[pathlib.Path, bool, int]

_OP_ORDER = ("mkdir", "upload", "replace", "delete_file", "delete_dir", "skip", "conflict")


@dataclass(frozen=True)
class SyncAction:
    op: str            # "mkdir" | "upload" | "replace" | "delete_file" | "delete_dir" | "skip" | "conflict"
    remote: str        # absolute remote path
    local: Optional[str]
    size: int
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return {"op": self.op, "remote": self.remote, "local": self.local,
                "size": self.size, "reason": self.reason}


@dataclass
class SyncResult:
    done: List[SyncAction]
    failed: List[Tuple[SyncAction, str]]
    bytes_sent: int
    # Exit code of the error behind each entry of ``failed`` (same order).
    # Not part of to_dict(); the command line uses it to pick its exit code.
    failed_exit_codes: List[int] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "done": [a.to_dict() for a in self.done],
            "failed": [{"action": a.to_dict(), "error": msg} for a, msg in self.failed],
            "bytes_sent": self.bytes_sent,
        }


# --------------------------------------------------------------------------- scanning

def _excluded(rel: str, name: str, excludes: Sequence[str]) -> bool:
    for pattern in excludes:
        pattern = pattern.rstrip("/")
        if not pattern:
            continue
        if fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(name, pattern):
            return True
    return False


def scan_local(root: pathlib.Path, *, excludes: Sequence[str] = ()) -> Dict[str, LocalItem]:
    """relative POSIX path -> (path, is_dir, size).

    Symbolic links are skipped, never followed. ``excludes`` are fnmatch
    patterns tested against the relative path and the basename; an excluded
    folder excludes everything below it.
    """
    root = pathlib.Path(root)
    result: Dict[str, LocalItem] = {}

    def _walk(directory: pathlib.Path, prefix: str) -> None:
        try:
            with os.scandir(directory) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            rel = prefix + entry.name
            try:
                if entry.is_symlink():
                    continue
                if _excluded(rel, entry.name, excludes):
                    continue
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            path = pathlib.Path(entry.path)
            if stat_module.S_ISDIR(st.st_mode):
                result[rel] = (path, True, 0)
                _walk(path, rel + "/")
            elif stat_module.S_ISREG(st.st_mode):
                result[rel] = (path, False, int(st.st_size))
            # sockets, devices, FIFOs: ignored

    _walk(root, "")
    return result


def scan_remote(client: DeviceClient, root: str) -> Dict[str, RemoteEntry]:
    """relative POSIX path -> RemoteEntry for everything below root. {} if root is missing."""
    root = normalize_remote_path(root)
    result: Dict[str, RemoteEntry] = {}
    base = "" if root == "/" else root
    try:
        for dir_path, subdirs, files in client.walk(root):
            rel_dir = dir_path[len(base):].strip("/")
            for entry in list(subdirs) + list(files):
                rel = (rel_dir + "/" + entry.name) if rel_dir else entry.name
                result[rel] = entry
    except NotFoundError:
        return {}
    return result


# --------------------------------------------------------------------------- planning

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
    return ("/" + name) if parent == "/" else (parent + "/" + name)


def plan_sync(local: Mapping[str, LocalItem], remote: Mapping[str, RemoteEntry], *,
              remote_root: str, delete: bool = False, force: bool = False) -> List[SyncAction]:
    """Compare a local scan with a remote scan and list what to do.

    Unchanged files and folders that already exist produce no action.
    """
    root = normalize_remote_path(remote_root)
    remote_by_key: Dict[str, Tuple[str, RemoteEntry]] = {}
    for rel, entry in remote.items():
        remote_by_key[rel.lower()] = (rel, entry)

    mkdirs: List[SyncAction] = []
    uploads: List[SyncAction] = []
    replaces: List[SyncAction] = []
    info: List[SyncAction] = []

    # lower-case relative folder path -> the path that folder has (or will have) on the reader
    dir_remote: Dict[str, str] = {"": root}
    blocked: Dict[str, str] = {}          # lower-case rel prefix -> reason
    conflict_keys: Set[str] = set()
    local_keys: Set[str] = set()

    def _blocked_reason(key: str) -> Optional[str]:
        parts = key.split("/")
        for i in range(1, len(parts)):
            reason = blocked.get("/".join(parts[:i]))
            if reason is not None:
                return reason
        return None

    # A hand-built scan may list "a/b.txt" without listing "a": add the implied folders.
    items: Dict[str, LocalItem] = dict(local)
    for rel in list(local):
        path = pathlib.Path(local[rel][0])
        parent_rel = rel.rpartition("/")[0]
        while parent_rel and parent_rel not in items:
            path = path.parent
            items[parent_rel] = (path, True, 0)
            parent_rel = parent_rel.rpartition("/")[0]

    for rel in sorted(items, key=lambda r: (r.count("/"), r.lower(), r)):
        path, is_dir, size = items[rel]
        key = rel.lower()
        local_keys.add(key)
        parent_key, _, name = key.rpartition("/")
        name = rel.rpartition("/")[2]
        local_str = str(path)

        inherited = _blocked_reason(key)
        if inherited is not None:
            guess = _join(root, rel)
            info.append(SyncAction("skip", guess, local_str, size, inherited))
            continue

        parent_remote = dir_remote.get(parent_key, _join(root, rel.rpartition("/")[0]) if parent_key else root)
        problem = _name_problem(name)
        target = _join(parent_remote, name)
        if problem is None:
            try:
                normalize_remote_path(target)
            except InvalidPathError:
                problem = "invalid name"
        if problem is not None:
            blocked[key] = problem
            info.append(SyncAction("skip", target, local_str, size, problem))
            continue

        found = remote_by_key.get(key)
        if is_dir:
            if found is None:
                dir_remote[key] = target
                mkdirs.append(SyncAction("mkdir", target, local_str, 0, "new"))
            elif found[1].is_dir:
                dir_remote[key] = found[1].path
            else:
                blocked[key] = "inside a file/folder mismatch"
                conflict_keys.add(key)
                info.append(SyncAction("conflict", found[1].path, local_str, 0, "file/folder mismatch"))
        else:
            if found is None:
                uploads.append(SyncAction("upload", target, local_str, size, "new"))
            elif found[1].is_dir:
                conflict_keys.add(key)
                info.append(SyncAction("conflict", found[1].path, local_str, size, "file/folder mismatch"))
            elif found[1].size != size:
                replaces.append(SyncAction("replace", found[1].path, local_str, size, "size differs"))
            elif force:
                replaces.append(SyncAction("replace", found[1].path, local_str, size, "forced"))

    delete_files: List[SyncAction] = []
    delete_dirs: List[SyncAction] = []
    if delete:
        def _under_conflict(key: str) -> bool:
            parts = key.split("/")
            return any("/".join(parts[:i]) in conflict_keys for i in range(1, len(parts) + 1))

        keep_dirs: Set[str] = set()       # folders that must stay because something inside stays
        candidates: List[Tuple[str, RemoteEntry]] = []
        for key, (rel, entry) in remote_by_key.items():
            if key in local_keys or _under_conflict(key):
                continue
            if any(part.startswith(".") or is_protected_name(part) for part in rel.split("/")):
                # Only visible when the reader shows hidden files; never deleted by sync.
                info.append(SyncAction("skip", entry.path, None, entry.size, "hidden on the reader"))
                parts = key.split("/")
                for i in range(1, len(parts)):
                    keep_dirs.add("/".join(parts[:i]))
                continue
            candidates.append((key, entry))
        for key, entry in candidates:
            if entry.is_dir:
                if key in keep_dirs:
                    continue
                delete_dirs.append(SyncAction("delete_dir", entry.path, None, 0, "not on computer"))
            else:
                delete_files.append(SyncAction("delete_file", entry.path, None, entry.size, "not on computer"))

    mkdirs.sort(key=lambda a: (a.remote.count("/"), a.remote.lower()))
    uploads.sort(key=lambda a: a.remote.lower())
    replaces.sort(key=lambda a: a.remote.lower())
    delete_files.sort(key=lambda a: a.remote.lower())
    delete_dirs.sort(key=lambda a: (-a.remote.count("/"), a.remote.lower()))
    info.sort(key=lambda a: (_OP_ORDER.index(a.op), a.remote.lower()))
    return mkdirs + uploads + replaces + delete_files + delete_dirs + info


# --------------------------------------------------------------------------- applying

def apply_plan(client: DeviceClient, plan: Sequence[SyncAction], *, via: str = "http",
               on_action: Optional[Callable[[SyncAction, Optional[str]], None]] = None,
               progress: Optional[ProgressCallback] = None) -> SyncResult:
    """Carry out a plan in order. A failed action is recorded and the run continues.

    ``on_action(action, error)`` is called after each attempted action with
    ``error`` set to None on success or to the error message on failure.
    ``skip`` and ``conflict`` entries are informational and are not attempted.
    A folder is never deleted when something inside it failed to delete.
    If the reader stops answering, the remaining actions are recorded as
    failed without being attempted.
    """
    result = SyncResult(done=[], failed=[], bytes_sent=0)
    failed_deletes: List[str] = []
    failed_mkdirs: List[str] = []
    unreachable: Optional[DeviceUnreachableError] = None

    def _inside(path: str, parents: Sequence[str]) -> bool:
        low = path.lower()
        return any(low == p or low.startswith(p.rstrip("/") + "/") for p in parents)

    def _fail(action: SyncAction, message: str, exit_code: int) -> None:
        result.failed.append((action, message))
        result.failed_exit_codes.append(exit_code)
        if action.op in ("delete_file", "delete_dir"):
            failed_deletes.append(action.remote.lower())
        elif action.op == "mkdir":
            failed_mkdirs.append(action.remote.lower())
        if on_action is not None:
            on_action(action, message)

    for action in plan:
        if action.op in ("skip", "conflict"):
            continue
        if unreachable is not None:
            _fail(action, "Not attempted: the reader stopped answering.", unreachable.exit_code)
            continue
        try:
            if action.op == "mkdir":
                client.mkdir(action.remote, parents=True, exist_ok=True)
            elif action.op in ("upload", "replace"):
                if action.local is None:
                    raise XPointError("Internal error: no local file for %s." % action.remote)
                parent, name = split_remote(action.remote)
                if _inside(parent, failed_mkdirs):
                    _fail(action, "Not sent: its folder could not be created.", 4)
                    continue
                client.upload_file(action.local, parent, name=name,
                                   overwrite=(action.op == "replace"), via=via,
                                   progress=progress)
                result.bytes_sent += action.size
            elif action.op == "delete_file":
                client.delete(action.remote)
            elif action.op == "delete_dir":
                prefix = action.remote.lower().rstrip("/") + "/"
                if any(p.startswith(prefix) for p in failed_deletes):
                    _fail(action, "Not deleted: something inside it could not be deleted.", 4)
                    continue
                client.delete(action.remote)
            else:
                raise XPointError("Internal error: unknown sync action %r." % action.op)
        except DeviceUnreachableError as exc:
            unreachable = exc
            _fail(action, str(exc), exc.exit_code)
            continue
        except XPointError as exc:
            _fail(action, str(exc), exc.exit_code)
            continue
        result.done.append(action)
        if on_action is not None:
            on_action(action, None)
    return result
