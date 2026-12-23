"""Sync planning and execution (architecture 9): size-only, one-way."""
from __future__ import annotations

import os
import pathlib
import unittest

try:
    from tests import support
except ImportError:
    import support

from xpoint import sync
from xpoint.client import RemoteEntry
from xpoint.sync import SyncAction

CHANGING = ("mkdir", "upload", "replace", "delete_file", "delete_dir")
ORDER = {"mkdir": 0, "upload": 1, "replace": 2, "delete_file": 3, "delete_dir": 4, "skip": 5, "conflict": 5}


def lfile(size):
    return (pathlib.Path("/local/x"), False, size)


def ldir():
    return (pathlib.Path("/local/d"), True, 0)


def rfile(path, size):
    return RemoteEntry(name=path.rsplit("/", 1)[-1], path=path, size=size, is_dir=False,
                       is_epub=path.lower().endswith(".epub"))


def rdir(path):
    return RemoteEntry(name=path.rsplit("/", 1)[-1], path=path, size=0, is_dir=True, is_epub=False)


def ops(plan, *wanted):
    wanted = wanted or CHANGING
    return [(a.op, a.remote) for a in plan if a.op in wanted]


class PlanSync(unittest.TestCase):
    def plan(self, local, remote, **kwargs):
        kwargs.setdefault("remote_root", "/Books")
        plan = sync.plan_sync(local, remote, **kwargs)
        self.assertTrue(all(isinstance(a, SyncAction) for a in plan))
        ranks = [ORDER[a.op] for a in plan]
        self.assertEqual(ranks, sorted(ranks), "plan is not in the documented order: %r" % ops(plan, *ORDER))
        return plan

    def test_new_files_and_folders(self):
        local = {"a.epub": lfile(10), "sub": ldir(), "sub/b.txt": lfile(5)}
        plan = self.plan(local, {})
        self.assertEqual(sorted(ops(plan)), sorted([("mkdir", "/Books/sub"), ("upload", "/Books/a.epub"),
                                                    ("upload", "/Books/sub/b.txt")]))
        upload = [a for a in plan if a.remote == "/Books/a.epub"][0]
        self.assertEqual(upload.size, 10)
        self.assertEqual(upload.reason, "new")
        self.assertEqual(pathlib.Path(upload.local), pathlib.Path("/local/x"))

    def test_remote_root_slash(self):
        plan = self.plan({"a.epub": lfile(1), "d": ldir(), "d/b.txt": lfile(1)}, {}, remote_root="/")
        self.assertEqual(sorted(ops(plan)), [("mkdir", "/d"), ("upload", "/a.epub"), ("upload", "/d/b.txt")])

    def test_unchanged_same_size_does_nothing(self):
        plan = self.plan({"a.epub": lfile(10), "d": ldir()},
                         {"a.epub": rfile("/Books/a.epub", 10), "d": rdir("/Books/d")})
        self.assertEqual(ops(plan), [])

    def test_changed_size_is_replaced(self):
        plan = self.plan({"a.epub": lfile(11)}, {"a.epub": rfile("/Books/a.epub", 10)})
        self.assertEqual(ops(plan), [("replace", "/Books/a.epub")])
        self.assertEqual(plan[0].reason, "size differs")
        self.assertEqual(plan[0].size, 11)

    def test_force_reuploads_same_size_files(self):
        plan = self.plan({"a.epub": lfile(10), "new.txt": lfile(1)},
                         {"a.epub": rfile("/Books/a.epub", 10)}, force=True)
        self.assertEqual(sorted(ops(plan)), [("replace", "/Books/a.epub"), ("upload", "/Books/new.txt")])

    def test_nothing_is_deleted_without_delete(self):
        remote = {"old.epub": rfile("/Books/old.epub", 3), "olddir": rdir("/Books/olddir"),
                  "olddir/x.txt": rfile("/Books/olddir/x.txt", 1)}
        plan = self.plan({"a.epub": lfile(10)}, remote)
        self.assertEqual(ops(plan), [("upload", "/Books/a.epub")])
        self.assertEqual(ops(plan, "delete_file", "delete_dir"), [])

    def test_delete_files_then_dirs_deepest_first(self):
        remote = {
            "keep.epub": rfile("/Books/keep.epub", 10),
            "old.epub": rfile("/Books/old.epub", 3),
            "gone": rdir("/Books/gone"),
            "gone/deep": rdir("/Books/gone/deep"),
            "gone/deep/x.txt": rfile("/Books/gone/deep/x.txt", 1),
            "gone/y.txt": rfile("/Books/gone/y.txt", 2),
        }
        plan = self.plan({"keep.epub": lfile(10)}, remote, delete=True)
        self.assertEqual(sorted(ops(plan, "delete_file")),
                         [("delete_file", "/Books/gone/deep/x.txt"), ("delete_file", "/Books/gone/y.txt"),
                          ("delete_file", "/Books/old.epub")])
        self.assertEqual(ops(plan, "delete_dir"),
                         [("delete_dir", "/Books/gone/deep"), ("delete_dir", "/Books/gone")])
        self.assertEqual(ops(plan, "upload", "replace", "mkdir"), [])
        for action in plan:
            if action.op.startswith("delete"):
                self.assertEqual(action.reason, "not on computer")
                self.assertIsNone(action.local)

    def test_mkdir_shallowest_first_and_only_missing(self):
        local = {"a": ldir(), "a/b": ldir(), "a/b/c": ldir(), "a/b/c/f.txt": lfile(1), "have": ldir()}
        plan = self.plan(local, {"have": rdir("/Books/have")})
        self.assertEqual(ops(plan, "mkdir"),
                         [("mkdir", "/Books/a"), ("mkdir", "/Books/a/b"), ("mkdir", "/Books/a/b/c")])

    def test_file_versus_folder_is_a_conflict_and_nothing_is_touched(self):
        local = {"thing": lfile(5), "other": ldir(), "other/in.txt": lfile(1)}
        remote = {"thing": rdir("/Books/thing"), "thing/inner.txt": rfile("/Books/thing/inner.txt", 1),
                  "other": rfile("/Books/other", 9)}
        for delete in (False, True):
            plan = self.plan(local, remote, delete=delete)
            conflicts = sorted(a.remote for a in plan if a.op == "conflict")
            self.assertEqual(conflicts, ["/Books/other", "/Books/thing"])
            for op, remote_path in ops(plan):
                self.assertFalse(remote_path == "/Books/thing" or remote_path == "/Books/other"
                                 or remote_path.startswith("/Books/other/"),
                                 "conflicting item was touched: %s %s" % (op, remote_path))
            self.assertNotIn(("delete_dir", "/Books/thing"), ops(plan))
            self.assertNotIn(("delete_file", "/Books/other"), ops(plan))

    def test_hidden_and_unstorable_local_items_are_skipped(self):
        local = {
            ".secret.txt": lfile(1),
            ".git": ldir(),
            ".git/config": lfile(1),
            "sub": ldir(),
            "sub/.DS_Store": lfile(1),
            "bad:name.txt": lfile(1),
            "trailing.": lfile(1),
            "XTCache": ldir(),
            "ok.txt": lfile(1),
        }
        plan = self.plan(local, {})
        self.assertEqual(sorted(ops(plan)), [("mkdir", "/Books/sub"), ("upload", "/Books/ok.txt")])
        skipped = [a for a in plan if a.op == "skip"]
        self.assertGreaterEqual(len(skipped), 5)
        self.assertTrue(all(a.reason for a in skipped))
        skipped_text = " ".join("%s %s" % (a.remote, a.local) for a in skipped)
        for name in (".secret.txt", "bad:name.txt", ".DS_Store"):
            self.assertIn(name, skipped_text)

    def test_names_compare_case_insensitively(self):
        local = {"Book.EPUB": lfile(10), "Sub": ldir(), "Sub/Inner.txt": lfile(2)}
        remote = {"BOOK.epub": rfile("/Books/BOOK.epub", 10), "SUB": rdir("/Books/SUB"),
                  "SUB/INNER.txt": rfile("/Books/SUB/INNER.txt", 2)}
        self.assertEqual(ops(self.plan(local, remote, delete=True)), [])
        remote["BOOK.epub"] = rfile("/Books/BOOK.epub", 99)
        plan = self.plan(local, remote, delete=True)
        self.assertEqual([a.op for a in plan if a.op in CHANGING], ["replace"])
        self.assertEqual(plan[0].remote.lower(), "/books/book.epub")

    def test_empty_inputs(self):
        self.assertEqual(self.plan({}, {}), [])
        self.assertEqual(self.plan({}, {}, delete=True, force=True), [])

    def test_to_dict(self):
        action = self.plan({"a.epub": lfile(10)}, {})[0]
        doc = action.to_dict()
        self.assertEqual(sorted(doc), ["local", "op", "reason", "remote", "size"])
        self.assertEqual((doc["op"], doc["remote"], doc["size"], doc["reason"]),
                         ("upload", "/Books/a.epub", 10, "new"))
        self.assertIsInstance(doc["local"], str)


class ScanLocal(support.TempDirCase):
    def test_scan(self):
        self.write_local("root/a.epub", b"12345")
        self.write_local("root/sub/b.txt", b"12")
        (self.tmp / "root" / "empty").mkdir()
        found = sync.scan_local(self.tmp / "root")
        self.assertEqual(sorted(found), ["a.epub", "empty", "sub", "sub/b.txt"])
        path, is_dir, size = found["a.epub"]
        self.assertEqual((pathlib.Path(path), is_dir, size), (self.tmp / "root" / "a.epub", False, 5))
        self.assertTrue(found["sub"][1])
        self.assertEqual(found["sub/b.txt"][2], 2)

    @unittest.skipUnless(hasattr(os, "symlink"), "needs symlinks")
    def test_symlinks_are_skipped(self):
        self.write_local("root/real.txt", b"x")
        self.write_local("outside/secret.txt", b"s")
        try:
            os.symlink(str(self.tmp / "outside"), str(self.tmp / "root" / "linkdir"))
            os.symlink(str(self.tmp / "outside" / "secret.txt"), str(self.tmp / "root" / "link.txt"))
        except OSError:
            self.skipTest("cannot create symlinks here")
        self.assertEqual(sorted(sync.scan_local(self.tmp / "root")), ["real.txt"])

    def test_excludes_match_basename_and_relative_path(self):
        for rel in ("keep.epub", "junk.tmp", "sub/also.tmp", "sub/keep.txt", "drafts/d1.txt", "drafts/deep/d2.txt"):
            self.write_local("root/" + rel, b"x")
        found = sync.scan_local(self.tmp / "root", excludes=["*.tmp", "drafts/*"])
        files = sorted(k for k, v in found.items() if not v[1])
        self.assertEqual(files, ["keep.epub", "sub/keep.txt"])


class ScanRemoteAndApply(support.MockCase):
    def build_local(self):
        self.write_local("lib/a.epub", b"A" * 100)
        self.write_local("lib/Series/one.epub", b"1" * 2000)
        self.write_local("lib/Series/Deep/two.txt", b"2" * 30)
        self.write_local("lib/.hidden", b"h")
        return self.tmp / "lib"

    def run_sync(self, root="/Books", **kwargs):
        client = self.client()
        local = sync.scan_local(self.tmp / "lib")
        remote = sync.scan_remote(client, root)
        plan = sync.plan_sync(local, remote, remote_root=root, **kwargs)
        return plan, sync.apply_plan(client, plan)

    def test_scan_remote(self):
        self.assertEqual(sync.scan_remote(self.client(), "/Nope"), {})
        self.dev.add_file("/Books/a.epub", b"12345")
        self.dev.add_file("/Books/Sub/b.txt", b"12")
        self.dev.add_file("/Elsewhere/c.txt", b"1")
        found = sync.scan_remote(self.client(), "/Books")
        self.assertEqual(sorted(found), ["Sub", "Sub/b.txt", "a.epub"])
        self.assertEqual(found["a.epub"].size, 5)
        self.assertEqual(found["Sub/b.txt"].path, "/Books/Sub/b.txt")
        self.assertTrue(found["Sub"].is_dir)
        self.assertEqual(self.dev.changing_requests(), [])

    def test_first_run_uploads_everything(self):
        self.build_local()
        self.dev.add_dir("/Books")
        seen = []
        client = self.client()
        plan = sync.plan_sync(sync.scan_local(self.tmp / "lib"), sync.scan_remote(client, "/Books"),
                              remote_root="/Books")
        result = sync.apply_plan(client, plan, on_action=lambda action, error: seen.append((action.op, error)))
        self.assertEqual(self.dev.tree(), ["/Books/", "/Books/Series/", "/Books/Series/Deep/",
                                           "/Books/Series/Deep/two.txt", "/Books/Series/one.epub",
                                           "/Books/a.epub"])
        self.assertEqual(self.dev.read_file("/Books/Series/one.epub"), b"1" * 2000)
        self.assertEqual(result.failed, [])
        self.assertEqual(result.bytes_sent, 2130)
        self.assertEqual(sorted(a.op for a in result.done if a.op in CHANGING),
                         ["mkdir", "mkdir", "upload", "upload", "upload"])
        self.assertEqual(sorted(op for op, _e in seen if op in CHANGING),
                         ["mkdir", "mkdir", "upload", "upload", "upload"])
        self.assertTrue(all(error is None for _op, error in seen))
        self.assertEqual(self.dev.max_concurrency, 1)
        doc = result.to_dict()
        self.assertEqual(doc["bytes_sent"], 2130)
        self.assertEqual(doc["failed"], [])

    def test_second_run_has_nothing_to_do(self):
        self.build_local()
        self.dev.add_dir("/Books")
        self.run_sync()
        self.dev.clear_requests()
        plan, result = self.run_sync()
        self.assertEqual(ops(plan), [])
        self.assertEqual(self.dev.changing_requests(), [])
        self.assertEqual(result.bytes_sent, 0)

    def test_changed_size_is_replaced_and_same_size_edit_is_not_detected(self):
        self.build_local()
        self.dev.add_dir("/Books")
        self.run_sync()
        self.write_local("lib/a.epub", b"B" * 100)          # same size: invisible to the device API
        self.write_local("lib/Series/one.epub", b"9" * 2500)  # different size
        plan, result = self.run_sync()
        self.assertEqual(ops(plan), [("replace", "/Books/Series/one.epub")])
        self.assertEqual(result.failed, [])
        self.assertEqual(self.dev.read_file("/Books/Series/one.epub"), b"9" * 2500)
        self.assertEqual(self.dev.read_file("/Books/a.epub"), b"A" * 100)
        plan, _result = self.run_sync(force=True)
        self.assertEqual(self.dev.read_file("/Books/a.epub"), b"B" * 100)

    def test_delete_mirrors_removals(self):
        self.build_local()
        self.dev.add_file("/Books/old.epub", b"old")
        self.dev.add_file("/Books/OldDir/Deeper/x.txt", b"x")
        plan, result = self.run_sync()
        self.assertTrue(self.dev.exists("/Books/old.epub"))  # no --delete: nothing removed
        plan, result = self.run_sync(delete=True)
        self.assertEqual(result.failed, [])
        self.assertFalse(self.dev.exists("/Books/old.epub"))
        self.assertFalse(self.dev.exists("/Books/OldDir"))
        self.assertTrue(self.dev.exists("/Books/a.epub"))

    def test_hidden_remote_items_are_never_deleted(self):
        self.build_local()
        self.dev.add_file("/Books/.crosspoint-cache", b"c")
        self.run_sync(delete=True)
        self.assertTrue(self.dev.exists("/Books/.crosspoint-cache"))

    def test_a_failed_action_is_recorded_and_the_rest_continue(self):
        self.build_local()
        self.dev.add_dir("/Books")
        self.dev.fail_next("POST", "/upload", 400, "Failed to write to SD card - disk may be full")
        plan, result = self.run_sync()
        self.assertEqual(len(result.failed), 1)
        action, message = result.failed[0]
        self.assertEqual(action.op, "upload")
        self.assertTrue(message)
        self.assertEqual(len([a for a in result.done if a.op == "upload"]), 2)
        self.assertEqual(len([p for p in self.dev.tree() if not p.endswith("/")]), 2)
        self.assertEqual(result.to_dict()["failed"][0]["error"], message)

    def test_a_folder_is_not_deleted_when_its_contents_failed_to_delete(self):
        (self.tmp / "lib").mkdir()
        self.dev.add_file("/Books/Gone/x.txt", b"x")
        self.dev.fail_next("POST", "/delete", 500, "Failed to delete some items: /Books/Gone/x.txt (deletion failed); ")
        plan, result = self.run_sync(delete=True)
        self.assertEqual(ops(plan), [("delete_file", "/Books/Gone/x.txt"), ("delete_dir", "/Books/Gone")])
        self.assertTrue(self.dev.exists("/Books/Gone/x.txt"))
        self.assertEqual(self.count("POST", "/delete"), 1)  # the folder delete was never attempted
        self.assertIn("delete_file", [a.op for a, _msg in result.failed])
        self.assertNotIn("delete_dir", [a.op for a in result.done])

    def test_via_ws(self):
        self.build_local()
        self.dev.add_dir("/Books")
        client = self.client()
        plan = sync.plan_sync(sync.scan_local(self.tmp / "lib"), sync.scan_remote(client, "/Books"),
                              remote_root="/Books")
        result = sync.apply_plan(client, plan, via="ws")
        self.assertEqual(result.failed, [])
        self.assertEqual(self.count("WS"), 3)
        self.assertEqual(self.count("POST", "/upload"), 0)
        self.assertEqual(self.dev.read_file("/Books/Series/Deep/two.txt"), b"2" * 30)


if __name__ == "__main__":
    unittest.main()
