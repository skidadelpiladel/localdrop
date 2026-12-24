"""HTTP surface: dashboard, health, static assets and hardening headers."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from localdrop import __version__
from localdrop.security import SESSION_COOKIE
from tests.conftest import create_session, extra_client


def test_index_serves_the_dashboard_without_side_effects(client: TestClient, runtime) -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "LocalDrop" in response.text
    # The production page must not ship placeholder device data.
    assert "Sample device" not in response.text
    assert "fixture" not in response.text.lower()
    # GET / must not create a session, set a cookie, or register a device.
    assert "set-cookie" not in response.headers
    assert SESSION_COOKIE not in client.cookies
    assert client.portal is not None
    assert client.portal.call(runtime.manager.counts) == (0, 0)


def test_session_endpoint_issues_an_httponly_session_cookie(client: TestClient) -> None:
    response = client.post("/api/session")
    assert response.status_code == 200
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{SESSION_COOKIE}=")
    assert "HttpOnly" in cookie
    assert "Path=/" in cookie
    assert "SameSite=lax" in cookie
    payload = response.json()
    assert payload["created"] is True
    assert payload["device"]["is_self"] is True
    assert len(payload["csrf_token"]) >= 40
    # The raw session credential is only in the HttpOnly cookie, never in JSON.
    session_token = client.cookies[SESSION_COOKIE]
    assert session_token not in response.text
    assert payload["csrf_token"] != session_token


def test_session_cookie_and_csrf_token_are_reused(client: TestClient) -> None:
    first = client.post("/api/session")
    token = client.cookies[SESSION_COOKIE]
    csrf = first.json()["csrf_token"]
    device_id = first.json()["device"]["id"]

    second = client.post("/api/session")
    assert second.status_code == 200
    assert "set-cookie" not in second.headers
    assert client.cookies[SESSION_COOKIE] == token
    assert second.json()["created"] is False
    assert second.json()["csrf_token"] == csrf
    assert second.json()["device"]["id"] == device_id


def test_session_cookie_is_long_and_unpredictable(client: TestClient) -> None:
    first_session = create_session(client)
    first_token = client.cookies[SESSION_COOKIE]
    assert len(first_token) >= 40

    other = extra_client(client.app)
    other_session = create_session(other)
    assert other.cookies[SESSION_COOKIE] != first_token
    assert other_session["csrf_token"] != first_session["csrf_token"]


def test_unknown_session_cookie_is_replaced(client: TestClient) -> None:
    client.cookies.set(SESSION_COOKIE, "attacker-supplied-value", domain="127.0.0.1")
    response = client.post("/api/session")
    assert response.status_code == 200
    assert "set-cookie" in response.headers
    assert "attacker-supplied-value" not in response.headers["set-cookie"]
    assert response.cookies[SESSION_COOKIE] != "attacker-supplied-value"
    assert response.json()["created"] is True


def test_health_endpoint(client: TestClient) -> None:
    payload = client.get("/api/health").json()
    assert payload["status"] == "ok"
    assert payload["service"] == "LocalDrop"
    assert payload["version"] == __version__
    assert payload["uptime_seconds"] >= 0
    assert payload["devices"] == {"online": 0, "total": 0}
    assert payload["discovery"]["service_type"] == "_localdrop._tcp.local."
    assert payload["discovery"]["mdns_running"] is False


def test_health_reflects_connected_devices(client: TestClient) -> None:
    create_session(client)
    from tests.conftest import ws_connect

    with ws_connect(client):
        payload = client.get("/api/health").json()
        assert payload["devices"] == {"online": 1, "total": 1}


def test_health_does_not_leak_environment_details(client: TestClient) -> None:
    body = client.get("/api/health").text
    assert "localdrop_session" not in body
    assert "127.0.0.1" not in body
    assert "secret" not in body.lower()


def test_api_docs_are_disabled(client: TestClient) -> None:
    assert client.get("/docs").status_code == 404
    assert client.get("/redoc").status_code == 404
    assert client.get("/openapi.json").status_code == 404


def test_unknown_route_returns_404(client: TestClient) -> None:
    assert client.get("/does-not-exist").status_code == 404


@pytest.mark.parametrize("path", ["/", "/api/health", "/api/devices", "/api/lan"])
def test_hardening_headers_present(client: TestClient, path: str) -> None:
    response = client.get(path)
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cross-origin-opener-policy"] == "same-origin"
    assert response.headers["cross-origin-resource-policy"] == "same-origin"
    csp = response.headers["content-security-policy"]
    assert "default-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert "object-src 'none'" in csp


def test_api_responses_are_not_cached(client: TestClient) -> None:
    assert client.get("/api/health").headers["cache-control"] == "no-store"
    assert client.get("/api/devices").headers["cache-control"] == "no-store"


def test_static_assets_are_served(client: TestClient) -> None:
    css = client.get("/static/css/app.css")
    assert css.status_code == 200
    assert css.headers["content-type"].startswith("text/css")

    js = client.get("/static/js/app.js")
    assert js.status_code == 200
    assert "javascript" in js.headers["content-type"]

    icon = client.get("/static/favicon.svg")
    assert icon.status_code == 200
    assert icon.headers["content-type"].startswith("image/svg+xml")


def test_dashboard_ships_the_transfer_interface_contract(client: TestClient) -> None:
    html = client.get("/").text
    for identifier in (
        "send-form",
        "transfer-device",
        "transfer-file",
        "file-summary",
        "send-button",
        "transfer-list",
        "transfer-empty",
        "transfer-error",
    ):
        assert f'id="{identifier}"' in html

    script = client.get("/static/js/app.js").text
    for endpoint in ("/api/transfers", "/approve", "/reject", "/cancel", "/upload", "/download"):
        assert endpoint in script
    assert "X-CSRF-Token" in script
    # Untrusted filenames and peer names must never reach HTML sinks.
    for unsafe in (".innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert unsafe not in script


@pytest.mark.parametrize(
    "path",
    [
        "/static/../localdrop/config.py",
        "/static/%2e%2e/localdrop/config.py",
        "/static/..%2flocaldrop/config.py",
        "/static/%2e%2e%2f%2e%2e%2flocaldrop/main.py",
        "/static/....//localdrop/config.py",
    ],
)
def test_static_mount_blocks_path_traversal(client: TestClient, path: str) -> None:
    response = client.get(path)
    assert response.status_code == 404
    assert "DATABASE" not in response.text
    assert "SESSION_COOKIE" not in response.text


def test_lan_endpoint_is_empty_on_loopback(client: TestClient) -> None:
    payload = client.get("/api/lan").json()
    assert payload == {"addresses": [], "loopback_only": True}
