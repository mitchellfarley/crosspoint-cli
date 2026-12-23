"""End-to-end runs through xpoint.cli.main() against the mock device.

Assertions are on exit codes, --json output and the state of the fake SD
card; human wording is cli's choice (architecture 10.3), except for the
unreachable-device message."""
from __future__ import annotations

import json
import os
import re
import unittest
import zipfile
from unittest import mock

try:
    from tests import support
except ImportError:
    import support

from xpoint import cli, discovery
from xpoint.client import DeviceClient

UNREACHABLE_TAIL = ("It is probably asleep or not on the File Transfer screen. Wake it, open "
                    "File Transfer, wait until it shows an address, then try again.")


class CliCase(support.MockCase):
    def j(self, *argv, **kwargs):
        """Run with --json; return (result, parsed document)."""
        result = self.cli("--json", *argv, **kwargs)
        return result, result.json()

    def assert_ok(self, result, doc, command):
        self.assertEqual(result.code, 0, result)
        self.assertIs(doc["ok"], True)
        self.assertEqual(doc["command"], command)

    def assert_error(self, result, doc, code, type_name=None):
        self.assertEqual(result.code, code, result)
        self.assertIs(doc["ok"], False)
        self.assertEqual(doc["error"]["exit_code"], code)
        self.assertTrue(doc["error"]["message"])
        if type_name is not None:
            self.assertEqual(doc["error"]["type"], type_name)
        self.assertTrue(result.err.strip(), "errors must also be explained on stderr")

    def assert_read_only(self):
        self.assertEqual(self.dev.changing_requests(), [])
        self.assertEqual(self.count("WS"), 0)


class Basics(CliCase):
    def test_entry_points(self):
        self.assertTrue(callable(cli.main))
        parser = cli.build_parser()
        self.assertEqual(parser.prog, "xpoint")

    def test_version(self):
        result = support.run_cli(["--version"])
        self.assertEqual(result.code, 0)
        self.assertEqual(result.out.strip(), "xpoint 0.1.0")

    def test_bad_usage_is_exit_2(self):
        for argv in (["no-such-command"], ["ls", "--no-such-flag"], [], ["mv", "/only-one"],
                     ["send"], ["settings"], ["firmware"]):
            result = support.run_cli(argv)
            self.assertEqual(result.code, 2, argv)
            self.assertEqual(self.dev.requests, [])

    def test_help_is_exit_0(self):
        for argv in (["--help"], ["send", "--help"], ["firmware", "push", "--help"]):
            result = support.run_cli(argv)
            self.assertEqual(result.code, 0, argv)
            self.assertIn("usage: xpoint", result.out)

    def test_module_entry_point(self):
        import runpy
        with mock.patch("sys.argv", ["xpoint", "--version"]), \
                mock.patch("sys.stdout", new=__import__("io").StringIO()) as out:
            with self.assertRaises(SystemExit) as ctx:
                runpy.run_module("xpoint", run_name="__main__")
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("xpoint 0.1.0", out.getvalue())

    def test_global_options_work_before_and_after_the_subcommand(self):
        before = support.run_cli(["--json"] + self.cli_args() + ["info"])
        after = support.run_cli(["info", "--json"] + self.cli_args())
        mixed = support.run_cli(["--host", "127.0.0.1", "info", "--port", str(self.dev.port), "--json"])
        for result in (before, after, mixed):
            self.assertEqual(result.code, 0, result)
            self.assertEqual(result.json()["status"]["version"], "2.1.0")

    def test_keyboard_interrupt_is_130(self):
        with mock.patch.object(DeviceClient, "status", side_effect=KeyboardInterrupt):
            self.assertEqual(self.cli("info").code, 130)

    def test_unexpected_error_is_1(self):
        with mock.patch.object(DeviceClient, "status", side_effect=RuntimeError("kaboom")):
            result = self.cli("info")
        self.assertEqual(result.code, 1)
        self.assertIn("Unexpected error", result.err)
        self.assertNotIn("Traceback", result.err)
        with mock.patch.object(DeviceClient, "status", side_effect=RuntimeError("kaboom")):
            verbose = self.cli("info", "-v")
        self.assertEqual(verbose.code, 1)
        self.assertIn("Traceback", verbose.err)

    def test_broken_pipe_is_0(self):
        with mock.patch.object(DeviceClient, "status", side_effect=BrokenPipeError):
            self.assertEqual(self.cli("info").code, 0)


class Info(CliCase):
    def test_json(self):
        result, doc = self.j("info")
        self.assert_ok(result, doc, "info")
        self.assertEqual(doc["host"], "127.0.0.1")
        self.assertEqual(doc["port"], self.dev.port)
        self.assertEqual(doc["source"], "flag")
        status = doc["status"]
        self.assertEqual((status["version"], status["firmware_family"], status["device"], status["mode"]),
                         ("2.1.0", "crosspoint", "X4", "STA"))
        self.assertIsNone(status["serial"])
        self.assertNotIn("raw", status)
        self.assertEqual(result.out.count("\n"), 1, "JSON mode prints exactly one line-terminated object")
        self.assert_read_only()

    def test_human(self):
        result = self.cli("info")
        self.assertEqual(result.code, 0, result)
        self.assertIn("2.1.0", result.out)
        self.assertIn("X4", result.out)
        # battery and storage are not available from the firmware, and info says so
        self.assertRegex(result.out.lower(), r"battery")

    def test_hotspot_mode(self):
        self.dev.mode = "AP"
        result, doc = self.j("info")
        self.assert_ok(result, doc, "info")
        self.assertEqual((doc["status"]["mode"], doc["status"]["ip"], doc["status"]["rssi"]),
                         ("AP", "192.168.4.1", 0))
        self.assertEqual(doc["host"], "127.0.0.1")  # the address we connected to, not the reported one

    def test_host_from_environment(self):
        result = support.run_cli(["--json", "info"], env={
            "XPOINT_HOST": "127.0.0.1:%d" % self.dev.port, "XPOINT_WS_PORT": str(self.dev.ws_port)})
        self.assertEqual(result.code, 0, result)
        self.assertEqual(result.json()["source"], "env")

    def test_host_from_config_file(self):
        path = self.tmp / "config.ini"
        path.write_text("[device]\nhost = 127.0.0.1\nport = %d\n" % self.dev.port, encoding="utf-8")
        result = support.run_cli(["--json", "info"], env={"XPOINT_CONFIG": str(path)})
        self.assertEqual(result.code, 0, result)
        self.assertEqual(result.json()["source"], "config")

    def test_broken_config_file_is_exit_2(self):
        path = self.tmp / "config.ini"
        path.write_text("[device]\nport = eighty\n", encoding="utf-8")
        result = support.run_cli(["info"], env={"XPOINT_CONFIG": str(path)})
        self.assertEqual(result.code, 2, result)

    def test_host_from_discovery(self):
        found = discovery.DiscoveredDevice(host="127.0.0.1", hostname="x", ws_port=self.dev.ws_port,
                                           source="udp", status=None)
        with support.patch_everywhere("discover", lambda *a, **k: [found], "xpoint.discovery"):
            result = support.run_cli(["--json", "info", "--port", str(self.dev.port)])
        self.assertEqual(result.code, 0, result)
        self.assertEqual(result.json()["source"], "discovery")

    def test_nothing_discovered_is_exit_3(self):
        with support.patch_everywhere("discover", lambda *a, **k: [], "xpoint.discovery"):
            result = support.run_cli(["--json", "info"])
        self.assertEqual(result.code, 3, result)
        self.assertEqual(result.json()["error"]["type"], "DeviceNotFoundError")

    def test_unreachable_device(self):
        argv = ["info", "--host", "127.0.0.1", "--port", str(support.free_port())]
        result = support.run_cli(argv)
        self.assertEqual(result.code, 3, result)
        self.assertEqual(result.out, "")
        text = " ".join(result.err.split())
        self.assertIn("Could not reach the reader at 127.0.0.1", text)
        self.assertIn(UNREACHABLE_TAIL, text)
        as_json = support.run_cli(argv + ["--json"])
        doc = as_json.json()
        self.assert_error(as_json, doc, 3, "DeviceUnreachableError")
        self.assertEqual(doc["command"], "info")
        self.assertIn(UNREACHABLE_TAIL, " ".join(doc["error"]["message"].split()))

    def test_not_a_crosspoint_device(self):
        self.dev.status_override = {"model": "some router"}
        result, doc = self.j("info")
        self.assert_error(result, doc, 3, "NotCrossPointError")

    def test_old_firmware_warns_once_but_never_blocks(self):
        self.dev.version = "1.9.3"
        self.dev.add_file("/a.txt", b"a")
        result = self.cli("ls", "/")
        self.assertEqual(result.code, 0, result)
        self.assertIn("a.txt", result.out)
        self.assertIn("1.9.3", result.err, "expected a warning about firmware older than 2.1.0")
        self.assertEqual(self.count("GET", "/api/status"), 1)
        quiet = self.cli("ls", "/", "--quiet")
        self.assertEqual(quiet.code, 0)
        self.assertEqual(quiet.err.strip(), "")

    def test_fork_firmware_warns(self):
        self.dev.firmware_family = "papyrix"
        result = self.cli("info")
        self.assertEqual(result.code, 0)
        self.assertIn("papyrix", result.err)
        self.dev.version = "weird-build"
        self.dev.firmware_family = "crosspoint"
        unparseable = self.cli("info")
        self.assertEqual(unparseable.code, 0)
        self.assertTrue(unparseable.err.strip())

    def test_current_firmware_does_not_warn(self):
        self.dev.add_file("/a.txt", b"a")
        result = self.cli("ls", "/")
        self.assertEqual((result.code, result.err.strip()), (0, ""))

    def test_https_host_is_refused(self):
        result = support.run_cli(["info", "--host", "https://127.0.0.1:%d" % self.dev.port])
        self.assertEqual(result.code, 2)
        self.assertEqual(self.dev.requests, [])


class Find(CliCase):
    def aimed_at_mock(self):
        real = discovery.discover

        def discover(*args, **kwargs):
            kwargs.update(udp_port=self.dev.udp_port, udp_addresses=["127.0.0.1"],
                          try_mdns=False, try_hotspot=False)
            return real(*args, **kwargs)

        return support.patch_everywhere("discover", discover, "xpoint.discovery")

    def test_find(self):
        with self.aimed_at_mock():
            result = support.run_cli(["--json", "find", "--timeout", "0.3", "--port", str(self.dev.port)])
        doc = result.json()
        self.assert_ok(result, doc, "find")
        self.assertEqual(len(doc["devices"]), 1)
        device = doc["devices"][0]
        self.assertEqual(device["host"], "127.0.0.1")
        self.assertEqual(device["hostname"], "CrossPoint-Reader-A1B2C3D4E5F6")
        self.assertEqual(device["ws_port"], self.dev.ws_port)
        self.assertEqual(device["source"], "udp")
        self.assertEqual(device["status"]["version"], "2.1.0")
        self.assert_read_only()

    def test_find_human(self):
        with self.aimed_at_mock():
            result = support.run_cli(["find", "--timeout", "0.3", "--port", str(self.dev.port)])
        self.assertEqual(result.code, 0, result)
        self.assertIn("127.0.0.1", result.out)
        self.assertIn("2.1.0", result.out)

    def test_find_ignores_host(self):
        with self.aimed_at_mock():
            result = support.run_cli(["--json", "find", "--timeout", "0.3", "--host", "203.0.113.5",
                                      "--port", str(self.dev.port)])
        self.assertEqual(result.code, 0, result)
        self.assertEqual(result.json()["devices"][0]["host"], "127.0.0.1")

    def test_nothing_found_is_exit_3(self):
        with support.patch_everywhere("discover", lambda *a, **k: [], "xpoint.discovery"):
            result = support.run_cli(["--json", "find", "--timeout", "0.2"])
        self.assertEqual(result.code, 3, result)
        self.assertIs(result.json()["ok"], False)


class Ls(CliCase):
    def setUp(self):
        super().setUp()
        self.dev.add_file("/Books/b.epub", b"12345")
        self.dev.add_file("/Books/Series/one.epub", b"1")
        self.dev.add_file("/Books/Series/Deep/two.txt", b"22")
        self.dev.add_file("/notes.txt", b"n")

    def test_root_is_the_default(self):
        result, doc = self.j("ls")
        self.assert_ok(result, doc, "ls")
        self.assertEqual(doc["path"], "/")
        self.assertEqual([e["name"] for e in doc["entries"]], ["Books", "notes.txt"])
        self.assertEqual(doc["entries"][1], {"name": "notes.txt", "path": "/notes.txt", "size": 1,
                                             "is_dir": False, "is_epub": False})
        self.assert_read_only()

    def test_folder_and_missing_leading_slash(self):
        for path in ("/Books", "Books", "/Books/"):
            result, doc = self.j("ls", path)
            self.assert_ok(result, doc, "ls")
            self.assertEqual(doc["path"], "/Books")
            self.assertEqual([(e["name"], e["is_dir"]) for e in doc["entries"]],
                             [("Series", True), ("b.epub", False)])

    def test_single_file(self):
        result, doc = self.j("ls", "/Books/b.epub")
        self.assert_ok(result, doc, "ls")
        self.assertEqual([(e["path"], e["size"], e["is_epub"]) for e in doc["entries"]],
                         [("/Books/b.epub", 5, True)])

    def test_recursive_is_a_flat_list(self):
        result, doc = self.j("ls", "-R", "/Books")
        self.assert_ok(result, doc, "ls")
        self.assertEqual(sorted(e["path"] for e in doc["entries"]),
                         ["/Books/Series", "/Books/Series/Deep", "/Books/Series/Deep/two.txt",
                          "/Books/Series/one.epub", "/Books/b.epub"])

    def test_human_output(self):
        result = self.cli("ls", "/Books")
        self.assertEqual(result.code, 0)
        lines = result.out.split("\n")
        self.assertIn("Series/", [l.strip() for l in lines])  # folders get a trailing slash
        self.assertIn("b.epub", result.out)
        long = self.cli("ls", "-l", "/Books")
        self.assertEqual(long.code, 0)
        self.assertIn("b.epub", long.out)
        self.assertRegex(long.out, r"\b5\b")

    def test_missing(self):
        result, doc = self.j("ls", "/Nope")
        self.assert_error(result, doc, 4, "NotFoundError")
        self.assertEqual(doc["command"], "ls")

    def test_invalid_path(self):
        result, doc = self.j("ls", "/a/../b")
        self.assert_error(result, doc, 2, "InvalidPathError")


class Mkdir(CliCase):
    def test_create(self):
        result, doc = self.j("mkdir", "/New")
        self.assert_ok(result, doc, "mkdir")
        self.assertEqual((doc["created"], doc["existing"], doc["failed"], doc["dry_run"]),
                         (["/New"], [], [], False))
        self.assertTrue(self.dev.exists("/New"))

    def test_existing_without_p_is_exit_4(self):
        self.dev.add_dir("/Have")
        result, doc = self.j("mkdir", "/Have")
        self.assertEqual(result.code, 4, result)
        self.assertIs(doc["ok"], False)
        self.assertEqual([f["path"] for f in doc["failed"]], ["/Have"])
        self.assertTrue(doc["failed"][0]["error"])

    def test_missing_parent_without_p(self):
        result, doc = self.j("mkdir", "/A/B")
        self.assertEqual(result.code, 4, result)
        self.assertEqual(self.dev.tree(), [])

    def test_parents(self):
        self.dev.add_dir("/Have")
        result, doc = self.j("mkdir", "-p", "/A/B/C", "/Have")
        self.assert_ok(result, doc, "mkdir")
        self.assertEqual(doc["created"], ["/A/B/C"])
        self.assertEqual(doc["existing"], ["/Have"])
        self.assertTrue(self.dev.exists("/A/B/C"))

    def test_partial_failure_is_exit_6(self):
        self.dev.add_dir("/Have")
        result, doc = self.j("mkdir", "/Fresh", "/Have")
        self.assertEqual(result.code, 6, result)
        self.assertIs(doc["ok"], False)
        self.assertEqual(doc["created"], ["/Fresh"])
        self.assertEqual([f["path"] for f in doc["failed"]], ["/Have"])
        self.assertTrue(self.dev.exists("/Fresh"))

    def test_dry_run(self):
        result, doc = self.j("mkdir", "-p", "--dry-run", "/A/B")
        self.assert_ok(result, doc, "mkdir")
        self.assertIs(doc["dry_run"], True)
        self.assertEqual(doc["created"], ["/A/B"])
        self.assert_read_only()
        self.assertEqual(self.dev.tree(), [])

    def test_hidden_name_is_refused(self):
        result, doc = self.j("mkdir", "/.secret")
        self.assertEqual(result.code, 4, result)
        self.assertEqual(self.dev.tree(), [])

    def test_file_in_the_way(self):
        self.dev.add_file("/thing", b"x")
        result, doc = self.j("mkdir", "-p", "/thing")
        self.assertEqual(result.code, 4, result)
        self.assertEqual(self.dev.read_file("/thing"), b"x")


class Send(CliCase):
    def setUp(self):
        super().setUp()
        self.book = self.write_local("in/My Book.epub", b"B" * 3000)

    def test_single_file_to_root(self):
        result, doc = self.j("send", str(self.book))
        self.assert_ok(result, doc, "send")
        self.assertIs(doc["dry_run"], False)
        self.assertEqual(doc["sent"], [{"local": str(self.book), "remote": "/My Book.epub", "size": 3000}])
        self.assertEqual((doc["skipped"], doc["failed"], doc["bytes"]), ([], [], 3000))
        self.assertEqual(self.dev.read_file("/My Book.epub"), b"B" * 3000)
        self.assertEqual(self.dev.max_concurrency, 1)

    def test_to_is_created_with_parents(self):
        result, doc = self.j("send", "--to", "/Library/Fiction", str(self.book))
        self.assert_ok(result, doc, "send")
        self.assertEqual(doc["created_dirs"], ["/Library", "/Library/Fiction"])
        self.assertEqual(doc["sent"][0]["remote"], "/Library/Fiction/My Book.epub")
        self.assertEqual(self.dev.read_file("/Library/Fiction/My Book.epub"), b"B" * 3000)

    def test_folder_is_copied_recursively_under_its_own_name(self):
        self.write_local("Shelf/a.epub", b"a")
        self.write_local("Shelf/Sub/b.txt", b"bb")
        self.write_local("Shelf/Sub/Deeper/c.md", b"ccc")
        self.write_local("Shelf/.hidden", b"h")
        self.write_local("Shelf/.git/config", b"g")
        (self.tmp / "Shelf" / "Empty").mkdir()
        result, doc = self.j("send", "--to", "/Books", str(self.tmp / "Shelf"))
        self.assert_ok(result, doc, "send")
        self.assertEqual(self.dev.tree(), [
            "/Books/", "/Books/Shelf/", "/Books/Shelf/Empty/", "/Books/Shelf/Sub/",
            "/Books/Shelf/Sub/Deeper/", "/Books/Shelf/Sub/Deeper/c.md", "/Books/Shelf/Sub/b.txt",
            "/Books/Shelf/a.epub"])
        self.assertEqual(sorted(s["remote"] for s in doc["sent"]),
                         ["/Books/Shelf/Sub/Deeper/c.md", "/Books/Shelf/Sub/b.txt", "/Books/Shelf/a.epub"])
        self.assertEqual(doc["bytes"], 6)
        skipped = " ".join(s["local"] for s in doc["skipped"])
        self.assertIn(".hidden", skipped)  # hidden files are skipped and reported
        self.assertTrue(all(s["reason"] for s in doc["skipped"]))

    def test_unstorable_names_are_skipped_and_reported(self):
        if os.name == "nt":
            self.skipTest("these names cannot exist on Windows")
        self.write_local("Shelf/ok.txt", b"1")
        self.write_local("Shelf/what?.txt", b"2")
        self.write_local("Shelf/a:b.txt", b"3")
        result, doc = self.j("send", str(self.tmp / "Shelf"))
        self.assertEqual(result.code, 0, result)
        self.assertEqual([s["remote"] for s in doc["sent"]], ["/Shelf/ok.txt"])
        self.assertEqual(len(doc["skipped"]), 2)
        self.assertEqual(self.dev.tree(), ["/Shelf/", "/Shelf/ok.txt"])

    def test_existing_remote_file_is_an_error(self):
        self.dev.add_file("/My Book.epub", b"original")
        result, doc = self.j("send", str(self.book))
        self.assertEqual(result.code, 4, result)
        self.assertIs(doc["ok"], False)
        self.assertEqual(doc["sent"], [])
        self.assertEqual([(f["local"], f["remote"]) for f in doc["failed"]], [(str(self.book), "/My Book.epub")])
        self.assertTrue(doc["failed"][0]["error"])
        self.assertEqual(self.dev.read_file("/My Book.epub"), b"original")
        self.assert_read_only()

    def test_overwrite(self):
        self.dev.add_file("/My Book.epub", b"original")
        result, doc = self.j("send", "--overwrite", str(self.book))
        self.assert_ok(result, doc, "send")
        self.assertEqual(self.dev.read_file("/My Book.epub"), b"B" * 3000)

    def test_skip_existing(self):
        self.dev.add_file("/My Book.epub", b"original")
        other = self.write_local("in/other.txt", b"o")
        result, doc = self.j("send", "--skip-existing", str(self.book), str(other))
        self.assert_ok(result, doc, "send")
        self.assertEqual([s["remote"] for s in doc["skipped"]], ["/My Book.epub"])
        self.assertEqual([s["remote"] for s in doc["sent"]], ["/other.txt"])
        self.assertEqual(self.dev.read_file("/My Book.epub"), b"original")

    def test_overwrite_and_skip_existing_are_exclusive(self):
        result = self.cli("send", "--overwrite", "--skip-existing", str(self.book))
        self.assertEqual(result.code, 2)
        self.assertEqual(self.dev.requests, [])

    def test_mixed_result_is_exit_6(self):
        self.dev.add_file("/My Book.epub", b"original")
        other = self.write_local("in/other.txt", b"o")
        result, doc = self.j("send", str(self.book), str(other))
        self.assertEqual(result.code, 6, result)
        self.assertIs(doc["ok"], False)
        self.assertEqual([s["remote"] for s in doc["sent"]], ["/other.txt"])
        self.assertEqual([f["remote"] for f in doc["failed"]], ["/My Book.epub"])
        self.assertEqual(doc["error"]["exit_code"], 6)

    def test_missing_local_file_is_exit_2(self):
        result, doc = self.j("send", str(self.tmp / "nope.epub"))
        self.assertEqual(result.code, 2, result)
        self.assertIs(doc["ok"], False)
        self.assert_read_only()

    def test_dry_run_changes_nothing(self):
        self.write_local("Shelf/a.epub", b"a")
        result, doc = self.j("send", "--dry-run", "--to", "/New/Place", str(self.book), str(self.tmp / "Shelf"))
        self.assert_ok(result, doc, "send")
        self.assertIs(doc["dry_run"], True)
        self.assertEqual(sorted(s["remote"] for s in doc["sent"]),
                         ["/New/Place/My Book.epub", "/New/Place/Shelf/a.epub"])
        self.assert_read_only()
        self.assertEqual(self.dev.tree(), [])

    def test_via_ws(self):
        result, doc = self.j("send", "--via", "ws", "--to", "/Books", str(self.book))
        self.assert_ok(result, doc, "send")
        self.assertEqual([p for (m, p) in self.dev.requests if m == "WS"], ["START:My Book.epub:3000:/Books"])
        self.assertEqual(self.count("POST", "/upload"), 0)
        self.assertEqual(self.dev.read_file("/Books/My Book.epub"), b"B" * 3000)

    def test_epub_conversion(self):
        notes = self.write_local("in/Trip Notes.md", b"# Day one\n\nWe left early.\n\n# Day two\n\nRain.\n")
        result, doc = self.j("send", "--epub", str(notes), str(self.book))
        self.assert_ok(result, doc, "send")
        self.assertEqual(sorted(s["remote"] for s in doc["sent"]), ["/My Book.epub", "/Trip Notes.epub"])
        landed = self.tmp / "landed.epub"
        landed.write_bytes(self.dev.read_file("/Trip Notes.epub"))
        with zipfile.ZipFile(str(landed)) as archive:
            self.assertEqual(archive.namelist()[0], "mimetype")
            self.assertIn("OEBPS/chapter-002.xhtml", archive.namelist())
        # the conversion happens in a temporary folder, not next to the source
        self.assertEqual(sorted(p.name for p in (self.tmp / "in").iterdir()), ["My Book.epub", "Trip Notes.md"])
        self.assertFalse(self.dev.exists("/Trip Notes.md"))

    def test_file_where_a_folder_is_needed(self):
        self.write_local("Shelf/Sub/a.txt", b"a")
        self.write_local("Shelf/top.txt", b"t")
        self.dev.add_file("/Shelf/Sub", b"a file in the way")
        result, doc = self.j("send", str(self.tmp / "Shelf"))
        self.assertEqual(result.code, 6, result)
        self.assertEqual([s["remote"] for s in doc["sent"]], ["/Shelf/top.txt"])
        self.assertEqual([f["remote"] for f in doc["failed"]], ["/Shelf/Sub/a.txt"])
        self.assertEqual(self.dev.read_file("/Shelf/Sub"), b"a file in the way")
        result, doc = self.j("send", "--overwrite", "--to", "/Shelf/Sub", str(self.book))
        self.assertEqual(result.code, 4, result)
        self.assertEqual(self.dev.read_file("/Shelf/Sub"), b"a file in the way")

    def test_hidden_destination_is_refused(self):
        for target in ("/.hidden", "/Books/.cache", "/XTCache", "/.crosspoint"):
            result, doc = self.j("send", "--to", target, str(self.book))
            self.assertEqual(result.code, 4, (target, result))
        self.assert_read_only()
        self.assertEqual(self.dev.tree(), [])

    def test_large_file_over_websocket(self):
        big = self.write_local("in/big.bin", os.urandom(300000))
        result, doc = self.j("send", "--via", "ws", str(big))
        self.assert_ok(result, doc, "send")
        self.assertEqual(self.dev.read_file("/big.bin"), big.read_bytes())
        self.assertEqual(doc["bytes"], 300000)

    def test_human_mode_lists_each_item(self):
        result = self.cli("send", str(self.book))
        self.assertEqual(result.code, 0, result)
        self.assertIn("My Book.epub", result.out)

    def test_dropped_upload_is_exit_5(self):
        self.dev.drop_next_upload(100)
        result, doc = self.j("send", str(self.book))
        self.assertEqual(result.code, 5, result)
        self.assertFalse(self.dev.exists("/My Book.epub"))
        self.assertEqual(self.count("POST", "/upload"), 1)


class Pull(CliCase):
    def setUp(self):
        super().setUp()
        self.dev.add_file("/Books/b.epub", b"E" * 5000)
        self.dev.add_file("/Books/Series/one.epub", b"1")
        self.dev.add_file("/Books/Series/Deep/two.txt", b"22")
        self.out = self.tmp / "out"

    def test_file_into_new_folder(self):
        result, doc = self.j("pull", "--to", str(self.out), "/Books/b.epub")
        self.assert_ok(result, doc, "pull")
        self.assertEqual(doc["pulled"], [{"remote": "/Books/b.epub", "local": str(self.out / "b.epub"), "size": 5000}])
        self.assertEqual((doc["skipped"], doc["failed"], doc["bytes"], doc["dry_run"]), ([], [], 5000, False))
        self.assertEqual((self.out / "b.epub").read_bytes(), b"E" * 5000)
        self.assert_read_only()

    def test_defaults_to_the_current_directory(self):
        result = self.cli("--json", "pull", "/Books/b.epub", cwd=self.tmp)
        self.assertEqual(result.code, 0, result)
        self.assertEqual((self.tmp / "b.epub").read_bytes(), b"E" * 5000)

    def test_folder_recursively_under_its_own_name(self):
        result, doc = self.j("pull", "--to", str(self.out), "/Books")
        self.assert_ok(result, doc, "pull")
        files = sorted(p.relative_to(self.out).as_posix() for p in self.out.rglob("*") if p.is_file())
        self.assertEqual(files, ["Books/Series/Deep/two.txt", "Books/Series/one.epub", "Books/b.epub"])
        self.assertEqual(doc["bytes"], 5003)
        self.assertEqual(len(doc["pulled"]), 3)
        self.assert_read_only()
        self.assertEqual(self.dev.max_concurrency, 1)

    def test_existing_local_file(self):
        self.out.mkdir()
        (self.out / "b.epub").write_bytes(b"mine")
        result, doc = self.j("pull", "--to", str(self.out), "/Books/b.epub")
        self.assertEqual(result.code, 2, result)
        self.assertEqual([f["remote"] for f in doc["failed"]], ["/Books/b.epub"])
        self.assertEqual((self.out / "b.epub").read_bytes(), b"mine")

        result, doc = self.j("pull", "--skip-existing", "--to", str(self.out), "/Books/b.epub")
        self.assert_ok(result, doc, "pull")
        self.assertEqual(len(doc["skipped"]), 1)
        self.assertEqual((self.out / "b.epub").read_bytes(), b"mine")

        result, doc = self.j("pull", "--overwrite", "--to", str(self.out), "/Books/b.epub")
        self.assert_ok(result, doc, "pull")
        self.assertEqual((self.out / "b.epub").read_bytes(), b"E" * 5000)

    def test_odd_names(self):
        name = "we ird + 100% #1 & é書.txt"
        self.dev.add_file("/Odd + Dir/" + name, b"w")
        result, doc = self.j("pull", "--to", str(self.out), "/Odd + Dir")
        self.assert_ok(result, doc, "pull")
        self.assertEqual((self.out / "Odd + Dir" / name).read_bytes(), b"w")

    def test_missing_remote(self):
        result, doc = self.j("pull", "--to", str(self.out), "/Books/nope.epub")
        self.assertEqual(result.code, 4, result)
        self.assertIs(doc["ok"], False)

    def test_mixed_is_exit_6(self):
        result, doc = self.j("pull", "--to", str(self.out), "/Books/b.epub", "/Books/nope.epub")
        self.assertEqual(result.code, 6, result)
        self.assertEqual(len(doc["pulled"]), 1)
        self.assertEqual([f["remote"] for f in doc["failed"]], ["/Books/nope.epub"])

    def test_truncated_download_is_exit_5_and_leaves_no_file(self):
        self.dev.truncate_next_download(1000)
        result, doc = self.j("pull", "--to", str(self.out), "/Books/b.epub")
        self.assertEqual(result.code, 5, result)
        leftovers = [p.name for p in self.out.rglob("*") if p.is_file()] if self.out.exists() else []
        self.assertEqual(leftovers, [])

    def test_dry_run_writes_nothing(self):
        result, doc = self.j("pull", "--dry-run", "--to", str(self.out), "/Books")
        self.assert_ok(result, doc, "pull")
        self.assertIs(doc["dry_run"], True)
        self.assertEqual(len(doc["pulled"]), 3)
        self.assertFalse(self.out.exists())
        self.assertEqual(self.count("GET", "/download"), 0)
        self.assert_read_only()


class Rm(CliCase):
    def setUp(self):
        super().setUp()
        self.dev.add_file("/Books/a.epub", b"a")
        self.dev.add_file("/Books/Sub/b.txt", b"b")
        self.dev.add_file("/Books/Sub/Deep/c.txt", b"c")
        self.dev.add_file("/single.txt", b"s")
        self.dev.add_dir("/Empty")

    def test_file_and_empty_folder(self):
        result, doc = self.j("rm", "/single.txt", "/Empty")
        self.assert_ok(result, doc, "rm")
        self.assertEqual((sorted(doc["deleted"]), doc["failed"], doc["dry_run"]),
                         (["/Empty", "/single.txt"], [], False))
        self.assertFalse(self.dev.exists("/single.txt"))
        self.assertFalse(self.dev.exists("/Empty"))

    def test_missing(self):
        result, doc = self.j("rm", "/nope.txt")
        self.assertEqual(result.code, 4, result)
        self.assertEqual([f["path"] for f in doc["failed"]], ["/nope.txt"])

    def test_mixed_is_exit_6(self):
        result, doc = self.j("rm", "/single.txt", "/nope.txt")
        self.assertEqual(result.code, 6, result)
        self.assertEqual(doc["deleted"], ["/single.txt"])
        self.assertFalse(self.dev.exists("/single.txt"))

    def test_non_empty_folder_needs_r(self):
        before = self.dev.tree()
        result, doc = self.j("rm", "/Books")
        self.assertEqual(result.code, 4, result)
        self.assertEqual(self.dev.tree(), before)

    def test_recursive_needs_confirmation(self):
        before = self.dev.tree()
        result = self.cli("rm", "-r", "/Books")  # stdin is not a terminal, no --yes
        self.assertEqual(result.code, 2, result)
        self.assertEqual(self.dev.tree(), before)
        self.assert_read_only()

    def test_json_mode_never_prompts(self):
        before = self.dev.tree()
        result = self.cli("--json", "rm", "-r", "/Books", stdin="y\n", tty=True)
        self.assertEqual(result.code, 2, result)
        self.assertIs(result.json()["ok"], False)
        self.assertEqual(self.dev.tree(), before)

    def test_recursive_with_yes(self):
        result, doc = self.j("rm", "-r", "-y", "/Books")
        self.assert_ok(result, doc, "rm")
        self.assertEqual(self.dev.tree(), ["/Empty/", "/single.txt"])
        self.assertEqual(sorted(doc["deleted"]),
                         ["/Books", "/Books/Sub", "/Books/Sub/Deep", "/Books/Sub/Deep/c.txt",
                          "/Books/Sub/b.txt", "/Books/a.epub"])
        # depth first: contents before their folder, one request per item
        order = doc["deleted"]
        self.assertLess(order.index("/Books/Sub/Deep/c.txt"), order.index("/Books/Sub/Deep"))
        self.assertLess(order.index("/Books/Sub/Deep"), order.index("/Books/Sub"))
        self.assertEqual(order[-1], "/Books")
        self.assertEqual(self.count("POST", "/delete"), 6)
        self.assertEqual(self.dev.max_concurrency, 1)

    def test_interactive_confirmation(self):
        before = self.dev.tree()
        declined = self.cli("rm", "-r", "/Books", stdin="n\n", tty=True)
        self.assertEqual(declined.code, 2, declined)
        self.assertEqual(self.dev.tree(), before)
        default_no = self.cli("rm", "-r", "/Books", stdin="\n", tty=True)
        self.assertEqual(default_no.code, 2, default_no)
        self.assertEqual(self.dev.tree(), before)
        accepted = self.cli("rm", "-r", "/Books", stdin="y\n", tty=True)
        self.assertEqual(accepted.code, 0, accepted)
        self.assertFalse(self.dev.exists("/Books"))

    def test_dry_run(self):
        before = self.dev.tree()
        result, doc = self.j("rm", "-r", "--dry-run", "/Books")
        self.assert_ok(result, doc, "rm")
        self.assertIs(doc["dry_run"], True)
        self.assertEqual(len(doc["deleted"]), 6)
        self.assertEqual(self.dev.tree(), before)
        self.assert_read_only()

    def test_root_can_never_be_deleted(self):
        before = self.dev.tree()
        for argv in (["rm", "/"], ["rm", "-r", "-y", "/"]):
            result = self.cli(*argv)
            self.assertEqual(result.code, 2, argv)
        self.assertEqual(self.dev.tree(), before)
        self.assert_read_only()

    def test_hidden_and_protected_items_are_refused(self):
        self.dev.add_file("/.crosspoint/wifi.json", b"{}")
        self.dev.add_file("/Books/.hidden", b"h")
        self.dev.add_dir("/XTCache")
        before = self.dev.tree()
        for path in ("/.crosspoint/wifi.json", "/.crosspoint", "/Books/.hidden", "/XTCache"):
            for extra in ([], ["-r", "-y"]):
                result = self.cli("rm", *(extra + [path]))
                self.assertEqual(result.code, 4, (path, extra, result))
        self.assertEqual(self.dev.tree(), before)
        self.assert_read_only()

    def test_folder_with_hidden_content_cannot_be_removed(self):
        self.dev.add_file("/Books/.hidden", b"h")
        result = self.cli("rm", "-r", "-y", "/Books")
        self.assertNotEqual(result.code, 0)
        self.assertEqual(self.dev.tree(), ["/Books/", "/Books/.hidden", "/Empty/", "/single.txt"])
        self.assertIn("hidden", result.err.lower())


class Mv(CliCase):
    def setUp(self):
        super().setUp()
        self.dev.add_file("/Books/a.epub", b"AAA")
        self.dev.add_file("/Books/b.epub", b"BBB")
        self.dev.add_file("/Books/Folder/inner.txt", b"I")
        self.dev.add_dir("/Dest")

    def test_rename_in_place(self):
        result, doc = self.j("mv", "/Books/a.epub", "/Books/renamed.epub")
        self.assert_ok(result, doc, "mv")
        self.assertEqual((doc["source"], doc["destination"], doc["method"], doc["dry_run"]),
                         ("/Books/a.epub", "/Books/renamed.epub", "rename", False))
        self.assertEqual(self.dev.read_file("/Books/renamed.epub"), b"AAA")
        self.assertEqual(self.count("POST", "/rename"), 1)

    def test_move_into_existing_folder(self):
        result, doc = self.j("mv", "/Books/a.epub", "/Dest")
        self.assert_ok(result, doc, "mv")
        self.assertEqual((doc["destination"], doc["method"]), ("/Dest/a.epub", "move"))
        self.assertEqual(self.dev.read_file("/Dest/a.epub"), b"AAA")
        self.assertEqual(self.count("POST", "/move"), 1)

    def test_move_to_full_path_same_name(self):
        result, doc = self.j("mv", "/Books/a.epub", "/Dest/a.epub")
        self.assert_ok(result, doc, "mv")
        self.assertEqual(doc["method"], "move")
        self.assertTrue(self.dev.exists("/Dest/a.epub"))

    def test_move_and_rename_uses_webdav(self):
        result, doc = self.j("mv", "/Books/a.epub", "/Dest/z.epub")
        self.assert_ok(result, doc, "mv")
        self.assertEqual((doc["destination"], doc["method"]), ("/Dest/z.epub", "dav_move"))
        self.assertEqual(self.dev.read_file("/Dest/z.epub"), b"AAA")

    def test_folder_uses_webdav(self):
        result, doc = self.j("mv", "/Books/Folder", "/Books/Renamed Folder")
        self.assert_ok(result, doc, "mv")
        self.assertEqual(doc["method"], "dav_move")
        self.assertEqual(self.dev.read_file("/Books/Renamed Folder/inner.txt"), b"I")
        result, doc = self.j("mv", "/Books/Renamed Folder", "/Dest")
        self.assert_ok(result, doc, "mv")
        self.assertEqual((doc["destination"], doc["method"]), ("/Dest/Renamed Folder", "dav_move"))
        self.assertTrue(self.dev.exists("/Dest/Renamed Folder/inner.txt"))
        moves = [h for (m, _p, h) in self.dev.request_headers if m == "MOVE"]
        self.assertTrue(moves and all(h.get("overwrite") == "F" for h in moves))

    def test_never_overwrites(self):
        for dst in ("/Books/b.epub", "/Dest/b.epub"):
            self.dev.add_file(dst, b"BBB")
            result, doc = self.j("mv", "/Books/a.epub", dst)
            self.assert_error(result, doc, 4, "AlreadyExistsError")
            self.assertEqual(self.dev.read_file(dst), b"BBB")
            self.assertEqual(self.dev.read_file("/Books/a.epub"), b"AAA")

    def test_missing_source_and_missing_parent(self):
        result, doc = self.j("mv", "/Books/nope.epub", "/Dest")
        self.assert_error(result, doc, 4, "NotFoundError")
        result, doc = self.j("mv", "/Books/a.epub", "/No/Such/x.epub")
        self.assertEqual(result.code, 4, result)
        self.assertEqual(self.dev.read_file("/Books/a.epub"), b"AAA")

    def test_root_cannot_be_moved(self):
        result = self.cli("mv", "/", "/Dest")
        self.assertEqual(result.code, 2)
        self.assert_read_only()

    def test_dry_run(self):
        before = self.dev.tree()
        result, doc = self.j("mv", "--dry-run", "/Books/Folder", "/Dest")
        self.assert_ok(result, doc, "mv")
        self.assertEqual((doc["dry_run"], doc["destination"], doc["method"]), (True, "/Dest/Folder", "dav_move"))
        self.assertEqual(self.dev.tree(), before)
        self.assert_read_only()


class Sync(CliCase):
    def setUp(self):
        super().setUp()
        self.write_local("lib/a.epub", b"A" * 100)
        self.write_local("lib/Series/one.epub", b"1" * 2000)
        self.write_local("lib/.hidden", b"h")
        self.lib = str(self.tmp / "lib")

    def plan_ops(self, doc, *ops):
        return sorted((a["op"], a["remote"]) for a in doc["plan"] if a["op"] in (ops or (
            "mkdir", "upload", "replace", "delete_file", "delete_dir")))

    def test_dry_run_prints_the_plan_and_changes_nothing(self):
        self.dev.add_dir("/Books")
        result, doc = self.j("sync", "--dry-run", self.lib, "/Books")
        self.assert_ok(result, doc, "sync")
        self.assertIs(doc["dry_run"], True)
        self.assertEqual(self.plan_ops(doc), [("mkdir", "/Books/Series"), ("upload", "/Books/Series/one.epub"),
                                              ("upload", "/Books/a.epub")])
        for action in doc["plan"]:
            self.assertEqual(sorted(action), ["local", "op", "reason", "remote", "size"])
        self.assertEqual(doc["done"], [])
        self.assert_read_only()
        self.assertEqual(self.dev.tree(), ["/Books/"])
        human = self.cli("sync", "--dry-run", self.lib, "/Books")
        self.assertEqual(human.code, 0)
        self.assertIn("/Books/Series/one.epub", human.out)

    def test_first_run_then_nothing_to_do(self):
        result, doc = self.j("sync", self.lib, "/Books")  # /Books is created
        self.assert_ok(result, doc, "sync")
        self.assertEqual(self.dev.tree(), ["/Books/", "/Books/Series/", "/Books/Series/one.epub", "/Books/a.epub"])
        self.assertEqual((doc["failed"], doc["bytes"], doc["dry_run"]), ([], 2100, False))
        self.assertEqual(self.dev.max_concurrency, 1)
        self.dev.clear_requests()
        result, doc = self.j("sync", self.lib, "/Books")
        self.assert_ok(result, doc, "sync")
        self.assertEqual(self.plan_ops(doc), [])
        self.assertEqual(doc["bytes"], 0)
        self.assert_read_only()

    def test_changed_size_is_replaced(self):
        self.cli("sync", self.lib, "/Books")
        self.write_local("lib/a.epub", b"A" * 150)
        result, doc = self.j("sync", self.lib, "/Books")
        self.assert_ok(result, doc, "sync")
        self.assertEqual(self.plan_ops(doc), [("replace", "/Books/a.epub")])
        self.assertEqual(self.dev.read_file("/Books/a.epub"), b"A" * 150)

    def test_force(self):
        self.cli("sync", self.lib, "/Books")
        self.write_local("lib/a.epub", b"Z" * 100)  # same size: only --force sees it
        result, doc = self.j("sync", self.lib, "/Books")
        self.assertEqual(self.plan_ops(doc), [])
        result, doc = self.j("sync", "--force", self.lib, "/Books")
        self.assert_ok(result, doc, "sync")
        self.assertEqual(self.dev.read_file("/Books/a.epub"), b"Z" * 100)

    def test_without_delete_nothing_is_removed(self):
        self.dev.add_file("/Books/extra.epub", b"x")
        result, doc = self.j("sync", self.lib, "/Books")
        self.assert_ok(result, doc, "sync")
        self.assertTrue(self.dev.exists("/Books/extra.epub"))
        self.assertEqual(self.count("POST", "/delete"), 0)

    def test_delete_needs_confirmation_when_deletions_are_planned(self):
        self.dev.add_file("/Books/extra.epub", b"x")
        self.dev.add_file("/Books/OldDir/y.txt", b"y")
        result = self.cli("sync", "--delete", self.lib, "/Books")
        self.assertEqual(result.code, 2, result)
        self.assert_read_only()  # nothing at all was done, uploads included
        self.assertEqual(self.dev.tree(), ["/Books/", "/Books/OldDir/", "/Books/OldDir/y.txt", "/Books/extra.epub"])

        result, doc = self.j("sync", "--delete", "--yes", self.lib, "/Books")
        self.assert_ok(result, doc, "sync")
        self.assertEqual(self.dev.tree(), ["/Books/", "/Books/Series/", "/Books/Series/one.epub", "/Books/a.epub"])
        self.assertEqual(self.plan_ops(doc, "delete_file", "delete_dir"),
                         [("delete_dir", "/Books/OldDir"), ("delete_file", "/Books/OldDir/y.txt"),
                          ("delete_file", "/Books/extra.epub")])

    def test_delete_without_planned_deletions_needs_no_confirmation(self):
        result, doc = self.j("sync", "--delete", self.lib, "/Books")
        self.assert_ok(result, doc, "sync")
        self.assertTrue(self.dev.exists("/Books/a.epub"))

    def test_delete_dry_run_needs_no_confirmation_and_deletes_nothing(self):
        self.dev.add_file("/Books/extra.epub", b"x")
        result, doc = self.j("sync", "--delete", "--dry-run", self.lib, "/Books")
        self.assert_ok(result, doc, "sync")
        self.assertIn(("delete_file", "/Books/extra.epub"), self.plan_ops(doc))
        self.assert_read_only()

    def test_conflict_is_exit_6_and_touches_neither_side(self):
        self.dev.add_file("/Books/Series", b"a file where a folder is expected")
        result, doc = self.j("sync", self.lib, "/Books")
        self.assertEqual(result.code, 6, result)
        self.assertIs(doc["ok"], False)
        self.assertEqual([a["remote"] for a in doc["plan"] if a["op"] == "conflict"], ["/Books/Series"])
        self.assertEqual(self.dev.read_file("/Books/Series"), b"a file where a folder is expected")
        self.assertEqual(self.dev.read_file("/Books/a.epub"), b"A" * 100)  # the rest still synced

    def test_exclude(self):
        self.write_local("lib/skip.tmp", b"t")
        result, doc = self.j("sync", "--exclude", "*.tmp", "--exclude", "Series/*", self.lib, "/Books")
        self.assert_ok(result, doc, "sync")
        files = [p for p in self.dev.tree() if not p.endswith("/")]
        self.assertEqual(files, ["/Books/a.epub"])

    def test_hidden_local_files_are_never_uploaded(self):
        result, doc = self.j("sync", self.lib, "/Books")
        self.assertFalse(self.dev.exists("/Books/.hidden"))
        self.assertIn("skip", [a["op"] for a in doc["plan"]])

    def test_via_ws(self):
        result, doc = self.j("sync", "--via", "ws", self.lib, "/Books")
        self.assert_ok(result, doc, "sync")
        self.assertEqual(self.count("WS"), 2)
        self.assertEqual(self.dev.read_file("/Books/Series/one.epub"), b"1" * 2000)

    def test_failed_upload_is_reported(self):
        self.dev.fail_next("POST", "/upload", 400, "Failed to write to SD card - disk may be full")
        result, doc = self.j("sync", self.lib, "/Books")
        self.assertEqual(result.code, 6, result)
        self.assertEqual(len(doc["failed"]), 1)
        self.assertEqual(doc["failed"][0]["action"]["op"], "upload")
        self.assertTrue(doc["failed"][0]["error"])

    def test_missing_local_folder(self):
        result = self.cli("sync", str(self.tmp / "nope"), "/Books")
        self.assertEqual(result.code, 2, result)
        self.assert_read_only()

    def test_root_as_target(self):
        result, doc = self.j("sync", self.lib, "/")
        self.assert_ok(result, doc, "sync")
        self.assertEqual(self.dev.tree(), ["/Series/", "/Series/one.epub", "/a.epub"])


class Settings(CliCase):
    def by_key(self, doc):
        return {s["key"]: s for s in doc["settings"]}

    def test_list(self):
        result, doc = self.j("settings", "list")
        self.assert_ok(result, doc, "settings")
        self.assertEqual(doc["action"], "list")
        settings = self.by_key(doc)
        self.assertEqual(len(settings), 6)
        self.assertEqual(settings["sleepScreen"]["options"], ["Dark", "Light", "Custom", "Cover"])
        self.assertEqual(settings["sleepTimeoutMinutes"]["value"], 10)
        self.assertIsNone(settings["koPassword"]["value"])
        self.assert_read_only()
        human = self.cli("settings", "list")
        self.assertEqual(human.code, 0)
        for text in ("sleepScreen", "Dark", "sleepTimeoutMinutes"):
            self.assertIn(text, human.out)

    def test_get(self):
        result, doc = self.j("settings", "get", "sleepScreen", "showHiddenFiles")
        self.assert_ok(result, doc, "settings")
        self.assertEqual(doc["action"], "get")
        self.assertEqual(sorted(self.by_key(doc)), ["showHiddenFiles", "sleepScreen"])
        gets = [p for (m, p) in self.dev.requests if m == "GET" and p.startswith("/api/settings")]
        self.assertTrue(any("keys=" in p for p in gets))
        result, doc = self.j("settings", "get")
        self.assertEqual(len(doc["settings"]), 6)

    def test_get_unknown_key(self):
        result, doc = self.j("settings", "get", "noSuchSetting")
        self.assertEqual(result.code, 4, result)
        self.assertIs(doc["ok"], False)

    def test_set_each_type(self):
        result, doc = self.j("settings", "set", "showHiddenFiles=on", "sleepScreen=light",
                             "sleepTimeoutMinutes=25", "koServerUrl=http://sync.lan:8080/x?y=1")
        self.assert_ok(result, doc, "settings")
        self.assertEqual((doc["action"], doc["dry_run"]), ("set", False))
        device = {s["key"]: s["value"] for s in self.dev.settings}
        self.assertEqual((device["showHiddenFiles"], device["sleepScreen"], device["sleepTimeoutMinutes"],
                          device["koServerUrl"]), (1, 1, 25, "http://sync.lan:8080/x?y=1"))
        changed = {c["key"]: c for c in doc["changed"]}
        self.assertEqual(sorted(changed), ["koServerUrl", "showHiddenFiles", "sleepScreen", "sleepTimeoutMinutes"])
        self.assertEqual((changed["sleepTimeoutMinutes"]["old"], changed["sleepTimeoutMinutes"]["new"]), (10, 25))
        self.assertEqual(self.by_key(doc)["sleepScreen"]["value"], 1)
        self.assertEqual(len(self.dev.settings_posts), 1)
        self.assertEqual(self.dev.settings_posts[0], {"showHiddenFiles": 1, "sleepScreen": 1,
                                                      "sleepTimeoutMinutes": 25,
                                                      "koServerUrl": "http://sync.lan:8080/x?y=1"})

    def test_toggle_spellings(self):
        for word, expected in (("on", 1), ("off", 0), ("true", 1), ("false", 0), ("yes", 1), ("no", 0),
                               ("1", 1), ("0", 0), ("ON", 1), ("Off", 0)):
            result = self.cli("settings", "set", "showHiddenFiles=" + word)
            self.assertEqual(result.code, 0, (word, result))
            device = {s["key"]: s["value"] for s in self.dev.settings}
            self.assertEqual(device["showHiddenFiles"], expected, word)

    def test_enum_by_index_and_label(self):
        for value, expected in (("3", 3), ("Custom", 2), ("DARK", 0)):
            self.assertEqual(self.cli("settings", "set", "sleepScreen=" + value).code, 0, value)
            self.assertEqual({s["key"]: s["value"] for s in self.dev.settings}["sleepScreen"], expected)

    def test_invalid_input_is_refused_before_anything_is_sent(self):
        bad = (["sleepTimeoutMinutes=99"], ["sleepTimeoutMinutes=0"], ["sleepTimeoutMinutes=soon"],
               ["sleepScreen=Purple"], ["sleepScreen=4"], ["sleepScreen=-1"], ["showHiddenFiles=maybe"],
               ["noSuchSetting=1"], ["sleepScreen"], ["=5"],
               ["sleepScreen=1", "sleepTimeoutMinutes=99"])  # one bad value blocks the whole request
        for argv in bad:
            result = self.cli("settings", "set", *argv)
            self.assertEqual(result.code, 2, (argv, result))
        self.assertEqual(self.dev.settings_posts, [])
        self.assert_read_only()
        self.assertEqual({s["key"]: s["value"] for s in self.dev.settings}["sleepScreen"], 0)

    def test_dry_run(self):
        result, doc = self.j("settings", "set", "--dry-run", "sleepScreen=Cover")
        self.assert_ok(result, doc, "settings")
        self.assertIs(doc["dry_run"], True)
        self.assertEqual([(c["key"], c["old"], c["new"]) for c in doc["changed"]], [("sleepScreen", 0, 3)])
        self.assert_read_only()

    def test_secret_can_be_set_but_is_never_shown(self):
        for argv in (["settings", "set", "koPassword=hunter2-very-secret"],
                     ["--json", "settings", "set", "koPassword=hunter2-very-secret"],
                     ["-v", "settings", "set", "koPassword=hunter2-very-secret"],
                     ["settings", "list"], ["--json", "settings", "get", "koPassword"]):
            result = self.cli(*argv)
            self.assertEqual(result.code, 0, (argv, result))
            self.assertNotIn("hunter2", result.out, argv)
            self.assertNotIn("hunter2", result.err, argv)
        self.assertEqual(self.dev.secrets["koPassword"], "hunter2-very-secret")

    def test_device_applying_fewer_settings_is_exit_4(self):
        self.dev.fail_next("POST", "/api/settings", 200, "Applied 0 setting(s)")
        result, doc = self.j("settings", "set", "sleepScreen=Light")
        self.assertEqual(result.code, 4, result)
        self.assertIs(doc["ok"], False)

    def test_string_too_long_is_exit_4(self):
        result, doc = self.j("settings", "set", "koServerUrl=" + "x" * 200)
        self.assertEqual(result.code, 4, result)
        self.assertEqual({s["key"]: s["value"] for s in self.dev.settings}["koServerUrl"], "https://example.org")

    def test_value_containing_equals_sign(self):
        self.assertEqual(self.cli("settings", "set", "koServerUrl=http://h/?a=b=c").code, 0)
        self.assertEqual({s["key"]: s["value"] for s in self.dev.settings}["koServerUrl"], "http://h/?a=b=c")


class Firmware(CliCase):
    def setUp(self):
        super().setUp()
        self.hub = support.FakeGitHub().start()
        self.addCleanup(self.hub.stop)
        patcher = self.hub.patched_into_xpoint()
        patcher.__enter__()
        self.addCleanup(patcher.__exit__, None, None, None)
        self.image = self.hub.assets["crosspoint-2.1.0-x3-x4.bin"]

    def local_image(self, name="crosspoint-2.1.0-x3-x4.bin", **kwargs):
        return self.write_local("fw/" + name, support.make_firmware_image(**kwargs) if kwargs else self.image)

    # -- latest ---------------------------------------------------------------
    def test_latest_with_device_up_to_date(self):
        result, doc = self.j("firmware", "latest")
        self.assert_ok(result, doc, "firmware latest")
        self.assertEqual(doc["release"]["tag"], "2.1.0")
        self.assertEqual(len(doc["release"]["assets"]), 10)
        self.assertIsNotNone(doc["device"])
        self.assertIs(doc["update_available"], False)
        self.assert_read_only()
        self.assertEqual(support.BLOCKED, [])

    def test_latest_with_older_device(self):
        self.dev.version = "2.0.3"
        result, doc = self.j("firmware", "latest")
        self.assert_ok(result, doc, "firmware latest")
        self.assertIs(doc["update_available"], True)
        human = self.cli("firmware", "latest")
        self.assertEqual(human.code, 0)
        self.assertIn("2.1.0", human.out)
        self.assertIn("2.0.3", human.out)

    def test_latest_with_unparseable_device_version(self):
        self.dev.version = "nightly-abcdef0"
        result, doc = self.j("firmware", "latest")
        self.assertEqual(result.code, 0, result)
        self.assertIsNone(doc["update_available"])

    def test_latest_without_a_reachable_device_is_not_an_error(self):
        result = support.run_cli(["--json", "firmware", "latest", "--host", "127.0.0.1",
                                  "--port", str(support.free_port())])
        doc = result.json()
        self.assert_ok(result, doc, "firmware latest")
        self.assertIsNone(doc["device"])
        self.assertIsNone(doc["update_available"])
        self.assertEqual(doc["release"]["tag"], "2.1.0")

    def test_latest_by_tag_and_unknown_tag(self):
        result, doc = self.j("firmware", "latest", "--tag", "2.1.0")
        self.assert_ok(result, doc, "firmware latest")
        result, doc = self.j("firmware", "latest", "--tag", "9.9.9")
        self.assert_error(result, doc, 7, "FirmwareError")

    def test_latest_lookup_failure_is_exit_7(self):
        self.hub.api_status = 403
        result, doc = self.j("firmware", "latest")
        self.assert_error(result, doc, 7, "FirmwareError")
        self.assertIn("rate limit", doc["error"]["message"].lower())

    # -- download ---------------------------------------------------------------
    def test_download_for_the_connected_device(self):
        out = self.tmp / "images"
        result, doc = self.j("firmware", "download", "--out", str(out))
        self.assert_ok(result, doc, "firmware download")
        self.assertEqual(doc["asset"]["name"], "crosspoint-2.1.0-x3-x4.bin")  # device says X4
        self.assertEqual((out / "crosspoint-2.1.0-x3-x4.bin").read_bytes(), self.image)
        self.assertEqual(doc["image"]["board_tag"], "x4")
        self.assertEqual(doc["image"]["size"], len(self.image))
        self.assertEqual(sorted(p.name for p in out.iterdir()), ["crosspoint-2.1.0-x3-x4.bin"])
        self.assert_read_only()

    def test_download_explicit_board_needs_no_device(self):
        out = self.tmp / "images"
        result = support.run_cli(["--json", "firmware", "download", "--board", "sticky", "--out", str(out),
                                  "--host", "127.0.0.1", "--port", str(support.free_port())])
        doc = result.json()
        self.assert_ok(result, doc, "firmware download")
        self.assertEqual(doc["asset"]["board"], "sticky")
        self.assertTrue((out / "crosspoint-2.1.0-sticky.bin").is_file())

    def test_download_defaults_to_current_directory(self):
        result = self.cli("--json", "firmware", "download", "--board", "x4c", cwd=self.tmp)
        self.assertEqual(result.code, 0, result)
        self.assertTrue((self.tmp / "crosspoint-2.1.0-x4c.bin").is_file())

    def test_download_unknown_model_asks_for_board(self):
        self.dev.device = "Mystery Board 9000"
        result, doc = self.j("firmware", "download", "--out", str(self.tmp / "images"))
        self.assertEqual(result.code, 2, result)
        self.assertIn("--board", doc["error"]["message"])
        self.assertIn("x3-x4", doc["error"]["message"])

    def test_download_bad_board(self):
        result = self.cli("firmware", "download", "--board", "toaster", "--out", str(self.tmp / "images"))
        self.assertIn(result.code, (2, 7))
        self.assertFalse((self.tmp / "images").exists() and list((self.tmp / "images").iterdir()))

    def test_download_checksum_mismatch_is_exit_7(self):
        self.hub.wrong_digest.append("crosspoint-2.1.0-x3-x4.bin")
        out = self.tmp / "images"
        result, doc = self.j("firmware", "download", "--out", str(out))
        self.assert_error(result, doc, 7, "FirmwareError")
        self.assertEqual(list(out.iterdir()) if out.exists() else [], [])

    # -- push -----------------------------------------------------------------
    def test_push_local_file(self):
        self.dev.version = "2.0.0"
        self.dev.add_file("/firmware.bin", b"an older image")
        path = self.local_image()
        result, doc = self.j("firmware", "push", str(path), "--yes")
        self.assert_ok(result, doc, "firmware push")
        self.assertEqual((doc["remote"], doc["dry_run"]), ("/firmware.bin", False))
        self.assertEqual(self.dev.read_file("/firmware.bin"), self.image)  # replaced
        self.assertEqual(doc["image"]["board_tag"], "x4")
        self.assertIsInstance(doc["next_steps"], list)
        self.assertGreaterEqual(len(doc["next_steps"]), 2)
        self.assertIn("SD Card Firmware Update", " ".join(doc["next_steps"]))
        human_text = " ".join(doc["next_steps"]).lower()
        self.assertIn("firmware.bin", human_text)

    def test_push_human_output_explains_the_on_device_steps(self):
        self.dev.version = "2.0.0"
        result = self.cli("firmware", "push", str(self.local_image()), "-y")
        self.assertEqual(result.code, 0, result)
        self.assertIn("SD Card Firmware Update", result.out + result.err)

    def test_push_needs_confirmation(self):
        self.dev.version = "2.0.0"
        result = self.cli("firmware", "push", str(self.local_image()))
        self.assertEqual(result.code, 2, result)
        self.assertFalse(self.dev.exists("/firmware.bin"))
        self.assert_read_only()
        declined = self.cli("firmware", "push", str(self.local_image()), stdin="n\n", tty=True)
        self.assertEqual(declined.code, 2)
        self.assertFalse(self.dev.exists("/firmware.bin"))
        accepted = self.cli("firmware", "push", str(self.local_image()), stdin="y\n", tty=True)
        self.assertEqual(accepted.code, 0, accepted)
        self.assertTrue(self.dev.exists("/firmware.bin"))

    def test_push_refuses_when_not_newer_unless_forced(self):
        path = self.local_image()  # 2.1.0 onto a device already running 2.1.0
        result, doc = self.j("firmware", "push", str(path), "--yes")
        self.assertEqual(result.code, 2, result)
        self.assertFalse(self.dev.exists("/firmware.bin"))
        self.assert_read_only()
        result, doc = self.j("firmware", "push", str(path), "--yes", "--force")
        self.assert_ok(result, doc, "firmware push")
        self.assertEqual(self.dev.read_file("/firmware.bin"), self.image)

    def test_push_board_mismatch_is_exit_7_and_uploads_nothing(self):
        self.dev.version = "2.0.0"
        path = self.local_image()
        result, doc = self.j("firmware", "push", str(path), "--board", "sticky", "--yes")
        self.assert_error(result, doc, 7, "FirmwareError")
        self.assertFalse(self.dev.exists("/firmware.bin"))
        self.assert_read_only()

    def test_push_wrong_image_for_the_connected_device(self):
        self.dev.version = "2.0.0"
        path = self.write_local("fw/crosspoint-2.1.0-sticky.bin", self.hub.assets["crosspoint-2.1.0-sticky.bin"])
        result, doc = self.j("firmware", "push", str(path), "--yes", "--force")
        self.assert_error(result, doc, 7, "FirmwareError")
        self.assertFalse(self.dev.exists("/firmware.bin"))

    def test_push_rejects_a_file_that_is_not_firmware(self):
        self.dev.version = "2.0.0"
        path = self.write_local("fw/crosspoint-2.1.0-x3-x4.bin", b"PK\x03\x04" + b"\x00" * 80000)
        result, doc = self.j("firmware", "push", str(path), "--yes")
        self.assert_error(result, doc, 7, "FirmwareError")
        self.assert_read_only()

    def test_push_missing_file(self):
        result = self.cli("firmware", "push", str(self.tmp / "nope.bin"), "--yes")
        self.assertIn(result.code, (2, 7))
        self.assert_read_only()

    def test_push_refuses_boards_without_sd_update(self):
        self.dev.version = "2.0.0"
        path = self.write_local("fw/crosspoint-2.1.0-picco.bin", self.hub.assets["crosspoint-2.1.0-picco.bin"])
        result, doc = self.j("firmware", "push", str(path), "--board", "picco", "--yes")
        self.assertEqual(result.code, 2, result)
        self.assertFalse(self.dev.exists("/firmware.bin"))
        self.assert_read_only()

    def test_push_dry_run(self):
        self.dev.version = "2.0.0"
        result, doc = self.j("firmware", "push", str(self.local_image()), "--dry-run")
        self.assert_ok(result, doc, "firmware push")
        self.assertIs(doc["dry_run"], True)
        self.assertFalse(self.dev.exists("/firmware.bin"))
        self.assert_read_only()

    def test_push_without_file_downloads_the_release_image(self):
        self.dev.version = "2.0.0"
        result, doc = self.j("firmware", "push", "--yes", cwd=self.tmp)
        self.assert_ok(result, doc, "firmware push")
        self.assertEqual(self.dev.read_file("/firmware.bin"), self.image)
        # downloaded to a temporary folder, not left in the working directory
        self.assertEqual([p.name for p in self.tmp.iterdir() if p.suffix == ".bin"], [])
        self.assertEqual(support.BLOCKED, [])

    def test_push_without_file_and_bad_download(self):
        self.dev.version = "2.0.0"
        self.hub.wrong_digest.append("crosspoint-2.1.0-x3-x4.bin")
        result, doc = self.j("firmware", "push", "--yes")
        self.assert_error(result, doc, 7, "FirmwareError")
        self.assertFalse(self.dev.exists("/firmware.bin"))

    def test_push_unknown_local_version_proceeds_with_a_warning(self):
        path = self.write_local("fw/custom-build.bin", self.image)
        result = self.cli("firmware", "push", str(path), "--yes")
        self.assertEqual(result.code, 0, result)
        self.assertTrue(result.err.strip())
        self.assertEqual(self.dev.read_file("/firmware.bin"), self.image)

    def test_push_upload_failure_keeps_exit_code_of_the_cause(self):
        self.dev.version = "2.0.0"
        self.dev.set_disk_full(True)
        result, doc = self.j("firmware", "push", str(self.local_image()), "--yes")
        self.assertEqual(result.code, 4, result)
        self.assertFalse(self.dev.exists("/firmware.bin"))


class Backup(CliCase):
    def setUp(self):
        super().setUp()
        self.dev.add_file("/Books/b.epub", b"E" * 5000)
        self.dev.add_file("/Books/Series/one.txt", b"1")
        self.dev.add_file("/notes.md", b"# n")
        self.dev.add_dir("/EmptyDir")
        self.dest = self.tmp / "backups"

    def backup_dir(self):
        folders = [p for p in self.dest.iterdir() if p.is_dir()]
        self.assertEqual(len(folders), 1)
        self.assertRegex(folders[0].name, r"^crosspoint-backup-\d{8}-\d{6}$")
        return folders[0]

    def test_full_backup(self):
        result, doc = self.j("backup", "--to", str(self.dest))
        self.assert_ok(result, doc, "backup")
        folder = self.backup_dir()
        self.assertEqual(doc["directory"], str(folder))
        self.assertEqual((doc["files"], doc["bytes"], doc["failed"], doc["dry_run"]), (3, 5004, [], False))
        self.assertEqual((folder / "sdcard" / "Books" / "b.epub").read_bytes(), b"E" * 5000)
        self.assertEqual((folder / "sdcard" / "Books" / "Series" / "one.txt").read_bytes(), b"1")
        self.assertEqual((folder / "sdcard" / "notes.md").read_bytes(), b"# n")
        status = json.loads((folder / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["version"], "2.1.0")
        settings = json.loads((folder / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(s["key"] for s in settings),
                         sorted(s["key"] for s in self.dev.settings))
        self.assertIn("options", [s for s in settings if s["key"] == "sleepScreen"][0])  # raw device JSON
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(manifest), ["created", "files", "firmware", "host", "skipped"])
        self.assertEqual(manifest["host"], "127.0.0.1")
        self.assertEqual(manifest["firmware"], "2.1.0")
        self.assertEqual(sorted((f["path"], f["size"]) for f in manifest["files"]),
                         [("/Books/Series/one.txt", 1), ("/Books/b.epub", 5000), ("/notes.md", 3)])
        self.assertEqual(sorted(p.name for p in self.tmp.rglob("*.part")), [])

    def test_backup_never_changes_the_device(self):
        before = self.dev.tree()
        self.cli("backup", "--to", str(self.dest))
        self.assert_read_only()
        self.assertEqual(self.dev.tree(), before)
        self.assertEqual(self.dev.max_concurrency, 1)

    def test_subfolder_and_no_settings(self):
        result, doc = self.j("backup", "--to", str(self.dest), "--path", "/Books", "--no-settings")
        self.assert_ok(result, doc, "backup")
        folder = self.backup_dir()
        self.assertEqual(doc["files"], 2)
        self.assertFalse((folder / "settings.json").exists())
        self.assertTrue((folder / "status.json").exists())
        files = sorted(p.name for p in (folder / "sdcard").rglob("*") if p.is_file())
        self.assertEqual(files, ["b.epub", "one.txt"])
        self.assertEqual(self.count("GET", "/api/settings"), 0)

    def test_defaults_to_the_current_directory(self):
        result = self.cli("backup", cwd=self.tmp)
        self.assertEqual(result.code, 0, result)
        self.assertEqual(len([p for p in self.tmp.iterdir() if p.name.startswith("crosspoint-backup-")]), 1)

    def test_refused_items_are_skipped_not_failed(self):
        self.dev.add_file("/Books/.hidden", b"h")
        self.dev.add_file("/.crosspoint/wifi.json", b'{"password":"WIFI-SECRET"}')
        for setting in self.dev.settings:
            if setting["key"] == "showHiddenFiles":
                setting["value"] = 1  # now the listing shows them, but /download refuses
        result, doc = self.j("backup", "--to", str(self.dest))
        self.assert_ok(result, doc, "backup")
        self.assertEqual(doc["failed"], [])
        self.assertEqual(doc["files"], 3)
        skipped = [s["path"] for s in doc["skipped"]]
        self.assertIn("/Books/.hidden", skipped)
        self.assertTrue(all(s["reason"] for s in doc["skipped"]))
        folder = self.backup_dir()
        for path in folder.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"WIFI-SECRET", path.read_bytes(), path)
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        self.assertIn("/Books/.hidden", [s["path"] for s in manifest["skipped"]])

    def test_human_summary_mentions_what_is_not_included(self):
        result = self.cli("backup", "--to", str(self.dest))
        self.assertEqual(result.code, 0, result)
        self.assertIn("hidden", (result.out + result.err).lower())

    def test_dry_run(self):
        result, doc = self.j("backup", "--dry-run", "--to", str(self.dest))
        self.assert_ok(result, doc, "backup")
        self.assertIs(doc["dry_run"], True)
        self.assertEqual((doc["files"], doc["bytes"]), (3, 5004))
        self.assertFalse(self.dest.exists() and any(self.dest.iterdir()))
        self.assertEqual(self.count("GET", "/download"), 0)
        self.assert_read_only()

    def test_existing_backup_folder_is_exit_2(self):
        import time
        self.dest.mkdir()
        now = time.time()
        for offset in range(0, 6):  # whichever second the command runs in, local time or UTC
            for stamp in (time.localtime(now + offset), time.gmtime(now + offset)):
                (self.dest / time.strftime("crosspoint-backup-%Y%m%d-%H%M%S", stamp)).mkdir(exist_ok=True)
        before = sorted(p.name for p in self.dest.rglob("*"))
        result, doc = self.j("backup", "--to", str(self.dest))
        self.assertEqual(result.code, 2, result)
        self.assertEqual(sorted(p.name for p in self.dest.rglob("*")), before)
        self.assertEqual(self.count("GET", "/download"), 0)

    def test_missing_remote_folder(self):
        result, doc = self.j("backup", "--to", str(self.dest), "--path", "/Nope")
        self.assertEqual(result.code, 4, result)

    def test_truncated_download_is_a_failure(self):
        self.dev.add_file("/Books/Series/one.txt", b"11111")
        self.dev.truncate_next_download(2)  # every file is longer than two bytes
        result, doc = self.j("backup", "--to", str(self.dest))
        self.assertIn(result.code, (5, 6), result)
        self.assertEqual(len(doc["failed"]), 1)
        self.assertEqual(doc["files"], 2)
        self.assertEqual(sorted(p.name for p in self.tmp.rglob("*.part")), [])


class Convert(support.TempDirCase):
    def no_device(self):
        def boom(*_a, **_k):
            raise AssertionError("convert must not look for a device")
        return support.patch_everywhere("discover", boom, "xpoint.discovery")

    def test_convert(self):
        source = self.write_local("notes.md", b"# One\n\nText.\n\n# Two\n\nMore.\n")
        out = self.tmp / "out.epub"
        with self.no_device():
            result = support.run_cli(["--json", "convert", "-o", str(out), "--title", "My Notes",
                                      "--author", "Me", "--language", "en-GB", str(source)])
        doc = result.json()
        self.assertEqual(result.code, 0, result)
        self.assertEqual((doc["ok"], doc["command"], doc["source"], doc["output"], doc["chapters"]),
                         (True, "convert", str(source), str(out), 2))
        with zipfile.ZipFile(str(out)) as archive:
            self.assertEqual(archive.namelist()[0], "mimetype")
            opf = archive.read("OEBPS/content.opf").decode("utf-8")
        self.assertIn("My Notes", opf)
        self.assertIn("en-GB", opf)
        self.assertRegex(opf, r"<dc:creator[^>]*>Me</dc:creator>")

    def test_default_output_name(self):
        source = self.write_local("story.txt", b"Once upon a time.\n")
        with self.no_device():
            result = support.run_cli(["convert", str(source)])
        self.assertEqual(result.code, 0, result)
        self.assertTrue(zipfile.is_zipfile(str(self.tmp / "story.epub")))
        self.assertIn("story.epub", result.out)

    def test_existing_output_is_exit_2(self):
        source = self.write_local("story.txt", b"Once.\n")
        existing = self.write_local("story.epub", b"keep me")
        result = support.run_cli(["--json", "convert", str(source)])
        self.assertEqual(result.code, 2, result)
        self.assertEqual(result.json()["error"]["type"], "LocalPathError")
        self.assertEqual(existing.read_bytes(), b"keep me")

    def test_unsupported_type_is_exit_8(self):
        source = self.write_local("paper.pdf", b"%PDF")
        result = support.run_cli(["--json", "convert", str(source)])
        self.assertEqual(result.code, 8, result)
        doc = result.json()
        self.assertEqual((doc["ok"], doc["command"], doc["error"]["type"], doc["error"]["exit_code"]),
                         (False, "convert", "ConversionError", 8))

    def test_missing_source(self):
        result = support.run_cli(["convert", str(self.tmp / "nope.md")])
        self.assertIn(result.code, (2, 8))


class JsonContract(CliCase):
    """Every command, success or failure, prints exactly one JSON object."""

    def test_one_object_per_run(self):
        self.dev.add_file("/Books/a.epub", b"a")
        local = self.write_local("x.txt", b"x")
        runs = (
            ["info"], ["ls", "/"], ["ls", "/Nope"], ["mkdir", "/New"], ["mkdir", "/New"],
            ["send", str(local)], ["send", str(local)], ["pull", "--to", str(self.tmp / "o"), "/Books/a.epub"],
            ["rm", "/x.txt"], ["rm", "/x.txt"], ["rm", "-r", "/Books"], ["mv", "/Books/a.epub", "/Books/b.epub"],
            ["mv", "/Nope", "/x"], ["sync", "--dry-run", str(self.tmp), "/S"], ["settings", "list"],
            ["settings", "get", "nope"], ["settings", "set", "sleepScreen=1"],
            ["settings", "set", "sleepScreen=99"], ["backup", "--dry-run", "--to", str(self.tmp / "b")],
            ["ls", "bad:path"],
        )
        for argv in runs:
            result = self.cli("--json", *argv)
            try:
                doc = result.json()
            except Exception as exc:
                self.fail("%r did not print one JSON object: %s\n%r" % (argv, exc, result))
            self.assertEqual(result.out.strip().count("\n"), 0, argv)
            self.assertIn("ok", doc, argv)
            self.assertEqual(doc["ok"], result.code == 0, argv)
            expected_command = " ".join(argv[:2]) if argv[0] == "firmware" else argv[0]
            self.assertEqual(doc["command"], expected_command, argv)
            if not doc["ok"]:
                self.assertEqual(doc["error"]["exit_code"], result.code, argv)
                self.assertRegex(doc["error"]["type"], r"^[A-Z][A-Za-z]+Error$", argv)

    def test_warnings_never_pollute_json_stdout(self):
        self.dev.version = "1.2.3"
        self.dev.firmware_family = "somefork"
        self.dev.add_file("/a.txt", b"a")
        result = self.cli("--json", "ls", "/")
        self.assertEqual(result.code, 0)
        self.assertEqual([e["name"] for e in result.json()["entries"]], ["a.txt"])
        self.assertTrue(result.err.strip())

    def test_status_is_checked_once_per_command(self):
        self.dev.add_file("/Books/a.epub", b"a")
        local = self.write_local("lib/x.txt", b"x")
        for argv in (["ls", "-R", "/"], ["send", str(local)], ["sync", str(self.tmp / "lib"), "/S"],
                     ["pull", "--to", str(self.tmp / "o"), "/Books"], ["rm", "/x.txt"],
                     ["backup", "--to", str(self.tmp / "b")], ["settings", "list"]):
            self.dev.clear_requests()
            result = self.cli("--json", *argv)
            self.assertEqual(result.code, 0, (argv, result))
            self.assertEqual(self.count("GET", "/api/status"), 1, argv)

    def test_quiet_human_mode_still_reports_errors(self):
        result = self.cli("-q", "ls", "/Nope")
        self.assertEqual(result.code, 4)
        self.assertTrue(result.err.strip())

    def test_progress_only_on_a_terminal_and_never_with_quiet_or_json(self):
        local = self.write_local("big.bin", b"x" * 300000)
        shown = self.cli("send", str(local), err_tty=True)
        self.assertEqual(shown.code, 0, shown)
        self.assertIn("%", shown.err)
        self.assertNotIn("%", shown.out)
        for flag in ("--quiet", "--json"):
            hidden = self.cli(flag, "send", "--overwrite", str(local), err_tty=True)
            self.assertEqual(hidden.code, 0, (flag, hidden))
            self.assertNotIn("%", hidden.err, flag)
            self.assertNotIn("\r", hidden.err, flag)

    def test_no_progress_noise_when_not_a_terminal(self):
        local = self.write_local("big.bin", b"x" * 200000)
        result = self.cli("send", str(local))
        self.assertEqual(result.code, 0, result)
        self.assertNotIn("\r", result.err)
        self.assertNotIn("\r", result.out)


if __name__ == "__main__":
    unittest.main()
