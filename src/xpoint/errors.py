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
    "OutcomeUnknownError",
    "PartialFailureError",
]


class XPointError(Exception):
    """Base class. str(e) is a complete, plain-language message for the user.

    Attributes:
        exit_code: process exit code the command line returns.
        code: stable machine-readable error code (architecture.md 16.5).
        hint: one plain sentence saying what to do next; never empty.

    ``code`` and ``hint`` have class defaults; passing ``code=`` or ``hint=``
    when raising overrides them for that one error.
    """

    exit_code: int = 1
    code: str = "internal_error"
    hint: str = "Re-run with -v and report the traceback."

    def __init__(self, message: str = "", *, code: Optional[str] = None,
                 hint: Optional[str] = None) -> None:
        super().__init__(message)
        if code:
            self.code = code
        if hint:
            self.hint = hint


class UsageError(XPointError):
    """Bad arguments, or an action refused for safety."""

    code = "usage"
    hint = "Run xpoint <command> --help."

    exit_code = 2


class InvalidPathError(UsageError):
    """A remote path or name the device could never accept."""

    code = "invalid_path"
    hint = "Use an absolute SD-card path without '..', hidden or reserved names."


class LocalPathError(UsageError):
    """A local file is missing, already exists, or is not a regular file."""

    code = "local_path"
    hint = "Check the local path; use --overwrite to replace an existing file."


class DeviceNotFoundError(XPointError):
    """No address was given and discovery found nothing (or several devices)."""

    code = "device_not_found"
    hint = "Open File Transfer on the reader, or pass --host."

    exit_code = 3


class DeviceUnreachableError(XPointError):
    """The connection was refused, timed out, or there is no route."""

    code = "device_unreachable"
    hint = "Wake the reader, open File Transfer, wait for an address, retry."

    exit_code = 3


class NotCrossPointError(XPointError):
    """Something answered at the address, but it is not CrossPoint."""

    code = "not_crosspoint"
    hint = "Check the address; the device must run CrossPoint firmware."

    exit_code = 3


class DeviceError(XPointError):
    """The device answered with an error.

    Attributes:
        status: HTTP status code, or ``None`` when the client found the problem itself.
        method: HTTP method of the failed request, when known.
        path: request path (or remote path) of the failed request, when known.
        device_message: the raw text the device sent, when any.
    """

    code = "device_error"
    hint = "See the message for what the reader reported."

    exit_code = 4

    def __init__(
        self,
        message: str,
        *,
        status: Optional[int] = None,
        method: Optional[str] = None,
        path: Optional[str] = None,
        device_message: Optional[str] = None,
        code: Optional[str] = None,
        hint: Optional[str] = None,
    ) -> None:
        super().__init__(message, code=code, hint=hint)
        self.status = status
        self.method = method
        self.path = path
        self.device_message = device_message


class NotFoundError(DeviceError):
    """The file or folder does not exist on the device."""

    code = "not_found"
    hint = "Check the path with xpoint ls."


class AlreadyExistsError(DeviceError):
    """Something with that name already exists on the device."""

    code = "already_exists"
    hint = "Use --overwrite or --skip-existing, or choose another name."


class ProtectedPathError(DeviceError):
    """The device protects this hidden or system item."""

    code = "protected_path"
    hint = "The reader does not allow changes to hidden or system items."


class DirectoryNotEmptyError(DeviceError):
    """The folder still contains items (possibly hidden ones)."""

    code = "directory_not_empty"
    hint = "Use rm -r; if it still fails the folder holds hidden files."


class TransferError(XPointError):
    """An upload or download was cut short, or the sizes do not match."""

    code = "transfer_failed"
    hint = "Retry; keep the reader awake and close to the access point."

    exit_code = 5


class OutcomeUnknownError(TransferError):
    """A request that changes something was sent, but the reader's answer
    never arrived: the change may or may not have been made."""

    code = "outcome_unknown"
    hint = "Check the result with xpoint ls (or settings get) before repeating the command."


class PartialFailureError(XPointError):
    """Some items of a multi-item command failed (raised by the CLI only)."""

    code = "partial_failure"
    hint = "See 'failed' for each item's error; re-run for those items."

    exit_code = 6


def _unreachable(host: str) -> DeviceUnreachableError:
    """Build the DeviceUnreachableError with the wording the contract requires."""
    return DeviceUnreachableError(
        "Could not reach the reader at {host}. It is probably asleep or not on "
        "the File Transfer screen. Wake it, open File Transfer, wait until it "
        "shows an address, then try again.".format(host=host)
    )


_CONNECTION_LOST = "connection lost; the transfer may have been cancelled on the device"
