"""Shared test fixtures.

Every test builds its own application. Nothing here touches real mDNS, real
sockets or the network: the transport is Starlette's in-process ``TestClient``.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from localdrop.config import Settings
from localdrop.main import AppRuntime, create_app

#: Matches the fixture settings' loopback bind and port so Host checks pass.
BASE_URL = "http://127.0.0.1:8000"
HOST_HEADER = "127.0.0.1:8000"


@pytest.fixture
def settings(tmp_path) -> Settings:
    """Fast, quiet, loopback-only settings with the sweeper effectively paused."""
    return Settings(
        host="127.0.0.1",
        port=8000,
        mdns_enabled=False,
        log_level="WARNING",
        sweep_interval_seconds=3600.0,
        transfer_root=str(tmp_path / "transfers"),
    )


@pytest.fixture
def app(settings: Settings):
    return create_app(settings)


@pytest.fixture
def client(app) -> Iterator[TestClient]:
    """A client that runs the application lifespan for the whole test."""
    with make_client(app) as test_client:
        yield test_client


@pytest.fixture
def runtime(app) -> AppRuntime:
    return app.state.localdrop


def make_client(app: Any, **kwargs: Any) -> TestClient:
    """Build a client that targets the configured loopback Host by default."""
    kwargs.setdefault("base_url", BASE_URL)
    return TestClient(app, **kwargs)


def extra_client(app) -> TestClient:
    """Return a second, independent browser sharing the same application state.

    It has its own cookie jar, so it receives its own session and device id.
    Lifespan is managed by the primary ``client`` fixture.
    """
    return make_client(app)


def create_session(client: TestClient) -> dict[str, Any]:
    """Bootstrap an explicit session and return the JSON payload."""
    response = client.post("/api/session")
    assert response.status_code == 200, response.text
    payload: dict[str, Any] = response.json()
    return payload


def csrf_headers(session: dict[str, Any], **extra: str) -> dict[str, str]:
    """Return mutation headers carrying a session's CSRF token."""
    return {"X-CSRF-Token": session["csrf_token"], **extra}


def ws_connect(
    client: TestClient,
    url: str = "/ws",
    *,
    headers: dict[str, str] | None = None,
    host: str = HOST_HEADER,
    origin: str | None = BASE_URL,
    **kwargs: Any,
):
    """Open a WebSocket with a same-origin Host and Origin by default."""
    if not url.startswith(("ws://", "wss://")):
        base = str(client.base_url).rstrip("/")
        if base.startswith("http://"):
            base = "ws://" + base[len("http://") :]
        elif base.startswith("https://"):
            base = "wss://" + base[len("https://") :]
        url = base + url
    merged = {"Host": host}
    if origin is not None:
        merged["Origin"] = origin
    if headers:
        merged.update(headers)
    return client.websocket_connect(url, headers=merged, **kwargs)


def read_until(websocket: Any, expected_type: str, *, limit: int = 20) -> dict[str, Any]:
    """Read frames until one has ``type == expected_type``."""
    seen: list[Any] = []
    for _ in range(limit):
        message = websocket.receive_json()
        seen.append(message.get("type") if isinstance(message, dict) else message)
        if isinstance(message, dict) and message.get("type") == expected_type:
            return message
    raise AssertionError(f"never received {expected_type!r}; saw {seen}")


class FakeClock:
    """Manually advanced UTC clock."""

    def __init__(self) -> None:
        from datetime import UTC, datetime

        self.now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)

    def __call__(self):
        return self.now

    def advance(self, seconds: float) -> None:
        from datetime import timedelta

        self.now = self.now + timedelta(seconds=seconds)
