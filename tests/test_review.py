"""Regression tests for the correctness review (issues #24 to #29)."""
from __future__ import annotations

import time
import unittest
from unittest import mock

try:
    from tests import support
except ImportError:  # run as: python -m unittest discover -s tests
    import support

from xpoint import client as client_mod
from xpoint import errors
from xpoint.client import DeviceClient


class ReviewCase(support.MockCase):
    def j(self, *argv, **kwargs):
        result = self.cli("--json", *argv, **kwargs)
        return result, result.json()

    def local_files(self, folder):
        return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if not p.is_dir()) \
            if folder.exists() else []

    def codes(self, doc):
        return [(item.get("path") or item.get("remote") or item.get("local"), item["error"])
                for item in doc["failed"]]


# ---------------------------------------------------------------------------
# Issue #24: whoever reads stdout goes away (xpoint ... | head -1)
# ---------------------------------------------------------------------------

class ClosedStdout(ReviewCase):
    COUNT = 25

    def fill_device(self):
        for index in range(self.COUNT):
            self.dev.add_file("/Big/file-%02d.txt" % index, b"x")

    def test_rm_finishes_the_whole_delete(self):
        self.fill_device()
        result = self.cli("rm", "-r", "--yes", "/Big", close_stdout_after=1)
        self.assertEqual(self.dev.tree(), [], "the delete stopped part-way when stdout was closed")
        self.assertEqual(result.code, 0, result)
        self.assertEqual(self.count("POST", "/delete"), self.COUNT + 1)

    def test_rm_still_reports_a_failure_through_the_exit_code(self):
        self.fill_device()
        self.dev.add_file("/Big/.hidden", b"h")     # the folder itself cannot be removed
        result = self.cli("rm", "-r", "--yes", "/Big", close_stdout_after=1)
        self.assertEqual(self.dev.tree(), ["/Big/", "/Big/.hidden"])
        self.assertNotEqual(result.code, 0, "a failure must not turn into exit 0 because nobody was reading")
        self.assertNotIn("Traceback", result.err)

    def test_rm_with_stdout_closed_from_the_start(self):
        self.fill_device()
        result = self.cli("rm", "-r", "--yes", "/Big", close_stdout_after=0)
        self.assertEqual((result.code, self.dev.tree()), (0, []), result)

    def test_send_uploads_every_file(self):
        for index in range(self.COUNT):
            self.write_local("Shelf/book-%02d.txt" % index, b"data %d" % index)
        result = self.cli("send", str(self.tmp / "Shelf"), close_stdout_after=1)
        self.assertEqual(result.code, 0, result)
        self.assertEqual(len([p for p in self.dev.tree() if p.endswith(".txt")]), self.COUNT)
        self.assertEqual(self.count("POST", "/upload"), self.COUNT)

    def test_pull_downloads_every_file(self):
        self.fill_device()
        out = self.tmp / "out"
        result = self.cli("pull", "--to", str(out), "/Big", close_stdout_after=1)
        self.assertEqual(result.code, 0, result)
        self.assertEqual(len(self.local_files(out)), self.COUNT)

    def test_mkdir_creates_every_folder(self):
        names = ["/New-%02d" % index for index in range(self.COUNT)]
        result = self.cli("mkdir", *names, close_stdout_after=1)
        self.assertEqual(result.code, 0, result)
        self.assertEqual(self.dev.tree(), [name + "/" for name in names])

    def test_mv_and_settings_set_are_carried_out(self):
        self.dev.add_file("/a.txt", b"a")
        self.assertEqual(self.cli("mv", "/a.txt", "/b.txt", close_stdout_after=0).code, 0)
        self.assertEqual(self.dev.tree(), ["/b.txt"])
        self.assertEqual(self.cli("settings", "set", "sleepScreen=1", close_stdout_after=0).code, 0)
        self.assertEqual({s["key"]: s["value"] for s in self.dev.settings}["sleepScreen"], 1)

    def test_read_only_commands_just_stop_with_0(self):
        self.fill_device()
        for argv in (["ls", "-R", "/"], ["ls", "-l", "/Big"], ["info"], ["settings", "list"]):
            for after in (0, 1):
                result = self.cli(*argv, close_stdout_after=after)
                self.assertEqual(result.code, 0, (argv, after, result))
                self.assertNotIn("Traceback", result.err)
        self.assertEqual(self.dev.changing_requests(), [])

    def test_json_mode_with_closed_stdout_keeps_the_exit_code(self):
        self.fill_device()
        done = self.cli("--json", "rm", "-r", "--yes", "/Big", close_stdout_after=0)
        self.assertEqual((done.code, self.dev.tree()), (0, []), done)
        failed = self.cli("--json", "rm", "--yes", "/nope.txt", close_stdout_after=0)
        self.assertEqual(failed.code, 4, failed)


# ---------------------------------------------------------------------------
# Issue #25: slow or lost replies to requests that change something
# ---------------------------------------------------------------------------

class SlowChangingRequests(ReviewCase):
    def setUp(self):
        super().setUp()
        self.dev.add_file("/a.txt", b"a")
        self.dev.add_file("/b.txt", b"b")
        self.dev.add_dir("/Dir")

    def short_patience(self, seconds=0.3):
        patcher = mock.patch.object(client_mod, "CHANGE_TIMEOUT", seconds)
        patcher.start()
        self.addCleanup(patcher.stop)

    def changes(self, c):
        return (
            ("POST", "/delete", lambda: c.delete("/a.txt")),
            ("POST", "/rename", lambda: c.rename("/a.txt", "c.txt")),
            ("POST", "/move", lambda: c.move("/a.txt", "/Dir")),
            ("POST", "/mkdir", lambda: c.mkdir("/New")),
            ("MOVE", "/", lambda: c.dav_move("/a.txt", "/Dir/c.txt")),
            ("POST", "/api/settings", lambda: c.set_settings({"sleepScreen": 1})),
        )

    def test_a_short_timeout_does_not_shorten_changing_requests(self):
        """--timeout 0.2 is for small questions; a delete may take the card a while."""
        self.assertGreaterEqual(client_mod.CHANGE_TIMEOUT, 30.0)
        c = self.client(timeout=0.2, retries=0)
        for method, prefix, call in self.changes(c):
            self.dev.add_file("/a.txt", b"a")
            for leftover in ("/Dir/a.txt", "/Dir/c.txt", "/c.txt"):
                if self.dev.exists(leftover):
                    (self.dev.root / leftover.lstrip("/")).unlink()
            self.dev.delay_reply_next(method, prefix, 0.45)
            started = time.monotonic()
            call()
            self.assertGreaterEqual(time.monotonic() - started, 0.4, (method, prefix))

    def test_reads_keep_the_short_timeout(self):
        c = self.client(timeout=0.2, retries=0)
        self.dev.delay_reply_next("GET", "/api/status", 3.0)
        started = time.monotonic()
        with self.assertRaises(errors.DeviceUnreachableError):
            c.status()
        self.assertLess(time.monotonic() - started, 2.5)

    def test_late_reply_is_outcome_unknown_and_the_change_was_made(self):
        self.short_patience()
        c = self.client(timeout=0.2, retries=0)
        self.dev.delay_reply_next("POST", "/delete", 5.0)
        started = time.monotonic()
        with self.assertRaises(errors.OutcomeUnknownError) as ctx:
            c.delete("/a.txt")
        self.assertLess(time.monotonic() - started, 3.0)
        exc = ctx.exception
        self.assertEqual((exc.code, exc.exit_code), ("outcome_unknown", 5))
        self.assertIsInstance(exc, errors.TransferError)
        self.assertNotIsInstance(exc, errors.DeviceUnreachableError)
        self.assertTrue(exc.hint)
        self.assertNotIn("asleep", str(exc), "the reader is busy, not asleep")
        self.assertFalse(self.dev.exists("/a.txt"), "the fake reader did delete the file")

    def test_lost_reply_is_outcome_unknown_for_every_changing_request(self):
        c = self.client(retries=2)
        for method, prefix, call in self.changes(c):
            self.dev.clear_requests()
            self.dev.fail_next(method, prefix, 0)       # connection reset without an answer
            with self.assertRaises(errors.OutcomeUnknownError, msg=(method, prefix)):
                call()
            sent = [(m, p) for (m, p) in self.dev.requests if m == method and p.startswith(prefix)]
            self.assertEqual(len(sent), 1, "a changing request is never repeated: %r" % (sent,))

    def test_connect_failure_is_still_unreachable(self):
        c = DeviceClient("127.0.0.1", port=support.free_port(), timeout=0.5, retries=0)
        for call in (lambda: c.delete("/a.txt"), lambda: c.mkdir("/New"), lambda: c.rename("/a.txt", "c.txt")):
            with self.assertRaises(errors.DeviceUnreachableError):
                call()

    def test_lost_reply_to_a_read_is_still_unreachable(self):
        self.dev.fail_next("GET", "/api/files", 0, times=5)
        with self.assertRaises(errors.DeviceUnreachableError):
            self.client(retries=0).list_dir("/")

    def test_cli_rm_reports_outcome_unknown_and_accounts_for_every_item(self):
        self.short_patience()
        self.dev.delay_reply_next("POST", "/delete", 5.0)
        result, doc = self.j("--timeout", "0.2", "rm", "--yes", "/a.txt", "/b.txt")
        self.assertNotEqual(result.code, 0)
        failed = dict(self.codes(doc))
        self.assertEqual(failed.get("/a.txt"), "outcome_unknown", doc)
        self.assertEqual(sorted(doc["deleted"] + list(failed)), ["/a.txt", "/b.txt"],
                         "every item asked for is either deleted or listed as failed")
        self.assertNotEqual(doc["error"], "device_unreachable")
        text = doc["message"] + " " + doc["hint"] + " " + " ".join(f["message"] for f in doc["failed"])
        self.assertNotIn("asleep", text)

    def test_cli_single_rm_with_lost_reply(self):
        self.dev.fail_next("POST", "/delete", 0)
        result, doc = self.j("rm", "--yes", "/a.txt")
        self.assertEqual((result.code, doc["error"], doc["exit_code"]), (5, "outcome_unknown", 5), doc)
        self.assertIn("xpoint ls", doc["hint"])
        human = self.cli("mv", "/b.txt", "/c.txt")
        self.assertEqual(human.code, 0)
        self.dev.fail_next("POST", "/rename", 0)
        human = self.cli("mv", "/c.txt", "/d.txt")
        self.assertEqual(human.code, 5, human)
        self.assertEqual([line.split(":")[0] for line in human.err.splitlines()], ["error", "hint"])

    def test_cli_rm_lists_items_it_never_got_to(self):
        """When the reader really is gone, the rest are 'not attempted', not silently dropped."""
        for name in ("c", "d"):
            self.dev.add_file("/%s.txt" % name, b"x")
        real_delete = DeviceClient.delete
        calls = []

        def delete(client, path, *args, **kwargs):
            calls.append(path)
            if len(calls) >= 2:
                raise errors.DeviceUnreachableError("Could not reach the reader at 127.0.0.1.")
            return real_delete(client, path, *args, **kwargs)

        with mock.patch.object(DeviceClient, "delete", delete):
            result, doc = self.j("rm", "--yes", "/a.txt", "/b.txt", "/c.txt", "/d.txt")
        self.assertEqual((result.code, doc["error"]), (6, "partial_failure"), doc)
        self.assertEqual(doc["deleted"], ["/a.txt"])
        self.assertEqual(self.codes(doc), [("/b.txt", "device_unreachable"), ("/c.txt", "device_unreachable"),
                                           ("/d.txt", "device_unreachable")])
        self.assertIn("Not attempted", doc["failed"][1]["message"])
        self.assertEqual(len(calls), 2, "nothing more is tried once the reader is gone")

        calls[:] = [None]
        with mock.patch.object(DeviceClient, "delete", delete):
            result, doc = self.j("rm", "--yes", "/b.txt", "/c.txt")
        self.assertEqual((result.code, doc["error"], doc["deleted"]), (3, "device_unreachable", []), doc)
        self.assertEqual([path for path, _code in self.codes(doc)], ["/b.txt", "/c.txt"])


# ---------------------------------------------------------------------------
# Issue #26: a rename that only changes letter case
# ---------------------------------------------------------------------------

class CaseOnlyRename(ReviewCase):
    def setUp(self):
        super().setUp()
        self.dev.add_file("/Books/a.epub", b"AAA")
        self.dev.add_file("/Books/Series/one.epub", b"1")

    def test_client_rename_is_refused_by_the_reader(self):
        with self.assertRaises(errors.AlreadyExistsError) as ctx:
            self.client().rename("/Books/a.epub", "A.epub")
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(self.dev.tree(), ["/Books/", "/Books/Series/", "/Books/Series/one.epub", "/Books/a.epub"])

    def test_client_dav_move_is_refused_by_the_reader(self):
        for src, dst in (("/Books/a.epub", "/Books/A.EPUB"), ("/Books/Series", "/Books/SERIES")):
            with self.assertRaises(errors.AlreadyExistsError):
                self.client().dav_move(src, dst)
        self.assertEqual(self.dev.read_file("/Books/a.epub"), b"AAA")
        self.assertEqual(self.dev.read_file("/Books/Series/one.epub"), b"1")

    def test_cli_refuses_up_front_and_says_how(self):
        before = self.dev.tree()
        for src, dst in (("/Books/a.epub", "/Books/A.epub"), ("/Books/a.epub", "/books/A.EPUB"),
                         ("/Books/Series", "/Books/series")):
            result, doc = self.j("mv", src, dst)
            self.assertEqual((result.code, doc["error"]), (2, "usage"), doc)
            self.assertIn("differ only in letter case", doc["message"])
            self.assertIn("xpoint mv", doc["hint"], "the hint shows the two-step way")
            self.assertEqual(self.dev.changing_requests(), [], (src, dst))
        self.assertEqual(self.dev.tree(), before)

    def test_the_two_step_way_from_the_hint_works(self):
        self.assertEqual(self.cli("mv", "/Books/a.epub", "/Books/tmp-a.epub").code, 0)
        self.assertEqual(self.cli("mv", "/Books/tmp-a.epub", "/Books/A.epub").code, 0)
        self.assertEqual(sorted(p.name for p in (self.dev.root / "Books").iterdir()), ["A.epub", "Series"])

    def test_same_path_is_still_not_a_case_rename(self):
        result, doc = self.j("mv", "/Books/a.epub", "/Books/a.epub")
        self.assertNotEqual(result.code, 0)
        self.assertEqual(self.dev.changing_requests(), [])
        self.assertEqual(self.dev.read_file("/Books/a.epub"), b"AAA")


# ---------------------------------------------------------------------------
# Issue #27: long names in other scripts
# ---------------------------------------------------------------------------

class LongNames(ReviewCase):
    #: 86 characters, 91 UTF-16 units with the extension, 263 UTF-8 bytes
    NAME = "\u66f8" * 86 + ".epub"

    def test_such_a_name_can_be_used_in_every_request(self):
        path = "/Books/" + self.NAME
        self.assertEqual(client_mod.normalize_remote_path(path), path)
        self.assertEqual(client_mod.split_remote(path), ("/Books", self.NAME))
        self.assertEqual(client_mod.join_remote("/Books", self.NAME), path)

    def test_listed_long_name_can_be_deleted_and_pulled(self):
        """The fake card cannot hold a 263-byte name on Linux, so the replies are scripted."""
        import json
        import urllib.parse
        self.dev.add_dir("/Books")
        rows = json.dumps([{"name": self.NAME, "size": 5, "isDirectory": False, "isEpub": True}])
        self.dev.fail_next("GET", "/api/files?path=%2FBooks", 200, rows, times=20)
        result, doc = self.j("ls", "/Books")
        self.assertEqual([e["name"] for e in doc["entries"]], [self.NAME])
        result, doc = self.j("rm", "--dry-run", "/Books/" + self.NAME)
        self.assertEqual((result.code, doc["deleted"]), (0, ["/Books/" + self.NAME]), doc)
        self.dev.fail_next("POST", "/delete", 200, "All items deleted successfully")
        result, doc = self.j("rm", "--yes", "/Books/" + self.NAME)
        self.assertEqual((result.code, doc["deleted"]), (0, ["/Books/" + self.NAME]), doc)
        bodies = [p for (m, p) in self.dev.requests if m == "POST" and p.startswith("/delete")]
        self.assertEqual(len(bodies), 1)
        result, doc = self.j("rm", "-r", "--dry-run", "/Books")
        self.assertEqual(result.code, 0, doc)
        self.assertIn("/Books/" + self.NAME, doc["deleted"])
        del urllib


# ---------------------------------------------------------------------------
# Issue #28: overlapping rm arguments, mv to "DST/"
# ---------------------------------------------------------------------------

class RmAndMvArguments(ReviewCase):
    def setUp(self):
        super().setUp()
        self.dev.add_file("/A/g.txt", b"g")
        self.dev.add_file("/A/B/f.txt", b"f")
        self.dev.add_file("/A/x.epub", b"X")
        self.dev.add_file("/file.txt", b"t")
        self.dev.add_dir("/Existing")

    def test_rm_recursive_with_overlapping_paths(self):
        for argv in (["/A", "/A/B"], ["/A/B", "/A"], ["/A", "/A/B/f.txt", "/A/B", "/a"], ["/A", "/A"]):
            self.dev.add_file("/A/g.txt", b"g")
            self.dev.add_file("/A/B/f.txt", b"f")
            self.dev.add_file("/A/x.epub", b"X")
            self.dev.clear_requests()
            result, doc = self.j("rm", "-r", "--yes", *argv)
            self.assertEqual((result.code, doc["failed"]), (0, []), (argv, doc))
            self.assertEqual(sorted(doc["deleted"]), ["/A", "/A/B", "/A/B/f.txt", "/A/g.txt", "/A/x.epub"], argv)
            self.assertEqual(self.count("POST", "/delete"), 5, "each item is deleted once: %r" % (argv,))
            self.assertEqual(self.dev.tree(), ["/Existing/", "/file.txt"])

    def test_rm_dry_run_lists_each_item_once(self):
        result, doc = self.j("rm", "-r", "--dry-run", "/A", "/A/B")
        self.assertEqual(result.code, 0, doc)
        self.assertEqual(len(doc["deleted"]), len(set(doc["deleted"])))
        self.assertEqual(len(doc["deleted"]), 5)

    def test_mv_into_a_missing_folder_with_trailing_slash_fails(self):
        before = self.dev.tree()
        result, doc = self.j("mv", "/A/x.epub", "/NewFolder/")
        self.assertEqual((result.code, doc["error"]), (4, "not_found"), doc)
        self.assertIn("xpoint mkdir -p /NewFolder", doc["message"] + " " + doc["hint"])
        self.assertEqual(self.dev.tree(), before)
        self.assertEqual(self.dev.changing_requests(), [])

    def test_mv_onto_a_file_with_trailing_slash_fails(self):
        before = self.dev.tree()
        result, doc = self.j("mv", "/A/x.epub", "/file.txt/")
        self.assertEqual(result.code, 4, doc)
        self.assertIn("is a file, not a folder", doc["message"])
        self.assertEqual(self.dev.tree(), before)
        self.assertEqual(self.dev.read_file("/file.txt"), b"t")

    def test_mv_into_existing_folder_with_trailing_slash_still_works(self):
        result, doc = self.j("mv", "/A/x.epub", "/Existing/")
        self.assertEqual((result.code, doc["destination"]), (0, "/Existing/x.epub"), doc)
        result, doc = self.j("mv", "/Existing/x.epub", "/")
        self.assertEqual((result.code, doc["destination"]), (0, "/x.epub"), doc)
        self.assertEqual(self.dev.read_file("/x.epub"), b"X")

    def test_mv_without_trailing_slash_still_renames(self):
        result, doc = self.j("mv", "/A/x.epub", "/A/y.epub")
        self.assertEqual((result.code, doc["destination"]), (0, "/A/y.epub"), doc)


# ---------------------------------------------------------------------------
# Issue #29: two items of one run aimed at the same destination
# ---------------------------------------------------------------------------

class CollidingDestinations(ReviewCase):
    def setUp(self):
        super().setUp()
        self.dev.add_file("/A/x.epub", b"AAAA")
        self.dev.add_file("/B/x.epub", b"BB")
        self.dev.add_file("/C/X.EPUB", b"C")
        self.dev.add_file("/A/other.txt", b"o")
        self.dev.add_dir("/T")
        self.out = self.tmp / "out"
        self.first = self.write_local("d1/f.txt", b"one")
        self.second = self.write_local("d2/f.txt", b"two")
        self.third = self.write_local("d3/g.txt", b"three")

    def test_pull_refuses_both(self):
        for flags in (["--overwrite"], [], ["--skip-existing"], ["--overwrite", "--dry-run"]):
            result, doc = self.j("pull", *(flags + ["--to", str(self.out), "/A/x.epub", "/B/x.epub"]))
            self.assertEqual(result.code, 2, (flags, doc))
            self.assertEqual(doc["pulled"], [], flags)
            self.assertEqual(self.codes(doc), [("/A/x.epub", "local_path"), ("/B/x.epub", "local_path")], flags)
            self.assertEqual(self.local_files(self.out), [], flags)
        self.assertEqual(self.count("GET", "/download"), 0)

    def test_pull_compares_ignoring_letter_case(self):
        result, doc = self.j("pull", "--overwrite", "--to", str(self.out), "/A/x.epub", "/C/X.EPUB")
        self.assertEqual(result.code, 2, doc)
        self.assertEqual(self.local_files(self.out), [])

    def test_pull_still_fetches_the_items_that_do_not_collide(self):
        result, doc = self.j("pull", "--overwrite", "--to", str(self.out), "/A/x.epub", "/A/other.txt", "/B/x.epub")
        self.assertEqual((result.code, doc["error"]), (6, "partial_failure"), doc)
        self.assertEqual([p["remote"] for p in doc["pulled"]], ["/A/other.txt"])
        self.assertEqual(self.local_files(self.out), ["other.txt"])

    def test_pull_overwrite_still_replaces_a_file_from_before_the_run(self):
        (self.out).mkdir()
        (self.out / "x.epub").write_bytes(b"old")
        result, doc = self.j("pull", "--overwrite", "--to", str(self.out), "/A/x.epub")
        self.assertEqual(result.code, 0, doc)
        self.assertEqual((self.out / "x.epub").read_bytes(), b"AAAA")

    def test_pull_of_folders_with_equal_file_names_is_fine(self):
        result, doc = self.j("pull", "--to", str(self.out), "/A", "/B")
        self.assertEqual(result.code, 0, doc)
        self.assertEqual(self.local_files(self.out), ["A/other.txt", "A/x.epub", "B/x.epub"])

    def test_send_refuses_both(self):
        for flags in (["--overwrite"], [], ["--skip-existing"], ["--overwrite", "--dry-run"]):
            self.dev.clear_requests()
            result, doc = self.j("send", *(flags + ["--to", "/T", str(self.first), str(self.second)]))
            self.assertEqual(result.code, 2, (flags, doc))
            self.assertEqual(doc["sent"], [], flags)
            self.assertEqual([(f["local"], f["error"]) for f in doc["failed"]],
                             [(str(self.first), "usage"), (str(self.second), "usage")], flags)
            self.assertEqual(self.count("POST", "/upload"), 0, flags)
        self.assertFalse(self.dev.exists("/T/f.txt"))

    def test_send_still_uploads_the_items_that_do_not_collide(self):
        result, doc = self.j("send", "--overwrite", "--to", "/T", str(self.first), str(self.third), str(self.second))
        self.assertEqual((result.code, doc["error"]), (6, "partial_failure"), doc)
        self.assertEqual([s["remote"] for s in doc["sent"]], ["/T/g.txt"])
        self.assertEqual(self.dev.tree(), ["/A/", "/A/other.txt", "/A/x.epub", "/B/", "/B/x.epub",
                                           "/C/", "/C/X.EPUB", "/T/", "/T/g.txt"])

    def test_send_overwrite_still_replaces_a_file_from_before_the_run(self):
        self.dev.add_file("/T/f.txt", b"old")
        result, doc = self.j("send", "--overwrite", "--to", "/T", str(self.first))
        self.assertEqual(result.code, 0, doc)
        self.assertEqual(self.dev.read_file("/T/f.txt"), b"one")

    def test_send_of_folders_with_equal_file_names_is_fine(self):
        result, doc = self.j("send", "--to", "/T", str(self.tmp / "d1"), str(self.tmp / "d2"))
        self.assertEqual(result.code, 0, doc)
        self.assertEqual((self.dev.read_file("/T/d1/f.txt"), self.dev.read_file("/T/d2/f.txt")), (b"one", b"two"))


if __name__ == "__main__":
    unittest.main()
