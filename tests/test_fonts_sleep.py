"""The fonts and sleep commands, and the fixes found on a real reader (firmware 2.0.0)."""
from __future__ import annotations

import os
import struct
import unittest

import support
from xpoint import client

CPFONT = b"CPFONT\0\0" + b"\x04\x00\x01\x00" + b"x" * 200


def bmp(width=480, height=800, depth=1, compression=0, size=64):
    header = b"BM" + struct.pack("<IHHI", 62 + size, 0, 0, 62)
    info = struct.pack("<IiiHHIIiiII", 40, width, height, 1, depth, compression, size, 2835, 2835, 2, 2)
    return header + info + b"\x00" * 8 + b"\x55" * size


class Case(support.MockCase):
    def j(self, *argv, **kwargs):
        result = self.cli("--json", *argv, **kwargs)
        return result, result.json()

    def local(self, name, data):
        path = os.path.join(self.tmp, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(data)
        return path

    def setUp(self):
        super().setUp()
        self.tmp = str(self.tmp)
        self.dev.add_file("/Books/a.epub", b"book")
        self.books = [p for p in self.dev.tree() if p.startswith("/Books")]

    def tearDown(self):
        self.assertEqual([p for p in self.dev.tree() if p.startswith("/Books")], self.books,
                         "books must never be touched by fonts or sleep")
        self.assertEqual(self.dev.read_file("/Books/a.epub"), b"book")
        super().tearDown()

    def changes(self):
        return self.dev.changing_requests()


class Checks(unittest.TestCase):
    def test_font_family_names(self):
        self.assertIsNone(client.font_family_problem("Literata-2_b"))
        for bad in ("", "a b", "../x", "a/b", "é", "x" * 65):
            self.assertIsNotNone(client.font_family_problem(bad), bad)

    def test_font_files(self):
        ok = client.font_file_problem
        self.assertIsNone(ok("Lit_12.cpfont", CPFONT, vector_fonts=False))
        self.assertIsNotNone(ok("Lit_12.cpfont", b"not a font", vector_fonts=False))
        self.assertIsNotNone(ok("Lit.12.cpfont", CPFONT, vector_fonts=False))
        self.assertIsNotNone(ok("Lit.txt", CPFONT, vector_fonts=True))
        self.assertIsNotNone(ok("Lit.ttf", b"\x00\x01\x00\x00", vector_fonts=False))
        self.assertIsNone(ok("Lit.ttf", b"\x00\x01\x00\x00", vector_fonts=True))
        self.assertIsNone(ok("Lit.OTF", b"OTTO", vector_fonts=True))
        self.assertIsNotNone(ok("Lit.otf", b"nope", vector_fonts=True))

    def test_bmp_headers(self):
        self.assertIsNone(client.bmp_problem(bmp()))
        self.assertIsNone(client.bmp_problem(bmp(depth=32, compression=3)))
        self.assertIsNone(client.bmp_problem(bmp(height=-800)))
        self.assertEqual(client.bmp_size(bmp(height=-800)), (480, 800))
        for bad in (b"", b"\x89PNG" + b"\0" * 60, bmp(depth=16), bmp(compression=1),
                    bmp(depth=24, compression=3), bmp(width=0)):
            self.assertIsNotNone(client.bmp_problem(bad))
        self.assertIsNone(client.bmp_size(b"\x89PNG" + b"\0" * 60))


class Fonts(Case):
    def test_list(self):
        result, doc = self.j("fonts", "list")
        self.assertEqual((result.code, doc["families"], doc["vector_fonts"]), (0, [], False))
        self.assertEqual(doc["max_families"], 128)
        self.assertIn("No fonts", self.cli("fonts", "list").err)
        self.dev.add_file("/.fonts/Lit/Lit_12.cpfont", CPFONT)
        self.dev.add_file("/fonts/Merri/Merri_14.cpfont", CPFONT)
        result, doc = self.j("fonts", "list")
        self.assertEqual(sorted(f["name"] for f in doc["families"]), ["Lit", "Merri"])
        lit = [f for f in doc["families"] if f["name"] == "Lit"][0]
        self.assertEqual((lit["sizes"], lit["size"], lit["files"]),
                         ([12], len(CPFONT), [{"name": "Lit_12.cpfont", "size": len(CPFONT)}]))
        self.assertIn("Lit", self.cli("fonts", "list").out)
        self.assertEqual(self.changes(), [])

    def test_add_folder_and_file(self):
        self.local("Lit/Lit_12.cpfont", CPFONT)
        self.local("Lit/Lit_14.cpfont", CPFONT + b"y")
        self.local("Lit/readme.txt", b"ignored")
        result, doc = self.j("fonts", "add", os.path.join(self.tmp, "Lit"))
        self.assertEqual(result.code, 0, result)
        self.assertEqual([(s["family"], s["name"]) for s in doc["sent"]],
                         [("Lit", "Lit_12.cpfont"), ("Lit", "Lit_14.cpfont")])
        self.assertEqual(self.dev.read_file("/.fonts/Lit/Lit_14.cpfont"), CPFONT + b"y")
        self.assertFalse(self.dev.exists("/.fonts/Lit/readme.txt"))
        self.assertEqual(doc["bytes"], 2 * len(CPFONT) + 1)
        # a lone file names its family; spaces become underscores as on the reader
        single = self.local("My Font_16.cpfont", CPFONT)
        result, doc = self.j("fonts", "add", single)
        self.assertEqual(result.code, 0, result)
        self.assertTrue(self.dev.exists("/.fonts/My_Font/My_Font_16.cpfont"))
        result, doc = self.j("fonts", "add", "--family", "Other", single)
        self.assertTrue(self.dev.exists("/.fonts/Other/My_Font_16.cpfont"))

    def test_add_needs_a_family(self):
        path = self.local("loose.cpfont", CPFONT)
        result, doc = self.j("fonts", "add", path)
        self.assertEqual((result.code, doc["error"]), (2, "usage"))
        self.assertIn("--family", doc["hint"])
        result, doc = self.j("fonts", "add", "--family", "bad name", path)
        self.assertEqual((result.code, doc["error"]), (2, "usage"))
        self.assertEqual(self.dev.requests, [])

    def test_add_refuses_what_the_reader_would_refuse(self):
        fake = self.local("Lit_12.cpfont", b"just text, not a font")
        ttf = self.local("Lit.ttf", b"\x00\x01\x00\x00" + b"z" * 50)
        result, doc = self.j("fonts", "add", fake)
        self.assertEqual((result.code, doc["error"]), (2, "usage"))
        result, doc = self.j("fonts", "add", "--family", "Lit", ttf)
        self.assertEqual((result.code, doc["error"]), (2, "usage"))
        self.assertIn(".cpfont", doc["message"])
        missing = os.path.join(self.tmp, "nope.cpfont")
        result, doc = self.j("fonts", "add", missing)
        self.assertEqual((result.code, doc["error"]), (2, "local_path"))
        self.assertEqual(self.changes(), [])
        self.dev.vector_fonts = True
        result, doc = self.j("fonts", "add", "--family", "Lit", ttf)
        self.assertEqual(result.code, 0, result)
        self.assertTrue(self.dev.exists("/.fonts/Lit/Lit.ttf"))

    def test_add_never_replaces_silently(self):
        self.dev.add_file("/.fonts/Lit/Lit_12.cpfont", CPFONT)
        path = self.local("Lit_12.cpfont", CPFONT + b"new")
        result, doc = self.j("fonts", "add", path)
        self.assertEqual((result.code, doc["error"]), (4, "already_exists"))
        self.assertEqual(self.changes(), [])
        result, doc = self.j("fonts", "add", "--skip-existing", path)
        self.assertEqual((result.code, len(doc["skipped"]), doc["sent"]), (0, 1, []))
        self.assertEqual(self.dev.read_file("/.fonts/Lit/Lit_12.cpfont"), CPFONT)
        result, doc = self.j("fonts", "add", "--overwrite", path)
        self.assertEqual(result.code, 0, result)
        self.assertEqual(self.dev.read_file("/.fonts/Lit/Lit_12.cpfont"), CPFONT + b"new")

    def test_add_dry_run_and_limit(self):
        path = self.local("Lit_12.cpfont", CPFONT)
        result, doc = self.j("fonts", "add", "--dry-run", path)
        self.assertEqual((result.code, doc["dry_run"], len(doc["sent"])), (0, True, 1))
        self.assertEqual(self.changes(), [])
        self.assertIn("would add", self.cli("fonts", "add", "--dry-run", path).out)
        self.dev.max_font_families = 1
        self.dev.add_file("/.fonts/Other/Other_12.cpfont", CPFONT)
        result, doc = self.j("fonts", "add", path)
        self.assertEqual((result.code, doc["error"]), (4, "device_error"))
        self.assertEqual(self.changes(), [])

    def test_add_reports_a_refusal_by_the_reader(self):
        path = self.local("Lit_12.cpfont", CPFONT)
        self.dev.fail_next("POST", "/api/fonts/upload", 400, '{"error":"Invalid font file"}')
        result, doc = self.j("fonts", "add", path)
        self.assertEqual((result.code, doc["error"]), (4, "device_error"))
        self.assertIn("Invalid font file", doc["message"])
        # "ok" from the reader is not believed until the file is listed
        self.dev.fail_next("POST", "/api/fonts/upload", 200, '{"ok":true}')
        result, doc = self.j("fonts", "add", path)
        self.assertEqual((result.code, doc["error"], doc["sent"]), (5, "transfer_failed", []))

    def test_rm(self):
        self.dev.add_file("/.fonts/Lit/Lit_12.cpfont", CPFONT)
        self.dev.add_file("/fonts/Merri/Merri_14.cpfont", CPFONT)
        result, doc = self.j("fonts", "rm", "Lit")
        self.assertEqual((result.code, doc["error"]), (2, "confirmation_required"))
        self.assertEqual(self.dev.requests, [])
        result, doc = self.j("fonts", "rm", "--dry-run", "Lit")
        self.assertEqual((result.code, doc["deleted"]), (0, ["Lit"]))
        self.assertEqual(self.changes(), [])
        result, doc = self.j("fonts", "rm", "--yes", "lit", "Merri")
        self.assertEqual((result.code, doc["deleted"]), (0, ["Lit", "Merri"]))
        self.assertFalse(self.dev.exists("/.fonts/Lit"))
        self.assertFalse(self.dev.exists("/fonts/Merri"))
        self.dev.clear_requests()
        result, doc = self.j("fonts", "rm", "--yes", "Lit")
        self.assertEqual((result.code, doc["error"]), (4, "not_found"))
        self.assertEqual(self.changes(), [])
        result, doc = self.j("fonts", "rm", "--yes", "../Books")
        self.assertEqual((result.code, doc["error"]), (2, "usage"))

    def test_needs_an_action(self):
        for group in ("fonts", "sleep"):
            result, doc = self.j(group)
            self.assertEqual((result.code, doc["error"]), (2, "usage"))
        self.assertEqual(self.dev.requests, [])


class Sleep(Case):
    def custom(self, label="Custom"):
        for setting in self.dev.settings:
            if setting["key"] == "sleepScreen":
                setting["value"] = setting["options"].index(label)

    def test_list(self):
        result, doc = self.j("sleep", "list")
        self.assertEqual((result.code, doc["images"], doc["folder"], doc["shown"]),
                         (0, [], "/sleep", False))
        self.custom()
        self.dev.add_file("/sleep/a.bmp", bmp())
        self.dev.add_file("/sleep/notes.txt", b"x")
        self.dev.add_file("/.sleep/hidden.bmp", bmp())
        result, doc = self.j("sleep", "list")
        self.assertEqual(sorted(i["path"] for i in doc["images"]), ["/.sleep/hidden.bmp", "/sleep/a.bmp"])
        self.assertEqual((doc["sleep_screen"], doc["shown"], doc["single_image"]), ("Custom", True, None))
        self.assertEqual(self.changes(), [])

    def test_list_explains_why_images_are_not_shown(self):
        self.custom("Dark")
        self.dev.add_file("/sleep/a.bmp", bmp())
        self.dev.add_file("/sleep.bmp", bmp())
        result = self.cli("sleep", "list")
        self.assertEqual(result.code, 0, result)
        self.assertIn("sleepScreen=Custom", result.err)
        self.assertIn("/sleep.bmp", result.err)
        result, doc = self.j("sleep", "list")
        self.assertEqual((doc["shown"], doc["single_image"]), (False, "/sleep.bmp"))

    def test_add(self):
        self.custom()
        path = self.local("beach.bmp", bmp())
        result, doc = self.j("sleep", "add", "--dry-run", path)
        self.assertEqual((result.code, len(doc["sent"])), (0, 1))
        self.assertEqual(self.changes(), [])
        result, doc = self.j("sleep", "add", path)
        self.assertEqual(result.code, 0, result)
        self.assertEqual(doc["sent"][0]["remote"], "/sleep/beach.bmp")
        self.assertEqual((doc["sent"][0]["width"], doc["sent"][0]["height"]), (480, 800))
        self.assertEqual(self.dev.read_file("/sleep/beach.bmp"), bmp())
        result, doc = self.j("sleep", "add", path)
        self.assertEqual((result.code, doc["error"]), (4, "already_exists"))
        result, doc = self.j("sleep", "add", "--skip-existing", path)
        self.assertEqual((result.code, len(doc["skipped"])), (0, 1))
        newer = self.local("new/beach.bmp", bmp(size=128))
        result, doc = self.j("sleep", "add", "--overwrite", newer)
        self.assertEqual(result.code, 0, result)
        self.assertEqual(self.dev.read_file("/sleep/beach.bmp"), bmp(size=128))

    def test_add_refuses_what_the_reader_cannot_show(self):
        for name, data in (("photo.png", b"\x89PNG" + b"\0" * 80), ("fake.bmp", b"\x89PNG" + b"\0" * 80),
                           ("packed.bmp", bmp(compression=1)), ("deep.bmp", bmp(depth=16))):
            result, doc = self.j("sleep", "add", self.local(name, data))
            self.assertEqual((result.code, doc["error"]), (2, "usage"), name)
        self.assertEqual(self.changes(), [])
        self.assertFalse(self.dev.exists("/sleep"))

    def test_rm(self):
        self.dev.add_file("/sleep/a.bmp", bmp())
        self.dev.add_file("/sleep/b.bmp", bmp())
        self.dev.add_file("/.sleep/hidden.bmp", bmp())
        result, doc = self.j("sleep", "rm", "a.bmp")
        self.assertEqual((result.code, doc["error"]), (2, "confirmation_required"))
        result, doc = self.j("sleep", "rm", "--dry-run", "a.bmp")
        self.assertEqual((result.code, doc["deleted"]), (0, ["/sleep/a.bmp"]))
        self.assertEqual(self.changes(), [])
        result, doc = self.j("sleep", "rm", "--yes", "A.BMP", "/sleep/b.bmp")
        self.assertEqual((result.code, doc["deleted"]), (0, ["/sleep/a.bmp", "/sleep/b.bmp"]))
        self.assertFalse(self.dev.exists("/sleep/a.bmp"))
        self.dev.clear_requests()
        result, doc = self.j("sleep", "rm", "--yes", "a.bmp")
        self.assertEqual((result.code, doc["error"]), (4, "not_found"))
        result, doc = self.j("sleep", "rm", "--yes", "hidden.bmp")
        self.assertEqual((result.code, doc["error"]), (4, "protected_path"))
        for bad in ("../Books/a.epub", "/Books/a.epub", "x/y.bmp", ".."):
            result, doc = self.j("sleep", "rm", "--yes", bad)
            self.assertEqual((result.code, doc["error"]), (2, "usage"), bad)
        self.assertEqual(self.changes(), [])
        self.assertTrue(self.dev.exists("/.sleep/hidden.bmp"))


class FoundOnARealReader(Case):
    def test_settings_get_on_firmware_that_ignores_keys(self):
        self.dev.version = "2.0.0"
        result, doc = self.j("settings", "get", "sleepScreen")
        self.assertEqual(result.code, 0, result)
        self.assertEqual([s["key"] for s in doc["settings"]], ["sleepScreen"])
        result, doc = self.j("settings", "get", "noSuchSetting")
        self.assertEqual((result.code, doc["error"]), (2, "invalid_setting"))
        lines = self.cli("settings", "get", "sleepScreen").out.strip().splitlines()
        self.assertEqual(len(lines), 1, lines)

    def test_firmware_2_0_0_is_not_warned_about(self):
        self.dev.version = "2.0.0"
        self.assertEqual(self.cli("ls", "/").err, "")

    def test_exists_hints_name_only_flags_the_command_has(self):
        self.dev.add_file("/note.txt", b"n")
        for argv in (["mv", "/Books/a.epub", "/note.txt"], ["mkdir", "/Books"]):
            result, doc = self.j(*argv)
            self.assertEqual((result.code, doc["error"]), (4, "already_exists"), argv)
            self.assertNotIn("--overwrite", doc["hint"], argv)
            self.assertNotIn("--skip-existing", doc["hint"], argv)
        result, doc = self.j("send", "--to", "/", self.local("note.txt", b"x"))
        self.assertIn("--overwrite", doc["hint"])


if __name__ == "__main__":
    unittest.main()
