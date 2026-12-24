"""Checks the fake device itself against docs/device-api.md, using only
http.client and raw sockets, so the mock is trustworthy independently of
the xpoint client it is used to test."""
from __future__ import annotations

import http.client
import json
import socket
import unittest
import urllib.parse
import xml.dom.minidom

try:
    from tests import support
except ImportError:  # run as: python -m unittest discover -s tests
    import support


class RawCase(support.MockCase):
    check_protocol = False  # these tests poke the mock with deliberately odd requests

    def raw(self, method, target, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.dev.port, timeout=5)
        try:
            conn.request(method, target, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
        finally:
            conn.close()

    def form(self, target, **fields):
        return self.raw("POST", target, urllib.parse.urlencode(fields),
                        {"Content-Type": "application/x-www-form-urlencoded"})

    def multipart(self, target, filename, data, extra_fields=None):
        boundary = "----testboundary"
        parts = []
        for key, value in (extra_fields or {}).items():
            parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                          % (boundary, key, value)).encode())
        if filename is not None:
            parts.append(("--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"%s\"\r\n"
                          "Content-Type: application/octet-stream\r\n\r\n" % (boundary, filename)).encode()
                         + data + b"\r\n")
        parts.append(("--%s--\r\n" % boundary).encode())
        return self.raw("POST", target, b"".join(parts),
                        {"Content-Type": "multipart/form-data; boundary=" + boundary})


class RoutingAndStatus(RawCase):
    def test_status_has_all_twelve_fields(self):
        status, headers, body = self.raw("GET", "/api/status")
        self.assertEqual(status, 200)
        self.assertIn("content-length", headers)
        doc = json.loads(body)
        self.assertEqual(sorted(doc), sorted([
            "version", "firmwareFamily", "pluginApi", "pluginCapabilities", "ip", "mode",
            "rssi", "freeHeap", "uptime", "embeddedFonts", "device", "serial"]))
        self.assertEqual(doc["version"], "2.1.0")
        self.assertEqual(doc["serial"], "Not found")

    def test_unknown_post_gets_plain_404(self):
        status, headers, body = self.raw("POST", "/nope")
        self.assertEqual(status, 404)
        self.assertEqual(body, b"404 Not Found\n\nURI: /nope\n")

    def test_unknown_get_falls_through_to_webdav(self):
        self.dev.add_file("/Books/a.txt", b"hello")
        self.assertEqual(self.raw("GET", "/Books/a.txt")[2], b"hello")
        self.assertEqual(self.raw("GET", "/Books/missing.txt")[0], 404)

    def test_route_table_shadows_sd_paths(self):
        self.dev.add_file("/files", b"sd card file")
        status, _h, body = self.raw("GET", "/files")
        self.assertEqual(status, 200)
        self.assertNotEqual(body, b"sd card file")


class Listing(RawCase):
    def test_chunked_array_and_fields(self):
        self.dev.add_file("/Books/My Book.epub", b"12345")
        self.dev.add_dir("/Books/Notes")
        status, headers, body = self.raw("GET", "/api/files?path=%2FBooks")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("transfer-encoding"), "chunked")
        self.assertNotIn("content-length", headers)
        entries = {e["name"]: e for e in json.loads(body)}
        self.assertEqual(entries["My Book.epub"],
                         {"name": "My Book.epub", "size": 5, "isDirectory": False, "isEpub": True})
        self.assertEqual(entries["Notes"],
                         {"name": "Notes", "size": 0, "isDirectory": True, "isEpub": False})

    def test_missing_folder_and_file_give_200_empty(self):
        self.dev.add_file("/a.txt", b"x")
        for target in ("/api/files?path=/nope", "/api/files?path=/a.txt"):
            status, _h, body = self.raw("GET", target)
            self.assertEqual((status, json.loads(body)), (200, []))

    def test_hidden_rules(self):
        self.dev.add_file("/.hidden", b"x")
        self.dev.add_dir("/XTCache")
        self.dev.add_dir("/System Volume Information")
        self.dev.add_file("/seen.txt", b"x")
        names = [e["name"] for e in json.loads(self.raw("GET", "/api/files")[2])]
        self.assertEqual(names, ["seen.txt"])
        self.raw("POST", "/api/settings", json.dumps({"showHiddenFiles": 1}),
                 {"Content-Type": "application/json"})
        names = sorted(e["name"] for e in json.loads(self.raw("GET", "/api/files")[2]))
        self.assertEqual(names, [".hidden", "seen.txt"])

    def test_case_insensitive_and_dotdot(self):
        self.dev.add_file("/Books/a.txt", b"x")
        self.assertEqual(len(json.loads(self.raw("GET", "/api/files?path=/BOOKS")[2])), 1)
        # '..' never climbs above the card root
        self.dev.add_file("/top.txt", b"x")
        names = [e["name"] for e in json.loads(self.raw("GET", "/api/files?path=/../../..")[2])]
        self.assertEqual(sorted(names), ["Books", "top.txt"])


class Download(RawCase):
    def test_success_headers(self):
        self.dev.add_file("/Books/b.epub", b"E" * 9000)
        status, headers, body = self.raw("GET", "/download?path=/Books/b.epub")
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-length"], "9000")
        self.assertEqual(headers["content-type"], "application/epub+zip")
        self.assertEqual(headers["content-disposition"], 'attachment; filename="b.epub"')
        self.assertEqual(body, b"E" * 9000)
        self.dev.add_file("/n.txt", b"t")
        self.assertEqual(self.raw("GET", "/download?path=/n.txt")[1]["content-type"],
                         "application/octet-stream")

    def test_error_table(self):
        self.dev.add_dir("/Books")
        self.dev.add_file("/.hid", b"x")
        self.dev.add_file("/.crosspoint/wifi.json", b"{}")
        self.dev.add_file("/.dir/inner.txt", b"inner")
        self.dev.add_dir("/XTCache")
        cases = [
            ("/download", 400, b"Missing path"),
            ("/download?path=/", 400, b"Invalid path"),
            ("/download?path=/.hid", 403, b"Cannot access system files"),
            ("/download?path=/.CrossPoint/WIFI.json", 403, b"Cannot access system files"),
            ("/download?path=/XTCache", 403, b"Cannot access protected items"),
            ("/download?path=/nope.txt", 404, b"Item not found"),
            ("/download?path=/Books", 400, b"Path is a directory"),
        ]
        for target, status, text in cases:
            got = self.raw("GET", target)
            self.assertEqual((got[0], got[2]), (status, text), target)
        # files inside a dot-folder are downloadable
        self.assertEqual(self.raw("GET", "/download?path=/.dir/inner.txt")[2], b"inner")

    def test_truncation(self):
        self.dev.add_file("/big.bin", b"B" * 50000)
        self.dev.truncate_next_download(1000)
        conn = http.client.HTTPConnection("127.0.0.1", self.dev.port, timeout=5)
        conn.request("GET", "/download?path=/big.bin")
        resp = conn.getresponse()
        self.assertEqual(resp.getheader("Content-Length"), "50000")
        with self.assertRaises(http.client.IncompleteRead):
            resp.read()
        conn.close()


class Upload(RawCase):
    def test_success_and_errors_are_400(self):
        self.dev.add_dir("/Books")
        status, _h, body = self.multipart("/upload?path=/Books", "a.epub", b"DATA")
        self.assertEqual((status, body), (200, b"File uploaded successfully: a.epub"))
        self.assertEqual(self.dev.read_file("/Books/a.epub"), b"DATA")

        got = self.multipart("/upload?path=/Books", "a.epub", b"NEW")
        self.assertEqual((got[0], got[2]), (400, b"File already exists: a.epub"))
        self.assertEqual(self.dev.read_file("/Books/a.epub"), b"DATA")

        got = self.multipart("/upload?path=/Books&overwrite=1", "a.epub", b"NEW")
        self.assertEqual(got[0], 200)
        self.assertEqual(self.dev.read_file("/Books/a.epub"), b"NEW")
        self.assertEqual(self.dev.staged_paths, ["a.epub.part"])
        self.assertFalse(self.dev.exists("/Books/a.epub.part"))

        got = self.multipart("/upload?path=/Books&overwrite=yes", "a.epub", b"X")
        self.assertEqual(got[0], 400)  # only exactly 1 or true

        self.dev.add_dir("/Books/folder")
        got = self.multipart("/upload?path=/Books&overwrite=true", "folder", b"X")
        self.assertEqual((got[0], got[2]), (400, b"A folder with this name already exists: folder"))

        got = self.multipart("/upload?path=/Missing", "a.epub", b"X")
        self.assertEqual((got[0], got[2]), (400, b"Failed to create file on SD card"))

        got = self.multipart("/upload?path=/.crosspoint", "wifi.json", b"X")
        self.assertEqual((got[0], got[2]), (400, b"Cannot write protected items"))

        got = self.multipart("/upload", "..", b"X")
        self.assertEqual((got[0], got[2]), (400, b"Invalid file name"))

        got = self.multipart("/upload", None, b"")
        self.assertEqual((got[0], got[2]), (400, b"Unknown error during upload"))

        self.dev.set_disk_full(True)
        got = self.multipart("/upload", "full.bin", b"X")
        self.assertEqual((got[0], got[2]), (400, b"Failed to write to SD card - disk may be full"))
        self.assertFalse(self.dev.exists("/full.bin"))

    def test_path_in_form_body_is_ignored(self):
        self.dev.add_dir("/Books")
        self.multipart("/upload", "a.txt", b"X", extra_fields={"path": "/Books"})
        self.assertTrue(self.dev.exists("/a.txt"))
        self.assertFalse(self.dev.exists("/Books/a.txt"))

    def test_dot_names_may_be_uploaded(self):
        self.assertEqual(self.multipart("/upload", ".hidden", b"X")[0], 200)


class Changes(RawCase):
    def test_mkdir(self):
        self.assertEqual(self.form("/mkdir", name="New", path="/")[::2], (200, b"Folder created: New"))
        self.assertTrue(self.dev.exists("/New"))
        self.assertEqual(self.form("/mkdir", name="NEW")[::2], (400, b"Folder already exists"))
        self.assertEqual(self.form("/mkdir", path="/")[::2], (400, b"Missing folder name"))
        self.assertEqual(self.form("/mkdir", name="")[::2], (400, b"Folder name cannot be empty"))
        self.assertEqual(self.form("/mkdir", name="a/b")[::2], (400, b"Invalid folder name"))
        self.assertEqual(self.form("/mkdir", name=".x")[::2], (403, b"Cannot create protected item"))
        self.assertEqual(self.form("/mkdir", name="XTCache")[::2], (403, b"Cannot create protected item"))
        # multipart fields are accepted too (what the web UI sends)
        self.assertEqual(self.multipart("/mkdir", None, b"", {"name": "Viaform", "path": "/New"})[0], 200)
        self.assertTrue(self.dev.exists("/New/Viaform"))

    def test_rename(self):
        self.dev.add_file("/Books/a.txt", b"A")
        self.dev.add_file("/Books/b.txt", b"B")
        self.dev.add_dir("/Books/Dir")
        f = self.form
        self.assertEqual(f("/rename", path="/Books/a.txt")[::2], (400, b"Missing path or new name"))
        self.assertEqual(f("/rename", path="/", name="x")[::2], (400, b"Invalid path"))
        self.assertEqual(f("/rename", path="/Books/a.txt", name="  ")[::2], (400, b"New name cannot be empty"))
        self.assertEqual(f("/rename", path="/Books/a.txt", name="x/y")[::2], (400, b"Invalid file name"))
        self.assertEqual(f("/rename", path="/Books/a.txt", name=".x")[::2], (403, b"Cannot rename to protected name"))
        self.assertEqual(f("/rename", path="/Books/zz.txt", name="x")[::2], (404, b"Item not found"))
        self.assertEqual(f("/rename", path="/Books/Dir", name="x")[::2], (400, b"Only files can be renamed"))
        self.assertEqual(f("/rename", path="/Books/a.txt", name="b.txt")[::2], (409, b"Target already exists"))
        self.assertEqual(f("/rename", path="/Books/a.txt", name="a.txt")[::2], (200, b"Name unchanged"))
        self.assertEqual(f("/rename", path="/Books/a.txt", name=" c.txt ")[::2], (200, b"Renamed successfully"))
        self.assertEqual(self.dev.read_file("/Books/c.txt"), b"A")
        self.assertFalse(self.dev.exists("/Books/a.txt"))

    def test_rename_that_only_changes_letter_case_is_refused(self):
        """Issue #26: the firmware asks the card, which finds the file itself."""
        self.dev.add_file("/Books/a.txt", b"A")
        f = self.form
        self.assertEqual(f("/rename", path="/Books/a.txt", name="A.txt")[::2], (409, b"Target already exists"))
        self.assertEqual(f("/rename", path="/Books/a.txt", name="A.TXT")[::2], (409, b"Target already exists"))
        self.assertEqual(f("/rename", path="/BOOKS/A.TXT", name="a.txt")[::2], (200, b"Name unchanged"))
        self.assertEqual([p.name for p in (self.dev.root / "Books").iterdir()], ["a.txt"])
        self.assertEqual(self.dev.read_file("/Books/a.txt"), b"A")

    def test_move(self):
        self.dev.add_file("/Books/a.txt", b"A")
        self.dev.add_file("/Other/a.txt", b"other")
        self.dev.add_file("/plain.txt", b"p")
        self.dev.add_dir("/Dest")
        f = self.form
        self.assertEqual(f("/move", path="/Books/a.txt")[::2], (400, b"Missing path or destination"))
        self.assertEqual(f("/move", path="/Books/zz", dest="/Dest")[::2], (404, b"Item not found"))
        self.assertEqual(f("/move", path="/Books", dest="/Dest")[::2], (400, b"Only files can be moved"))
        self.assertEqual(f("/move", path="/Books/a.txt", dest="/Nope")[::2], (404, b"Destination not found"))
        self.assertEqual(f("/move", path="/Books/a.txt", dest="/plain.txt")[::2], (400, b"Destination is not a folder"))
        self.assertEqual(f("/move", path="/Books/a.txt", dest="/Books")[::2], (200, b"Already in destination"))
        self.assertEqual(f("/move", path="/Books/a.txt", dest="/Other")[::2], (409, b"Target already exists"))
        self.assertEqual(f("/move", path="/Books/a.txt", dest="/.x")[::2], (403, b"Cannot move into protected folder"))
        self.assertEqual(f("/move", path="/Books/a.txt", dest="/Dest")[::2], (200, b"Moved successfully"))
        self.assertEqual(self.dev.read_file("/Dest/a.txt"), b"A")

    def test_delete(self):
        self.dev.add_file("/a.txt", b"A")
        self.dev.add_file("/Full/x.txt", b"x")
        self.dev.add_dir("/Empty")
        self.dev.add_file("/.dot", b"d")
        f = self.form
        self.assertEqual(f("/delete")[::2], (400, b"Missing `path` or `paths` argument"))
        self.assertEqual(f("/delete", path="/a.txt", paths="[]")[::2],
                         (400, b"Provide either 'path' or 'paths', not both"))
        self.assertEqual(f("/delete", paths="not json")[::2], (400, b"Invalid paths format"))
        self.assertEqual(f("/delete", paths="[]")[::2], (400, b"No paths provided"))
        self.assertEqual(f("/delete", paths='{"a":1}')[::2], (400, b"No paths provided"))
        got = f("/delete", paths=json.dumps(["/a.txt", "/nope", "/Full", "/", "/XTCache"]))
        self.assertEqual(got[0], 500)
        self.assertEqual(got[2], b"Failed to delete some items: /nope (not found); /Full (folder not empty); "
                                 b"/ (cannot delete root); /XTCache (protected file); ")
        self.assertFalse(self.dev.exists("/a.txt"))  # the others were deleted
        self.assertEqual(f("/delete", path="/Empty")[::2], (200, b"All items deleted successfully"))
        self.assertEqual(f("/delete", path="/.dot")[0], 200)  # dot items can be deleted


class Settings(RawCase):
    def get(self, target="/api/settings"):
        return {s["key"]: s for s in json.loads(self.raw("GET", target)[2])}

    def post(self, doc):
        body = doc if isinstance(doc, (bytes, str)) else json.dumps(doc)
        got = self.raw("POST", "/api/settings", body, {"Content-Type": "application/json"})
        return got[0], got[2].decode()

    def test_get(self):
        settings = self.get()
        self.assertEqual({s["type"] for s in settings.values()}, {"toggle", "enum", "value", "string"})
        self.assertIn("showHiddenFiles", settings)
        self.assertIsNone(settings["koPassword"]["value"])
        self.assertTrue(settings["koPassword"]["hasPassword"])
        self.assertNotIn("category", settings["invertButtons"])
        self.assertFalse(any(k.startswith("_") for s in settings.values() for k in s))
        self.assertEqual(sorted(self.get("/api/settings?keys=sleepScreen,nope,koServerUrl")),
                         ["koServerUrl", "sleepScreen"])

    def test_post_rules(self):
        self.assertEqual(self.post({"sleepTimeoutMinutes": 15, "showHiddenFiles": 7}), (200, "Applied 2 setting(s)"))
        self.assertEqual(self.get()["showHiddenFiles"]["value"], 1)
        self.assertEqual(self.post({"sleepTimeoutMinutes": 99}), (200, "Applied 0 setting(s)"))
        self.assertEqual(self.post({"sleepScreen": 4}), (200, "Applied 0 setting(s)"))
        self.assertEqual(self.post({"sleepScreen": 3, "unknownKey": 1}), (200, "Applied 1 setting(s)"))
        self.assertEqual(self.get()["sleepTimeoutMinutes"]["value"], 15)
        self.assertEqual(self.post(""), (400, "Missing JSON body"))
        self.assertTrue(self.post("{nope")[1].startswith("Invalid JSON: "))
        status, text = self.post({"sleepScreen": 0, "koServerUrl": "x" * 65})
        self.assertEqual((status, text), (400, "Sync Server URL: at most 64 bytes, no NUL"))
        self.assertEqual(self.get()["sleepScreen"]["value"], 3)  # nothing changed


class WebDav(RawCase):
    def test_options(self):
        status, headers, _b = self.raw("OPTIONS", "/")
        self.assertEqual(status, 200)
        self.assertEqual(headers["dav"], "1")
        self.assertIn("PROPFIND", headers["allow"])

    def test_propfind(self):
        self.dev.add_file("/Books/My Book.epub", b"12345")
        self.dev.add_file("/Books/.hidden", b"x")
        status, headers, body = self.raw("PROPFIND", "/Books", headers={"Depth": "1"})
        self.assertEqual(status, 207)
        doc = xml.dom.minidom.parseString(body)
        hrefs = [n.firstChild.data for n in doc.getElementsByTagName("D:href")]
        self.assertEqual(hrefs, ["/Books/", "/Books/My%20Book.epub"])
        self.assertIn(b"<D:getcontentlength>5</D:getcontentlength>", body)
        self.assertIn(b"Thu, 01 Jan 2024 00:00:00 GMT", body)
        status, _h, body = self.raw("PROPFIND", "/Books", headers={"Depth": "0"})
        self.assertEqual(body.count(b"<D:response>"), 1)
        self.assertEqual(self.raw("PROPFIND", "/nope")[0], 404)

    def test_put_delete_mkcol_head(self):
        self.dev.add_dir("/Books")
        self.assertEqual(self.raw("PUT", "/Books/a.txt", b"one")[0], 201)
        self.assertEqual(self.raw("PUT", "/Books/a.txt", b"two!")[0], 204)
        self.assertEqual(self.dev.read_file("/Books/a.txt"), b"two!")
        self.assertEqual(self.raw("PUT", "/Nope/a.txt", b"x")[::2],
                         (500, b"Write failed - incomplete upload or disk full"))
        status, headers, body = self.raw("HEAD", "/Books/a.txt")
        self.assertEqual((status, headers["content-length"], body), (200, "4", b""))
        self.assertEqual(self.raw("GET", "/Books")[0], 405)
        self.assertEqual(self.raw("MKCOL", "/Books/Sub")[0], 201)
        self.assertEqual(self.raw("MKCOL", "/Books/Sub")[::2], (405, b"Already exists"))
        self.assertEqual(self.raw("MKCOL", "/No/Sub")[::2], (409, b"Parent directory does not exist"))
        self.assertEqual(self.raw("MKCOL", "/Books/B", b"body")[0], 415)
        self.assertEqual(self.raw("DELETE", "/Books")[::2], (409, b"Directory not empty"))
        self.assertEqual(self.raw("DELETE", "/Books/Sub")[0], 204)
        self.assertEqual(self.raw("DELETE", "/Books/Sub")[0], 404)
        self.assertEqual(self.raw("DELETE", "/")[::2], (403, b"Cannot delete root"))

    def test_move_that_only_changes_letter_case(self):
        """Issue #26: only an exactly equal path counts as "the same item"."""
        self.dev.add_file("/Books/a.txt", b"A")
        self.dev.add_file("/Dir/inner.txt", b"I")
        same = self.raw("MOVE", "/Books/a.txt", headers={"Destination": "/Books/a.txt", "Overwrite": "F"})
        self.assertEqual(same[0], 204)
        for src, dst in (("/Books/a.txt", "/Books/A.txt"), ("/Dir", "/DIR")):
            refused = self.raw("MOVE", src, headers={"Destination": dst, "Overwrite": "F"})
            self.assertEqual(refused[::2], (412, b"Destination exists and Overwrite is F"), src)
        self.assertEqual(self.dev.tree(), ["/Books/", "/Books/a.txt", "/Dir/", "/Dir/inner.txt"])
        # With the default Overwrite: T the firmware removes the "destination"
        # first, and that is the source itself. xpoint never sends this.
        lost = self.raw("MOVE", "/Books/a.txt", headers={"Destination": "/Books/A.txt"})
        self.assertEqual(lost[0], 500)
        self.assertFalse(self.dev.exists("/Books/a.txt"))

    def test_move_and_copy(self):
        self.dev.add_file("/Books/a.txt", b"A")
        self.dev.add_file("/Books/b.txt", b"B")
        self.dev.add_file("/Dir/inner.txt", b"I")
        self.assertEqual(self.raw("MOVE", "/Books/a.txt")[::2], (400, b"Missing Destination header"))
        self.assertEqual(self.raw("MOVE", "/Books/zz", headers={"Destination": "/x"})[::2],
                         (404, b"Source not found"))
        self.assertEqual(self.raw("MOVE", "/Books/a.txt", headers={"Destination": "/No/x"})[::2],
                         (409, b"Destination parent does not exist"))
        self.assertEqual(self.raw("MOVE", "/Books/a.txt",
                                  headers={"Destination": "/Books/b.txt", "Overwrite": "F"})[::2],
                         (412, b"Destination exists and Overwrite is F"))
        self.assertEqual(self.dev.read_file("/Books/b.txt"), b"B")
        # folders move too, and absolute URLs are accepted
        dest = "http://127.0.0.1:%d/Renamed%%20Dir" % self.dev.port
        self.assertEqual(self.raw("MOVE", "/Dir", headers={"Destination": dest})[0], 201)
        self.assertEqual(self.dev.read_file("/Renamed Dir/inner.txt"), b"I")
        # Overwrite defaults to T: the destination is replaced
        self.assertEqual(self.raw("MOVE", "/Books/a.txt", headers={"Destination": "/Books/b.txt"})[0], 204)
        self.assertEqual(self.dev.read_file("/Books/b.txt"), b"A")
        self.assertEqual(self.raw("COPY", "/Books/b.txt", headers={"Destination": "/Books/c.txt"})[0], 201)
        self.assertEqual(self.dev.read_file("/Books/c.txt"), b"A")
        self.assertEqual(self.raw("COPY", "/Books", headers={"Destination": "/B2"})[::2],
                         (403, b"Cannot copy directories"))

    def test_protected_components_are_403(self):
        self.dev.add_file("/.dot/a.txt", b"x")
        for method in ("GET", "HEAD", "PROPFIND", "DELETE", "MKCOL", "LOCK"):
            self.assertEqual(self.raw(method, "/.dot/a.txt")[0], 403, method)
        self.assertEqual(self.raw("PUT", "/XTCache/a", b"x")[0], 403)
        self.assertEqual(self.raw("MOVE", "/x", headers={"Destination": "/.dot/y"})[0], 403)

    def test_lock_unlock_are_dummies(self):
        status, _h, body = self.raw("LOCK", "/a.txt")
        self.assertEqual(status, 200)
        self.assertIn(b"urn:uuid:dummy-lock-token", body)
        self.assertEqual(self.raw("UNLOCK", "/a.txt")[0], 204)


class FaultsAndConcurrency(RawCase):
    def test_fail_next_and_reset(self):
        self.dev.fail_next("GET", "/api/status", 503, "busy")
        self.assertEqual(self.raw("GET", "/api/status")[::2], (503, b"busy"))
        self.assertEqual(self.raw("GET", "/api/status")[0], 200)
        self.dev.fail_next("GET", "/api/status", 0)
        with self.assertRaises((ConnectionError, http.client.HTTPException)):
            self.raw("GET", "/api/status")

    def test_requests_are_recorded_in_order(self):
        self.raw("GET", "/api/status")
        self.form("/mkdir", name="A")
        self.assertEqual(self.dev.requests, [("GET", "/api/status"), ("POST", "/mkdir")])
        self.assertEqual(self.dev.changing_requests(), [("POST", "/mkdir")])
        self.assertEqual(self.dev.max_concurrency, 1)

    def test_protocol_violations_are_noticed(self):
        self.assertEqual(self.dev.protocol_violations, [])
        self.raw("POST", "/mkdir", b"4\r\nname\r\n0\r\n\r\n", {"Transfer-Encoding": "chunked"})
        self.raw("POST", "/upload", b"--b\r\nContent-Disposition: form-data; name=\"file\"; "
                                    b"filename=\"a.txt\"\r\n\r\nDATA\r\n--b--\r\nEXTRA",
                 {"Content-Type": "multipart/form-data; boundary=b", "Expect": "100-continue"})
        text = " | ".join(self.dev.protocol_violations)
        self.assertIn("chunked request body", text)
        self.assertIn("Expect header sent", text)
        self.assertIn("closing boundary", text)

    def test_parallel_requests_are_noticed_and_served_one_at_a_time(self):
        import threading
        import time
        # A: a POST whose body is only half sent, so the device is busy with it.
        first = socket.create_connection(("127.0.0.1", self.dev.port), timeout=5)
        self.addCleanup(first.close)
        first.sendall(b"POST /mkdir HTTP/1.1\r\nHost: x\r\nContent-Length: 8\r\n"
                      b"Content-Type: application/x-www-form-urlencoded\r\n\r\nname")
        deadline = time.monotonic() + 5
        while not self.dev.requests and time.monotonic() < deadline:
            threading.Event().wait(0.005)
        # B: arrives meanwhile and has to wait its turn.
        second = []
        thread = threading.Thread(target=lambda: second.append(self.raw("GET", "/api/status")[0]))
        thread.start()
        while self.dev.max_concurrency < 2 and time.monotonic() < deadline:
            threading.Event().wait(0.005)
        self.assertEqual(self.dev.max_concurrency, 2)
        self.assertEqual(second, [])            # not served while A is in progress
        self.assertEqual(self.dev.requests, [("POST", "/mkdir")])
        first.sendall(b"=New")
        reply = b""
        while b"Folder created: New" not in reply:
            piece = first.recv(4096)
            if not piece:
                break
            reply += piece
        self.assertIn(b"Folder created: New", reply)
        thread.join(5)
        self.assertEqual(second, [200])
        self.assertEqual(self.dev.requests, [("POST", "/mkdir"), ("GET", "/api/status")])

    def test_sequential_requests_never_count_as_overlapping(self):
        self.dev.add_file("/big.bin", b"x" * 100000)
        for _ in range(60):
            self.raw("GET", "/api/status")
            self.raw("GET", "/api/files")
            self.raw("GET", "/download?path=/big.bin")
        self.assertEqual(self.dev.max_concurrency, 1)

    def test_udp_only_answers_exact_hello(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(sock.close)
        sock.settimeout(0.1)
        for payload in (b"hello\n", b"HELLO", b"hello\x00", b"hi"):
            sock.sendto(payload, ("127.0.0.1", self.dev.udp_port))
            with self.assertRaises(socket.timeout):
                sock.recvfrom(100)
        sock.settimeout(2)
        sock.sendto(b"hello", ("127.0.0.1", self.dev.udp_port))
        data, addr = sock.recvfrom(100)
        self.assertEqual(data.decode(), "crosspoint (on CrossPoint-Reader-A1B2C3D4E5F6);81")

    def test_stop_removes_the_temp_card(self):
        dev = support.MockDevice().start()
        root = dev.root
        self.assertTrue(root.is_dir())
        dev.stop()
        self.assertFalse(root.exists())


if __name__ == "__main__":
    unittest.main()
