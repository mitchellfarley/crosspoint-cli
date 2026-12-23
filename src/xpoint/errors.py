"""Exception hierarchy for xpoint.

Every exception derives from :class:`XPointError`. ``str(error)`` is a
complete, plain-language message meant to be shown to the user unchanged, and
``error.exit_code`` is the process exit code the command line uses for it.
"""

from __future__ import annotations

from typing import Optional

__all__ = [
    "XPointError",
    "UsageError",
    "InvalidPathError",
    "LocalPathError",
    "DeviceNotFoundError",
    "DeviceUnreachableError",
    "NotCrossPointError",
    "DeviceError",
    "NotFoundError",
    "AlreadyExistsError",
    "ProtectedPathError",
    "DirectoryNotEmptyError",
    "TransferError",
    "PartialFailureError",
    "FirmwareError",
    "ConversionError",
]


class XPointError(Exception):
    """Base class. str(e) is a complete, plain-language message for the user."""

    exit_code: int = 1


class UsageError(XPointError):
    """Bad arguments, or an action refused for safety."""

    exit_code = 2


class InvalidPathError(UsageError):
    """A remote path or name the device could never accept."""


class LocalPathError(UsageError):
    """A local file is missing, already exists, or is not a regular file."""


class DeviceNotFoundError(XPointError):
    """No address was given and discovery found nothing (or several devices)."""

    exit_code = 3


class DeviceUnreachableError(XPointError):
    """The connection was refused, timed out, or there is no route."""

    exit_code = 3


class NotCrossPointError(XPointError):
    """Something answered at the address, but it is not CrossPoint."""

    exit_code = 3


class DeviceError(XPointError):
    """The device answered with an error.

    Attributes:
        status: HTTP status code, or ``None`` for WebSocket errors.
        method: HTTP method of the failed request, when known.
        path: request path (or remote path) of the failed request, when known.
        device_message: the raw text the device sent, when any.
    """

    exit_code = 4

    def __init__(
        self,
        message: str,
        *,
        status: Optional[int] = None,
        method: Optional[str] = None,
        path: Optional[str] = None,
        device_message: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.method = method
        self.path = path
        self.device_message = device_message


class NotFoundError(DeviceError):
    """The file or folder does not exist on the device."""


class AlreadyExistsError(DeviceError):
    """Something with that name already exists on the device."""


class ProtectedPathError(DeviceError):
    """The device protects this hidden or system item."""


class DirectoryNotEmptyError(DeviceError):
    """The folder still contains items (possibly hidden ones)."""


class TransferError(XPointError):
    """An upload or download was cut short, or the sizes do not match."""

    exit_code = 5


class PartialFailureError(XPointError):
    """Some items of a multi-item command failed (raised by the CLI only)."""

    exit_code = 6


class FirmwareError(XPointError):
    """A GitHub release lookup, download or image verification failed."""

    exit_code = 7


class ConversionError(XPointError):
    """A document could not be converted to EPUB."""

    exit_code = 8


def _unreachable(host: str) -> DeviceUnreachableError:
    """Build the DeviceUnreachableError with the wording the contract requires."""
    return DeviceUnreachableError(
        "Could not reach the reader at {host}. It is probably asleep or not on "
        "the File Transfer screen. Wake it, open File Transfer, wait until it "
        "shows an address, then try again.".format(host=host)
    )


_CONNECTION_LOST = "connection lost; the transfer may have been cancelled on the device"
