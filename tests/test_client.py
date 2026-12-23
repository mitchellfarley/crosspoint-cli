"""DeviceClient against the mock device (architecture 4.3, error mapping in 3)."""
from __future__ import annotations

import json
import os
import unittest

try:
    from tests import support
except ImportError:
    import support

from xpoint import client as client_mod
from xpoint import errors
from xpoint.client import DeviceClient, DeviceStatus, RemoteEntry, Setting

UNREACHABLE_TAIL = ("It is probably asleep or not on the File Transfer screen. Wake it, open "
                    "File Transfer, wait until it shows an address, then try again.")
ODD_NAME = "A & B + C #1 100% (é書).epub"


class Construction(unittest.TestCase):
    def test_ws_port_defaults(self):
        self.assertEqual(DeviceClient("192.0.2.1").port, 80)
        self.assertEqual(DeviceClient("192.0.2.1").ws_port, 81)
        self.assertEqual(DeviceClient("192.0.2.1", port=8080).ws_port, 8081)
        self.assertEqual(DeviceClient("192.0.2.1", port=8080, ws_port=9000).ws_port, 9000)
        self.assertEqual(DeviceClient("192.0.2.1").host, "192.0.2.1")

    def test_context_manager(self):
        with DeviceClient("192.0.2.1") as c:
            self.assertIsInstance(c, DeviceClient)
        c.close()  # a no-op, must not raise


class Status(support.MockCase):
    def test_fields(self):
        st = self.client().status()
        self.assertIsInstance(st, DeviceStatus)
        self.assertEqual(st.version, "2.1.0")
        self.assertEqual(st.firmware_family, "crosspoint")
        self.assertEqual(st.device, "X4")
        self.assertEqual(st.ip, "127.0.0.1")
        self.assertEqual(st.mode, "STA")
        self.assertEqual(st.rssi, -52)
        self.assertEqual(st.free_heap, 143212)
        self.assertEqual(st.uptime, 734)
        self.assertIs(st.embedded_fonts, False)
        self.assertIsNone(st.serial)  # the device said "Not found"
        self.assertEqual(st.version_tuple, (2, 1, 0))
        self.assertEqual(st.raw["pluginApi"], 1)
        self.assertEqual(st.raw["serial"], "Not found")

    def test_to_dict(self):
        doc = self.client().status().to_dict()
        self.assertEqual(sorted(doc), sorted([
            "version", "firmware_family", "device", "ip", "mode", "rssi", "free_heap",
            "uptime", "serial", "embedded_fonts"]))
        json.dumps(doc)

    def test_real_serial_and_lenient_versions(self):
        self.dev.serial = "XP4-000123"
        self.assertEqual(self.client().status().serial, "XP4-000123")
        for text, expected in (("2.1.0-rc+abc1234", (2, 1, 0)), ("2.1.0-slim", (2, 1, 0)),
                               ("10.20.30", (10, 20, 30)), ("dev-branch-abc1234", None)):
            self.dev.version = text
            st = self.client().status()
            self.assertEqual(st.version, text)
            self.assertEqual(st.version_tuple, expected, text)

    def test_missing_optional_fields_become_none(self):
        self.dev.status_override = {"version": "1.0.0"}
        st = self.client().status()
        self.assertEqual(st.version, "1.0.0")
        self.assertIsNone(st.firmware_family)
        self.assertIsNone(st.device)
        self.assertIsNone(st.rssi)

    def test_not_crosspoint(self):
        for override in ({"hello": "world"}, {"version": 210}, ["version"], "2.1.0"):
            self.dev.status_override = override
            with self.assertRaises(errors.NotCrossPointError, msg=repr(override)):
                self.client().status()

    def test_not_crosspoint_when_status_is_not_200_or_not_json(self):
        self.dev.fail_next("GET", "/api/status", 404, "404 Not Found")
        with self.assertRaises(errors.NotCrossPointError):
            self.client().status()
        self.dev.fail_next("GET", "/api/status", 200, "<html>router login</html>")
        with self.assertRaises(errors.NotCrossPointError):
            self.client().status()

    def test_unreachable(self):
        c = DeviceClient("127.0.0.1", port=support.free_port(), retries=0, timeout=2)
        with self.assertRaises(errors.DeviceUnreachableError) as ctx:
            c.status()
        message = str(ctx.exception)
        self.assertTrue(message.startswith("Could not reach the reader at 127.0.0.1"), message)
        self.assertIn(UNREACHABLE_TAIL, " ".join(message.split()))
        self.assertEqual(ctx.exception.exit_code, 3)


class Listing(support.MockCase):
    def setUp(self):
        super().setUp()
        self.dev.add_file("/Books/zeta.epub", b"z" * 10)
        self.dev.add_file("/Books/Alpha.txt", b"a" * 3)
        self.dev.add_file("/Books/beta.EPUB", b"b" * 7)
        self.dev.add_dir("/Books/Zoo")
        self.dev.add_dir("/Books/archive")
        self.dev.add_dir("/Empty")

    def test_list_dir_sorted_dirs_first_case_insensitive(self):
        entries = self.client().list_dir("/Books")
        self.assertEqual([e.name for e in entries], ["archive", "Zoo", "Alpha.txt", "beta.EPUB", "zeta.epub"])
        self.assertTrue(all(isinstance(e, RemoteEntry) for e in entries))
        by_name = {e.name: e for e in entries}
        self.assertEqual(by_name["zeta.epub"].path, "/Books/zeta.epub")
        self.assertEqual(by_name["zeta.epub"].size, 10)
        self.assertFalse(by_name["zeta.epub"].is_dir)
        self.assertTrue(by_name["zeta.epub"].is_epub)
        self.assertTrue(by_name["beta.EPUB"].is_epub)
        self.assertFalse(by_name["Alpha.txt"].is_epub)
        self.assertTrue(by_name["Zoo"].is_dir)
        self.assertEqual(by_name["Zoo"].size, 0)
        self.assertEqual(by_name["Zoo"].path, "/Books/Zoo")
        self.assertEqual(by_name["zeta.epub"].to_dict(),
                         {"name": "zeta.epub", "path": "/Books/zeta.epub", "size": 10,
                          "is_dir": False, "is_epub": True})

    def test_default_is_root_and_paths_are_normalised(self):
        self.assertEqual([e.name for e in self.client().list_dir()], ["Books", "Empty"])
        self.assertEqual([e.path for e in self.client().list_dir("Books/")][0], "/Books/archive")

    def test_missing_folder_raises_not_found(self):
        with self.assertRaises(errors.NotFoundError):
            self.client().list_dir("/Nope")
        with self.assertRaises(errors.NotFoundError):
            self.client().list_dir("/Books/Nope/Deeper")

    def test_file_is_not_a_folder(self):
        with self.assertRaises(errors.DeviceError) as ctx:
            self.client().list_dir("/Books/Alpha.txt")
        self.assertNotIsInstance(ctx.exception, errors.NotFoundError)

    def test_empty_folder_and_empty_root(self):
        self.assertEqual(self.client().list_dir("/Empty"), [])
        with support.MockDevice() as blank:
            self.assertEqual(DeviceClient("127.0.0.1", port=blank.port).list_dir("/"), [])

    def test_check_exists_false_skips_the_extra_lookup(self):
        self.assertEqual(self.client().list_dir("/Nope", check_exists=False), [])
        self.assertEqual(self.count("GET", "/api/files"), 1)

    def test_hidden_items_follow_the_device_setting(self):
        self.dev.add_file("/Books/.hidden", b"h")
        self.dev.add_dir("/XTCache")
        self.assertNotIn(".hidden", [e.name for e in self.client().list_dir("/Books")])
        self.assertNotIn("XTCache", [e.name for e in self.client().list_dir("/")])
        self.client().set_settings({"showHiddenFiles": 1})
        self.assertIn(".hidden", [e.name for e in self.client().list_dir("/Books")])

    def test_odd_names_survive_query_encoding(self):
        self.dev.add_file("/Odd & Ends + 100%/" + ODD_NAME, b"12345")
        entries = self.client().list_dir("/Odd & Ends + 100%")
        self.assertEqual([(e.name, e.size) for e in entries], [(ODD_NAME, 5)])
        self.assertEqual(entries[0].path, "/Odd & Ends + 100%/" + ODD_NAME)

    def test_stat(self):
        c = self.client()
        entry = c.stat("/Books/zeta.epub")
        self.assertEqual((entry.name, entry.path, entry.size, entry.is_dir), ("zeta.epub", "/Books/zeta.epub", 10, False))
        self.assertTrue(c.stat("/Books").is_dir)
        self.assertIsNone(c.stat("/Books/nope.epub"))
        self.assertIsNone(c.stat("/No/Such/Thing"))
        root = c.stat("/")
        self.assertTrue(root.is_dir)
        self.assertEqual(root.path, "/")

    def test_stat_matches_case_insensitively_like_fat(self):
        entry = self.client().stat("/Books/ZETA.EPUB")
        self.assertIsNotNone(entry)
        self.assertEqual(entry.name, "zeta.epub")
        self.assertEqual(entry.size, 10)

    def test_exists(self):
        c = self.client()
        self.assertTrue(c.exists("/Books"))
        self.assertTrue(c.exists("/Books/Alpha.txt"))
        self.assertTrue(c.exists("/"))
        self.assertFalse(c.exists("/Books/nope"))

    def test_walk(self):
        self.dev.add_file("/Books/Zoo/deep/leaf.txt", b"l")
        seen = {}
        for dir_path, subdirs, files in self.client().walk("/Books"):
            seen[dir_path] = ([d.name for d in subdirs], [f.name for f in files])
        self.assertEqual(seen, {
            "/Books": (["archive", "Zoo"], ["Alpha.txt", "beta.EPUB", "zeta.epub"]),
            "/Books/archive": ([], []),
            "/Books/Zoo": (["deep"], []),
            "/Books/Zoo/deep": ([], ["leaf.txt"]),
        })
        order = [d for d, _s, _f in self.client().walk("/Books")]
        self.assertEqual(order[0], "/Books")  # top-down
        self.assertLess(order.index("/Books/Zoo"), order.index("/Books/Zoo/deep"))

    def test_walk_missing_top(self):
        with self.assertRaises(errors.NotFoundError):
            list(self.client().walk("/Nope"))

    def test_invalid_paths_never_reach_the_device(self):
        c = self.client()
        for call in (lambda: c.list_dir("/a/../b"), lambda: c.stat("/bad:name"),
                     lambda: c.download("/a*b", self.tmp / "x"), lambda: c.delete("/trailing."),
                     lambda: c.mkdir("/a?b")):
            with self.assertRaises(errors.InvalidPathError):
                call()
        self.assertEqual(self.dev.requests, [])


class Download(support.MockCase):
    def setUp(self):
        super().setUp()
        self.payload = bytes(range(256)) * 300  # 76 800 bytes
        self.dev.add_file("/Books/book.epub", self.payload)

    def assert_no_part_files(self):
        self.assertEqual([p.name for p in self.tmp.rglob("*.part")], [])

    def test_to_file_path(self):
        dest = self.tmp / "out.epub"
        written = self.client().download("/Books/book.epub", dest)
        self.assertEqual(written, len(self.payload))
        self.assertEqual(dest.read_bytes(), self.payload)
        self.assert_no_part_files()
        self.assertEqual(self.count("GET", "/download"), 1)

    def test_into_existing_directory_uses_remote_name(self):
        self.client().download("/Books/book.epub", str(self.tmp))
        self.assertEqual((self.tmp / "book.epub").read_bytes(), self.payload)

    def test_progress_callback(self):
        calls = []
        self.client().download("/Books/book.epub", self.tmp / "p.epub",
                               progress=lambda done, total: calls.append((done, total)))
        self.assertTrue(calls)
        self.assertEqual(calls[-1], (len(self.payload), len(self.payload)))
        self.assertEqual([d for d, _t in calls], sorted(d for d, _t in calls))

    def test_refuses_to_overwrite_local_file(self):
        dest = self.write_local("keep.epub", b"precious")
        with self.assertRaises(errors.LocalPathError):
            self.client().download("/Books/book.epub", dest)
        self.assertEqual(dest.read_bytes(), b"precious")
        self.assert_no_part_files()
        self.client().download("/Books/book.epub", dest, overwrite=True)
        self.assertEqual(dest.read_bytes(), self.payload)

    def test_refuses_existing_file_inside_target_directory(self):
        self.write_local("book.epub", b"precious")
        with self.assertRaises(errors.LocalPathError):
            self.client().download("/Books/book.epub", self.tmp)
        self.assertEqual((self.tmp / "book.epub").read_bytes(), b"precious")

    def test_truncated_download_is_a_transfer_error_and_leaves_nothing(self):
        self.dev.truncate_next_download(5000)
        dest = self.tmp / "cut.epub"
        with self.assertRaises(errors.TransferError) as ctx:
            self.client().download("/Books/book.epub", dest)
        self.assertEqual(ctx.exception.exit_code, 5)
        self.assertFalse(dest.exists())
        self.assert_no_part_files()
        self.assertEqual(self.count("GET", "/download"), 1)  # never retried

    def test_truncated_download_keeps_an_existing_file_when_overwriting(self):
        dest = self.write_local("keep.epub", b"old copy")
        self.dev.truncate_next_download(100)
        with self.assertRaises(errors.TransferError):
            self.client().download("/Books/book.epub", dest, overwrite=True)
        self.assertEqual(dest.read_bytes(), b"old copy")
        self.assert_no_part_files()

    def test_empty_file(self):
        self.dev.add_file("/empty.txt", b"")
        self.assertEqual(self.client().download("/empty.txt", self.tmp / "e.txt"), 0)
        self.assertEqual((self.tmp / "e.txt").read_bytes(), b"")

    def test_odd_name(self):
        self.dev.add_file("/Odd + Dir/" + ODD_NAME, b"odd")
        self.client().download("/Odd + Dir/" + ODD_NAME, self.tmp)
        self.assertEqual((self.tmp / ODD_NAME).read_bytes(), b"odd")

    def test_errors(self):
        c = self.client()
        self.dev.add_file("/Books/.hidden", b"h")
        with self.assertRaises(errors.NotFoundError):
            c.download("/Books/nope.epub", self.tmp / "a")
        with self.assertRaises(errors.DeviceError) as ctx:
            c.download("/Books", self.tmp / "b")
        self.assertNotIsInstance(ctx.exception, errors.NotFoundError)
        with self.assertRaises(errors.XPointError) as ctx:
            c.download("/Books/.hidden", self.tmp / "c")
        self.assertIsInstance(ctx.exception, (errors.ProtectedPathError, errors.UsageError))
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), [])

    def test_device_403_maps_to_protected(self):
        self.dev.fail_next("GET", "/download", 403, "Cannot access protected items")
        with self.assertRaises(errors.ProtectedPathError) as ctx:
            self.client().download("/Books/book.epub", self.tmp / "x")
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(ctx.exception.device_message, "Cannot access protected items")
        self.assertFalse((self.tmp / "x").exists())


class Upload(support.MockCase):
    def setUp(self):
        super().setUp()
        self.dev.add_dir("/Books")
        self.payload = os.urandom(50000)
        self.local = self.write_local("local book.epub", self.payload)

    def test_http_happy_path(self):
        entry = self.client().upload_file(self.local, "/Books")
        self.assertIsInstance(entry, RemoteEntry)
        self.assertEqual((entry.name, entry.path, entry.size, entry.is_dir),
                         ("local book.epub", "/Books/local book.epub", 50000, False))
        self.assertEqual(self.dev.read_file("/Books/local book.epub"), self.payload)
        posts = [p for (m, p) in self.dev.requests if m == "POST"]
        self.assertEqual(len(posts), 1)
        self.assertTrue(posts[0].startswith("/upload?"), posts[0])
        self.assertIn("path=%2FBooks", posts[0])  # the folder travels in the URL
        self.assertNotIn("overwrite", posts[0])
        self.assertEqual([m for (m, _p) in self.dev.requests if m == "WS"], [])

    def test_request_follows_the_wire_rules(self):
        self.client().upload_file(self.local, "/Books")
        _m, _p, headers = [h for h in self.dev.request_headers if h[0] == "POST"][0]
        self.assertTrue(headers["content-type"].startswith("multipart/form-data; boundary="))
        self.assertTrue(headers["content-length"].isdigit())
        self.assertNotIn("transfer-encoding", headers)
        self.assertNotIn("expect", headers)

    def test_to_root_and_name_override(self):
        entry = self.client().upload_file(self.local, "/", name="Renamed.epub")
        self.assertEqual(entry.path, "/Renamed.epub")
        self.assertEqual(self.dev.read_file("/Renamed.epub"), self.payload)

    def test_odd_name_round_trips(self):
        entry = self.client().upload_file(self.local, "/Books", name=ODD_NAME)
        self.assertEqual(entry.name, ODD_NAME)
        self.assertEqual(self.dev.read_file("/Books/" + ODD_NAME), self.payload)

    def test_empty_file(self):
        empty = self.write_local("empty.txt", b"")
        for via in ("http", "ws"):
            entry = self.client().upload_file(empty, "/Books", name="empty-%s.txt" % via, via=via)
            self.assertEqual(entry.size, 0)
            self.assertEqual(self.dev.read_file("/Books/empty-%s.txt" % via), b"")

    def test_progress(self):
        for via in ("http", "ws"):
            calls = []
            self.client().upload_file(self.local, "/Books", name="p-%s.bin" % via, via=via,
                                      progress=lambda d, t: calls.append((d, t)))
            self.assertTrue(calls, via)
            self.assertEqual(calls[-1], (50000, 50000), via)

    def test_existing_file_is_refused_before_any_bytes_are_sent(self):
        self.dev.add_file("/Books/local book.epub", b"original")
        for via in ("http", "ws"):
            with self.assertRaises(errors.AlreadyExistsError):
                self.client().upload_file(self.local, "/Books", via=via)
        self.assertEqual(self.dev.read_file("/Books/local book.epub"), b"original")
        self.assertEqual(self.dev.changing_requests(), [])
        self.assertEqual(self.count("WS"), 0)

    def test_existing_file_matched_case_insensitively(self):
        self.dev.add_file("/Books/LOCAL BOOK.EPUB", b"original")
        with self.assertRaises(errors.AlreadyExistsError):
            self.client().upload_file(self.local, "/Books")
        self.assertEqual(self.dev.changing_requests(), [])

    def test_overwrite_replaces_through_staging_file(self):
        self.dev.add_file("/Books/local book.epub", b"original")
        entry = self.client().upload_file(self.local, "/Books", overwrite=True)
        self.assertEqual(entry.size, 50000)
        self.assertEqual(self.dev.read_file("/Books/local book.epub"), self.payload)
        post = [p for (m, p) in self.dev.requests if m == "POST"][0]
        self.assertRegex(post, r"[?&]overwrite=(1|true)(&|$)")
        self.assertEqual(self.dev.staged_paths, ["local book.epub.part"])

    def test_overwrite_flag_is_not_sent_for_a_new_file_collision_free(self):
        # overwrite=True on a brand-new name must still work
        entry = self.client().upload_file(self.local, "/Books", overwrite=True)
        self.assertEqual(self.dev.read_file(entry.path), self.payload)

    def test_folder_with_the_same_name_is_always_an_error(self):
        self.dev.add_dir("/Books/local book.epub")
        for overwrite in (False, True):
            with self.assertRaises(errors.AlreadyExistsError):
                self.client().upload_file(self.local, "/Books", overwrite=overwrite)
        self.assertEqual(self.dev.changing_requests(), [])

    def test_missing_remote_folder(self):
        for via in ("http", "ws"):
            with self.assertRaises(errors.NotFoundError):
                self.client().upload_file(self.local, "/Nope", via=via)
        self.assertEqual(self.dev.tree(), ["/Books/"])

    def test_local_problems(self):
        with self.assertRaises(errors.LocalPathError):
            self.client().upload_file(self.tmp / "missing.epub", "/Books")
        with self.assertRaises(errors.LocalPathError):
            self.client().upload_file(self.tmp, "/Books")
        self.assertEqual(self.dev.changing_requests(), [])

    def test_invalid_names(self):
        for bad in ("a:b.epub", "trail.", 'quo"te.epub', "a/b.epub"):
            with self.assertRaises(errors.InvalidPathError, msg=bad):
                self.client().upload_file(self.local, "/Books", name=bad)
        self.assertEqual(self.dev.changing_requests(), [])

    def test_bad_via(self):
        with self.assertRaises((errors.UsageError, ValueError)):
            self.client().upload_file(self.local, "/Books", via="carrier-pigeon")

    def test_ws_happy_path(self):
        entry = self.client().upload_file(self.local, "/Books", via="ws")
        self.assertEqual(entry.size, 50000)
        self.assertEqual(self.dev.read_file("/Books/local book.epub"), self.payload)
        self.assertEqual([p for (m, p) in self.dev.requests if m == "WS"],
                         ["START:local book.epub:50000:/Books"])
        self.assertEqual(self.count("POST"), 0)
        self.assertEqual(self.dev.ws_unmasked_frames, 0)

    def test_ws_with_overwrite_of_existing_file_silently_uses_http(self):
        self.dev.add_file("/Books/local book.epub", b"original")
        self.client().upload_file(self.local, "/Books", via="ws", overwrite=True)
        self.assertEqual(self.dev.read_file("/Books/local book.epub"), self.payload)
        self.assertEqual(self.count("WS"), 0)
        self.assertEqual(self.count("POST", "/upload"), 1)

    def test_ws_server_down(self):
        with support.MockDevice(enable_ws=False) as dev:
            dev.add_dir("/Books")
            c = DeviceClient("127.0.0.1", port=dev.port, ws_port=dev.ws_port)
            with self.assertRaises(errors.DeviceUnreachableError):
                c.upload_file(self.local, "/Books", via="ws")

    def test_dropped_http_upload_is_a_transfer_error_and_not_retried(self):
        self.dev.drop_next_upload(4096)
        with self.assertRaises(errors.TransferError):
            self.client().upload_file(self.local, "/Books")
        self.assertFalse(self.dev.exists("/Books/local book.epub"))
        self.assertEqual(self.count("POST", "/upload"), 1)

    def test_dropped_ws_upload_is_a_transfer_error(self):
        self.dev.drop_next_upload(8192)
        with self.assertRaises(errors.TransferError):
            self.client().upload_file(self.local, "/Books", via="ws")
        self.assertFalse(self.dev.exists("/Books/local book.epub"))
        self.assertEqual(self.count("WS"), 1)

    def test_disk_full(self):
        self.dev.set_disk_full(True)
        with self.assertRaises(errors.DeviceError) as ctx:
            self.client().upload_file(self.local, "/Books")
        self.assertEqual(ctx.exception.status, 400)
        self.assertIn("disk may be full", ctx.exception.device_message)
        self.assertNotIsInstance(ctx.exception, errors.AlreadyExistsError)
        with self.assertRaises(errors.DeviceError) as ctx:
            self.client().upload_file(self.local, "/Books", via="ws")
        self.assertIsNone(ctx.exception.status)
        self.assertEqual(self.dev.tree(), ["/Books/"])

    def test_device_side_collision_message_maps_to_already_exists(self):
        # The device can still report a collision (a race); all upload errors are 400.
        for text in ("File already exists: local book.epub",
                     "A folder with this name already exists: local book.epub"):
            self.dev.fail_next("POST", "/upload", 400, text)
            with self.assertRaises(errors.AlreadyExistsError) as ctx:
                self.client().upload_file(self.local, "/Books")
            self.assertEqual(ctx.exception.status, 400)

    def test_verify_catches_an_upload_that_did_not_land(self):
        self.dev.fail_next("POST", "/upload", 200, "File uploaded successfully: local book.epub")
        with self.assertRaises(errors.TransferError):
            self.client().upload_file(self.local, "/Books")

    def test_verify_false_skips_the_check(self):
        self.dev.fail_next("POST", "/upload", 200, "File uploaded successfully: local book.epub")
        entry = self.client().upload_file(self.local, "/Books", verify=False)
        self.assertEqual((entry.path, entry.size), ("/Books/local book.epub", 50000))

    def test_upload_bytes(self):
        c = self.client()
        entry = c.upload_bytes(b"hello bytes", "/Books", "note.txt")
        self.assertEqual((entry.path, entry.size), ("/Books/note.txt", 11))
        self.assertEqual(self.dev.read_file("/Books/note.txt"), b"hello bytes")
        with self.assertRaises(errors.AlreadyExistsError):
            c.upload_bytes(b"again", "/Books", "note.txt")
        c.upload_bytes(b"again", "/Books", "note.txt", overwrite=True)
        self.assertEqual(self.dev.read_file("/Books/note.txt"), b"again")
        c.upload_bytes(b"over websocket", "/Books", "ws.txt", via="ws")
        self.assertEqual(self.dev.read_file("/Books/ws.txt"), b"over websocket")
        with self.assertRaises(errors.NotFoundError):
            c.upload_bytes(b"x", "/Nope", "a.txt")


class Mkdir(support.MockCase):
    def test_create(self):
        self.assertIs(self.client().mkdir("/New"), True)
        self.assertTrue(self.dev.exists("/New"))
        self.assertEqual(self.count("POST", "/mkdir"), 1)

    def test_existing_folder(self):
        self.dev.add_dir("/Have")
        with self.assertRaises(errors.AlreadyExistsError):
            self.client().mkdir("/Have")
        self.assertIs(self.client().mkdir("/Have", exist_ok=True), False)
        self.assertIs(self.client().mkdir("/HAVE", exist_ok=True), False)  # FAT

    def test_existing_file_is_always_an_error(self):
        self.dev.add_file("/thing", b"x")
        for kwargs in ({}, {"exist_ok": True}, {"parents": True, "exist_ok": True}):
            with self.assertRaises(errors.AlreadyExistsError, msg=kwargs):
                self.client().mkdir("/thing", **kwargs)
        with self.assertRaises(errors.AlreadyExistsError):
            self.client().mkdir("/thing/below", parents=True)
        self.assertEqual(self.dev.tree(), ["/thing"])

    def test_missing_parent(self):
        with self.assertRaises(errors.NotFoundError):
            self.client().mkdir("/A/B")
        self.assertEqual(self.count("POST"), 0)  # checked client-side, nothing was sent
        self.assertEqual(self.dev.tree(), [])

    def test_parents_one_level_per_request(self):
        self.dev.add_dir("/A")
        self.assertIs(self.client().mkdir("/A/B/C/D", parents=True), True)
        self.assertTrue(self.dev.exists("/A/B/C/D"))
        self.assertEqual(self.count("POST", "/mkdir"), 3)
        self.assertIs(self.client().mkdir("/A/B/C/D", parents=True, exist_ok=True), False)

    def test_protected_names(self):
        for path in ("/.hidden", "/XTCache"):
            with self.assertRaises(errors.XPointError) as ctx:
                self.client().mkdir(path)
            self.assertIsInstance(ctx.exception, (errors.ProtectedPathError, errors.UsageError))
        self.assertEqual(self.dev.tree(), [])

    def test_device_error_mapping(self):
        self.dev.fail_next("POST", "/mkdir", 400, "Folder already exists")
        with self.assertRaises(errors.AlreadyExistsError):
            self.client().mkdir("/Race")
        self.dev.fail_next("POST", "/mkdir", 500, "Failed to create folder")
        with self.assertRaises(errors.DeviceError) as ctx:
            self.client().mkdir("/Broken")
        self.assertEqual(type(ctx.exception), errors.DeviceError)
        self.assertEqual(ctx.exception.status, 500)
        self.assertEqual(ctx.exception.device_message, "Failed to create folder")


class Delete(support.MockCase):
    def test_file_and_empty_folder(self):
        self.dev.add_file("/Books/a.epub", b"x")
        c = self.client()
        self.assertIsNone(c.delete("/Books/a.epub"))
        self.assertFalse(self.dev.exists("/Books/a.epub"))
        c.delete("/Books")
        self.assertEqual(self.dev.tree(), [])
        self.assertEqual(self.count("POST", "/delete"), 2)

    def test_non_empty_folder(self):
        self.dev.add_file("/Books/a.epub", b"x")
        with self.assertRaises(errors.DirectoryNotEmptyError) as ctx:
            self.client().delete("/Books")
        self.assertEqual(ctx.exception.status, 500)
        self.assertTrue(self.dev.exists("/Books/a.epub"))

    def test_folder_with_only_hidden_content_is_not_empty(self):
        self.dev.add_file("/Books/.hidden", b"x")
        self.assertEqual(self.client().list_dir("/Books"), [])
        with self.assertRaises(errors.DirectoryNotEmptyError):
            self.client().delete("/Books")

    def test_missing(self):
        with self.assertRaises(errors.NotFoundError):
            self.client().delete("/nope.txt")

    def test_root_is_refused_client_side(self):
        for root in ("/", ""):
            with self.assertRaises(errors.UsageError):
                self.client().delete(root)
        self.assertEqual(self.dev.requests, [])

    def test_reason_mapping(self):
        self.dev.add_file("/x", b"x")
        cases = (
            ("protected file", errors.ProtectedPathError),
            ("cannot delete root", errors.ProtectedPathError),
            ("not found", errors.NotFoundError),
            ("folder not empty", errors.DirectoryNotEmptyError),
            ("deletion failed", errors.DeviceError),
        )
        for reason, expected in cases:
            self.dev.fail_next("POST", "/delete", 500, "Failed to delete some items: /x (%s); " % reason)
            with self.assertRaises(expected, msg=reason) as ctx:
                self.client().delete("/x")
            self.assertEqual(ctx.exception.status, 500)
            if expected is errors.DeviceError:
                self.assertEqual(type(ctx.exception), errors.DeviceError)

    def test_never_retried(self):
        self.dev.add_file("/x", b"x")
        self.dev.fail_next("POST", "/delete", 0)
        with self.assertRaises(errors.XPointError):
            self.client().delete("/x")
        self.assertEqual(self.count("POST", "/delete"), 1)


class RenameMove(support.MockCase):
    def setUp(self):
        super().setUp()
        self.dev.add_file("/Books/a.epub", b"AAA")
        self.dev.add_file("/Books/b.epub", b"BBB")
        self.dev.add_file("/Other/a.epub", b"other")
        self.dev.add_dir("/Dest")

    def test_rename(self):
        self.assertEqual(self.client().rename("/Books/a.epub", "new name.epub"), "/Books/new name.epub")
        self.assertEqual(self.dev.read_file("/Books/new name.epub"), b"AAA")
        self.assertFalse(self.dev.exists("/Books/a.epub"))
        self.assertEqual(self.count("POST", "/rename"), 1)

    def test_rename_errors(self):
        c = self.client()
        with self.assertRaises(errors.AlreadyExistsError) as ctx:
            c.rename("/Books/a.epub", "b.epub")
        self.assertEqual(self.dev.read_file("/Books/b.epub"), b"BBB")
        with self.assertRaises(errors.NotFoundError):
            c.rename("/Books/zz.epub", "y.epub")
        with self.assertRaises(errors.DeviceError) as ctx:
            c.rename("/Books", "Library")  # files only
        self.assertNotIsInstance(ctx.exception, (errors.NotFoundError, errors.AlreadyExistsError))
        for bad in ("x/y.epub", "a:b", ""):
            with self.assertRaises(errors.InvalidPathError, msg=bad):
                c.rename("/Books/a.epub", bad)
        self.assertEqual(self.dev.read_file("/Books/a.epub"), b"AAA")

    def test_rename_odd_name(self):
        self.assertEqual(self.client().rename("/Books/a.epub", ODD_NAME), "/Books/" + ODD_NAME)
        self.assertEqual(self.dev.read_file("/Books/" + ODD_NAME), b"AAA")

    def test_move(self):
        self.assertEqual(self.client().move("/Books/a.epub", "/Dest"), "/Dest/a.epub")
        self.assertEqual(self.dev.read_file("/Dest/a.epub"), b"AAA")
        self.assertFalse(self.dev.exists("/Books/a.epub"))
        self.assertEqual(self.client().move("/Books/b.epub", "/"), "/b.epub")
        self.assertTrue(self.dev.exists("/b.epub"))

    def test_move_errors(self):
        c = self.client()
        with self.assertRaises(errors.AlreadyExistsError):
            c.move("/Books/a.epub", "/Other")
        self.assertEqual(self.dev.read_file("/Other/a.epub"), b"other")
        with self.assertRaises(errors.NotFoundError):
            c.move("/Books/a.epub", "/Nowhere")
        with self.assertRaises(errors.NotFoundError):
            c.move("/Books/zz.epub", "/Dest")
        with self.assertRaises(errors.DeviceError) as ctx:
            c.move("/Books", "/Dest")
        self.assertNotIsInstance(ctx.exception, (errors.NotFoundError, errors.AlreadyExistsError))
        self.assertEqual(self.dev.read_file("/Books/a.epub"), b"AAA")

    def test_dav_move_renames_a_folder(self):
        self.assertIsNone(self.client().dav_move("/Books", "/Library"))
        self.assertEqual(self.dev.read_file("/Library/a.epub"), b"AAA")
        self.assertFalse(self.dev.exists("/Books"))
        self.assertEqual(self.count("MOVE", "/Books"), 1)

    def test_dav_move_moves_and_renames_a_file_in_one_step(self):
        self.client().dav_move("/Books/a.epub", "/Dest/renamed.epub")
        self.assertEqual(self.dev.read_file("/Dest/renamed.epub"), b"AAA")

    def test_dav_move_always_sends_overwrite_f(self):
        with self.assertRaises(errors.AlreadyExistsError) as ctx:
            self.client().dav_move("/Books/a.epub", "/Books/b.epub")
        self.assertEqual(ctx.exception.status, 412)
        self.assertEqual(self.dev.read_file("/Books/b.epub"), b"BBB")
        self.assertEqual(self.dev.read_file("/Books/a.epub"), b"AAA")
        moves = [h for (m, _p, h) in self.dev.request_headers if m == "MOVE"]
        self.assertEqual([h.get("overwrite") for h in moves], ["F"])
        self.assertIn("destination", moves[0])

    def test_dav_move_url_encoding(self):
        self.dev.add_file("/Odd + Dir 100%/" + ODD_NAME, b"odd")
        self.client().dav_move("/Odd + Dir 100%/" + ODD_NAME, "/Dest/C + D #2 50%.epub")
        self.assertEqual(self.dev.read_file("/Dest/C + D #2 50%.epub"), b"odd")
        self.client().dav_move("/Odd + Dir 100%", "/Dest/Plus + Space")
        self.assertTrue(self.dev.exists("/Dest/Plus + Space"))

    def test_dav_move_errors(self):
        c = self.client()
        with self.assertRaises(errors.NotFoundError):
            c.dav_move("/Nope", "/Dest/x")
        with self.assertRaises(errors.NotFoundError):  # 409 "... does not exist" (amendment 15.2)
            c.dav_move("/Books/a.epub", "/No/Parent/x.epub")
        with self.assertRaises(errors.XPointError) as ctx:
            c.dav_move("/Books/a.epub", "/.hidden.epub")
        self.assertIsInstance(ctx.exception, (errors.ProtectedPathError, errors.UsageError))
        self.assertEqual(self.dev.read_file("/Books/a.epub"), b"AAA")

    def test_status_mapping_table(self):
        cases = (
            (403, "Cannot rename protected item", errors.ProtectedPathError),
            (404, "Item not found", errors.NotFoundError),
            (409, "Target already exists", errors.AlreadyExistsError),
            (409, "Directory not empty", errors.DirectoryNotEmptyError),
            (412, "Destination exists and Overwrite is F", errors.AlreadyExistsError),
            (400, "Folder already exists", errors.AlreadyExistsError),
            (400, "Only files can be renamed", errors.DeviceError),
            (500, "Failed to rename file", errors.DeviceError),
            (503, "busy", errors.DeviceError),
        )
        for status, text, expected in cases:
            self.dev.fail_next("POST", "/rename", status, text)
            with self.assertRaises(expected, msg=(status, text)) as ctx:
                self.client().rename("/Books/a.epub", "z.epub")
            exc = ctx.exception
            if expected is errors.DeviceError:
                self.assertEqual(type(exc), errors.DeviceError, (status, text))
            self.assertEqual(exc.status, status)
            self.assertEqual(exc.device_message, text)
            self.assertEqual(exc.exit_code, 4)
            self.assertTrue(str(exc))


class Settings(support.MockCase):
    def test_get_all(self):
        settings = self.client().get_settings()
        self.assertTrue(all(isinstance(s, Setting) for s in settings))
        by_key = {s.key: s for s in settings}
        self.assertEqual(set(by_key), {"sleepScreen", "showHiddenFiles", "sleepTimeoutMinutes",
                                       "koServerUrl", "koPassword", "invertButtons"})
        enum = by_key["sleepScreen"]
        self.assertEqual((enum.type, enum.value, enum.options, enum.name, enum.category),
                         ("enum", 0, ["Dark", "Light", "Custom", "Cover"], "Sleep Screen", "Display"))
        self.assertEqual(enum.display_value(), "Dark")
        toggle = by_key["showHiddenFiles"]
        self.assertEqual((toggle.type, toggle.value, toggle.options), ("toggle", 0, None))
        self.assertEqual(toggle.display_value(), "off")
        self.assertEqual(by_key["invertButtons"].display_value(), "on")
        self.assertIsNone(by_key["invertButtons"].category)
        value = by_key["sleepTimeoutMinutes"]
        self.assertEqual((value.type, value.value, value.min, value.max, value.step), ("value", 10, 1, 30, 1))
        self.assertEqual(value.display_value(), "10")
        string = by_key["koServerUrl"]
        self.assertEqual((string.type, string.value, string.has_password), ("string", "https://example.org", None))
        self.assertEqual(string.display_value(), "https://example.org")
        secret = by_key["koPassword"]
        self.assertEqual((secret.type, secret.value, secret.has_password), ("string", None, True))
        self.assertEqual(secret.display_value(), "(set)")
        json.dumps([s.to_dict() for s in settings])
        self.assertEqual(enum.to_dict()["key"], "sleepScreen")

    def test_secret_not_set(self):
        for setting in self.dev.settings:
            if setting["key"] == "koPassword":
                setting["hasPassword"] = False
        secret = {s.key: s for s in self.client().get_settings()}["koPassword"]
        self.assertEqual(secret.display_value(), "(not set)")

    def test_keys_filter(self):
        got = self.client().get_settings(["sleepScreen", "koServerUrl", "noSuchKey"])
        self.assertEqual(sorted(s.key for s in got), ["koServerUrl", "sleepScreen"])
        target = [p for (m, p) in self.dev.requests if m == "GET"][0]
        self.assertTrue(target.startswith("/api/settings?keys="), target)

    def test_set_returns_applied_count(self):
        c = self.client()
        self.assertEqual(c.set_settings({"sleepTimeoutMinutes": 15}), 1)
        self.assertEqual(c.set_settings({"sleepScreen": 2, "showHiddenFiles": 1, "koServerUrl": "http://kosync.lan"}), 3)
        by_key = {s.key: s for s in c.get_settings()}
        self.assertEqual(by_key["sleepTimeoutMinutes"].value, 15)
        self.assertEqual(by_key["sleepScreen"].display_value(), "Custom")
        self.assertEqual(by_key["showHiddenFiles"].value, 1)
        self.assertEqual(by_key["koServerUrl"].value, "http://kosync.lan")
        self.assertEqual(self.dev.settings_posts[0], {"sleepTimeoutMinutes": 15})
        post_headers = [h for (m, _p, h) in self.dev.request_headers if m == "POST"]
        self.assertTrue(all(h["content-type"].startswith("application/json") for h in post_headers))

    def test_device_silently_ignores_bad_values(self):
        c = self.client()
        self.assertEqual(c.set_settings({"sleepTimeoutMinutes": 99}), 0)
        self.assertEqual(c.set_settings({"sleepScreen": 9}), 0)
        self.assertEqual(c.set_settings({"noSuchKey": 1}), 0)
        self.assertEqual(c.set_settings({"sleepTimeoutMinutes": 20, "noSuchKey": 1}), 1)

    def test_string_too_long_is_a_device_error(self):
        with self.assertRaises(errors.DeviceError) as ctx:
            self.client().set_settings({"koServerUrl": "x" * 100, "sleepScreen": 1})
        self.assertEqual(ctx.exception.status, 400)
        self.assertIn("at most 64 bytes", ctx.exception.device_message)
        self.assertEqual({s.key: s for s in self.client().get_settings()}["sleepScreen"].value, 0)

    def test_secret_can_be_set(self):
        self.assertEqual(self.client().set_settings({"koPassword": "hunter2"}), 1)
        self.assertEqual(self.dev.secrets["koPassword"], "hunter2")
        secret = {s.key: s for s in self.client().get_settings()}["koPassword"]
        self.assertIsNone(secret.value)


class LowLevelAndTransport(support.MockCase):
    def test_request_returns_status_headers_body_and_never_raises_for_status(self):
        c = self.client()
        status, headers, body = c.request("POST", "/nope")
        self.assertEqual((status, body), (404, b"404 Not Found\n\nURI: /nope\n"))
        self.assertEqual(headers["content-type"], "text/plain")
        status, headers, body = c.request("OPTIONS", "/")
        self.assertEqual((status, headers["dav"]), (200, "1"))

    def test_request_encodes_query_values(self):
        self.dev.add_file("/A & B/x.txt", b"x")
        status, _headers, body = self.client().request("GET", "/api/files", query={"path": "/A & B"})
        self.assertEqual(status, 200)
        self.assertEqual([e["name"] for e in json.loads(body)], ["x.txt"])
        self.assertEqual(self.dev.requests[-1], ("GET", "/api/files?path=%2FA%20%26%20B"))

    def test_request_with_body_and_headers(self):
        status, _h, body = self.client().request(
            "POST", "/mkdir", body=b"name=Raw&path=%2F",
            headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual((status, body), (200, b"Folder created: Raw"))

    def test_request_unreachable(self):
        c = DeviceClient("127.0.0.1", port=support.free_port(), retries=0)
        with self.assertRaises(errors.DeviceUnreachableError):
            c.request("GET", "/api/status")

    def test_every_request_closes_the_connection_and_identifies_itself(self):
        c = self.client()
        local = self.write_local("a.txt", b"hello")
        c.status()
        c.mkdir("/Books")
        c.upload_file(local, "/Books")
        c.list_dir("/Books")
        c.rename("/Books/a.txt", "b.txt")
        c.dav_move("/Books/b.txt", "/c.txt")
        c.download("/c.txt", self.tmp / "back.txt")
        c.get_settings()
        c.set_settings({"sleepScreen": 1})
        c.delete("/c.txt")
        self.assertGreaterEqual(len(self.dev.request_headers), 10)
        for method, path, headers in self.dev.request_headers:
            where = "%s %s" % (method, path)
            self.assertEqual(headers.get("connection", "").lower(), "close", where)
            self.assertTrue(headers.get("user-agent", "").startswith("xpoint/"), where)
            self.assertNotIn("expect", headers, where)
            self.assertNotIn("authorization", headers, where)
        self.assertEqual(self.dev.max_concurrency, 1)

    def test_get_is_retried_after_connection_errors(self):
        self.dev.fail_next("GET", "/api/status", 0, times=2)
        self.assertEqual(self.client().status().version, "2.1.0")
        self.assertEqual(self.count("GET", "/api/status"), 3)

    def test_get_retries_are_bounded(self):
        self.dev.fail_next("GET", "/api/status", 0, times=10)
        with self.assertRaises(errors.XPointError):
            self.client().status()
        self.assertEqual(self.count("GET", "/api/status"), 3)  # 1 try + 2 retries
        self.dev.clear_requests()
        with self.assertRaises(errors.XPointError):
            self.client(retries=0).status()
        self.assertEqual(self.count("GET", "/api/status"), 1)

    def test_listing_and_settings_gets_are_retried(self):
        self.dev.add_dir("/Books")
        self.dev.fail_next("GET", "/api/files", 0, times=1)
        self.assertEqual(self.client().list_dir("/"), self.client().list_dir("/"))
        self.dev.fail_next("GET", "/api/settings", 0, times=1)
        self.assertEqual(len(self.client().get_settings()), 6)

    def test_http_errors_are_not_retried(self):
        self.dev.fail_next("GET", "/api/settings", 500, "boom", times=5)
        with self.assertRaises(errors.DeviceError):
            self.client().get_settings()
        self.assertEqual(self.count("GET", "/api/settings"), 1)

    def test_writes_and_transfers_are_never_retried(self):
        self.dev.add_file("/Books/a.txt", b"A")
        local = self.write_local("up.txt", b"hello")
        c = self.client()
        attempts = (
            ("POST", "/mkdir", lambda: c.mkdir("/New")),
            ("POST", "/rename", lambda: c.rename("/Books/a.txt", "b.txt")),
            ("POST", "/move", lambda: c.move("/Books/a.txt", "/")),
            ("POST", "/api/settings", lambda: c.set_settings({"sleepScreen": 1})),
            ("MOVE", "/Books", lambda: c.dav_move("/Books/a.txt", "/Books/c.txt")),
            ("GET", "/download", lambda: c.download("/Books/a.txt", self.tmp / "dl.txt")),
            ("POST", "/upload", lambda: c.upload_file(local, "/Books")),
        )
        for method, prefix, call in attempts:
            self.dev.clear_requests()
            self.dev.fail_next(method, prefix, 0, times=5)
            with self.assertRaises(errors.XPointError, msg=prefix):
                call()
            self.assertEqual(self.count(method, prefix), 1, prefix)
            self.dev._faults.clear()
        self.assertEqual(self.dev.read_file("/Books/a.txt"), b"A")
        self.assertFalse((self.tmp / "dl.txt").exists())

    def test_timeout_on_a_silent_peer_is_reported_as_an_xpoint_error(self):
        import socket
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen(4)  # accepts at TCP level, never answers
        c = DeviceClient("127.0.0.1", port=listener.getsockname()[1], timeout=0.3, retries=0)
        with self.assertRaises(errors.XPointError) as ctx:
            c.status()
        self.assertIn(ctx.exception.exit_code, (3, 5))


class Constants(unittest.TestCase):
    def test_timeouts(self):
        self.assertEqual(client_mod.DEFAULT_TIMEOUT, 10.0)
        self.assertEqual(client_mod.LIST_TIMEOUT, 30.0)
        self.assertEqual(client_mod.TRANSFER_TIMEOUT, 60.0)


if __name__ == "__main__":
    unittest.main()
