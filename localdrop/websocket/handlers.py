"""WebSocket connection hub, endpoint and staleness sweeper.

The hub owns socket bookkeeping only. Presence state lives in ``DeviceManager``
and the credential check uses the HttpOnly session cookie, never anything the
client sends in a frame.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect, WebSocketState

from localdrop import __version__
from localdrop.config import Settings
from localdrop.devices.manager import DeviceManager
from localdrop.devices.models import Device
from localdrop.errors import (
    WS_CLOSE_GOING_AWAY,
    WS_CLOSE_POLICY_VIOLATION,
    WS_CLOSE_UNAUTHORIZED,
    DeviceNotFound,
    ProtocolError,
    ValidationError,
)
from localdrop.logging_setup import get_logger
from localdrop.security import SESSION_COOKIE
from localdrop.websocket.protocol import Ping, Pong, error_payload, parse_client_message

logger = get_logger("websocket")

#: Close code for frames that are not UTF-8 text (RFC 6455 §7.4.1).
WS_CLOSE_UNSUPPORTED = 1003


@dataclass(slots=True)
class Connection:
    """One live socket and the device it belongs to."""

    websocket: WebSocket
    device_id: str
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    #: Monotonic timestamp of the last server-initiated ping. Negative infinity
    #: makes the first ping due immediately, independent of host uptime.
    last_ping_sent: float = float("-inf")


class ConnectionHub:
    """Track live sockets and fan presence updates out to them."""

    def __init__(self, manager: DeviceManager) -> None:
        self._manager = manager
        self._connections: dict[str, Connection] = {}

    @property
    def connection_count(self) -> int:
        return len(self._connections)

    def add(self, websocket: WebSocket, device_id: str) -> tuple[Connection, Connection | None]:
        """Register a socket, returning it and any socket it replaces.

        A browser session can open several tabs, all sharing one cookie. Only the
        newest socket is kept; the caller closes the previous one.
        """
        previous = self._connections.get(device_id)
        connection = Connection(websocket=websocket, device_id=device_id)
        self._connections[device_id] = connection
        return connection, previous

    def discard(self, connection: Connection) -> bool:
        """Forget ``connection`` only if it is still the current one."""
        if self._connections.get(connection.device_id) is connection:
            del self._connections[connection.device_id]
            return True
        return False

    def remove(self, device_id: str) -> Connection | None:
        return self._connections.pop(device_id, None)

    async def close_socket(self, connection: Connection, *, code: int, reason: str) -> None:
        """Close one socket without touching the registry."""
        try:
            async with connection.send_lock:
                await connection.websocket.close(code=code, reason=reason)
        except Exception:  # noqa: BLE001 - closing an already-dead socket is fine
            logger.debug("ws.close_failed", extra={"device_id": connection.device_id})

    async def send(self, connection: Connection, payload: dict[str, Any]) -> bool:
        """Send ``payload`` to one client. Returns False when the socket is gone."""
        if connection.websocket.client_state is not WebSocketState.CONNECTED:
            return False
        try:
            encoded = json.dumps(payload, ensure_ascii=False)
            async with connection.send_lock:
                await connection.websocket.send_text(encoded)
        except Exception:  # noqa: BLE001 - any transport failure means "dead socket"
            return False
        return True

    async def broadcast(self) -> None:
        """Push the current device list to every live connection."""
        devices = await self._manager.snapshot()
        stale: list[Connection] = []
        for device_id, connection in list(self._connections.items()):
            view = [{**device, "is_self": device["id"] == device_id} for device in devices]
            if not await self.send(connection, {"type": "devices", "devices": view}):
                stale.append(connection)
        for connection in stale:
            self.discard(connection)

    async def send_welcome(
        self, connection: Connection, device: Device, settings: Settings
    ) -> bool:
        devices = await self._manager.snapshot()
        return await self.send(
            connection,
            {
                "type": "welcome",
                "server": {
                    "name": settings.service_name,
                    "version": __version__,
                    "heartbeat_interval_seconds": heartbeat_interval(settings),
                },
                "device": {**device.public_view(), "is_self": True},
                "devices": [
                    {**entry, "is_self": entry["id"] == connection.device_id}
                    for entry in devices
                ],
            },
        )

    async def send_pings(self, interval: float) -> None:
        """Ping every connection whose last ping is older than ``interval``.

        Server-initiated pings are the authoritative heartbeat: they are
        answered by the client's event handler, which keeps working in
        background tabs where timers are throttled.
        """
        now = time.monotonic()
        for _device_id, connection in list(self._connections.items()):
            if now - connection.last_ping_sent < interval:
                continue
            connection.last_ping_sent = now
            if not await self.send(connection, {"type": "ping", "server_time": _now_iso()}):
                self.discard(connection)

    async def close(self, device_id: str, *, code: int, reason: str) -> None:
        """Close and forget one connection."""
        connection = self._connections.pop(device_id, None)
        if connection is None:
            return
        await self.close_socket(connection, code=code, reason=reason)

    async def close_all(self, *, code: int = WS_CLOSE_GOING_AWAY, reason: str = "shutdown") -> None:
        for device_id in list(self._connections):
            await self.close(device_id, code=code, reason=reason)


def heartbeat_interval(settings: Settings) -> float:
    """How often clients should ping: comfortably below the stale threshold."""
    return max(1.0, settings.device_ttl_seconds / 3.0)


def build_websocket_endpoint(*, settings: Settings, manager: DeviceManager, hub: ConnectionHub):
    """Create the ``/ws`` endpoint bound to the given collaborators."""

    async def endpoint(websocket: WebSocket) -> None:
        session_id = websocket.cookies.get(SESSION_COOKIE)
        device = await manager.find_by_session(session_id)
        if device is None:
            # No session cookie, or one the server does not recognise.
            await websocket.close(code=WS_CLOSE_UNAUTHORIZED)
            return

        await websocket.accept()
        try:
            device = await manager.attach(device.device_id)
        except DeviceNotFound:
            await websocket.close(code=WS_CLOSE_UNAUTHORIZED)
            return

        connection, previous = hub.add(websocket, device.device_id)
        if previous is not None:
            logger.info("ws.replaced", extra={"device_id": device.device_id})
            await hub.close_socket(
                previous, code=WS_CLOSE_POLICY_VIOLATION, reason="replaced by a newer connection"
            )
        logger.info("ws.connected", extra={"device_id": device.device_id})
        try:
            await hub.send_welcome(connection, device, settings)
            await hub.broadcast()
            await _receive_loop(connection, settings=settings, manager=manager, hub=hub)
        except WebSocketDisconnect:
            pass
        finally:
            # A replaced socket must not take the device offline for the live one.
            if hub.discard(connection):
                await manager.detach(device.device_id)
                logger.info("ws.disconnected", extra={"device_id": device.device_id})
                await hub.broadcast()

    return endpoint


async def _receive_loop(
    connection: Connection,
    *,
    settings: Settings,
    manager: DeviceManager,
    hub: ConnectionHub,
) -> None:
    while True:
        message = await connection.websocket.receive()
        if message["type"] == "websocket.disconnect":
            return

        raw = message.get("text")
        if not isinstance(raw, str):
            await hub.send(
                connection,
                error_payload("unsupported_frame", "only UTF-8 text frames are accepted"),
            )
            await hub.close(
                connection.device_id, code=WS_CLOSE_UNSUPPORTED, reason="unsupported frame"
            )
            return

        try:
            parsed = parse_client_message(raw, max_bytes=settings.max_message_bytes)
        except ProtocolError as exc:
            await hub.send(connection, error_payload(exc.code, exc.message))
            await hub.close(connection.device_id, code=exc.close_code, reason=exc.code)
            return

        if isinstance(parsed, (Ping, Pong)):
            await manager.touch(connection.device_id)
            if isinstance(parsed, Ping):
                await hub.send(connection, {"type": "pong", "server_time": _now_iso()})
            continue

        try:
            device = await manager.rename(connection.device_id, parsed.name)
        except ValidationError as exc:
            await hub.send(connection, error_payload("invalid_name", exc.reason))
            continue
        except DeviceNotFound:
            return

        await hub.send(
            connection,
            {"type": "renamed", "device": {**device.public_view(), "is_self": True}},
        )
        await hub.broadcast()


async def sweep_once(*, settings: Settings, manager: DeviceManager, hub: ConnectionHub) -> None:
    """One heartbeat pass: ping peers, expire silent devices, push the result."""
    await hub.send_pings(heartbeat_interval(settings))
    report = await manager.sweep()

    for device_id in report.offlined:
        await hub.close(device_id, code=WS_CLOSE_GOING_AWAY, reason="heartbeat timeout")
    for device_id in report.removed:
        hub.remove(device_id)
    if report.changed:
        await hub.broadcast()


async def run_sweeper(*, settings: Settings, manager: DeviceManager, hub: ConnectionHub) -> None:
    """Periodically call :func:`sweep_once` until cancelled."""
    while True:
        await asyncio.sleep(settings.sweep_interval_seconds)
        try:
            await sweep_once(settings=settings, manager=manager, hub=hub)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("ws.sweeper_failed")


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()
