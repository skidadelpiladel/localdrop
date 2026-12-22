"""Device domain models.

A ``Device`` is the public face of a browser session. The session identifier is
the credential and never leaves the server; ``device_id`` is the short public
handle that other clients are allowed to see.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Final


class DeviceStatus(StrEnum):
    """Presence state shown to every connected client."""

    ONLINE = "online"
    OFFLINE = "offline"


@dataclass(slots=True)
class Device:
    """A single tracked browser client."""

    device_id: str
    session_id: str
    csrf_token: str = field(repr=False)
    display_name: str
    status: DeviceStatus
    created_at: datetime
    last_seen: datetime
    connected_at: datetime | None = None

    def public_view(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Serialise for broadcast.

        Deliberately excludes ``session_id``, client IP addresses and any other
        value that could be replayed or used to fingerprint the peer.
        """
        return {
            "id": self.device_id,
            "name": self.display_name,
            "status": self.status.value,
            "connected_at": _isoformat(self.connected_at),
            "last_seen": _isoformat(self.last_seen),
        }


#: Keys a public device payload is allowed to contain. Used by tests and docs.
PUBLIC_DEVICE_FIELDS: Final = frozenset({"id", "name", "status", "connected_at", "last_seen"})


def _isoformat(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()
