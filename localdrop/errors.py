"""Typed error hierarchy.

Every failure that crosses a module boundary is raised as one of these so the
API layer can map it to a precise HTTP status without inspecting messages.
"""

from __future__ import annotations

from typing import Final

#: WebSocket close code used when a client presents no valid session.
WS_CLOSE_UNAUTHORIZED: Final = 4401
#: WebSocket close code used when Host/Origin validation rejects an upgrade.
WS_CLOSE_FORBIDDEN: Final = 4403
#: WebSocket close code used when the client exceeded the request rate limit.
WS_CLOSE_RATE_LIMITED: Final = 4429
#: WebSocket close code used when a client violates the protocol.
WS_CLOSE_POLICY_VIOLATION: Final = 1008
#: WebSocket close code used when a message exceeds the configured limit.
WS_CLOSE_MESSAGE_TOO_BIG: Final = 1009
#: WebSocket close code used for a normal server-side shutdown.
WS_CLOSE_GOING_AWAY: Final = 1001


class LocalDropError(Exception):
    """Base class for every LocalDrop-specific error."""


class ConfigurationError(LocalDropError):
    """Configuration is missing, malformed or out of range."""


class ValidationError(LocalDropError):
    """A client-supplied value failed validation."""

    def __init__(self, field: str, reason: str) -> None:
        super().__init__(f"{field}: {reason}")
        self.field = field
        self.reason = reason


class DeviceError(LocalDropError):
    """A device operation could not be completed."""


class DeviceNotFound(DeviceError):
    """No device matches the requested identifier."""


class DeviceLimitReached(DeviceError):
    """The configured maximum number of tracked devices has been reached."""


class ProtocolError(LocalDropError):
    """An inbound WebSocket message was malformed or unsupported."""

    def __init__(
        self, code: str, message: str, *, close_code: int = WS_CLOSE_POLICY_VIOLATION
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.close_code = close_code


class DiscoveryError(LocalDropError):
    """mDNS advertisement could not be started or stopped."""


class StorageError(LocalDropError):
    """A path could not be resolved inside the configured storage root."""


class TransferError(LocalDropError):
    """A transfer lifecycle or quota operation was rejected."""
