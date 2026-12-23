"""Config file and device address resolution (architecture 8)."""
from __future__ import annotations

import pathlib
import unittest
from unittest import mock

try:
    from tests import support
except ImportError:
    import support

from xpoint import config, errors
from xpoint.client import DeviceClient
from xpoint.config import Config, Target
from xpoint.discovery import DiscoveredDevice


def found(host, hostname="CrossPoint-Reader-AABBCCDDEEFF", ws_port=81):
    return DiscoveredDevice(host=host, hostname=hostname, ws_port=ws_port, source="udp", status=None)


class ParseHost(unittest.TestCase):
    def test_forms(self):
        cases = {
            "192.168.1.50": ("192.168.1.50", None),
            "crosspoint.local": ("crosspoint.local", None),
            "192.168.1.50:8080": ("192.168.1.50", 8080),
            "crosspoint.local:8080": ("crosspoint.local", 8080),
            "http://192.168.1.50": ("192.168.1.50", None),
            "http://192.168.1.50/": ("192.168.1.50", None),
            "http://192.168.1.50:8080/": ("192.168.1.50", 8080),
            "http://crosspoint.local/files?x=1": ("crosspoint.local", None),
            "  192.168.1.50  ": ("192.168.1.50", None),
        }
        for value, expected in cases.items():
            self.assertEqual(config.parse_host(value), expected, value)

    def test_https_is_rejected(self):
        for value in ("https://192.168.1.50", "https://crosspoint.local:443/"):
            with self.assertRaises(errors.UsageError, msg=value):
                config.parse_host(value)

    def test_nonsense_is_a_usage_error(self):
        for value in ("", "host:notaport", "host:99999", "http://"):
            with self.assertRaises(errors.UsageError, msg=value):
                config.parse_host(value)


class ConfigFile(support.TempDirCase):
    def write(self, text, name="config.ini"):
        path = self.tmp / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_config_path_from_environment(self):
        self.assertEqual(config.config_path({"XPOINT_CONFIG": "/somewhere/my.ini"}),
                         pathlib.Path("/somewhere/my.ini"))

    @unittest.skipIf(__import__("os").name == "nt", "POSIX layout")
    def test_config_path_xdg_and_home(self):
        self.assertEqual(config.config_path({"XDG_CONFIG_HOME": "/xdg", "HOME": "/users/u"}),
                         pathlib.Path("/xdg/xpoint/config.ini"))
        path = config.config_path({"HOME": "/users/u"})
        self.assertEqual(path.parts[-3:], (".config", "xpoint", "config.ini"))
        # XPOINT_CONFIG wins over XDG
        self.assertEqual(config.config_path({"XPOINT_CONFIG": "/a.ini", "XDG_CONFIG_HOME": "/xdg"}),
                         pathlib.Path("/a.ini"))

    def test_missing_file_is_not_an_error(self):
        self.assertEqual(config.load_config(self.tmp / "nope.ini"), Config())
        self.assertEqual(Config(), Config(host=None, port=None, ws_port=None, timeout=None))

    def test_full_file(self):
        path = self.write("[device]\nhost = 192.168.1.50\nport = 8080\nws_port = 8181\ntimeout = 4.5\n")
        self.assertEqual(config.load_config(path),
                         Config(host="192.168.1.50", port=8080, ws_port=8181, timeout=4.5))

    def test_all_keys_optional(self):
        self.assertEqual(config.load_config(self.write("[device]\nhost = crosspoint.local\n")),
                         Config(host="crosspoint.local"))
        self.assertEqual(config.load_config(self.write("")), Config())
        self.assertEqual(config.load_config(self.write("[other]\nx = 1\n")), Config())

    def test_path_from_env_mapping(self):
        path = self.write("[device]\nhost = 10.1.2.3\n")
        self.assertEqual(config.load_config(env={"XPOINT_CONFIG": str(path)}).host, "10.1.2.3")

    def test_malformed_file_names_the_file(self):
        for text in ("this is not an ini file\n", "[device\nhost = x\n", "[device]\nport = eighty\n",
                     "[device]\ntimeout = soon\n", "[device]\nws_port = 1.5\n"):
            path = self.write(text, "broken.ini")
            with self.assertRaises(errors.UsageError, msg=text) as ctx:
                config.load_config(path)
            self.assertIn("broken.ini", str(ctx.exception))

    def test_unreadable_file(self):
        folder = self.tmp / "config.ini"
        folder.mkdir()  # a directory where a file is expected
        with self.assertRaises(errors.UsageError):
            config.load_config(folder)

    def test_loading_never_writes(self):
        path = self.tmp / "sub" / "config.ini"
        config.load_config(path)
        self.assertFalse(path.exists())
        self.assertFalse(path.parent.exists())


class ResolveTarget(support.TempDirCase):
    def no_discovery(self):
        def boom(*_args, **_kwargs):
            raise AssertionError("discovery must not run when an address is known")
        return support.patch_everywhere("discover", boom, "xpoint.discovery")

    def test_flag_beats_env_beats_config(self):
        cfg = Config(host="10.0.0.3")
        env = {"XPOINT_HOST": "10.0.0.2"}
        with self.no_discovery():
            target = config.resolve_target(host="10.0.0.1", env=env, config=cfg)
            self.assertEqual((target.host, target.source), ("10.0.0.1", "flag"))
            target = config.resolve_target(env=env, config=cfg)
            self.assertEqual((target.host, target.source), ("10.0.0.2", "env"))
            target = config.resolve_target(env={}, config=cfg)
            self.assertEqual((target.host, target.source), ("10.0.0.3", "config"))
        self.assertIsInstance(target, Target)

    def test_defaults(self):
        with self.no_discovery():
            target = config.resolve_target(host="10.0.0.1", env={}, config=Config())
        self.assertEqual((target.port, target.ws_port, target.timeout), (80, 81, 10.0))

    def test_port_precedence(self):
        cfg = Config(port=7000)
        with self.no_discovery():
            r = config.resolve_target
            self.assertEqual(r(host="h:9000", port=8000, env={}, config=cfg).port, 8000)
            self.assertEqual(r(host="h:9000", env={}, config=cfg).port, 9000)
            self.assertEqual(r(host="h", env={}, config=cfg).port, 7000)
            self.assertEqual(r(host="h", env={}, config=Config()).port, 80)
            self.assertEqual(r(host="http://h:9000/", env={}, config=Config()).host, "h")
            self.assertEqual(r(env={"XPOINT_HOST": "h:9100"}, config=cfg).port, 9100)
            self.assertEqual(r(env={}, config=Config(host="h:9200")).port, 9200)

    def test_ws_port_precedence(self):
        cfg = Config(ws_port=7001)
        env = {"XPOINT_WS_PORT": "8001"}
        with self.no_discovery():
            r = config.resolve_target
            self.assertEqual(r(host="h", ws_port=9001, env=env, config=cfg).ws_port, 9001)
            self.assertEqual(r(host="h", env=env, config=cfg).ws_port, 8001)
            self.assertEqual(r(host="h", env={}, config=cfg).ws_port, 7001)
            self.assertEqual(r(host="h", env={}, config=Config()).ws_port, 81)
            self.assertEqual(r(host="h", port=8080, env={}, config=Config()).ws_port, 8081)
            self.assertEqual(r(host="h:8080", env={}, config=Config()).ws_port, 8081)

    def test_bad_ws_port_env(self):
        with self.no_discovery():
            with self.assertRaises(errors.UsageError):
                config.resolve_target(host="h", env={"XPOINT_WS_PORT": "eighty-one"}, config=Config())

    def test_timeout_precedence(self):
        with self.no_discovery():
            r = config.resolve_target
            self.assertEqual(r(host="h", timeout=3.0, env={}, config=Config(timeout=7.0)).timeout, 3.0)
            self.assertEqual(r(host="h", env={}, config=Config(timeout=7.0)).timeout, 7.0)

    def test_https_flag_is_refused(self):
        with self.no_discovery():
            with self.assertRaises(errors.UsageError):
                config.resolve_target(host="https://10.0.0.1", env={}, config=Config())

    def test_config_is_loaded_from_the_env_path_when_not_given(self):
        path = self.tmp / "c.ini"
        path.write_text("[device]\nhost = 10.9.8.7\nport = 8088\n", encoding="utf-8")
        with self.no_discovery():
            target = config.resolve_target(env={"XPOINT_CONFIG": str(path)})
        self.assertEqual((target.host, target.port, target.ws_port, target.source),
                         ("10.9.8.7", 8088, 8089, "config"))

    def test_discovery_exactly_one(self):
        calls = []

        def discover(*args, **kwargs):
            calls.append((args, kwargs))
            return [found("10.0.0.77")]

        with support.patch_everywhere("discover", discover, "xpoint.discovery"):
            target = config.resolve_target(env={}, config=Config())
        self.assertEqual((target.host, target.source, target.port), ("10.0.0.77", "discovery", 80))
        self.assertEqual(len(calls), 1)

    def test_discovery_none(self):
        with support.patch_everywhere("discover", lambda *a, **k: [], "xpoint.discovery"):
            with self.assertRaises(errors.DeviceNotFoundError) as ctx:
                config.resolve_target(env={}, config=Config())
        self.assertEqual(ctx.exception.exit_code, 3)
        self.assertTrue(str(ctx.exception))

    def test_discovery_several_lists_them_and_asks_for_host(self):
        both = [found("10.0.0.77"), found("10.0.0.78", hostname="CrossPoint-Reader-112233445566")]
        with support.patch_everywhere("discover", lambda *a, **k: both, "xpoint.discovery"):
            with self.assertRaises(errors.DeviceNotFoundError) as ctx:
                config.resolve_target(env={}, config=Config())
        message = str(ctx.exception)
        self.assertIn("10.0.0.77", message)
        self.assertIn("10.0.0.78", message)
        self.assertIn("--host", message)

    def test_make_client(self):
        target = Target(host="127.0.0.1", port=8080, ws_port=8090, timeout=4.0, source="flag")
        client = config.make_client(target)
        self.assertIsInstance(client, DeviceClient)
        self.assertEqual((client.host, client.port, client.ws_port), ("127.0.0.1", 8080, 8090))


class MakeClientLive(support.MockCase):
    def test_client_from_resolved_target_talks_to_the_mock(self):
        target = config.resolve_target(host="http://127.0.0.1:%d/" % self.dev.port,
                                       ws_port=self.dev.ws_port, env={}, config=Config())
        self.assertEqual(config.make_client(target).status().version, "2.1.0")


if __name__ == "__main__":
    unittest.main()
