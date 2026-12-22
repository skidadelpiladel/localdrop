"""Heartbeat-based stale detection and the sweep loop."""

from __future__ import annotations

import asyncio
import json
import logging

import pytest
from starlette.websockets import WebSocketState

from localdrop.config import Settings
from localdrop.devices.manager import DeviceManager
from localdrop.devices.models import DeviceStatus
from localdrop.errors import WS_CLOSE_GOING_AWAY
from localdrop.websocket.handlers import (
    ConnectionHub,
    heartbeat_interval,
    run_sweeper,
    sweep_once,
)
from tests.conftest import FakeClock

SETTINGS = Settings(
    device_ttl_seconds=10.0,
    offline_retention_seconds=60.0,
    sweep_interval_seconds=1.0,
    log_level="WARNING",
)


class FakeWebSocket:
    """Minimal stand-in for ``starlette.websockets.WebSocket``."""

    def __init__(self) -> None:
        self.client_state = WebSocketState.CONNECTED
        self.sent: list[dict] = []
        self.closed: tuple[int, str] | None = None
        self.broken = False

    async def send_text(self, text: str) -> None:
        if self.broken:
            raise RuntimeError("socket is gone")
        self.sent.append(json.loads(text))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.client_state = WebSocketState.DISCONNECTED
        self.closed = (code, reason)

    @property
    def types(self) -> list[str]:
        return [message.get("type") for message in self.sent]


def run(coro):
    return asyncio.run(coro)


def make_world() -> tuple[FakeClock, DeviceManager, ConnectionHub]:
    clock = FakeClock()
    manager = DeviceManager(SETTINGS, clock=clock)
    return clock, manager, ConnectionHub(manager)


# -- DeviceManager.sweep ---------------------------------------------------


def test_online_device_goes_offline_after_ttl() -> None:
    clock, manager, _ = make_world()

    async def scenario() -> None:
        device, _ = await manager.ensure_session(None)
        await manager.attach(device.device_id)
        assert (await manager.counts()) == (1, 1)

        # Just under the threshold: still online.
        clock.advance(9.9)
        assert (await manager.sweep()).changed is False
        assert (await manager.get(device.device_id)).status is DeviceStatus.ONLINE

        clock.advance(0.2)  # now 10.1s of silence
        report = await manager.sweep()
        assert report.offlined == (device.device_id,)
        assert report.changed is True
        assert (await manager.get(device.device_id)).status is DeviceStatus.OFFLINE
        assert (await manager.counts()) == (0, 1)

    run(scenario())


def test_touch_keeps_device_online() -> None:
    clock, manager, _ = make_world()

    async def scenario() -> None:
        device, _ = await manager.ensure_session(None)
        await manager.attach(device.device_id)
        for _ in range(5):
            clock.advance(8.0)
            await manager.touch(device.device_id)
            assert (await manager.sweep()).changed is False
        assert (await manager.get(device.device_id)).status is DeviceStatus.ONLINE

    run(scenario())


def test_offline_devices_are_forgotten_after_retention() -> None:
    clock, manager, _ = make_world()

    async def scenario() -> None:
        device, _ = await manager.ensure_session(None)
        await manager.attach(device.device_id)
        clock.advance(11)
        await manager.sweep()  # online -> offline
        assert (await manager.get(device.device_id)) is not None

        # last_seen is the last heartbeat (t=0), not the moment it went offline.
        clock.advance(48)  # 59s since last contact
        report = await manager.sweep()
        assert report.removed == ()
        assert (await manager.get(device.device_id)) is not None

        clock.advance(2)  # 61s since last contact
        report = await manager.sweep()
        assert report.removed == (device.device_id,)
        assert (await manager.get(device.device_id)) is None
        assert await manager.find_by_session(device.session_id) is None
        assert (await manager.counts()) == (0, 0)

    run(scenario())


def test_sweep_is_idempotent() -> None:
    # The type() dance above compares two reports; this test pins the contract.
    clock, manager, _ = make_world()

    async def scenario() -> None:
        device, _ = await manager.ensure_session(None)
        await manager.attach(device.device_id)
        clock.advance(20)
        first = await manager.sweep()
        second = await manager.sweep()
        assert first.offlined == (device.device_id,)
        assert first.removed == ()
        assert second.offlined == ()
        assert second.changed is False

    run(scenario())


# -- ConnectionHub ---------------------------------------------------------


def test_send_pings_reaches_every_connection() -> None:
    _, _, hub = make_world()

    async def scenario() -> None:
        ws_a, ws_b = FakeWebSocket(), FakeWebSocket()
        hub.add(ws_a, "a")
        hub.add(ws_b, "b")
        await hub.send_pings(0.0)
        assert ws_a.types == ["ping"]
        assert ws_b.types == ["ping"]
        assert "server_time" in ws_a.sent[0]

    run(scenario())


def test_send_pings_respects_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, hub = make_world()
    clock = [5.0]  # low monotonic value, like a freshly booted host
    monkeypatch.setattr("localdrop.websocket.handlers.time.monotonic", lambda: clock[0])

    async def scenario() -> None:
        ws = FakeWebSocket()
        hub.add(ws, "a")
        await hub.send_pings(60.0)
        assert ws.types == ["ping"]

        clock[0] = 6.0
        await hub.send_pings(60.0)
        assert ws.types == ["ping"]

        clock[0] = 66.0
        await hub.send_pings(60.0)
        assert ws.types == ["ping", "ping"]

    run(scenario())


def test_send_pings_drops_dead_connections() -> None:
    _, _, hub = make_world()

    async def scenario() -> None:
        ws = FakeWebSocket()
        ws.broken = True
        hub.add(ws, "dead")
        await hub.send_pings(0.0)
        assert hub.connection_count == 0

    run(scenario())


def test_broadcast_drops_dead_connections() -> None:
    _, manager, hub = make_world()

    async def scenario() -> None:
        await manager.ensure_session(None)
        dead = FakeWebSocket()
        dead.broken = True
        hub.add(dead, "dead")
        await hub.broadcast()
        assert hub.connection_count == 0

    run(scenario())


def test_close_and_close_all() -> None:
    _, _, hub = make_world()

    async def scenario() -> None:
        ws_a, ws_b = FakeWebSocket(), FakeWebSocket()
        hub.add(ws_a, "a")
        hub.add(ws_b, "b")

        await hub.close("a", code=4401, reason="nope")
        assert ws_a.closed == (4401, "nope")
        assert hub.connection_count == 1

        await hub.close("missing", code=1000, reason="noop")  # no error
        await hub.close_all()
        assert ws_b.closed == (WS_CLOSE_GOING_AWAY, "shutdown")
        assert hub.connection_count == 0

    run(scenario())


# -- sweep_once / run_sweeper ---------------------------------------------


def test_sweep_once_closes_stale_socket_and_broadcasts() -> None:
    clock, manager, hub = make_world()

    async def scenario() -> None:
        stale, _ = await manager.ensure_session(None)
        live, _ = await manager.ensure_session(None)
        ws_stale, ws_live = FakeWebSocket(), FakeWebSocket()
        hub.add(ws_stale, stale.device_id)
        hub.add(ws_live, live.device_id)
        await manager.attach(stale.device_id)
        await manager.attach(live.device_id)

        clock.advance(30)
        await manager.touch(live.device_id)  # only the stale one went silent

        await sweep_once(settings=SETTINGS, manager=manager, hub=hub)

        assert ws_stale.closed == (WS_CLOSE_GOING_AWAY, "heartbeat timeout")
        assert (await manager.get(stale.device_id)).status is DeviceStatus.OFFLINE
        assert (await manager.get(live.device_id)).status is DeviceStatus.ONLINE
        assert hub.connection_count == 1

        updates = [frame for frame in ws_live.sent if frame["type"] == "devices"]
        assert updates, "live client was not told about the change"
        by_id = {device["id"]: device for device in updates[-1]["devices"]}
        assert by_id[stale.device_id]["status"] == "offline"
        assert by_id[live.device_id]["status"] == "online"

    run(scenario())


def test_sweep_once_is_quiet_when_nothing_changed() -> None:
    _, manager, hub = make_world()

    async def scenario() -> None:
        device, _ = await manager.ensure_session(None)
        ws = FakeWebSocket()
        hub.add(ws, device.device_id)
        await manager.attach(device.device_id)

        await sweep_once(settings=SETTINGS, manager=manager, hub=hub)
        assert "devices" not in ws.types

    run(scenario())


def test_run_sweeper_cancels_cleanly() -> None:
    _, manager, hub = make_world()

    async def scenario() -> None:
        task = asyncio.create_task(
            run_sweeper(settings=SETTINGS, manager=manager, hub=hub)
        )
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(scenario())


def test_run_sweeper_survives_a_failing_pass(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _, manager, hub = make_world()
    calls = 0

    async def exploding_once(**_: object) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("boom")

    async def scenario() -> None:
        task = asyncio.create_task(
            run_sweeper(
                settings=SETTINGS.with_overrides(sweep_interval_seconds=0.01),
                manager=manager,
                hub=hub,
            )
        )
        for _ in range(100):
            if calls >= 2:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert calls >= 2

    monkeypatch.setattr("localdrop.websocket.handlers.sweep_once", exploding_once)
    with caplog.at_level(logging.ERROR, logger="localdrop.websocket"):
        run(scenario())
    assert any("sweeper_failed" in record.getMessage() for record in caplog.records)


def test_heartbeat_interval_is_below_ttl() -> None:
    interval = heartbeat_interval(SETTINGS)
    assert interval == pytest.approx(SETTINGS.device_ttl_seconds / 3)
    assert interval < SETTINGS.device_ttl_seconds
    assert heartbeat_interval(Settings(device_ttl_seconds=0.3)) == 1.0
