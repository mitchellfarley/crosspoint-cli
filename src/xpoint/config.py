"""Config file handling and device address resolution.

Resolution order for the device address, first hit wins:

1. the ``--host`` flag
2. the ``XPOINT_HOST`` environment variable
3. ``[device] host`` in the config file
4. discovery on the local network

The CLI only ever reads the config file; it never writes it.
"""
from __future__ import annotations

import configparser
import os
import pathlib
from dataclasses import dataclass
from typing import Mapping, Optional, Tuple
from urllib.parse import urlsplit

from . import discovery
from .client import DEFAULT_HTTP_PORT, DEFAULT_TIMEOUT, DEFAULT_WS_PORT, DeviceClient
from .errors import DeviceNotFoundError, UsageError

ENV_HOST = "XPOINT_HOST"
ENV_WS_PORT = "XPOINT_WS_PORT"
ENV_CONFIG = "XPOINT_CONFIG"


@dataclass(frozen=True)
class Config:
    host: Optional[str] = None
    port: Optional[int] = None
    ws_port: Optional[int] = None
    timeout: Optional[float] = None


@dataclass(frozen=True)
class Target:
    host: str
    port: int
    ws_port: int
    timeout: float
    source: str  # "flag" | "env" | "config" | "discovery"


def config_path(env: Optional[Mapping[str, str]] = None) -> pathlib.Path:
    """Where the config file lives (it does not have to exist)."""
    if env is None:
        env = os.environ
    explicit = env.get(ENV_CONFIG)
    if explicit:
        return pathlib.Path(explicit).expanduser()
    if os.name == "nt":
        appdata = env.get("APPDATA")
        if appdata:
            return pathlib.Path(appdata) / "xpoint" / "config.ini"
    xdg = env.get("XDG_CONFIG_HOME")
    if xdg:
        return pathlib.Path(xdg) / "xpoint" / "config.ini"
    home = env.get("HOME") or env.get("USERPROFILE")
    base = pathlib.Path(home) if home else pathlib.Path.home()
    return base / ".config" / "xpoint" / "config.ini"


def _check_port(value: int, what: str) -> int:
    if not 1 <= value <= 65535:
        raise UsageError("%s must be a port number between 1 and 65535, not %d." % (what, value))
    return value


def load_config(path: Optional[pathlib.Path] = None,
                env: Optional[Mapping[str, str]] = None) -> Config:
    """Read the config file. A missing file gives an empty Config."""
    if path is None:
        path = config_path(env)
    path = pathlib.Path(path)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (FileNotFoundError, NotADirectoryError):
        return Config()
    except (OSError, UnicodeDecodeError) as exc:
        raise UsageError("Could not read the config file %s: %s. Fix or remove it." % (path, exc))

    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(text, source=str(path))
    except configparser.Error as exc:
        first_line = (str(exc).splitlines()[0] if str(exc) else "not a valid INI file").rstrip(".")
        raise UsageError("The config file %s is not valid: %s. Fix or remove it." % (path, first_line))

    if not parser.has_section("device"):
        return Config()
    section = parser["device"]

    def _number(key: str, kind: type) -> Optional[float]:
        raw = section.get(key)
        if raw is None or not raw.strip():
            return None
        try:
            return kind(raw.strip())
        except ValueError:
            raise UsageError("The config file %s has an invalid value for '%s': %r. "
                             "It must be a number." % (path, key, raw))

    host = section.get("host")
    host = host.strip() if host and host.strip() else None
    port = _number("port", int)
    ws_port = _number("ws_port", int)
    timeout = _number("timeout", float)
    try:
        if port is not None:
            _check_port(int(port), "port")
        if ws_port is not None:
            _check_port(int(ws_port), "ws_port")
        if timeout is not None and timeout <= 0:
            raise UsageError("timeout must be greater than zero.")
    except UsageError as exc:
        raise UsageError("The config file %s is not valid: %s" % (path, exc))
    return Config(host=host,
                  port=int(port) if port is not None else None,
                  ws_port=int(ws_port) if ws_port is not None else None,
                  timeout=float(timeout) if timeout is not None else None)


def parse_host(value: str) -> Tuple[str, Optional[int]]:
    """Split a host value into (host, port or None).

    Accepts ``192.168.1.50``, ``crosspoint.local``, ``host:port`` and URLs such
    as ``http://host:port/`` (scheme and path are dropped). ``https`` is
    refused because the reader only speaks plain HTTP.
    """
    text = (value or "").strip()
    if not text:
        raise UsageError("The reader address is empty. Give an address such as 192.168.1.50 "
                         "or crosspoint.local.")
    rest = text
    if "://" in text:
        scheme, rest = text.split("://", 1)
        scheme = scheme.lower()
        if scheme == "https":
            raise UsageError("The reader only speaks plain HTTP, not HTTPS. "
                             "Use http://%s or just the address." % rest.split("/", 1)[0])
        if scheme != "http":
            raise UsageError("Unsupported address %r. Use an address such as 192.168.1.50, "
                             "crosspoint.local or http://192.168.1.50/." % value)
    for sep in ("/", "?", "#"):
        rest = rest.split(sep, 1)[0]
    if "@" in rest:
        raise UsageError("Unsupported address %r: the reader has no user names or passwords." % value)
    # A bare IPv6 address has several colons and no brackets: no port inside.
    if rest.count(":") > 1 and not rest.startswith("["):
        return rest, None
    try:
        parts = urlsplit("//" + rest)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise UsageError("Could not understand the reader address %r. Use an address such as "
                         "192.168.1.50, crosspoint.local or 192.168.1.50:8080." % value)
    if not host:
        raise UsageError("Could not understand the reader address %r. Use an address such as "
                         "192.168.1.50 or crosspoint.local." % value)
    if port is not None:
        if port == 0:
            raise UsageError("The port in %r must be between 1 and 65535." % value)
    return host, port


def _env_int(env: Mapping[str, str], key: str) -> Optional[int]:
    raw = env.get(key)
    if raw is None or not raw.strip():
        return None
    try:
        return _check_port(int(raw.strip()), key)
    except ValueError:
        raise UsageError("%s must be a port number, not %r." % (key, raw))


def resolve_target(*, host: Optional[str] = None, port: Optional[int] = None,
                   ws_port: Optional[int] = None, timeout: Optional[float] = None,
                   env: Optional[Mapping[str, str]] = None, config: Optional[Config] = None,
                   discover_timeout: float = 3.0) -> Target:
    """Work out which reader to talk to. See the module docstring for the order."""
    if env is None:
        env = os.environ
    if config is None:
        config = load_config(env=env)

    if port is not None:
        _check_port(port, "--port")
    if ws_port is not None:
        _check_port(ws_port, "--ws-port")
    if timeout is not None and timeout <= 0:
        raise UsageError("--timeout must be greater than zero.")

    env_host = env.get(ENV_HOST)
    env_host = env_host.strip() if env_host and env_host.strip() else None

    source: str
    raw_host: Optional[str]
    if host is not None and host.strip():
        raw_host, source = host, "flag"
    elif env_host:
        raw_host, source = env_host, "env"
    elif config.host:
        raw_host, source = config.host, "config"
    else:
        raw_host, source = None, "discovery"

    final_timeout = timeout if timeout is not None else (
        config.timeout if config.timeout is not None else DEFAULT_TIMEOUT)

    discovered_ws: Optional[int] = None
    inline_port: Optional[int] = None
    if raw_host is not None:
        final_host, inline_port = parse_host(raw_host)
    else:
        probe_port = port if port is not None else config.port
        if probe_port is not None and probe_port != DEFAULT_HTTP_PORT:
            devices = discovery.discover(timeout=discover_timeout, http_port=probe_port)
        else:
            devices = discovery.discover(timeout=discover_timeout)
        if not devices:
            raise DeviceNotFoundError(
                "No reader was found on this network. Wake the reader, open File Transfer and "
                "wait until it shows an address, then try again, or give that address with "
                "--host (for example --host 192.168.1.50).")
        if len(devices) > 1:
            listing = ", ".join(
                "%s (%s)" % (d.host, d.hostname) if d.hostname else d.host for d in devices)
            raise DeviceNotFoundError(
                "Found %d readers: %s. Choose one with --host." % (len(devices), listing))
        final_host = devices[0].host
        discovered_ws = devices[0].ws_port

    if port is not None:
        final_port = port
    elif inline_port is not None:
        final_port = inline_port
    elif config.port is not None:
        final_port = config.port
    else:
        final_port = DEFAULT_HTTP_PORT

    env_ws = _env_int(env, ENV_WS_PORT)
    if ws_port is not None:
        final_ws = ws_port
    elif env_ws is not None:
        final_ws = env_ws
    elif config.ws_port is not None:
        final_ws = config.ws_port
    elif discovered_ws and final_port == DEFAULT_HTTP_PORT:
        final_ws = discovered_ws
    elif final_port == DEFAULT_HTTP_PORT:
        final_ws = DEFAULT_WS_PORT
    else:
        final_ws = final_port + 1

    return Target(host=final_host, port=final_port, ws_port=final_ws,
                  timeout=float(final_timeout), source=source)


def make_client(target: Target) -> DeviceClient:
    return DeviceClient(target.host, port=target.port, ws_port=target.ws_port,
                        timeout=target.timeout)
