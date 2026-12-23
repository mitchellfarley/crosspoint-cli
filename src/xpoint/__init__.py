"""xpoint: unofficial command-line client for CrossPoint Reader firmware.

The library half of the package: :class:`DeviceClient` talks to the web
server the reader runs on its File Transfer screen.
"""

from __future__ import annotations

__version__ = "0.1.0"   # must stay above the imports below (they read it)

from .errors import (  # noqa: E402
    AlreadyExistsError,
    ConversionError,
    DeviceError,
    DeviceNotFoundError,
    DeviceUnreachableError,
    DirectoryNotEmptyError,
    FirmwareError,
    InvalidPathError,
    LocalPathError,
    NotCrossPointError,
    NotFoundError,
    PartialFailureError,
    ProtectedPathError,
    TransferError,
    UsageError,
    XPointError,
)
from .client import DeviceClient, DeviceStatus, RemoteEntry, Setting  # noqa: E402

__all__ = [
    "__version__",
    "DeviceClient",
    "DeviceStatus",
    "RemoteEntry",
    "Setting",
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
