"""Firmware release lookup, download and image checks (architecture 7).

GitHub is faked by a server on 127.0.0.1; nothing here uses the internet."""
from __future__ import annotations

import hashlib
import json
import pathlib
import unittest

try:
    from tests import support
except ImportError:
    import support

from xpoint import errors, firmware
from xpoint.firmware import ImageInfo, Release, ReleaseAsset

REPO_PATH = "/repos/crosspoint-reader/crosspoint-reader/releases/"


class Constants(unittest.TestCase):
    def test_values(self):
        self.assertEqual(firmware.GITHUB_REPO, "crosspoint-reader/crosspoint-reader")
        self.assertEqual(firmware.GITHUB_API, "https://api.github.com")
        self.assertEqual(firmware.DOWNLOAD_PREFIX,
                         "https://github.com/crosspoint-reader/crosspoint-reader/releases/download/")
        self.assertEqual(firmware.BOARDS, support.BOARDS)
        self.assertEqual(firmware.NO_SD_UPDATE_BOARDS, ("picco",))
        self.assertEqual(firmware.SD_FIRMWARE_PATH, "/firmware.bin")
        self.assertEqual(firmware.MIN_IMAGE_SIZE, 65536)
        self.assertEqual(firmware.BOARD_TAG_PREFIX, b"CROSSPOINT-BOARD-V1:")


class Versions(unittest.TestCase):
    def test_parse_version(self):
        cases = {
            "2.1.0": (2, 1, 0), "v2.1.0": (2, 1, 0), "2.1.0-rc+abc1234": (2, 1, 0),
            "2.1.0-slim": (2, 1, 0), "10.20.30": (10, 20, 30), "0.0.1": (0, 0, 1),
            "garbage": None, "": None, "2.1": None, "dev-2.1.0": None,
        }
        for text, expected in cases.items():
            self.assertEqual(firmware.parse_version(text), expected, text)

    def test_is_newer(self):
        self.assertIs(firmware.is_newer("2.2.0", "2.1.0"), True)
        self.assertIs(firmware.is_newer("2.1.1", "2.1.0"), True)
        self.assertIs(firmware.is_newer("3.0.0", "2.9.9"), True)
        self.assertIs(firmware.is_newer("2.10.0", "2.9.0"), True)  # numeric, not text, comparison
        self.assertIs(firmware.is_newer("2.1.0", "2.1.0"), False)
        self.assertIs(firmware.is_newer("2.0.9", "2.1.0"), False)
        self.assertIs(firmware.is_newer("v2.2.0", "2.1.0-rc+abc"), True)
        self.assertIsNone(firmware.is_newer("nightly", "2.1.0"))
        self.assertIsNone(firmware.is_newer("2.1.0", "custom-build"))


class Boards(unittest.TestCase):
    def test_board_for_device(self):
        cases = {
            "X3": "x3-x4", "X4": "x3-x4", "Sticky": "sticky", "sticky": "sticky", "X4Pro": "x4pro",
            "Metalio Eink4": "metalio_eink4", "eego-a4": "eego_a4", "EEGO A4": "eego_a4",
            "x3-x4": "x3-x4", "papermono": "papermono", "WS397": "ws397",
            None: None, "": None, "Kindle": None, "X5": None,
        }
        for device, expected in cases.items():
            self.assertEqual(firmware.board_for_device(device), expected, device)

    def test_board_tag_for(self):
        self.assertEqual(firmware.board_tag_for("x3-x4"), "x4")
        for board in support.BOARDS:
            if board != "x3-x4":
                self.assertEqual(firmware.board_tag_for(board), board)


class GitHubCase(support.TempDirCase):
    def setUp(self):
        super().setUp()
        self.hub = support.FakeGitHub().start()
        self.addCleanup(self.hub.stop)

    def fetch(self, tag=None, **kwargs):
        return firmware.fetch_release(tag, api_base=self.hub.api_base, timeout=5, **kwargs)

    def asset(self, board="x3-x4"):
        return self.fetch().asset_for(board)

    def download(self, asset, **kwargs):
        kwargs.setdefault("allowed_prefix", self.hub.download_prefix)
        return firmware.download_asset(asset, self.tmp / "dl", timeout=5, **kwargs)

    def leftovers(self):
        folder = self.tmp / "dl"
        return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


class FetchRelease(GitHubCase):
    def test_latest(self):
        release = self.fetch()
        self.assertIsInstance(release, Release)
        self.assertEqual(release.tag, "2.1.0")
        self.assertEqual(release.name, "2.1.0")
        self.assertEqual(release.published_at, "2026-12-15T10:01:00Z")
        self.assertIs(release.prerelease, False)
        # LICENSE and the .sig are not firmware images
        self.assertEqual(sorted(a.board for a in release.assets), sorted(support.BOARDS))
        self.assertTrue(all(isinstance(a, ReleaseAsset) for a in release.assets))

    def test_request_shape(self):
        self.fetch()
        self.assertEqual(len(self.hub.requests), 1)
        path, headers = self.hub.requests[0]
        self.assertEqual(path, REPO_PATH + "latest")
        self.assertEqual(headers["accept"], "application/vnd.github+json")
        self.assertRegex(headers["user-agent"], r"^xpoint/\d+\.\d+\.\d+")
        for private in ("authorization", "cookie", "from", "referer"):
            self.assertNotIn(private, headers)

    def test_by_tag(self):
        release = self.fetch("2.1.0")
        self.assertEqual(release.tag, "2.1.0")
        self.assertEqual(self.hub.requests[0][0], REPO_PATH + "tags/2.1.0")

    def test_asset_fields(self):
        asset = self.asset("x3-x4")
        data = self.hub.assets["crosspoint-2.1.0-x3-x4.bin"]
        self.assertEqual(asset.name, "crosspoint-2.1.0-x3-x4.bin")
        self.assertEqual(asset.board, "x3-x4")
        self.assertEqual(asset.size, len(data))
        self.assertEqual(asset.sha256, hashlib.sha256(data).hexdigest())
        self.assertEqual(asset.url, self.hub.asset_url("crosspoint-2.1.0-x3-x4.bin"))
        self.assertEqual(self.asset("metalio_eink4").name, "crosspoint-2.1.0-metalio_eink4.bin")

    def test_missing_digest_gives_none(self):
        self.hub.omit_digest.append("crosspoint-2.1.0-sticky.bin")
        self.assertIsNone(self.asset("sticky").sha256)
        self.assertIsNotNone(self.asset("x4c").sha256)

    def test_asset_for_unknown_board(self):
        release = self.fetch()
        with self.assertRaises(errors.FirmwareError):
            release.asset_for("toaster")
        del self.hub.assets["crosspoint-2.1.0-picco.bin"]
        with self.assertRaises(errors.FirmwareError):
            self.fetch().asset_for("picco")

    def test_to_dict_is_json_ready(self):
        doc = self.fetch().to_dict()
        json.dumps(doc)
        self.assertEqual(doc["tag"], "2.1.0")
        self.assertEqual(len(doc["assets"]), 10)
        first = doc["assets"][0]
        for key in ("name", "board", "size", "sha256", "url"):
            self.assertIn(key, first)

    def test_unknown_tag(self):
        with self.assertRaises(errors.FirmwareError) as ctx:
            self.fetch("9.9.9")
        self.assertEqual(ctx.exception.exit_code, 7)

    def test_rate_limit(self):
        for status in (403, 429):
            self.hub.api_status = status
            with self.assertRaises(errors.FirmwareError) as ctx:
                self.fetch()
            self.assertIn("rate limit", str(ctx.exception).lower(), status)

    def test_server_error(self):
        self.hub.api_status = 500
        with self.assertRaises(errors.FirmwareError):
            self.fetch()

    def test_not_json(self):
        self.hub.routes[REPO_PATH + "latest"] = (200, b"<html>captive portal</html>")
        with self.assertRaises(errors.FirmwareError):
            self.fetch()

    def test_unexpected_json_shape(self):
        for body in (b"[]", b'{"message": "hi"}'):
            self.hub.routes[REPO_PATH + "latest"] = (200, body)
            with self.assertRaises(errors.FirmwareError, msg=body):
                self.fetch()
        # a release without a usable asset list has no image for any board
        self.hub.routes[REPO_PATH + "latest"] = (200, b'{"tag_name": "2.1.0", "assets": "nope"}')
        with self.assertRaises(errors.FirmwareError):
            self.fetch().asset_for("x3-x4")

    def test_unreachable(self):
        with self.assertRaises(errors.FirmwareError):
            firmware.fetch_release(api_base="http://127.0.0.1:%d" % support.free_port(), timeout=2)

    def test_real_github_is_never_contacted_by_the_suite(self):
        self.allow_blocked_network = True
        with self.assertRaises(errors.FirmwareError):
            firmware.fetch_release(timeout=2)  # default api_base: blocked by the test guard
        self.assertTrue(support.BLOCKED)


class DownloadAsset(GitHubCase):
    def test_happy_path(self):
        asset = self.asset()
        calls = []
        path = self.download(asset, progress=lambda d, t: calls.append((d, t)))
        self.assertIsInstance(path, pathlib.Path)
        self.assertEqual(path, self.tmp / "dl" / "crosspoint-2.1.0-x3-x4.bin")
        self.assertEqual(path.read_bytes(), self.hub.assets[asset.name])
        self.assertEqual(self.leftovers(), ["crosspoint-2.1.0-x3-x4.bin"])  # no .part left
        self.assertEqual(calls[-1], (asset.size, asset.size))
        download_requests = [p for p, _h in self.hub.requests if "/releases/download/" in p]
        self.assertEqual(len(download_requests), 1)
        _path, headers = self.hub.requests[-1]
        self.assertNotIn("authorization", headers)

    def test_without_digest_only_size_is_checked(self):
        self.hub.omit_digest.append("crosspoint-2.1.0-x3-x4.bin")
        path = self.download(self.asset())
        self.assertTrue(path.is_file())

    def test_sha_mismatch(self):
        self.hub.wrong_digest.append("crosspoint-2.1.0-x3-x4.bin")
        with self.assertRaises(errors.FirmwareError):
            self.download(self.asset())
        self.assertEqual(self.leftovers(), [])

    def test_size_mismatch(self):
        self.hub.wrong_size.append("crosspoint-2.1.0-x3-x4.bin")
        with self.assertRaises(errors.FirmwareError):
            self.download(self.asset())
        self.assertEqual(self.leftovers(), [])

    def test_tampered_body(self):
        asset = self.asset()
        data = bytearray(self.hub.assets[asset.name])
        data[5000] ^= 0xFF  # same size, different content
        self.hub.assets[asset.name] = bytes(data)
        with self.assertRaises(errors.FirmwareError):
            self.download(asset)
        self.assertEqual(self.leftovers(), [])

    def test_url_outside_the_allowed_prefix_is_refused_without_a_request(self):
        asset = self.asset()
        before = len(self.hub.requests)
        with self.assertRaises(errors.FirmwareError):
            firmware.download_asset(asset, self.tmp / "dl", timeout=5)  # default: github.com only
        elsewhere = ReleaseAsset(name=asset.name, board=asset.board, size=asset.size, sha256=asset.sha256,
                                 url="http://127.0.0.1:%d/evil/%s" % (self.hub.port, asset.name))
        with self.assertRaises(errors.FirmwareError):
            self.download(elsewhere)
        self.assertEqual(len(self.hub.requests), before)
        self.assertEqual(self.leftovers(), [])
        self.assertEqual(support.BLOCKED, [])

    def test_http_error(self):
        asset = self.asset()
        del self.hub.assets[asset.name]
        with self.assertRaises(errors.FirmwareError):
            self.download(asset)
        self.assertEqual(self.leftovers(), [])

    def test_existing_file_survives_a_failed_download(self):
        asset = self.asset()
        target = self.write_local("dl/" + asset.name, b"previous good copy")
        self.hub.wrong_digest.append(asset.name)
        with self.assertRaises(errors.FirmwareError):
            self.download(self.asset())
        self.assertEqual(target.read_bytes(), b"previous good copy")
        self.assertEqual(self.leftovers(), [asset.name])


class VerifyImage(support.TempDirCase):
    def image(self, name="fw.bin", **kwargs):
        data = support.make_firmware_image(**kwargs)
        return self.write_local(name, data), data

    def test_good_image(self):
        path, data = self.image(board_tag="x4")
        info = firmware.verify_image(path, board="x3-x4", sha256=hashlib.sha256(data).hexdigest())
        self.assertIsInstance(info, ImageInfo)
        self.assertEqual(pathlib.Path(info.path), path)
        self.assertEqual(info.size, len(data))
        self.assertEqual(info.sha256, hashlib.sha256(data).hexdigest())
        self.assertEqual(info.board_tag, "x4")
        self.assertIs(info.appended_hash_ok, True)
        json.dumps(info.to_dict())
        self.assertEqual(info.to_dict()["board_tag"], "x4")

    def test_other_boards(self):
        path, _data = self.image(board_tag="sticky")
        self.assertEqual(firmware.verify_image(path, board="sticky").board_tag, "sticky")
        self.assertEqual(firmware.verify_image(path).board_tag, "sticky")  # no board asked: informational

    def test_sha256_is_case_insensitive(self):
        path, data = self.image()
        firmware.verify_image(path, sha256=hashlib.sha256(data).hexdigest().upper())

    def test_no_appended_hash(self):
        path, _data = self.image(appended_hash=False)
        self.assertIsNone(firmware.verify_image(path, board="x3-x4").appended_hash_ok)

    def test_bad_appended_hash_is_informational(self):
        data = bytearray(support.make_firmware_image())
        data[-1] ^= 0xFF
        path = self.write_local("fw.bin", bytes(data))
        self.assertIs(firmware.verify_image(path, board="x3-x4").appended_hash_ok, False)

    def test_too_small(self):
        path, _data = self.image(size=65535)
        with self.assertRaises(errors.FirmwareError):
            firmware.verify_image(path)
        ok, _data = self.image("min.bin", size=65536)
        firmware.verify_image(ok)

    def test_wrong_magic_byte(self):
        path, _data = self.image(first_byte=0x7F)
        with self.assertRaises(errors.FirmwareError):
            firmware.verify_image(path)

    def test_not_firmware_at_all(self):
        path = self.write_local("book.epub", b"PK\x03\x04" + b"\x00" * 70000)
        with self.assertRaises(errors.FirmwareError):
            firmware.verify_image(path, board="x3-x4")

    def test_sha_mismatch(self):
        path, _data = self.image()
        with self.assertRaises(errors.FirmwareError):
            firmware.verify_image(path, sha256="0" * 64)

    def test_board_mismatch(self):
        path, _data = self.image(board_tag="x4")
        for board in ("sticky", "x4pro", "x4c"):  # x4c / x4pro must not match the x4 tag by prefix
            with self.assertRaises(errors.FirmwareError, msg=board):
                firmware.verify_image(path, board=board)
        pro, _data = self.image("pro.bin", board_tag="x4pro")
        with self.assertRaises(errors.FirmwareError):
            firmware.verify_image(pro, board="x3-x4")

    def test_untagged_image(self):
        path, _data = self.image(board_tag=None)
        self.assertIsNone(firmware.verify_image(path).board_tag)
        with self.assertRaises(errors.FirmwareError):
            firmware.verify_image(path, board="x3-x4")

    def test_image_tagged_for_several_boards_is_rejected(self):
        data = bytearray(support.make_firmware_image("x4", appended_hash=False))
        extra = b"CROSSPOINT-BOARD-V1:sticky;"
        data[9000:9000 + len(extra)] = extra
        path = self.write_local("multi.bin", bytes(data))
        with self.assertRaises(errors.FirmwareError):
            firmware.verify_image(path, board="x3-x4")

    def test_missing_file(self):
        with self.assertRaises(errors.XPointError):
            firmware.verify_image(self.tmp / "nope.bin")


class EndToEnd(GitHubCase):
    def test_fetch_download_verify(self):
        release = self.fetch()
        for board in ("x3-x4", "sticky", "metalio_eink4"):
            asset = release.asset_for(board)
            path = self.download(asset)
            info = firmware.verify_image(path, board=board, sha256=asset.sha256)
            self.assertEqual(info.board_tag, firmware.board_tag_for(board))
            self.assertEqual(info.size, asset.size)


if __name__ == "__main__":
    unittest.main()
