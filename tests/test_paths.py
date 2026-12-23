"""Remote path helpers and the exception hierarchy (architecture 3 and 4.2)."""
from __future__ import annotations

import unittest

try:
    from tests import support  # noqa: F401
except ImportError:
    import support  # noqa: F401

from xpoint import client, errors


class NormalizeRemotePath(unittest.TestCase):
    def test_root_forms(self):
        self.assertEqual(client.normalize_remote_path(""), "/")
        self.assertEqual(client.normalize_remote_path("/"), "/")
        self.assertEqual(client.normalize_remote_path("//"), "/")

    def test_adds_leading_slash_and_cleans_up(self):
        n = client.normalize_remote_path
        self.assertEqual(n("Books"), "/Books")
        self.assertEqual(n("/Books/"), "/Books")
        self.assertEqual(n("//Books//Sci Fi///a.epub/"), "/Books/Sci Fi/a.epub")
        self.assertEqual(n("/Bücher/Ünïcödé 書.epub"), "/Bücher/Ünïcödé 書.epub")
        self.assertEqual(n("/a+b & c #1 100%.txt"), "/a+b & c #1 100%.txt")

    def test_dot_components_are_rejected_not_resolved(self):
        for bad in ("/a/../b", "..", "/..", "/a/./b", "./a", "/a/.."):
            with self.assertRaises(errors.InvalidPathError, msg=bad):
                client.normalize_remote_path(bad)

    def test_fat_forbidden_characters(self):
        for ch in '\\:*?"<>|':
            with self.assertRaises(errors.InvalidPathError, msg=ch):
                client.normalize_remote_path("/Books/a%sb.epub" % ch)

    def test_control_characters(self):
        for ch in ("\x00", "\x01", "\n", "\r", "\t", "\x1f"):
            with self.assertRaises(errors.InvalidPathError, msg=repr(ch)):
                client.normalize_remote_path("/Books/a%sb" % ch)

    def test_leading_space_trailing_dot_or_space(self):
        for bad in ("/ lead", "/Books/ lead.txt", "/trail.", "/Books./a", "/trail ", "/Books /a"):
            with self.assertRaises(errors.InvalidPathError, msg=bad):
                client.normalize_remote_path(bad)

    def test_too_long(self):
        with self.assertRaises(errors.InvalidPathError):
            client.normalize_remote_path("/" + "a" * 300)
        with self.assertRaises(errors.InvalidPathError):
            client.normalize_remote_path("/" + "é" * 200)  # 400 UTF-8 bytes
        self.assertEqual(client.normalize_remote_path("/" + "a" * 100), "/" + "a" * 100)


class SplitJoinValidate(unittest.TestCase):
    def test_split_remote(self):
        self.assertEqual(client.split_remote("/Books/a.epub"), ("/Books", "a.epub"))
        self.assertEqual(client.split_remote("/a.epub"), ("/", "a.epub"))
        self.assertEqual(client.split_remote("/A/B/C"), ("/A/B", "C"))
        self.assertEqual(client.split_remote("/"), ("/", ""))

    def test_join_remote(self):
        self.assertEqual(client.join_remote("/Books", "a.epub"), "/Books/a.epub")
        self.assertEqual(client.join_remote("/", "a.epub"), "/a.epub")
        self.assertEqual(client.join_remote("/Books/", "My Book.epub"), "/Books/My Book.epub")
        for bad in ("a/b", "..", "", "a:b", "x."):
            with self.assertRaises(errors.InvalidPathError, msg=bad):
                client.join_remote("/Books", bad)

    def test_validate_name_accepts_ordinary_names(self):
        for good in ("a.epub", "My Book (2nd ed.) [x].epub", "書.txt", "a+b&c#d%e.md", "x" * 200):
            self.assertIsNone(client.validate_name(good))

    def test_validate_name_rejects(self):
        for bad in ("", ".", "..", "a/b", "a\\b", "a:b", "a*b", "a?b", 'a"b', "a<b", "a>b", "a|b",
                    " lead", "trail ", "trail.", "new\nline", "x" * 256):
            with self.assertRaises(errors.InvalidPathError, msg=repr(bad)):
                client.validate_name(bad)

    def test_protected_helpers(self):
        self.assertTrue(client.is_protected_name(".hidden"))
        self.assertTrue(client.is_protected_name(".crosspoint"))
        self.assertTrue(client.is_protected_name("XTCache"))
        self.assertTrue(client.is_protected_name("System Volume Information"))
        self.assertFalse(client.is_protected_name("Books"))
        self.assertFalse(client.is_protected_name("a.epub"))
        self.assertTrue(client.is_protected_path("/Books/.hidden/a.epub"))
        self.assertTrue(client.is_protected_path("/.crosspoint/wifi.json"))
        self.assertTrue(client.is_protected_path("/XTCache"))
        self.assertFalse(client.is_protected_path("/Books/a.epub"))
        self.assertFalse(client.is_protected_path("/"))

    def test_constants(self):
        self.assertEqual(client.DEFAULT_HTTP_PORT, 80)
        self.assertEqual(client.DEFAULT_WS_PORT, 81)
        self.assertEqual(client.SYSTEM_NAMES, ("System Volume Information", "XTCache"))
        self.assertEqual(client.FAT_FORBIDDEN_CHARS, '\\/:*?"<>|')
        self.assertEqual(client.MIN_TESTED_VERSION, (2, 1, 0))


class ErrorHierarchy(unittest.TestCase):
    def test_exit_codes(self):
        expected = {
            "XPointError": 1, "UsageError": 2, "InvalidPathError": 2, "LocalPathError": 2,
            "DeviceNotFoundError": 3, "DeviceUnreachableError": 3, "NotCrossPointError": 3,
            "DeviceError": 4, "NotFoundError": 4, "AlreadyExistsError": 4,
            "ProtectedPathError": 4, "DirectoryNotEmptyError": 4,
            "TransferError": 5, "PartialFailureError": 6, "FirmwareError": 7, "ConversionError": 8,
        }
        for name, code in expected.items():
            cls = getattr(errors, name)
            self.assertTrue(issubclass(cls, errors.XPointError), name)
            self.assertEqual(cls.exit_code, code, name)

    def test_inheritance(self):
        self.assertTrue(issubclass(errors.InvalidPathError, errors.UsageError))
        self.assertTrue(issubclass(errors.LocalPathError, errors.UsageError))
        for name in ("NotFoundError", "AlreadyExistsError", "ProtectedPathError", "DirectoryNotEmptyError"):
            self.assertTrue(issubclass(getattr(errors, name), errors.DeviceError), name)
        self.assertFalse(issubclass(errors.TransferError, errors.DeviceError))

    def test_device_error_attributes(self):
        exc = errors.DeviceError("The reader said no.", status=409, method="POST", path="/rename",
                                 device_message="Target already exists")
        self.assertEqual(str(exc), "The reader said no.")
        self.assertEqual(exc.status, 409)
        self.assertEqual(exc.device_message, "Target already exists")
        bare = errors.DeviceError("x")
        self.assertIsNone(bare.status)
        self.assertIsNone(bare.device_message)
        sub = errors.NotFoundError("gone", status=404)
        self.assertEqual((sub.status, sub.exit_code), (404, 4))

    def test_package_reexports(self):
        import xpoint
        self.assertEqual(xpoint.__version__, "0.1.0")
        for name in ("DeviceClient", "DeviceStatus", "RemoteEntry", "Setting", "XPointError",
                     "DeviceUnreachableError", "TransferError", "FirmwareError"):
            self.assertTrue(hasattr(xpoint, name), name)


if __name__ == "__main__":
    unittest.main()
