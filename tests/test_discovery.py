"""UDP / mDNS / hotspot discovery (architecture 6, API 2). Loopback only."""
from __future__ import annotations

import socket
import threading
import time
import unittest
from unittest import mock

try:
    from tests import support
except ImportError:
    import support

from xpoint import discovery
from xpoint.client import DeviceStatus
from xpoint.discovery import DiscoveredDevice


class UdpResponder:
    """A UDP socket on 127.0.0.1 that answers every datagram with fixed replies."""

    def __init__(self, *replies: bytes) -> None:
        self.replies = replies
        self.seen = []
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(0.05)
        self.port = self.sock.getsockname()[1]
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(100)
            except socket.timeout:
                continue
            except OSError:
                return
            self.seen.append(data)
            for reply in self.replies:
                self.sock.sendto(reply, addr)

    def close(self) -> None:
        self._stop.set()
        self.thread.join(timeout=3)
        self.sock.close()


def fake_status(version="2.1.0"):
    return DeviceStatus(version=version, firmware_family="crosspoint", device="X4", ip="127.0.0.1",
                        mode="STA", rssi=-50, free_heap=1, uptime=1, serial=None,
                        embedded_fonts=False, raw={"version": version})


class Constants(unittest.TestCase):
    def test_values(self):
        self.assertEqual(discovery.UDP_DISCOVERY_PORT, 8134)
        self.assertEqual(discovery.MDNS_NAME, "crosspoint.local")
        self.assertEqual(discovery.HOTSPOT_IP, "192.168.4.1")


class UdpDiscover(support.MockCase):
    def test_finds_the_mock(self):
        found = discovery.udp_discover(0.15, port=self.dev.udp_port, addresses=["127.0.0.1"])
        self.assertEqual(len(found), 1)
        device = found[0]
        self.assertIsInstance(device, DiscoveredDevice)
        self.assertEqual(device.host, "127.0.0.1")  # the reply's source address
        self.assertEqual(device.hostname, "CrossPoint-Reader-A1B2C3D4E5F6")
        self.assertFalse(hasattr(device, "ws_port"), "the port in the reply is parsed and ignored")
        self.assertEqual(device.source, "udp")
        self.assertIsNone(device.status)

    def test_sends_exactly_hello(self):
        discovery.udp_discover(0.15, port=self.dev.udp_port, addresses=["127.0.0.1"])
        self.assertTrue(self.dev.udp_datagrams)
        self.assertEqual(set(self.dev.udp_datagrams), {b"hello"})

    def test_duplicates_are_merged_by_ip(self):
        found = discovery.udp_discover(0.15, port=self.dev.udp_port, addresses=["127.0.0.1", "127.0.0.1"])
        self.assertEqual(len(found), 1)

    def test_to_dict(self):
        doc = discovery.udp_discover(0.15, port=self.dev.udp_port, addresses=["127.0.0.1"])[0].to_dict()
        self.assertEqual(doc["host"], "127.0.0.1")
        self.assertEqual(doc["hostname"], "CrossPoint-Reader-A1B2C3D4E5F6")
        self.assertNotIn("ws_port", doc)
        self.assertEqual(doc["source"], "udp")
        self.assertIn("status", doc)
        self.assertIsNone(doc["status"])


class UdpReplies(support.TempDirCase):
    def discover(self, *replies):
        responder = UdpResponder(*replies)
        self.addCleanup(responder.close)
        return discovery.udp_discover(0.15, port=responder.port, addresses=["127.0.0.1"])

    def test_reply_parsing(self):
        found = self.discover(b"crosspoint (on My-Reader_2.lan);8181")
        self.assertEqual([(d.host, d.hostname) for d in found], [("127.0.0.1", "My-Reader_2.lan")])

    def test_odd_host_name_is_dropped_but_the_reader_is_kept(self):
        """Architecture section 17: only [A-Za-z0-9._-]{1,63} is passed on as a host name."""
        for raw in (b"crosspoint (on My (odd) Host; v2);8181", b"crosspoint (on " + b"h" * 64 + b");81",
                    b"crosspoint (on a\x1b[2Jb);81", "crosspoint (on caf\u00e9);81".encode("utf-8")):
            found = self.discover(raw)
            self.assertEqual([(d.host, d.hostname) for d in found], [("127.0.0.1", None)], raw[:40])

    def test_fallback_hostname(self):
        found = self.discover(b"crosspoint (on crosspoint);81")
        self.assertEqual([d.hostname for d in found], ["crosspoint"])

    def test_garbage_replies_are_ignored(self):
        junk = (b"hello", b"crosspoint", b"crosspoint (on x);", b"crosspoint (on x);abc",
                b"CROSSPOINT (on x);81", b"xcrosspoint (on x);81", b"\xff\xfe\x00garbage",
                b"crosspoint (on x);81 trailing", b"")
        self.assertEqual(self.discover(*junk), [])

    def test_garbage_then_valid(self):
        found = self.discover(b"noise", b"crosspoint (on real);81")
        self.assertEqual([d.hostname for d in found], ["real"])

    def test_nothing_answers(self):
        started = time.monotonic()
        found = discovery.udp_discover(0.15, port=support.free_udp_port(), addresses=["127.0.0.1"])
        self.assertEqual(found, [])
        self.assertLess(time.monotonic() - started, 3)

    def test_network_errors_never_raise(self):
        self.allow_blocked_network = True  # the guard refuses 203.0.113.9; must be swallowed
        self.assertEqual(discovery.udp_discover(0.2, port=9, addresses=["203.0.113.9"]), [])


class Probe(support.MockCase):
    def test_probe_ok(self):
        status = discovery.probe("127.0.0.1", port=self.dev.port)
        self.assertIsInstance(status, DeviceStatus)
        self.assertEqual(status.version, "2.1.0")

    def test_probe_closed_port_is_none_and_not_retried_slowly(self):
        started = time.monotonic()
        self.assertIsNone(discovery.probe("127.0.0.1", port=support.free_port(), timeout=1))
        self.assertLess(time.monotonic() - started, 3)

    def test_probe_not_crosspoint_is_none(self):
        self.dev.status_override = {"router": "admin"}
        self.assertIsNone(discovery.probe("127.0.0.1", port=self.dev.port))

    def test_probe_does_not_retry(self):
        self.dev.fail_next("GET", "/api/status", 0, times=5)
        self.assertIsNone(discovery.probe("127.0.0.1", port=self.dev.port))
        self.assertEqual(self.count("GET", "/api/status"), 1)


class Discover(support.MockCase):
    def run_discover(self, **kwargs):
        kwargs.setdefault("udp_port", self.dev.udp_port)
        kwargs.setdefault("udp_addresses", ["127.0.0.1"])
        kwargs.setdefault("try_mdns", False)
        kwargs.setdefault("try_hotspot", False)
        return discovery.discover(0.15, **kwargs)

    def test_unverified(self):
        found = self.run_discover(verify=False)
        self.assertEqual([(d.host, d.source, d.status) for d in found], [("127.0.0.1", "udp", None)])
        self.assertEqual(self.dev.requests, [])

    def test_verified_candidates_carry_status(self):
        with mock.patch.object(discovery, "probe", return_value=fake_status()) as probe:
            found = self.run_discover(verify=True)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].status.version, "2.1.0")
        self.assertEqual(probe.call_args[0][0], "127.0.0.1")
        self.assertEqual(found[0].to_dict()["status"]["version"], "2.1.0")

    def test_verified_against_the_mock_http_port(self):
        found = self.run_discover(verify=True, http_port=self.dev.port)
        self.assertEqual(len(found), 1)
        self.assertEqual((found[0].host, found[0].source), ("127.0.0.1", "udp"))
        self.assertEqual(found[0].status.version, "2.1.0")
        self.assertEqual(found[0].status.device, "X4")
        self.assertEqual(self.count("GET", "/api/status"), 1)

    def test_verification_drops_a_udp_hit_whose_http_port_is_dead(self):
        self.assertEqual(self.run_discover(verify=True, http_port=support.free_port()), [])

    def test_verification_drops_something_that_is_not_crosspoint(self):
        self.dev.status_override = {"not": "a reader"}
        self.assertEqual(self.run_discover(verify=True, http_port=self.dev.port), [])

    def test_candidates_that_fail_the_probe_are_dropped(self):
        with mock.patch.object(discovery, "probe", return_value=None):
            self.assertEqual(self.run_discover(verify=True), [])

    def test_nothing_found(self):
        found = discovery.discover(0.15, udp_port=support.free_udp_port(), udp_addresses=["127.0.0.1"],
                                   try_mdns=False, try_hotspot=False)
        self.assertEqual(found, [])

    def test_mdns_is_tried_when_udp_finds_nothing(self):
        with mock.patch.object(discovery, "resolve_mdns", return_value="127.0.0.9") as resolve, \
                mock.patch.object(discovery, "probe", return_value=fake_status()) as probe:
            found = discovery.discover(0.15, udp_port=support.free_udp_port(), udp_addresses=["127.0.0.1"],
                                       try_mdns=True, try_hotspot=True)
        self.assertEqual([(d.host, d.source) for d in found], [("127.0.0.9", "mdns")])
        self.assertTrue(resolve.called)
        probed = [c[0][0] for c in probe.call_args_list]
        self.assertNotIn("192.168.4.1", probed)  # hotspot only when nothing else was found

    def test_mdns_result_equal_to_udp_hit_is_not_duplicated(self):
        with mock.patch.object(discovery, "resolve_mdns", return_value="127.0.0.1"), \
                mock.patch.object(discovery, "probe", return_value=fake_status()):
            found = self.run_discover(try_mdns=True)
        self.assertEqual([(d.host, d.source) for d in found], [("127.0.0.1", "udp")])

    def test_udp_hits_come_first(self):
        with mock.patch.object(discovery, "resolve_mdns", return_value="127.0.0.9"), \
                mock.patch.object(discovery, "probe", return_value=fake_status()):
            found = self.run_discover(try_mdns=True)
        self.assertEqual([d.source for d in found], ["udp", "mdns"])

    def test_hotspot_is_the_last_resort(self):
        def probe(host, **_kwargs):
            return fake_status() if host == "192.168.4.1" else None

        with mock.patch.object(discovery, "resolve_mdns", return_value=None), \
                mock.patch.object(discovery, "probe", side_effect=probe):
            found = discovery.discover(0.15, udp_port=support.free_udp_port(), udp_addresses=["127.0.0.1"],
                                       try_mdns=True, try_hotspot=True)
        self.assertEqual([(d.host, d.source) for d in found], [("192.168.4.1", "hotspot")])

    def test_hotspot_not_tried_when_disabled(self):
        with mock.patch.object(discovery, "resolve_mdns", return_value=None), \
                mock.patch.object(discovery, "probe", return_value=fake_status()) as probe:
            found = discovery.discover(0.15, udp_port=support.free_udp_port(), udp_addresses=["127.0.0.1"],
                                       try_mdns=False, try_hotspot=False)
        self.assertEqual(found, [])
        self.assertFalse(probe.called)


class ResolveMdns(support.TempDirCase):
    def test_ipv4_answer(self):
        answer = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.7", 0))]
        with mock.patch("socket.getaddrinfo", return_value=answer) as lookup:
            self.assertEqual(discovery.resolve_mdns(), "10.0.0.7")
        self.assertEqual(lookup.call_args[0][0], "crosspoint.local")

    def test_ipv6_only_answer_is_none(self):
        def lookup(host, port, family=0, *_args, **_kwargs):
            if family == socket.AF_INET:
                raise socket.gaierror(-5, "No address associated with hostname")
            return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fe80::1", 0, 0, 0))]

        with mock.patch("socket.getaddrinfo", side_effect=lookup):
            self.assertIsNone(discovery.resolve_mdns("crosspoint.local", timeout=1))

    def test_lookup_failure_is_none(self):
        with mock.patch("socket.getaddrinfo", side_effect=socket.gaierror(-2, "Name or service not known")):
            self.assertIsNone(discovery.resolve_mdns("crosspoint.local", timeout=1))

    def test_slow_resolver_is_abandoned_after_the_timeout(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def slow(*_args, **_kwargs):
            release.wait(5)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.7", 0))]

        started = time.monotonic()
        with mock.patch("socket.getaddrinfo", side_effect=slow):
            self.assertIsNone(discovery.resolve_mdns("crosspoint.local", timeout=0.2))
            elapsed = time.monotonic() - started
            release.set()
        self.assertLess(elapsed, 2)

    def test_real_lookup_is_blocked_in_tests_and_returns_none(self):
        self.allow_blocked_network = True
        self.assertIsNone(discovery.resolve_mdns("crosspoint.local", timeout=1))


if __name__ == "__main__":
    unittest.main()
