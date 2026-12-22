"""Device registry and the HTTP endpoints that expose it."""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from localdrop.config import Settings
from localdrop.devices.manager import DeviceManager
from localdrop.devices.models import PUBLIC_DEVICE_FIELDS, DeviceStatus
from localdrop.errors import DeviceLimitReached, DeviceNotFound, ValidationError
from tests.conftest import (
    FakeClock,
    create_session,
    csrf_headers,
    extra_client,
    make_client,
)


def run(coro):
    return asyncio.run(coro)


def make_manager(**overrides) -> DeviceManager:
    settings = Settings(
        device_ttl_seconds=10.0,
        offline_retention_seconds=60.0,
        sweep_interval_seconds=1.0,
        log_level="WARNING",
        **overrides,
    )
    return DeviceManager(settings, clock=FakeClock())


def test_ensure_session_creates_a_device() -> None:
    manager = make_manager()
    device, created = run(manager.ensure_session(None))
    assert created is True
    assert device.status is DeviceStatus.OFFLINE
    assert device.connected_at is None
    assert device.display_name == f"Device {device.device_id[:4].upper()}"
    assert len(device.session_id) >= 40


def test_ensure_session_reuses_known_cookie() -> None:
    manager = make_manager()
    first, _ = run(manager.ensure_session(None))
    second, created = run(manager.ensure_session(first.session_id))
    assert created is False
    assert second.device_id == first.device_id


def test_ensure_session_ignores_unknown_cookie() -> None:
    manager = make_manager()
    device, created = run(manager.ensure_session("made-up-session"))
    assert created is True
    assert device.session_id != "made-up-session"


def test_every_session_gets_distinct_tokens() -> None:
    manager = make_manager()
    devices = [run(manager.ensure_session(None))[0] for _ in range(20)]
    assert len({device.session_id for device in devices}) == 20
    assert len({device.device_id for device in devices}) == 20


def test_device_limit_is_enforced() -> None:
    manager = make_manager(max_devices=2)
    run(manager.ensure_session(None))
    run(manager.ensure_session(None))
    with pytest.raises(DeviceLimitReached):
        run(manager.ensure_session(None))


def test_purged_sessions_free_capacity() -> None:
    clock = FakeClock()
    settings = Settings(
        device_ttl_seconds=5.0,
        offline_retention_seconds=10.0,
        sweep_interval_seconds=1.0,
        max_devices=1,
        log_level="WARNING",
    )
    manager = DeviceManager(settings, clock=clock)
    first, _ = run(manager.ensure_session(None))
    clock.advance(11)
    second, _ = run(manager.ensure_session(None))
    assert second.device_id != first.device_id


def test_rename_validates_and_persists() -> None:
    manager = make_manager()
    device, _ = run(manager.ensure_session(None))
    renamed = run(manager.rename(device.device_id, "  Living   Room  "))
    assert renamed.display_name == "Living Room"
    with pytest.raises(ValidationError):
        run(manager.rename(device.device_id, "   "))
    with pytest.raises(ValidationError):
        run(manager.rename(device.device_id, "x" * 100))


def test_rename_unknown_device_raises() -> None:
    manager = make_manager()
    with pytest.raises(DeviceNotFound):
        run(manager.rename("nope", "Name"))


def test_attach_detach_touch_transitions() -> None:
    manager = make_manager()
    device, _ = run(manager.ensure_session(None))

    attached = run(manager.attach(device.device_id))
    assert attached.status is DeviceStatus.ONLINE
    assert attached.connected_at is not None

    assert run(manager.touch(device.device_id)) is True
    assert run(manager.touch("missing")) is False

    detached = run(manager.detach(device.device_id))
    assert detached is not None
    assert detached.status is DeviceStatus.OFFLINE
    assert run(manager.detach("missing")) is None


def test_reconnect_keeps_original_connected_at() -> None:
    clock = FakeClock()
    manager = DeviceManager(
        Settings(device_ttl_seconds=10.0, offline_retention_seconds=60.0, log_level="WARNING"),
        clock=clock,
    )
    device, _ = run(manager.ensure_session(None))
    first = run(manager.attach(device.device_id)).connected_at
    run(manager.detach(device.device_id))
    clock.advance(5)
    assert run(manager.attach(device.device_id)).connected_at == first


def test_public_view_hides_session_id() -> None:
    manager = make_manager()
    device, _ = run(manager.ensure_session(None))
    view = device.public_view()
    assert set(view) == PUBLIC_DEVICE_FIELDS
    assert device.session_id not in str(view)
    assert "session" not in str(view).lower()


def test_snapshot_lists_online_devices_first() -> None:
    manager = make_manager()
    offline, _ = run(manager.ensure_session(None))
    online, _ = run(manager.ensure_session(None))
    run(manager.rename(offline.device_id, "Zeta"))
    run(manager.rename(online.device_id, "Alpha"))
    run(manager.attach(online.device_id))

    snapshot = run(manager.snapshot())
    assert [entry["id"] for entry in snapshot] == [online.device_id, offline.device_id]
    assert snapshot[0]["status"] == "online"
    assert snapshot[1]["status"] == "offline"


def test_counts_reports_online_and_total() -> None:
    manager = make_manager()
    a, _ = run(manager.ensure_session(None))
    run(manager.ensure_session(None))
    run(manager.attach(a.device_id))
    assert run(manager.counts()) == (1, 2)


# -- HTTP surface ---------------------------------------------------------


def test_get_devices_marks_self(client: TestClient) -> None:
    create_session(client)
    payload = client.get("/api/devices").json()
    assert len(payload["devices"]) == 1
    device = payload["devices"][0]
    assert device["is_self"] is True
    assert set(device) == PUBLIC_DEVICE_FIELDS | {"is_self"}


def test_devices_are_not_shared_between_clients(app, client: TestClient) -> None:
    create_session(client)
    other = extra_client(app)
    create_session(other)
    mine = client.get("/api/devices").json()["devices"]
    theirs = other.get("/api/devices").json()["devices"]
    assert len(mine) == 2
    assert sum(1 for device in mine if device["is_self"]) == 1
    assert [d["id"] for d in mine if d["is_self"]] != [d["id"] for d in theirs if d["is_self"]]


def test_devices_without_session_is_empty(client: TestClient) -> None:
    assert client.get("/api/devices").json() == {"devices": []}


def test_set_name_endpoint(client: TestClient) -> None:
    session = create_session(client)
    response = client.post(
        "/api/device/name", json={"name": "  Study   PC  "}, headers=csrf_headers(session)
    )
    assert response.status_code == 200
    assert response.json()["device"]["name"] == "Study PC"
    assert response.json()["device"]["is_self"] is True
    listed = client.get("/api/devices").json()["devices"]
    assert listed[0]["name"] == "Study PC"


def test_set_name_rejects_invalid_values(client: TestClient) -> None:
    session = create_session(client)
    headers = csrf_headers(session)
    blank = client.post("/api/device/name", json={"name": "   "}, headers=headers)
    assert blank.status_code == 400
    assert blank.json()["error"]["code"] == "invalid_request"
    assert blank.json()["error"]["field"] == "name"

    too_long = client.post("/api/device/name", json={"name": "x" * 33}, headers=headers)
    assert too_long.status_code == 400

    wrong_type = client.post("/api/device/name", json={"name": 7}, headers=headers)
    assert wrong_type.status_code == 422


def test_set_name_without_session_is_rejected(client: TestClient) -> None:
    response = client.post("/api/device/name", json={"name": "Ghost"})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "no_session"


def test_device_limit_returns_503() -> None:
    limited = Settings(
        host="127.0.0.1",
        mdns_enabled=False,
        log_level="WARNING",
        max_devices=2,
        sweep_interval_seconds=3600.0,
    )
    from localdrop.main import create_app

    app = create_app(limited)
    with make_client(app) as first:
        create_session(first)
        second = extra_client(app)
        create_session(second)
        third = extra_client(app)
        response = third.post("/api/session")
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "device_limit_reached"
