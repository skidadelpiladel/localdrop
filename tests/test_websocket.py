"""WebSocket presence protocol end to end."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from localdrop.devices.models import PUBLIC_DEVICE_FIELDS
from localdrop.errors import (
    WS_CLOSE_MESSAGE_TOO_BIG,
    WS_CLOSE_POLICY_VIOLATION,
)
from localdrop.security import SESSION_COOKIE
from tests.conftest import extra_client, read_until

ALLOWED_DEVICE_KEYS = PUBLIC_DEVICE_FIELDS | {"is_self"}


def test_connection_without_session_is_rejected(client: TestClient) -> None:
    with pytest.raises(WebSocketDisconnect), client.websocket_connect("/ws"):
        pass


def test_forged_session_cookie_is_rejected(client: TestClient) -> None:
    client.cookies.set("localdrop_session", "not-a-real-session")
    with pytest.raises(WebSocketDisconnect), client.websocket_connect("/ws"):
        pass


def test_welcome_frame_contains_server_and_self(client: TestClient) -> None:
    client.get("/")
    with client.websocket_connect("/ws") as ws:
        welcome = read_until(ws, "welcome")

    assert welcome["server"]["name"] == "LocalDrop"
    assert welcome["server"]["version"] == "0.1.0"
    assert welcome["server"]["heartbeat_interval_seconds"] > 0
    assert welcome["device"]["is_self"] is True
    assert welcome["device"]["status"] == "online"
    assert set(welcome["device"]) == ALLOWED_DEVICE_KEYS
    assert len(welcome["devices"]) == 1
    assert welcome["devices"][0]["id"] == welcome["device"]["id"]


def test_device_list_updates_on_connect_and_disconnect(app, client: TestClient) -> None:
    client.get("/")
    other = extra_client(app)
    other.get("/")

    with client.websocket_connect("/ws") as ws:
        read_until(ws, "welcome")
        read_until(ws, "devices")

        with other.websocket_connect("/ws") as other_ws:
            welcome = read_until(other_ws, "welcome")
            assert len(welcome["devices"]) == 2

            update = read_until(ws, "devices")
            by_id = {device["id"]: device for device in update["devices"]}
            assert len(by_id) == 2
            other_id = welcome["device"]["id"]
            assert by_id[other_id]["status"] == "online"
            assert by_id[other_id]["is_self"] is False

        after = read_until(ws, "devices")
        by_id = {device["id"]: device for device in after["devices"]}
        assert by_id[welcome["device"]["id"]]["status"] == "offline"


def test_rename_over_websocket_notifies_everyone(app, client: TestClient) -> None:
    client.get("/")
    other = extra_client(app)
    other.get("/")

    with client.websocket_connect("/ws") as ws:
        read_until(ws, "welcome")
        with other.websocket_connect("/ws") as other_ws:
            read_until(other_ws, "welcome")
            read_until(ws, "devices")
            read_until(other_ws, "devices")

            ws.send_json({"type": "rename", "name": "  Front   Desk "})
            renamed = read_until(ws, "renamed")
            assert renamed["device"]["name"] == "Front Desk"
            assert renamed["device"]["is_self"] is True

            update = read_until(other_ws, "devices")
            names = {device["id"]: device["name"] for device in update["devices"]}
            assert "Front Desk" in names.values()


def test_invalid_rename_reports_error_and_keeps_connection(client: TestClient) -> None:
    client.get("/")
    with client.websocket_connect("/ws") as ws:
        read_until(ws, "welcome")
        ws.send_json({"type": "rename", "name": "   "})
        error = read_until(ws, "error")
        assert error["code"] == "invalid_name"

        # Still usable afterwards.
        ws.send_json({"type": "ping"})
        assert read_until(ws, "pong")["type"] == "pong"


def test_ping_gets_pong(client: TestClient) -> None:
    client.get("/")
    with client.websocket_connect("/ws") as ws:
        read_until(ws, "welcome")
        ws.send_json({"type": "ping"})
        pong = read_until(ws, "pong")
        assert "server_time" in pong


def test_server_initiated_ping_is_sent(client: TestClient, runtime) -> None:
    client.get("/")
    with client.websocket_connect("/ws") as ws:
        read_until(ws, "welcome")
        # No ping has been sent yet, so interval 0 makes one due immediately.
        # Driving the hub through the test portal keeps this deterministic.
        assert client.portal is not None
        client.portal.call(runtime.hub.send_pings, 0.0)
        assert read_until(ws, "ping")["type"] == "ping"


def test_pong_updates_presence_without_reply(client: TestClient) -> None:
    client.get("/")
    with client.websocket_connect("/ws") as ws:
        read_until(ws, "welcome")
        ws.send_json({"type": "pong"})
        ws.send_json({"type": "ping"})
        # Only the explicit ping produces a frame; the pong is silent.
        assert read_until(ws, "pong")["type"] == "pong"


def test_invalid_json_closes_connection(client: TestClient) -> None:
    client.get("/")
    with client.websocket_connect("/ws") as ws:
        read_until(ws, "welcome")
        ws.send_text("not json at all")
        error = read_until(ws, "error")
        assert error["code"] == "invalid_json"
        with pytest.raises(WebSocketDisconnect) as info:
            ws.receive_json()
        assert info.value.code == WS_CLOSE_POLICY_VIOLATION


def test_unknown_message_type_closes_connection(client: TestClient) -> None:
    client.get("/")
    with client.websocket_connect("/ws") as ws:
        read_until(ws, "welcome")
        ws.send_json({"type": "delete_everything"})
        assert read_until(ws, "error")["code"] == "unknown_type"
        with pytest.raises(WebSocketDisconnect) as info:
            ws.receive_json()
        assert info.value.code == WS_CLOSE_POLICY_VIOLATION


def test_oversized_message_closes_connection(client: TestClient) -> None:
    client.get("/")
    with client.websocket_connect("/ws") as ws:
        read_until(ws, "welcome")
        ws.send_json({"type": "rename", "name": "x" * 20_000})
        assert read_until(ws, "error")["code"] == "message_too_large"
        with pytest.raises(WebSocketDisconnect) as info:
            ws.receive_json()
        assert info.value.code == WS_CLOSE_MESSAGE_TOO_BIG


def test_binary_frame_is_refused(client: TestClient) -> None:
    client.get("/")
    with client.websocket_connect("/ws") as ws:
        read_until(ws, "welcome")
        ws.send_bytes(b"\x00\x01\x02")
        assert read_until(ws, "error")["code"] == "unsupported_frame"
        with pytest.raises(WebSocketDisconnect) as info:
            ws.receive_json()
        assert info.value.code == 1003


def test_broadcast_never_includes_credentials(client: TestClient) -> None:
    client.get("/")
    session_token = client.cookies[SESSION_COOKIE]
    with client.websocket_connect("/ws") as ws:
        welcome = read_until(ws, "welcome")
        update = read_until(ws, "devices")

        for frame in (welcome, update):
            raw = str(frame)
            assert "session" not in raw.lower()
            assert session_token not in raw
            for device in frame["devices"]:
                assert set(device) == ALLOWED_DEVICE_KEYS


def test_http_rename_broadcasts_to_websocket(client: TestClient) -> None:
    client.get("/")
    with client.websocket_connect("/ws") as ws:
        read_until(ws, "welcome")
        read_until(ws, "devices")
        response = client.post("/api/device/name", json={"name": "Via HTTP"})
        assert response.status_code == 200
        update = read_until(ws, "devices")
        assert update["devices"][0]["name"] == "Via HTTP"


def test_second_tab_replaces_first_without_going_offline(client: TestClient) -> None:
    client.get("/")
    with client.websocket_connect("/ws") as first:
        read_until(first, "welcome")
        read_until(first, "devices")

        with client.websocket_connect("/ws") as second:
            read_until(second, "welcome")
            with pytest.raises(WebSocketDisconnect) as info:
                first.receive_json()
            assert info.value.code == WS_CLOSE_POLICY_VIOLATION

            # The replaced tab must not have marked the device offline.
            payload = client.get("/api/health").json()
            assert payload["devices"] == {"online": 1, "total": 1}

        # The live tab closing does mark it offline.
        payload = client.get("/api/health").json()
        assert payload["devices"] == {"online": 0, "total": 1}


def test_reconnecting_after_close_marks_online_again(client: TestClient) -> None:
    client.get("/")
    with client.websocket_connect("/ws"):
        pass
    # First connection closed; a new one must flip the same device back online.
    with client.websocket_connect("/ws") as ws:
        welcome = read_until(ws, "welcome")
        assert welcome["device"]["status"] == "online"
        assert len(welcome["devices"]) == 1
        assert welcome["devices"][0]["status"] == "online"
