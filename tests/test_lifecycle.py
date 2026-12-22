"""Startup, shutdown and mDNS wiring through the real application lifespan."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from localdrop.config import Settings
from localdrop.discovery.mdns import MdnsAdvertiser
from localdrop.errors import DiscoveryError
from localdrop.main import create_app
from tests.conftest import extra_client


def quiet_settings(**overrides: object) -> Settings:
    base = {
        "host": "127.0.0.1",
        "mdns_enabled": False,
        "log_level": "WARNING",
        "sweep_interval_seconds": 3600.0,
    }
    return Settings(**{**base, **overrides})


def test_startup_starts_the_sweeper_and_shutdown_stops_it() -> None:
    app = create_app(quiet_settings())
    with TestClient(app) as client:
        runtime = app.state.localdrop
        assert runtime.sweeper is not None
        assert not runtime.sweeper.done()
        assert client.get("/api/health").json()["status"] == "ok"

    assert runtime.sweeper is None
    assert runtime.mdns.is_running is False


def test_shutdown_closes_sockets_and_clears_devices() -> None:
    app = create_app(quiet_settings())
    runtime = app.state.localdrop

    with TestClient(app) as client:
        client.get("/")
        with client.websocket_connect("/ws"):
            assert runtime.hub.connection_count == 1
            assert client.get("/api/health").json()["devices"] == {"online": 1, "total": 1}
        assert client.portal is not None
        online, total = client.portal.call(runtime.manager.counts)
        assert (online, total) == (0, 1)

    assert runtime.hub.connection_count == 0
    import asyncio

    assert asyncio.run(runtime.manager.counts()) == (0, 0)


def test_shutdown_is_idempotent() -> None:
    from localdrop.main import _shutdown

    app = create_app(quiet_settings())
    with TestClient(app):
        pass
    # A second shutdown must not raise (reload, signal races).
    import asyncio

    asyncio.run(_shutdown(app.state.localdrop))
    asyncio.run(_shutdown(app.state.localdrop))


def test_mdns_is_advertised_on_a_lan_bind(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    monkeypatch.setattr(MdnsAdvertiser, "start", lambda self: events.append("start"))
    monkeypatch.setattr(MdnsAdvertiser, "stop", lambda self: events.append("stop"))

    app = create_app(quiet_settings(host="192.168.1.10", mdns_enabled=True))
    with TestClient(app):
        assert events == ["start"]

    assert events == ["start", "stop"]


def test_mdns_is_skipped_on_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    monkeypatch.setattr(MdnsAdvertiser, "start", lambda self: events.append("start"))

    app = create_app(quiet_settings(host="127.0.0.1", mdns_enabled=True))
    with TestClient(app):
        pass

    assert events == []


def test_mdns_is_skipped_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    monkeypatch.setattr(MdnsAdvertiser, "start", lambda self: events.append("start"))

    app = create_app(quiet_settings(host="192.168.1.10", mdns_enabled=False))
    with TestClient(app):
        pass

    assert events == []


def test_mdns_failure_degrades_instead_of_crashing(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_start(self: MdnsAdvertiser) -> None:
        raise DiscoveryError("multicast blocked")

    monkeypatch.setattr(MdnsAdvertiser, "start", broken_start)

    app = create_app(quiet_settings(host="192.168.1.10", mdns_enabled=True))
    with TestClient(app) as client:
        payload = client.get("/api/health").json()
        assert payload["status"] == "ok"
        assert payload["discovery"]["mdns_enabled"] is True
        assert payload["discovery"]["mdns_running"] is False


def test_health_reports_online_devices_after_shutdown_of_one_client() -> None:
    app = create_app(quiet_settings())
    with TestClient(app) as client:
        client.get("/")
        other = extra_client(app)
        other.get("/")
        with client.websocket_connect("/ws"):
            with other.websocket_connect("/ws"):
                assert client.get("/api/health").json()["devices"] == {"online": 2, "total": 2}
            assert client.get("/api/health").json()["devices"] == {"online": 1, "total": 2}
