"""Network security baseline: Host/Origin, CSRF, explicit sessions, and limits."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from localdrop.config import Settings
from localdrop.errors import (
    WS_CLOSE_FORBIDDEN,
    WS_CLOSE_RATE_LIMITED,
    WS_CLOSE_UNAUTHORIZED,
)
from localdrop.http_security import RateLimiter, SecurityPolicy
from localdrop.main import create_app
from localdrop.security import (
    CSRF_HEADER,
    SESSION_COOKIE,
    TrustedHostSet,
    new_csrf_token,
    normalize_host,
    parse_host_header,
    parse_origin_header,
)
from tests.conftest import (
    create_session,
    csrf_headers,
    extra_client,
    make_client,
    read_until,
    ws_connect,
)

# -- pure parsing and policy -------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("LocalHost", "localhost"),
        ("localhost.", "localhost"),
        ("127.0.0.1", "127.0.0.1"),
        ("[::1]", "::1"),
        ("2001:DB8:0:0::1", "2001:db8::1"),
        ("My-PC.Local", "my-pc.local"),
    ],
)
def test_normalize_host_accepts_hosts_and_ips(raw: str, expected: str) -> None:
    assert normalize_host(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "*",
        "*.local",
        "http://host",
        "host/path",
        "user@host",
        "two hosts",
        "a:b",
        "[::1",
        "::1]",
        "[127.0.0.1]",
        "[not-ipv6]",
    ],
)
def test_normalize_host_rejects_malformed_or_wildcard_values(raw: str) -> None:
    with pytest.raises(ValueError):
        normalize_host(raw)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("127.0.0.1:8000", ("127.0.0.1", 8000)),
        ("localhost", ("localhost", 80)),
        ("localhost:443", ("localhost", 443)),
        ("[::1]:8000", ("::1", 8000)),
        ("[::1]", ("::1", 80)),
        ("DROP.LOCAL:9000", ("drop.local", 9000)),
    ],
)
def test_parse_host_header_accepts_valid_values(raw: str, expected: tuple[str, int]) -> None:
    parsed = parse_host_header(raw)
    assert parsed is not None
    assert (parsed.host, parsed.port) == expected


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "host:",
        "host:0",
        "host:65536",
        "host:notaport",
        "host:+80",
        "::1",
        "[::1",
        "[not-ipv6]:8000",
        "user@host:8000",
        "host/path",
        "host name",
        "host,evil",
    ],
)
def test_parse_host_header_rejects_malformed_values(raw: str | None) -> None:
    assert parse_host_header(raw) is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("http://127.0.0.1:8000", ("http", "127.0.0.1", 8000)),
        ("https://localhost", ("https", "localhost", 443)),
        ("http://[::1]:8000", ("http", "::1", 8000)),
        ("HTTP://LOCALHOST:8000", ("http", "localhost", 8000)),
    ],
)
def test_parse_origin_header_accepts_valid_origins(
    raw: str, expected: tuple[str, str, int]
) -> None:
    parsed = parse_origin_header(raw)
    assert parsed is not None
    assert (parsed.scheme, parsed.host, parsed.port) == expected


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "null",
        "file://",
        "ftp://localhost",
        "http://localhost/",
        "http://localhost/path",
        "http://localhost?query",
        "http://localhost#frag",
        "http://user@localhost:8000",
        "http://localhost:bad",
        "http://",
        " http://localhost:8000",
        "http://localhost:8000 ",
        "javascript:alert(1)",
    ],
)
def test_parse_origin_header_rejects_malformed_values(raw: str | None) -> None:
    assert parse_origin_header(raw) is None


def test_trusted_host_set_normalizes_entries() -> None:
    hosts = TrustedHostSet(["Drop.Local", "[::1]", "192.168.1.5"])
    assert hosts.hosts == frozenset({"drop.local", "::1", "192.168.1.5"})
    assert "DROP.LOCAL" in hosts
    assert "2001:db8::1" not in hosts
    with pytest.raises(ValueError):
        TrustedHostSet(["*.local"])


def test_policy_allows_loopback_bind_and_configured_hosts() -> None:
    settings = Settings(
        host="127.0.0.1",
        port=8000,
        trusted_hosts=("drop.local", "2001:db8::10"),
    )
    policy = SecurityPolicy(settings)

    for raw in (
        "localhost:8000",
        "127.0.0.1:8000",
        "[::1]:8000",
        "drop.local:8000",
        "[2001:db8::10]:8000",
    ):
        parsed = policy.validate_host_header(raw)
        assert parsed is not None, raw
        assert policy.validate_origin_header(f"http://{raw}", parsed)

    for raw in (
        None,
        "evil.example:8000",
        "127.0.0.1.evil.example:8000",
        "127.0.0.1:8001",
        "localhost",
        "0.0.0.0:8000",
        "testserver",
    ):
        assert policy.validate_host_header(raw) is None, raw


def test_policy_allows_lan_bind_host_and_interface_addresses() -> None:
    lan_settings = Settings(
        host="192.168.1.20",
        port=8000,
        trusted_hosts=("drop.local",),
    )
    policy = SecurityPolicy(lan_settings, local_addresses=["192.168.1.20", "10.0.0.5"])
    assert policy.validate_host_header("192.168.1.20:8000") is not None
    assert policy.validate_host_header("10.0.0.5:8000") is not None
    assert policy.validate_host_header("drop.local:8000") is not None
    assert policy.validate_host_header("192.168.1.99:8000") is None

    wildcard = Settings(host="0.0.0.0", port=8000)
    wildcard_policy = SecurityPolicy(wildcard, local_addresses=["192.168.1.50"])
    assert wildcard_policy.validate_host_header("192.168.1.50:8000") is not None
    assert wildcard_policy.validate_host_header("0.0.0.0:8000") is None
    assert wildcard_policy.validate_host_header("192.168.1.51:8000") is None


def test_origin_must_match_request_host_exactly() -> None:
    settings = Settings(host="127.0.0.1", port=8000)
    policy = SecurityPolicy(settings)
    host = policy.validate_host_header("127.0.0.1:8000")
    assert host is not None

    assert policy.validate_origin_header("http://127.0.0.1:8000", host)
    for origin in (
        None,
        "null",
        "https://127.0.0.1:8000",
        "http://127.0.0.1:8001",
        "http://localhost:8000",
        "http://evil.example:8000",
        "http://127.0.0.1:8000/",
    ):
        assert not policy.validate_origin_header(origin, host), origin


def test_rate_limiter_sliding_window_with_manual_clock() -> None:
    now = [100.0]
    limiter = RateLimiter(limit=2, window_seconds=10.0, clock=lambda: now[0])

    assert limiter.check("a").allowed
    now[0] = 101.0
    assert limiter.check("a").allowed
    denied = limiter.check("a")
    assert denied.allowed is False
    assert denied.retry_after == pytest.approx(9.0)

    now[0] = 105.0
    denied = limiter.check("a")
    assert denied.allowed is False
    assert denied.retry_after == pytest.approx(5.0)

    assert limiter.check("b").allowed
    now[0] = 111.0
    assert limiter.check("a").allowed
    assert limiter.check("a").allowed
    assert not limiter.check("a").allowed


# -- Host / Origin enforcement over HTTP ------------------------------------


@pytest.mark.parametrize(
    ("headers", "expected_status", "expected_code"),
    [
        ({"Host": "evil.example:8000"}, 403, "invalid_host"),
        ({"Host": "127.0.0.1.evil.example:8000"}, 403, "invalid_host"),
        ({"Host": "127.0.0.1:9999"}, 403, "invalid_host"),
        ({"Host": "0.0.0.0:8000"}, 403, "invalid_host"),
        ({"Host": "localhost:8000"}, 200, None),
        ({"Host": "127.0.0.1:8000"}, 200, None),
        ({"Host": "[::1]:8000"}, 200, None),
    ],
)
def test_host_allow_deny_matrix(
    client: TestClient,
    headers: dict[str, str],
    expected_status: int,
    expected_code: str | None,
) -> None:
    response = client.get("/api/health", headers=headers)
    assert response.status_code == expected_status
    if expected_code is not None:
        assert response.json()["error"]["code"] == expected_code
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"


def test_dns_rebinding_host_is_rejected_without_creating_a_session(
    client: TestClient, runtime
) -> None:
    response = client.post("/api/session", headers={"Host": "rebind.evil.example:8000"})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "invalid_host"
    assert "set-cookie" not in response.headers
    assert client.portal is not None
    assert client.portal.call(runtime.manager.counts) == (0, 0)


@pytest.mark.parametrize(
    ("host", "origin", "expected_status", "expected_code"),
    [
        ("127.0.0.1:8000", "http://127.0.0.1:8000", 200, None),
        ("localhost:8000", "http://localhost:8000", 200, None),
        ("[::1]:8000", "http://[::1]:8000", 200, None),
        ("127.0.0.1:8000", None, 200, None),
        ("127.0.0.1:8000", "http://evil.example", 403, "invalid_origin"),
        ("127.0.0.1:8000", "http://localhost:8000", 403, "invalid_origin"),
        ("localhost:8000", "http://127.0.0.1:8000", 403, "invalid_origin"),
        ("127.0.0.1:8000", "https://127.0.0.1:8000", 403, "invalid_origin"),
        ("127.0.0.1:8000", "http://127.0.0.1:9999", 403, "invalid_origin"),
        ("127.0.0.1:8000", "null", 403, "invalid_origin"),
        ("127.0.0.1:8000", "http://127.0.0.1:8000/", 403, "invalid_origin"),
    ],
)
def test_http_origin_allow_deny_matrix(
    client: TestClient,
    host: str,
    origin: str | None,
    expected_status: int,
    expected_code: str | None,
) -> None:
    headers = {"Host": host}
    if origin is not None:
        headers["Origin"] = origin
    response = client.post("/api/session", headers=headers)
    assert response.status_code == expected_status
    if expected_code is not None:
        assert response.json()["error"]["code"] == expected_code
    assert "access-control-allow-origin" not in response.headers


def test_cross_origin_get_is_rejected_and_never_gets_cors_headers(client: TestClient) -> None:
    response = client.get(
        "/api/devices",
        headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "GET"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "invalid_origin"
    assert "access-control-allow-origin" not in response.headers

    preflight = client.options(
        "/api/device/name",
        headers={
            "Origin": "http://evil.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": CSRF_HEADER,
        },
    )
    assert preflight.status_code == 403
    assert "access-control-allow-origin" not in preflight.headers


def test_configured_lan_hostname_and_origin_work(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("localdrop.main.local_ipv4_addresses", lambda: ["192.168.1.50"])
    settings = Settings(
        host="0.0.0.0",
        port=8000,
        trusted_hosts=("drop.local",),
        mdns_enabled=False,
        log_level="WARNING",
        sweep_interval_seconds=3600.0,
    )
    app = create_app(settings)

    with make_client(app, base_url="http://192.168.1.50:8000") as lan_client:
        assert lan_client.get("/api/health").status_code == 200
        response = lan_client.post("/api/session", headers={"Origin": "http://192.168.1.50:8000"})
        assert response.status_code == 200

    with make_client(app, base_url="http://drop.local:8000") as named_client:
        assert named_client.get("/api/health").status_code == 200
        assert (
            named_client.post(
                "/api/session", headers={"Origin": "http://drop.local:8000"}
            ).status_code
            == 200
        )

    with make_client(app, base_url="http://192.168.1.99:8000") as other_client:
        response = other_client.get("/api/health")
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "invalid_host"


def test_lan_bind_host_itself_is_trusted() -> None:
    settings = Settings(
        host="192.168.1.20",
        port=8000,
        mdns_enabled=False,
        log_level="WARNING",
        sweep_interval_seconds=3600.0,
    )
    app = create_app(settings)
    with make_client(app, base_url="http://192.168.1.20:8000") as lan_client:
        assert lan_client.get("/api/health").status_code == 200
        assert (
            lan_client.post(
                "/api/session", headers={"Origin": "http://192.168.1.20:8000"}
            ).status_code
            == 200
        )


# -- CSRF and session requirements ------------------------------------------


def test_mutation_requires_session_plus_csrf_header(client: TestClient) -> None:
    session = create_session(client)
    url = "/api/device/name"
    body = {"name": "Secure Desk"}

    missing = client.post(url, json=body)
    assert missing.status_code == 403
    assert missing.json()["error"]["code"] == "csrf_missing"

    empty = client.post(url, json=body, headers={CSRF_HEADER: ""})
    assert empty.status_code == 403
    assert empty.json()["error"]["code"] == "csrf_missing"

    wrong = client.post(url, json=body, headers={CSRF_HEADER: "not-the-token"})
    assert wrong.status_code == 403
    assert wrong.json()["error"]["code"] == "csrf_invalid"

    query_only = client.post(f"{url}?csrf_token={session['csrf_token']}", json=body)
    assert query_only.status_code == 403
    assert query_only.json()["error"]["code"] == "csrf_missing"

    ok = client.post(url, json=body, headers=csrf_headers(session))
    assert ok.status_code == 200
    assert ok.json()["device"]["name"] == "Secure Desk"


def test_csrf_token_from_another_session_is_rejected(app, client: TestClient) -> None:
    mine = create_session(client)
    other = extra_client(app)
    theirs = create_session(other)

    response = client.post(
        "/api/device/name",
        json={"name": "Hijack"},
        headers=csrf_headers(theirs),
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "csrf_invalid"
    assert mine["csrf_token"] != theirs["csrf_token"]


def test_cross_origin_mutation_is_rejected_even_with_valid_csrf(
    client: TestClient,
) -> None:
    session = create_session(client)
    response = client.post(
        "/api/device/name",
        json={"name": "Cross Origin"},
        headers=csrf_headers(session, Origin="http://evil.example"),
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "invalid_origin"


def test_cli_style_mutation_without_origin_works(client: TestClient) -> None:
    session = create_session(client)
    response = client.post(
        "/api/device/name",
        json={"name": "Command Line"},
        headers=csrf_headers(session),
    )
    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers


def test_session_bootstrap_response_does_not_leak_session_id(client: TestClient) -> None:
    response = client.post("/api/session")
    payload = response.json()
    session_id = client.cookies[SESSION_COOKIE]
    assert session_id not in response.text
    assert "session" not in payload["device"]
    assert set(payload["device"]) == {
        "id",
        "name",
        "status",
        "connected_at",
        "last_seen",
        "is_self",
    }
    assert payload["csrf_token"] == response.json()["csrf_token"]
    assert len(payload["csrf_token"]) >= 40


def test_multiple_tabs_reuse_one_session_and_token(client: TestClient) -> None:
    first = create_session(client)
    token = client.cookies[SESSION_COOKIE]
    second = create_session(client)
    assert second["created"] is False
    assert second["device"]["id"] == first["device"]["id"]
    assert second["csrf_token"] == first["csrf_token"]
    assert client.cookies[SESSION_COOKIE] == token


def test_expired_session_requires_explicit_rebootstrap(client: TestClient, runtime) -> None:
    first = create_session(client)
    old_token = client.cookies[SESSION_COOKIE]
    assert client.portal is not None
    client.portal.call(runtime.manager.clear)

    with pytest.raises(WebSocketDisconnect) as info, ws_connect(client):
        pass
    assert info.value.code == WS_CLOSE_UNAUTHORIZED

    fresh = create_session(client)
    assert fresh["created"] is True
    assert fresh["device"]["id"] != first["device"]["id"]
    assert client.cookies[SESSION_COOKIE] != old_token
    assert fresh["csrf_token"] != first["csrf_token"]

    with ws_connect(client) as ws:
        welcome = read_until(ws, "welcome")
        assert welcome["device"]["id"] == fresh["device"]["id"]


# -- WebSocket Origin enforcement -------------------------------------------


def test_ws_requires_matching_host_and_origin(client: TestClient) -> None:
    create_session(client)

    with pytest.raises(WebSocketDisconnect) as info, ws_connect(client, origin=None):
        pass
    assert info.value.code == WS_CLOSE_FORBIDDEN

    with (
        pytest.raises(WebSocketDisconnect) as info,
        ws_connect(client, origin="http://evil.example"),
    ):
        pass
    assert info.value.code == WS_CLOSE_FORBIDDEN

    with (
        pytest.raises(WebSocketDisconnect) as info,
        ws_connect(client, origin="http://localhost:8000"),
    ):
        pass
    assert info.value.code == WS_CLOSE_FORBIDDEN

    with (
        pytest.raises(WebSocketDisconnect) as info,
        ws_connect(
            client,
            host="evil.example:8000",
            origin="http://evil.example:8000",
        ),
    ):
        pass
    assert info.value.code == WS_CLOSE_FORBIDDEN

    with (
        pytest.raises(WebSocketDisconnect) as info,
        ws_connect(client, host="127.0.0.1:9999", origin="http://127.0.0.1:9999"),
    ):
        pass
    assert info.value.code == WS_CLOSE_FORBIDDEN


def test_rejected_ws_upgrade_does_not_attach_the_device(client: TestClient) -> None:
    create_session(client)
    with pytest.raises(WebSocketDisconnect), ws_connect(client, origin="http://evil.example"):
        pass
    assert client.get("/api/health").json()["devices"] == {"online": 0, "total": 1}


def test_ws_same_origin_lan_and_hostname_work(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("localdrop.main.local_ipv4_addresses", lambda: ["192.168.1.50"])
    settings = Settings(
        host="0.0.0.0",
        port=8000,
        trusted_hosts=("drop.local",),
        mdns_enabled=False,
        log_level="WARNING",
        sweep_interval_seconds=3600.0,
    )
    app = create_app(settings)

    with make_client(app, base_url="http://192.168.1.50:8000") as lan_client:
        create_session(lan_client)
        with ws_connect(
            lan_client,
            host="192.168.1.50:8000",
            origin="http://192.168.1.50:8000",
        ):
            pass

    with make_client(app, base_url="http://drop.local:8000") as named_client:
        create_session(named_client)
        with ws_connect(
            named_client,
            host="drop.local:8000",
            origin="http://drop.local:8000",
        ):
            pass


# -- rate limits and headers -------------------------------------------------


def test_rate_limit_returns_429_and_security_headers() -> None:
    settings = Settings(
        host="127.0.0.1",
        port=8000,
        mdns_enabled=False,
        log_level="WARNING",
        sweep_interval_seconds=3600.0,
        rate_limit_requests=3,
        rate_limit_window_seconds=60.0,
    )
    app = create_app(settings)
    with make_client(app) as client:
        for _ in range(3):
            assert client.get("/api/health").status_code == 200

        limited = client.get("/api/health")
        assert limited.status_code == 429
        assert limited.json()["error"]["code"] == "rate_limited"
        assert limited.headers["retry-after"].isdigit()
        assert limited.headers["x-content-type-options"] == "nosniff"
        assert "default-src 'self'" in limited.headers["content-security-policy"]
        assert "access-control-allow-origin" not in limited.headers

        other_ip = make_client(app, client=("192.168.1.99", 50000))
        assert other_ip.get("/api/health").status_code == 200


def test_rate_limit_applies_to_session_bootstrap() -> None:
    settings = Settings(
        host="127.0.0.1",
        port=8000,
        mdns_enabled=False,
        log_level="WARNING",
        sweep_interval_seconds=3600.0,
        rate_limit_requests=2,
        rate_limit_window_seconds=60.0,
    )
    app = create_app(settings)
    with make_client(app) as client:
        assert client.post("/api/session").status_code == 200
        assert client.post("/api/session").status_code == 200
        limited = client.post("/api/session")
        assert limited.status_code == 429
        assert limited.json()["error"]["code"] == "rate_limited"


def test_ws_upgrade_counts_toward_rate_limit() -> None:
    settings = Settings(
        host="127.0.0.1",
        port=8000,
        mdns_enabled=False,
        log_level="WARNING",
        sweep_interval_seconds=3600.0,
        rate_limit_requests=2,
        rate_limit_window_seconds=60.0,
    )
    app = create_app(settings)
    with make_client(app) as client:
        assert client.post("/api/session").status_code == 200
        with ws_connect(client):
            pass
        with pytest.raises(WebSocketDisconnect) as info, ws_connect(client):
            pass
        assert info.value.code == WS_CLOSE_RATE_LIMITED


def test_session_bootstrap_does_not_require_prior_session_for_cli(client: TestClient) -> None:
    response = client.post("/api/session")
    assert response.status_code == 200
    assert response.json()["created"] is True
    assert response.json()["csrf_token"] == create_session(client)["csrf_token"]


def test_helpers_are_opaque_and_not_reused() -> None:
    tokens = {new_csrf_token() for _ in range(20)}
    assert len(tokens) == 20
    assert all(len(token) >= 40 for token in tokens)


def test_rate_limiter_tracks_bounded_keys_and_evicts_least_recent() -> None:
    now = [100.0]
    limiter = RateLimiter(limit=5, window_seconds=60.0, clock=lambda: now[0])
    for index in range(RateLimiter._MAX_TRACKED_KEYS + 50):
        assert limiter.check(f"ip-{index}").allowed
    assert len(limiter._events) == RateLimiter._MAX_TRACKED_KEYS
    # The oldest keys were evicted, while the freshest key still has a bucket.
    assert "ip-0" not in limiter._events
    assert f"ip-{RateLimiter._MAX_TRACKED_KEYS + 49}" in limiter._events


def test_browser_flow_multiple_tabs_and_reconnect_share_session() -> None:
    settings = Settings(
        host="127.0.0.1",
        port=8000,
        mdns_enabled=False,
        log_level="WARNING",
        sweep_interval_seconds=3600.0,
    )
    app = create_app(settings)
    with make_client(app) as client:
        first = create_session(client)
        second = create_session(client)
        assert second["created"] is False
        assert second["csrf_token"] == first["csrf_token"]

        with ws_connect(client) as first_tab:
            welcome = read_until(first_tab, "welcome")
            assert welcome["device"]["id"] == first["device"]["id"]
            read_until(first_tab, "devices")
            with ws_connect(client) as second_tab:
                read_until(second_tab, "welcome")
                read_until(second_tab, "devices")
                with pytest.raises(WebSocketDisconnect):
                    first_tab.receive_json()

                rename = client.post(
                    "/api/device/name",
                    json={"name": "Two Tabs"},
                    headers=csrf_headers(second),
                )
                assert rename.status_code == 200
                update = read_until(second_tab, "devices")
                assert update["devices"][0]["name"] == "Two Tabs"

        # Reconnecting after the tab closed reuses the same session/device.
        with ws_connect(client) as reconnected:
            welcome = read_until(reconnected, "welcome")
            assert welcome["device"]["id"] == first["device"]["id"]
            assert welcome["device"]["status"] == "online"


def test_csrf_token_is_never_broadcast_or_returned_by_other_endpoints(
    client: TestClient,
) -> None:
    session = create_session(client)
    csrf = session["csrf_token"]
    for path in ("/api/health", "/api/devices", "/api/lan"):
        response = client.get(path)
        assert response.status_code == 200
        assert csrf not in response.text

    with ws_connect(client) as ws:
        welcome = read_until(ws, "welcome")
        devices = read_until(ws, "devices")
        assert csrf not in str(welcome)
        assert csrf not in str(devices)
        for device in welcome["devices"]:
            assert "csrf" not in device
            assert "session" not in device
