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

    def test_length_limit_is_255_utf16_units_not_bytes(self):
        """Issue #27: the card stores long names as UTF-16; 3-byte characters count once."""
        fits = ("a" * 255, "\u00e9" * 200, "\u00e9" * 255, "\u66f8" * 255, "\u66f8" * 86 + ".epub",
                "\u0416" * 250 + ".epub", "\U0001F600" * 127)
        for name in fits:
            self.assertEqual(client.normalize_remote_path("/Books/" + name), "/Books/" + name, repr(name[:3]))
            client.validate_name(name)  # does not raise
        too_long = ("a" * 256, "\u00e9" * 256, "\u66f8" * 256, "\U0001F600" * 128,   # an emoji is two units
                    "\U0001F600" * 127 + "ab")
        for name in too_long:
            with self.assertRaises(errors.InvalidPathError, msg=repr(name[:3])):
                client.normalize_remote_path("/Books/" + name)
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
            "TransferError": 5, "PartialFailureError": 6,
        }
        for name, code in expected.items():
            cls = getattr(errors, name)
            self.assertTrue(issubclass(cls, errors.XPointError), name)
            self.assertEqual(cls.exit_code, code, name)

    def test_error_codes_and_hints(self):
        """Architecture section 16.5: each class carries its stable code and default hint."""
        expected = {
            "XPointError": ("internal_error", 1), "UsageError": ("usage", 2),
            "InvalidPathError": ("invalid_path", 2), "LocalPathError": ("local_path", 2),
            "DeviceNotFoundError": ("device_not_found", 3),
            "DeviceUnreachableError": ("device_unreachable", 3),
            "NotCrossPointError": ("not_crosspoint", 3),
            "DeviceError": ("device_error", 4), "NotFoundError": ("not_found", 4),
            "AlreadyExistsError": ("already_exists", 4), "ProtectedPathError": ("protected_path", 4),
            "DirectoryNotEmptyError": ("directory_not_empty", 4),
            "TransferError": ("transfer_failed", 5), "PartialFailureError": ("partial_failure", 6),
            "OutcomeUnknownError": ("outcome_unknown", 5),
        }
        hints = set()
        for name, (code, exit_code) in expected.items():
            cls = getattr(errors, name)
            self.assertEqual((cls.code, cls.exit_code), (code, exit_code), name)
            self.assertIsInstance(cls.hint, str, name)
            self.assertTrue(cls.hint.strip(), "%s needs a default hint" % name)
            exc = cls("Something went wrong.")
            self.assertEqual((str(exc), exc.code, exc.hint), ("Something went wrong.", code, cls.hint), name)
            hints.add(cls.hint)
        self.assertEqual(len(hints), len(expected), "every row of the table has its own hint")
        self.assertIn("--host", errors.DeviceNotFoundError.hint)
        self.assertIn("File Transfer", errors.DeviceUnreachableError.hint)
        self.assertIn("xpoint ls", errors.NotFoundError.hint)
        self.assertIn("--overwrite", errors.AlreadyExistsError.hint)
        self.assertIn("rm -r", errors.DirectoryNotEmptyError.hint)
        self.assertIn("xpoint ls", errors.OutcomeUnknownError.hint)
        self.assertTrue(issubclass(errors.OutcomeUnknownError, errors.TransferError))

    def test_code_and_hint_can_be_set_per_instance(self):
        exc = errors.UsageError("Refusing to delete 1 item without --yes.", code="confirmation_required",
                                hint="Re-run with --yes, or use --dry-run first.")
        self.assertEqual((exc.code, exc.hint, exc.exit_code),
                         ("confirmation_required", "Re-run with --yes, or use --dry-run first.", 2))
        self.assertEqual(errors.UsageError.code, "usage", "the class default is left alone")
        only_code = errors.DeviceNotFoundError("Two readers answered.", code="multiple_devices")
        self.assertEqual((only_code.code, only_code.hint), ("multiple_devices", errors.DeviceNotFoundError.hint))
        device = errors.DeviceError("The reader ignored the value.", status=200, code="setting_not_applied",
                                    hint="Re-read with xpoint settings get.")
        self.assertEqual((device.status, device.code, device.exit_code), (200, "setting_not_applied", 4))
        self.assertEqual(device.hint, "Re-read with xpoint settings get.")

    def test_removed_errors_are_gone(self):
        import xpoint
        for name in ("FirmwareError", "ConversionError"):
            self.assertFalse(hasattr(errors, name), name)
            self.assertFalse(hasattr(xpoint, name), name)
        used = sorted(getattr(errors, n).exit_code for n in dir(errors)
                      if isinstance(getattr(errors, n), type) and issubclass(getattr(errors, n), Exception))
        self.assertTrue(set(used) <= {1, 2, 3, 4, 5, 6}, "exit codes 7 and 8 are retired: %r" % used)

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
                     "DeviceUnreachableError", "TransferError"):
            self.assertTrue(hasattr(xpoint, name), name)


if __name__ == "__main__":
    unittest.main()
