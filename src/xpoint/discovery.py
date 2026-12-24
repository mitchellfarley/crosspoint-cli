"""Find CrossPoint readers on the local network.

Three methods, in order of preference (device-api.md section 2): the UDP
"hello" responder on port 8134, the mDNS host name ``crosspoint.local``, and
the fixed hotspot address ``192.168.4.1``. Only local-network traffic is
produced; nothing here contacts the internet.
"""

from __future__ import annotations

import re
import socket
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .client import DeviceClient, DeviceStatus
from .errors import XPointError

__all__ = [
    "UDP_DISCOVERY_PORT",
    "MDNS_NAME",
    "HOTSPOT_IP",
    "DiscoveredDevice",
    "udp_discover",
    "resolve_mdns",
    "probe",
    "discover",
]

UDP_DISCOVERY_PORT = 8134
MDNS_NAME = "crosspoint.local"
HOTSPOT_IP = "192.168.4.1"

_HELLO = b"hello"
_MAX_CANDIDATES = 8     # most UDP responders that are kept and probed
_REPLY_RE = re.compile(r"^crosspoint \(on (.*)\);(\d+)$")
_HOSTNAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,63}$")


@dataclass(frozen=True)
class DiscoveredDevice:
    """One reader found by discovery."""

    host: str                       # IP address to connect to
    hostname: Optional[str]         # name from the UDP reply, if any
    source: str                     # "udp" | "mdns" | "hotspot"
    status: Optional[DeviceStatus]  # filled when verify=True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "host": self.host,
            "hostname": self.hostname,
            "source": self.source,
            "status": self.status.to_dict() if self.status is not None else None,
        }


def _local_broadcast() -> Optional[str]:
    """The /24 broadcast address of the default-route interface, or None.

    Uses the connect-a-UDP-socket trick: connecting a datagram socket sends
    nothing, it only makes the system pick the outgoing interface.
    """
    try:
        probe_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe_sock.connect(("192.0.2.1", 9))
            local_ip = probe_sock.getsockname()[0]
        finally:
            probe_sock.close()
    except OSError:
        return None
    parts = local_ip.split(".")
    if len(parts) != 4 or parts[0] in ("127", "0"):
        return None
    return ".".join(parts[:3] + ["255"])


def _parse_reply(data: bytes) -> Optional[Tuple[Optional[str]]]:
    """Parse ``crosspoint (on <hostname>);<port>`` into ``(hostname,)``.

    The trailing number is the reader's WebSocket port; it must be there for
    the reply to count, but xpoint does not use it.
    """
    text = data.decode("utf-8", errors="replace").strip("\x00\r\n")
    match = _REPLY_RE.match(text)
    if not match:
        return None
    hostname = match.group(1)
    # The name is shown to people and agents: keep it only if it is a plain host name.
    return (hostname if _HOSTNAME_RE.match(hostname) else None,)


def udp_discover(
    timeout: float = 2.5,
    *,
    port: int = UDP_DISCOVERY_PORT,
    addresses: Optional[Sequence[str]] = None,
) -> List[DiscoveredDevice]:
    """Broadcast ``hello`` and collect CrossPoint replies until ``timeout``.

    ``addresses`` defaults to ``255.255.255.255`` plus the /24 broadcast
    address of the default-route interface. The device IP is the reply's
    source address; results are de-duplicated by IP and at most eight
    responders are kept, so a flood of fake replies cannot make discovery run
    long. Never raises for network errors; returns ``[]``.
    """
    if addresses is None:
        targets = ["255.255.255.255"]
        local = _local_broadcast()
        if local and local not in targets:
            targets.append(local)
    else:
        targets = list(addresses)
    found: Dict[str, DiscoveredDevice] = {}
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    except OSError:
        return []
    try:
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        except OSError:
            pass
        try:
            sock.bind(("", 0))
        except OSError:
            pass

        def send_all() -> None:
            for address in targets:
                try:
                    sock.sendto(_HELLO, (address, port))
                except (OSError, UnicodeError, OverflowError):
                    continue

        start = time.monotonic()
        deadline = start + max(0.0, timeout)
        resend_at = start + max(0.0, timeout) * 0.4   # datagrams get lost; ask twice
        send_all()
        while True:
            now = time.monotonic()
            if resend_at is not None and now >= resend_at:
                send_all()
                resend_at = None
            remaining = deadline - now
            if remaining <= 0:
                break
            wait = remaining if resend_at is None else min(remaining, max(0.01, resend_at - now))
            try:
                sock.settimeout(wait)
                data, sender = sock.recvfrom(512)
            except socket.timeout:
                continue
            except OSError:
                # e.g. ICMP "port unreachable" surfacing on some systems
                time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
                continue
            parsed = _parse_reply(data)
            if parsed is None:
                continue
            host = sender[0]
            if host not in found and len(found) < _MAX_CANDIDATES:
                found[host] = DiscoveredDevice(host=host, hostname=parsed[0], source="udp", status=None)
    finally:
        sock.close()
    return list(found.values())


def resolve_mdns(name: str = MDNS_NAME, timeout: float = 2.0) -> Optional[str]:
    """Resolve ``name`` to an IPv4 address using the system resolver.

    The lookup runs in a daemon thread so it cannot hang longer than
    ``timeout``. Returns None on failure or timeout.
    """
    result: List[str] = []

    def lookup() -> None:
        try:
            infos = socket.getaddrinfo(name, None, socket.AF_INET, socket.SOCK_STREAM)
        except (OSError, UnicodeError):
            return
        for info in infos:
            address = info[4][0]
            if address:
                result.append(address)
                return

    thread = threading.Thread(target=lookup, name="xpoint-mdns", daemon=True)
    thread.start()
    thread.join(max(0.0, timeout))
    if thread.is_alive() or not result:
        return None
    return result[0]


def probe(host: str, *, port: int = 80, timeout: float = 2.0) -> Optional[DeviceStatus]:
    """Status of the CrossPoint reader at ``host``, or None if there is none.

    The reply is size-capped and the whole probe ends within three times
    ``timeout``, whatever the other side sends.
    """
    try:
        return DeviceClient(host, port=port, timeout=timeout, retries=0).status()
    except XPointError:
        return None


def discover(
    timeout: float = 3.0,
    *,
    verify: bool = True,
    udp_port: int = UDP_DISCOVERY_PORT,
    udp_addresses: Optional[Sequence[str]] = None,
    try_mdns: bool = True,
    try_hotspot: bool = True,
    http_port: int = 80,
) -> List[DiscoveredDevice]:
    """Find readers: UDP first; then ``crosspoint.local`` if not already found;
    then ``192.168.4.1`` only if nothing was found so far.

    With ``verify=True`` each candidate must pass :func:`probe` (candidates
    that fail are dropped) and gets its ``status`` filled in. The result is
    de-duplicated by IP, UDP hits first. ``timeout`` bounds each step (UDP
    wait, name lookup, each probe), not the total.

    ``http_port`` is the port :func:`probe` checks; a real device always uses
    80, the parameter exists for tests against a mock on another port.
    """
    timeout = max(0.0, timeout)
    probe_timeout = max(0.5, min(2.0, timeout))
    results: List[DiscoveredDevice] = []
    seen = set()

    def consider(candidate: DiscoveredDevice) -> None:
        if candidate.host in seen:
            return
        seen.add(candidate.host)
        if verify:
            status = probe(candidate.host, port=http_port, timeout=probe_timeout)
            if status is None:
                return
            candidate = DiscoveredDevice(host=candidate.host, hostname=candidate.hostname,
                                         source=candidate.source, status=status)
        results.append(candidate)

    for device in udp_discover(min(2.5, timeout), port=udp_port, addresses=udp_addresses):
        consider(device)
    if try_mdns:
        address = resolve_mdns(MDNS_NAME, min(2.0, timeout))
        if address:
            consider(DiscoveredDevice(host=address, hostname=None, source="mdns", status=None))
    if try_hotspot and not results:
        if verify:
            consider(DiscoveredDevice(host=HOTSPOT_IP, hostname=None, source="hotspot", status=None))
        # Without verification the hotspot address is only a guess, so it is
        # not reported as a found device.
    return results
