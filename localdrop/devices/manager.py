"""In-memory device registry.

The registry owns device identity, presence and staleness. It is deliberately
free of WebSocket and HTTP concerns: transports ask it for state and tell it
about lifecycle events, never the other way round.

All mutating operations are guarded by a single ``asyncio.Lock`` so the registry
stays consistent when many clients connect at once.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from localdrop.config import Settings
from localdrop.devices.models import Device, DeviceStatus
from localdrop.devices.validation import default_display_name, normalize_display_name
from localdrop.errors import DeviceLimitReached, DeviceNotFound
from localdrop.logging_setup import get_logger
from localdrop.security import new_csrf_token, new_device_id, new_session_id

logger = get_logger("devices.manager")

Clock = Callable[[], datetime]


def utc_now() -> datetime:
    """Return the current time as an aware UTC datetime."""
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class SweepReport:
    """Outcome of one staleness sweep."""

    offlined: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()

    @property
    def changed(self) -> bool:
        return bool(self.offlined or self.removed)


class DeviceManager:
    """Track browser sessions and their presence."""

    def __init__(
        self,
        settings: Settings,
        *,
        clock: Clock = utc_now,
        session_id_factory: Callable[[], str] = new_session_id,
        device_id_factory: Callable[[], str] = new_device_id,
        csrf_token_factory: Callable[[], str] = new_csrf_token,
    ) -> None:
        self._settings = settings
        self._clock = clock
        self._new_session_id = session_id_factory
        self._new_device_id = device_id_factory
        self._new_csrf_token = csrf_token_factory
        self._devices: dict[str, Device] = {}
        self._by_session: dict[str, str] = {}
        self._lock = asyncio.Lock()

    # -- lookups ----------------------------------------------------------

    async def find_by_session(self, session_id: str | None) -> Device | None:
        """Return the device bound to ``session_id``, or ``None``."""
        if not session_id:
            return None
        async with self._lock:
            device_id = self._by_session.get(session_id)
            return None if device_id is None else self._devices.get(device_id)

    async def get(self, device_id: str) -> Device | None:
        async with self._lock:
            return self._devices.get(device_id)

    async def snapshot(self) -> list[dict[str, object]]:
        """Public view of every tracked device, online first."""
        async with self._lock:
            devices = sorted(
                self._devices.values(),
                key=lambda device: (
                    device.status is not DeviceStatus.ONLINE,
                    device.display_name.casefold(),
                    device.device_id,
                ),
            )
            return [device.public_view() for device in devices]

    async def counts(self) -> tuple[int, int]:
        """Return ``(online, total)``."""
        async with self._lock:
            online = sum(
                1 for device in self._devices.values() if device.status is DeviceStatus.ONLINE
            )
            return online, len(self._devices)

    # -- lifecycle --------------------------------------------------------

    async def ensure_session(self, session_id: str | None) -> tuple[Device, bool]:
        """Resolve an existing session or create a fresh one.

        Returns:
            ``(device, created)`` — ``created`` is true when a new session
            identifier was minted and the caller must send the cookie.
        """
        async with self._lock:
            now = self._clock()
            self._purge(now)

            if session_id:
                existing_id = self._by_session.get(session_id)
                if existing_id is not None:
                    return self._devices[existing_id], False

            if len(self._devices) >= self._settings.max_devices:
                raise DeviceLimitReached(
                    f"device limit of {self._settings.max_devices} reached"
                )

            device = self._create(now)
            logger.info("device.registered", extra={"device_id": device.device_id})
            return device, True

    async def rename(self, device_id: str, name: object) -> Device:
        """Set a validated display name."""
        normalized = normalize_display_name(name, max_length=self._settings.max_name_length)
        async with self._lock:
            device = self._require(device_id)
            device.display_name = normalized
        logger.info("device.renamed", extra={"device_id": device_id})
        return device

    async def attach(self, device_id: str) -> Device:
        """Mark a device online after its WebSocket is accepted."""
        async with self._lock:
            now = self._clock()
            device = self._require(device_id)
            device.status = DeviceStatus.ONLINE
            device.last_seen = now
            if device.connected_at is None:
                device.connected_at = now
            return device

    async def detach(self, device_id: str) -> Device | None:
        """Mark a device offline; safe to call for unknown devices."""
        async with self._lock:
            device = self._devices.get(device_id)
            if device is None:
                return None
            device.status = DeviceStatus.OFFLINE
            device.last_seen = self._clock()
            return device

    async def touch(self, device_id: str) -> bool:
        """Record a heartbeat. Returns False when the device is unknown."""
        async with self._lock:
            device = self._devices.get(device_id)
            if device is None:
                return False
            device.last_seen = self._clock()
            return True

    async def sweep(self) -> SweepReport:
        """Expire silent devices and forget long-gone ones."""
        async with self._lock:
            now = self._clock()
            offlined: list[str] = []
            removed: list[str] = []
            ttl = self._settings.device_ttl_seconds
            retention = self._settings.offline_retention_seconds

            for device in self._devices.values():
                age = (now - device.last_seen).total_seconds()
                if device.status is DeviceStatus.ONLINE and age > ttl:
                    device.status = DeviceStatus.OFFLINE
                    offlined.append(device.device_id)
                elif device.status is DeviceStatus.OFFLINE and age > retention:
                    removed.append(device.device_id)

            for device_id in removed:
                device = self._devices.pop(device_id)
                self._by_session.pop(device.session_id, None)

        for device_id in offlined:
            logger.info("device.stale", extra={"device_id": device_id})
        for device_id in removed:
            logger.info("device.forgotten", extra={"device_id": device_id})
        return SweepReport(offlined=tuple(offlined), removed=tuple(removed))

    async def clear(self) -> None:
        """Drop every tracked device (used on shutdown and in tests)."""
        async with self._lock:
            self._devices.clear()
            self._by_session.clear()

    # -- internals --------------------------------------------------------

    def _create(self, now: datetime) -> Device:
        device_id = self._new_device_id()
        while device_id in self._devices:
            device_id = self._new_device_id()
        device = Device(
            device_id=device_id,
            session_id=self._new_session_id(),
            csrf_token=self._new_csrf_token(),
            display_name=default_display_name(device_id),
            status=DeviceStatus.OFFLINE,
            created_at=now,
            last_seen=now,
        )
        self._devices[device.device_id] = device
        self._by_session[device.session_id] = device.device_id
        return device

    def _require(self, device_id: str) -> Device:
        device = self._devices.get(device_id)
        if device is None:
            raise DeviceNotFound(f"unknown device {device_id!r}")
        return device

    def _purge(self, now: datetime) -> None:
        retention = self._settings.offline_retention_seconds
        expired = [
            device.device_id
            for device in self._devices.values()
            if device.status is DeviceStatus.OFFLINE
            and (now - device.last_seen).total_seconds() > retention
        ]
        for device_id in expired:
            device = self._devices.pop(device_id)
            self._by_session.pop(device.session_id, None)
