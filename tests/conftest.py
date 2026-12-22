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


@pytest.fixture
def settings() -> Settings:
    """Fast, quiet, loopback-only settings with the sweeper effectively paused."""
    return Settings(
        host="127.0.0.1",
        port=8000,
        mdns_enabled=False,
        log_level="WARNING",
        sweep_interval_seconds=3600.0,
    )


@pytest.fixture
def app(settings: Settings):
    return create_app(settings)


@pytest.fixture
def client(app) -> Iterator[TestClient]:
    """A client that runs the application lifespan for the whole test."""
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def runtime(app) -> AppRuntime:
    return app.state.localdrop


def extra_client(app) -> TestClient:
    """Return a second, independent browser sharing the same application state.

    It has its own cookie jar, so it receives its own session and device id.
    Lifespan is managed by the primary ``client`` fixture.
    """
    return TestClient(app)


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
