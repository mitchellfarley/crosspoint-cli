"""Find, download and check official CrossPoint firmware images.

The device cannot be told to install firmware (device-api.md section 10).
This module only talks to the public GitHub releases API of
``crosspoint-reader/crosspoint-reader`` (no token, no personal data), checks
the SHA-256 digest GitHub publishes for each asset, and inspects an image
before it is copied to the SD card.

All network access goes through ``urllib.request.urlopen`` looked up at call
time, and the API base and download prefix are parameters, so tests can patch
or redirect every request.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from . import __version__
from .errors import FirmwareError

__all__ = [
    "GITHUB_REPO",
    "GITHUB_API",
    "DOWNLOAD_PREFIX",
    "BOARDS",
    "NO_SD_UPDATE_BOARDS",
    "SD_FIRMWARE_PATH",
    "MIN_IMAGE_SIZE",
    "BOARD_TAG_PREFIX",
    "ReleaseAsset",
    "Release",
    "ImageInfo",
    "board_for_device",
    "board_tag_for",
    "fetch_release",
    "download_asset",
    "verify_image",
    "parse_version",
    "is_newer",
]

GITHUB_REPO = "crosspoint-reader/crosspoint-reader"
GITHUB_API = "https://api.github.com"
DOWNLOAD_PREFIX = "https://github.com/crosspoint-reader/crosspoint-reader/releases/download/"
BOARDS = ("x3-x4", "sticky", "x4pro", "x4c", "papermono", "metalio_eink4",
          "eego_a4", "picco", "onepage", "ws397")
NO_SD_UPDATE_BOARDS = ("picco",)
SD_FIRMWARE_PATH = "/firmware.bin"
MIN_IMAGE_SIZE = 64 * 1024
BOARD_TAG_PREFIX = b"CROSSPOINT-BOARD-V1:"

ProgressCallback = Callable[[int, int], None]     # (bytes_done, bytes_total)

_USER_AGENT = "xpoint/" + __version__
_CHUNK = 64 * 1024
_MAX_API_REPLY = 8 * 1024 * 1024
_VERSION_RE = re.compile(r"^[vV]?(\d+)\.(\d+)\.(\d+)")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
_TAG_RE = re.compile(re.escape(BOARD_TAG_PREFIX) + rb"([A-Za-z0-9_.-]{1,48});")
_TAG_OVERLAP = len(BOARD_TAG_PREFIX) + 64
_ESP_IMAGE_MAGIC = 0xE9
_ESP_HASH_APPENDED_OFFSET = 23


@dataclass(frozen=True)
class ReleaseAsset:
    """One firmware image attached to a release."""

    name: str
    board: str
    size: int
    sha256: Optional[str]
    url: str

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "board": self.board, "size": self.size,
                "sha256": self.sha256, "url": self.url}


@dataclass(frozen=True)
class Release:
    """One official release and its firmware images."""

    tag: str
    name: str
    published_at: str
    prerelease: bool
    assets: List[ReleaseAsset]

    def asset_for(self, board: str) -> ReleaseAsset:
        """The image for ``board``; FirmwareError if the release has none."""
        for asset in self.assets:
            if asset.board == board:
                return asset
        available = ", ".join(sorted(asset.board for asset in self.assets)) or "none"
        raise FirmwareError(
            "Release {0} has no firmware image for board '{1}' (available: {2}).".format(
                self.tag, board, available)
        )

    def to_dict(self) -> Dict[str, Any]:
        return {"tag": self.tag, "name": self.name, "published_at": self.published_at,
                "prerelease": self.prerelease, "assets": [asset.to_dict() for asset in self.assets]}


@dataclass(frozen=True)
class ImageInfo:
    """What :func:`verify_image` learned about a firmware file."""

    path: str
    size: int
    sha256: str
    board_tag: Optional[str]
    appended_hash_ok: Optional[bool]     # None when the image has no appended hash

    def to_dict(self) -> Dict[str, Any]:
        return {"path": self.path, "size": self.size, "sha256": self.sha256,
                "board_tag": self.board_tag, "appended_hash_ok": self.appended_hash_ok}


# ---------------------------------------------------------------------------
# boards and versions
# ---------------------------------------------------------------------------

def board_for_device(device: Optional[str]) -> Optional[str]:
    """Map ``/api/status`` ``device`` to a release board name.

    'X3'/'X4' -> 'x3-x4'. Otherwise lower-case, replace spaces and '-' with
    '_', and return it only if it is in BOARDS; else None (the caller must ask
    for ``--board``).
    """
    if not isinstance(device, str):
        return None
    text = device.strip()
    if not text:
        return None
    if text.upper() in ("X3", "X4"):
        return "x3-x4"
    lowered = text.lower()
    if lowered in BOARDS:
        return lowered
    candidate = lowered.replace(" ", "_").replace("-", "_")
    return candidate if candidate in BOARDS else None


def board_tag_for(board: str) -> str:
    """The tag embedded in a board's image: 'x3-x4' -> 'x4'; otherwise the board itself."""
    return "x4" if board == "x3-x4" else board


def parse_version(text: str) -> Optional[Tuple[int, int, int]]:
    """Parse '2.1.0', 'v2.1.0' or '2.1.0-rc+abc' into (2, 1, 0); None if unparseable."""
    if not isinstance(text, str):
        return None
    match = _VERSION_RE.match(text.strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def is_newer(candidate: str, current: str) -> Optional[bool]:
    """True if ``candidate`` is a higher version than ``current``; None if
    either cannot be parsed."""
    new, old = parse_version(candidate), parse_version(current)
    if new is None or old is None:
        return None
    return new > old


# ---------------------------------------------------------------------------
# GitHub release lookup
# ---------------------------------------------------------------------------

def _open(url: str, accept: str, timeout: float) -> Any:
    """GET ``url`` (http/https only). The request carries nothing but the
    Accept and User-Agent headers."""
    scheme = urllib.parse.urlsplit(url).scheme.lower()
    if scheme not in ("http", "https"):
        raise FirmwareError("Refusing to open {0}: only http(s) addresses are allowed.".format(url))
    request = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": _USER_AGENT})
    return urllib.request.urlopen(request, timeout=timeout)


def _http_error(exc: urllib.error.HTTPError, what: str) -> FirmwareError:
    try:
        exc.close()         # the error object holds the open connection
    except Exception:
        pass
    if exc.code in (403, 429):
        return FirmwareError(
            "GitHub refused the request for {0} (HTTP {1}). This is usually GitHub's rate limit "
            "for anonymous requests; wait a while (up to an hour) and try again.".format(what, exc.code)
        )
    if exc.code == 404:
        return FirmwareError("GitHub has no {0} (HTTP 404).".format(what))
    return FirmwareError("GitHub answered HTTP {0} for {1}.".format(exc.code, what))


def _parse_release(data: Any) -> Release:
    """Build a Release from the GitHub API JSON object."""
    if not isinstance(data, dict) or not isinstance(data.get("tag_name"), str) or not data["tag_name"]:
        raise FirmwareError("GitHub's release information could not be understood (no tag name).")
    tag = data["tag_name"]
    pattern = re.compile("^crosspoint-" + re.escape(tag) + r"-([A-Za-z0-9_.-]+)\.bin$")
    assets: List[ReleaseAsset] = []
    raw_assets = data.get("assets")
    for item in raw_assets if isinstance(raw_assets, list) else []:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        url = item.get("browser_download_url")
        size = item.get("size")
        if not isinstance(name, str) or not isinstance(url, str):
            continue
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            continue
        match = pattern.match(name)
        if not match:
            continue
        sha256 = None
        digest = item.get("digest")
        if isinstance(digest, str) and digest.lower().startswith("sha256:"):
            value = digest.split(":", 1)[1].strip().lower()
            if _SHA256_RE.match(value):
                sha256 = value
        assets.append(ReleaseAsset(name=name, board=match.group(1), size=size, sha256=sha256, url=url))
    assets.sort(key=lambda asset: asset.board)
    return Release(
        tag=tag,
        name=data["name"] if isinstance(data.get("name"), str) and data["name"] else tag,
        published_at=data["published_at"] if isinstance(data.get("published_at"), str) else "",
        prerelease=bool(data.get("prerelease")),
        assets=assets,
    )


def fetch_release(tag: Optional[str] = None, *, timeout: float = 15.0,
                  api_base: str = GITHUB_API) -> Release:
    """Look up the latest official release, or the release with ``tag``.

    GET ``{api_base}/repos/{GITHUB_REPO}/releases/latest`` (or
    ``/releases/tags/<tag>``) with ``Accept: application/vnd.github+json`` and
    ``User-Agent: xpoint/<version>``. No token, no personal data. Keeps only
    assets named ``crosspoint-<tag>-<board>.bin``; ``sha256`` comes from the
    asset's ``digest`` field when present.

    Raises:
        FirmwareError: GitHub could not be reached, answered with an error
            (403/429 mention the rate limit), or sent something unreadable.
    """
    base = api_base.rstrip("/") + "/repos/" + GITHUB_REPO + "/releases/"
    if tag is None:
        url, what = base + "latest", "the latest CrossPoint release"
    else:
        tag = tag.strip()
        if not tag:
            raise FirmwareError("The release tag cannot be empty.")
        url = base + "tags/" + urllib.parse.quote(tag, safe="")
        what = "CrossPoint release '{0}'".format(tag)
    try:
        response = _open(url, "application/vnd.github+json", timeout)
        try:
            body = response.read(_MAX_API_REPLY + 1)
        finally:
            response.close()
    except urllib.error.HTTPError as exc:
        raise _http_error(exc, what) from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", None) or exc
        raise FirmwareError(
            "Could not reach GitHub to look up {0}: {1}. Check the internet connection.".format(what, reason)
        ) from exc
    if len(body) > _MAX_API_REPLY:
        raise FirmwareError("GitHub's reply about {0} was unexpectedly large.".format(what))
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise FirmwareError("GitHub's reply about {0} was not valid JSON.".format(what)) from exc
    return _parse_release(data)


# ---------------------------------------------------------------------------
# download
# ---------------------------------------------------------------------------

def download_asset(asset: ReleaseAsset, dest_dir: Union[str, "os.PathLike[str]"], *,
                   timeout: float = 30.0,
                   progress: Optional[ProgressCallback] = None,
                   allowed_prefix: str = DOWNLOAD_PREFIX) -> pathlib.Path:
    """Download one release image into ``dest_dir`` and return its path.

    Refuses URLs not starting with ``allowed_prefix``. Streams to
    ``<name>.part``, checks the size and (when known) the SHA-256, then
    renames. Any mismatch removes the partial file and raises FirmwareError.
    ``dest_dir`` is created if missing; a file of the same name there is
    replaced only after the new download has been verified.
    """
    if not asset.url.startswith(allowed_prefix):
        raise FirmwareError(
            "Refusing to download {0}: the address {1} is not an official CrossPoint release "
            "download (expected it to start with {2}).".format(asset.name, asset.url, allowed_prefix)
        )
    if not _SAFE_NAME_RE.match(asset.name) or asset.name in (".", ".."):
        raise FirmwareError("Refusing to download a file with the unsafe name {0!r}.".format(asset.name))
    folder = pathlib.Path(os.fspath(dest_dir))
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise FirmwareError("Cannot use the folder {0}: {1}".format(folder, exc.strerror or exc)) from exc
    final = folder / asset.name
    part = folder / (asset.name + ".part")
    digest = hashlib.sha256()
    done = 0
    keep = False
    try:
        try:
            response = _open(asset.url, "application/octet-stream", timeout)
        except urllib.error.HTTPError as exc:
            raise _http_error(exc, "the firmware file {0}".format(asset.name)) from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            reason = getattr(exc, "reason", None) or exc
            raise FirmwareError(
                "Could not download {0}: {1}. Check the internet connection.".format(asset.name, reason)
            ) from exc
        try:
            try:
                out = open(part, "wb")
            except OSError as exc:
                raise FirmwareError("Cannot write {0}: {1}".format(part, exc.strerror or exc)) from exc
            with out:
                if progress is not None:
                    progress(0, asset.size)
                while True:
                    try:
                        chunk = response.read(_CHUNK)
                    except Exception as exc:    # OSError, timeouts, http.client.IncompleteRead
                        raise FirmwareError(
                            "The download of {0} was interrupted after {1} bytes.".format(asset.name, done)
                        ) from exc
                    if not chunk:
                        break
                    done += len(chunk)
                    if done > asset.size:
                        raise FirmwareError(
                            "The download of {0} is larger than the {1} bytes GitHub announced; "
                            "it was discarded.".format(asset.name, asset.size)
                        )
                    digest.update(chunk)
                    try:
                        out.write(chunk)
                    except OSError as exc:
                        raise FirmwareError(
                            "Cannot write {0}: {1}".format(part, exc.strerror or exc)
                        ) from exc
                    if progress is not None:
                        progress(done, asset.size)
        finally:
            try:
                response.close()
            except Exception:
                pass
        if done != asset.size:
            raise FirmwareError(
                "The download of {0} is incomplete: got {1} of {2} bytes; it was discarded.".format(
                    asset.name, done, asset.size)
            )
        actual = digest.hexdigest()
        if asset.sha256 is not None and actual != asset.sha256.lower():
            raise FirmwareError(
                "The downloaded {0} does not match the SHA-256 checksum GitHub publishes "
                "(expected {1}, got {2}); it was discarded.".format(asset.name, asset.sha256, actual)
            )
        try:
            os.replace(part, final)
        except OSError as exc:
            raise FirmwareError("Cannot save {0}: {1}".format(final, exc.strerror or exc)) from exc
        keep = True
        return final
    finally:
        if not keep:
            try:
                os.remove(part)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# image verification
# ---------------------------------------------------------------------------

def verify_image(path: Union[str, "os.PathLike[str]"], *, board: Optional[str] = None,
                 sha256: Optional[str] = None) -> ImageInfo:
    """Check that a file looks like a CrossPoint firmware image.

    Raises FirmwareError unless: size >= MIN_IMAGE_SIZE; the first byte is
    0xE9; the SHA-256 matches when given; and, when ``board`` is given, the
    image contains ``BOARD_TAG_PREFIX + board_tag_for(board) + b';'``. An
    image tagged for a DIFFERENT board is always an error; an image with no
    tag is an error only when ``board`` is given. ``appended_hash_ok`` is
    informational (byte 23 == 1 means the last 32 bytes should equal the
    SHA-256 of everything before them).

    This is a plausibility check, not a guarantee: the device runs its own,
    stricter validation before flashing.
    """
    name = os.fspath(path)
    try:
        size = os.path.getsize(name)
        if not os.path.isfile(name):
            raise FirmwareError("{0} is not a regular file.".format(name))
        if size < MIN_IMAGE_SIZE:
            raise FirmwareError(
                "{0} is too small to be a firmware image ({1} bytes; at least {2} expected).".format(
                    name, size, MIN_IMAGE_SIZE)
            )
        whole = hashlib.sha256()
        body = hashlib.sha256()         # everything except the last 32 bytes
        body_left = size - 32
        tags: List[str] = []
        tail = b""
        trailer = b""
        header = b""
        with open(name, "rb") as handle:
            while True:
                chunk = handle.read(_CHUNK)
                if not chunk:
                    break
                if len(header) < _ESP_HASH_APPENDED_OFFSET + 1:
                    header += chunk[:_ESP_HASH_APPENDED_OFFSET + 1 - len(header)]
                whole.update(chunk)
                if body_left > 0:
                    body.update(chunk[:body_left])
                    body_left -= min(body_left, len(chunk))
                trailer = (trailer + chunk)[-32:]
                window = tail + chunk
                for match in _TAG_RE.finditer(window):
                    tag = match.group(1).decode("ascii")
                    if tag not in tags:
                        tags.append(tag)
                tail = window[-_TAG_OVERLAP:]
    except OSError as exc:
        raise FirmwareError("Cannot read {0}: {1}".format(name, exc.strerror or exc)) from exc
    if not header or header[0] != _ESP_IMAGE_MAGIC:
        raise FirmwareError(
            "{0} is not a firmware image (it does not start with the expected 0xE9 byte).".format(name)
        )
    actual = whole.hexdigest()
    if sha256 is not None and actual != sha256.strip().lower():
        raise FirmwareError(
            "{0} does not match the expected SHA-256 checksum (expected {1}, got {2}).".format(
                name, sha256.strip().lower(), actual)
        )
    if board is not None:
        expected = board_tag_for(board)
        if expected not in tags:
            if tags:
                raise FirmwareError(
                    "{0} is firmware for a different board ('{1}'), not for '{2}'. "
                    "Installing it could make the reader unusable.".format(name, ", ".join(tags), board)
                )
            raise FirmwareError(
                "{0} carries no CrossPoint board tag, so it cannot be confirmed as firmware "
                "for '{1}'.".format(name, board)
            )
        other = [tag for tag in tags if tag != expected]
        if other:
            raise FirmwareError(
                "{0} carries board tags for more than one board ({1}); refusing to use it.".format(
                    name, ", ".join(tags))
            )
    appended: Optional[bool] = None
    if len(header) > _ESP_HASH_APPENDED_OFFSET and header[_ESP_HASH_APPENDED_OFFSET] == 1:
        appended = trailer == body.digest()
    return ImageInfo(path=name, size=size, sha256=actual,
                     board_tag=tags[0] if tags else None, appended_hash_ok=appended)
