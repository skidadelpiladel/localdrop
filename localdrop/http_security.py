"""Centralized HTTP/WebSocket security checks.

Every HTTP request and WebSocket upgrade passes through ``SecurityMiddleware``:

1. Per-client sliding-window rate limit.
2. Trusted ``Host`` validation (DNS-rebinding defense), including the configured
   port.
3. Strict ``Origin`` validation against the request's own Host. Origin is
   optional for non-browser HTTP clients but required for WebSocket upgrades.
4. For mutating ``/api/*`` requests (except the explicit session bootstrap),
   a valid session cookie plus the per-session ``X-CSRF-Token`` header.

No CORS response headers are emitted, so cross-origin browser reads are not
permitted.
"""

from __future__ import annotations

import ipaddress
import json
import math
import time
from collections import deque
from collections.abc import Callable, Iterable
from typing import Any, Final

from starlette.datastructures import Headers
from starlette.requests import cookie_parser

from localdrop.config import Settings
from localdrop.devices.manager import DeviceManager
from localdrop.errors import WS_CLOSE_FORBIDDEN, WS_CLOSE_RATE_LIMITED
from localdrop.security import (
    CSRF_HEADER,
    SAFE_METHODS,
    SESSION_COOKIE,
    HostPort,
    TrustedHostSet,
    constant_time_equals,
    normalize_host,
    parse_host_header,
    parse_origin_header,
)

#: The only mutating API route that may run without an existing session/CSRF token.
SESSION_BOOTSTRAP_PATH: Final = "/api/session"


class SecurityPolicy:
    """Trusted Host/Origin policy derived from settings and the local interfaces."""

    def __init__(self, settings: Settings, *, local_addresses: Iterable[str] = ()) -> None:
        self.settings = settings
        hosts = {"localhost", "127.0.0.1", "::1"}

        if not _is_wildcard_bind(settings.host):
            hosts.add(normalize_host(settings.host))
        if not settings.is_loopback:
            for address in local_addresses:
                try:
                    hosts.add(normalize_host(address))
                except ValueError:
                    continue
        hosts.update(settings.trusted_hosts)
        self._trusted = TrustedHostSet(hosts)

    @property
    def trusted_hosts(self) -> frozenset[str]:
        return self._trusted.hosts

    def validate_host_header(self, raw: str | None) -> HostPort | None:
        """Return the parsed Host when it is trusted and uses the configured port."""
        hostport = parse_host_header(raw)
        if hostport is None:
            return None
        if hostport.port != self.settings.port:
            return None
        if hostport.host not in self._trusted:
            return None
        return hostport

    def validate_origin_header(self, raw: str | None, host: HostPort) -> bool:
        """Accept only an HTTP origin exactly matching the validated request Host."""
        origin = parse_origin_header(raw)
        if origin is None or origin.scheme != "http":
            return False
        return origin.host == host.host and origin.port == host.port


def _is_wildcard_bind(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_unspecified
    except ValueError:
        return False


class RateLimitDecision:
    """Outcome of one rate-limit check."""

    __slots__ = ("allowed", "retry_after")

    def __init__(self, *, allowed: bool, retry_after: float = 0.0) -> None:
        self.allowed = allowed
        self.retry_after = retry_after


class RateLimiter:
    """In-memory per-client sliding-window limiter.

    Keys are client IP addresses as seen by the ASGI server; forwarded headers
    are never trusted. State is bounded by pruning stale keys and evicting the
    least recently active key when the table is full.
    """

    _MAX_TRACKED_KEYS: Final = 4096

    def __init__(
        self,
        *,
        limit: int,
        window_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._limit = limit
        self._window = window_seconds
        self._clock = clock
        self._events: dict[str, deque[float]] = {}

    def check(self, key: str) -> RateLimitDecision:
        now = self._clock()
        cutoff = now - self._window
        events = self._events.get(key)
        if events is None:
            if len(self._events) >= self._MAX_TRACKED_KEYS:
                self._prune(cutoff)
            if len(self._events) >= self._MAX_TRACKED_KEYS:
                self._evict_least_recent()
            events = deque()
            self._events[key] = events

        while events and events[0] <= cutoff:
            events.popleft()

        if len(events) >= self._limit:
            retry_after = max(0.0, events[0] + self._window - now)
            return RateLimitDecision(allowed=False, retry_after=retry_after)

        events.append(now)
        return RateLimitDecision(allowed=True)

    def _prune(self, cutoff: float) -> None:
        for key in list(self._events):
            events = self._events[key]
            while events and events[0] <= cutoff:
                events.popleft()
            if not events:
                del self._events[key]

    def _evict_least_recent(self) -> None:
        if not self._events:
            return
        oldest_key = min(self._events, key=lambda key: self._events[key][-1])
        del self._events[oldest_key]


class SecurityMiddleware:
    """Enforce rate limits, trusted Host/Origin, and CSRF on every request."""

    def __init__(
        self,
        app: Any,
        *,
        policy: SecurityPolicy,
        manager: DeviceManager,
        limiter: RateLimiter,
    ) -> None:
        self.app = app
        self._policy = policy
        self._manager = manager
        self._limiter = limiter

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        scope_type = scope.get("type")
        if scope_type not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        decision = self._limiter.check(_client_key(scope))
        if not decision.allowed:
            if scope_type == "websocket":
                await _close_websocket(
                    send, code=WS_CLOSE_RATE_LIMITED, reason="rate limited"
                )
            else:
                retry_after = str(max(1, math.ceil(decision.retry_after)))
                await _send_json_error(
                    send,
                    status=429,
                    code="rate_limited",
                    message="too many requests; try again shortly",
                    extra_headers=[(b"retry-after", retry_after.encode("ascii"))],
                )
            return

        host_values = headers.getlist("host")
        host = (
            self._policy.validate_host_header(host_values[0])
            if len(host_values) == 1
            else None
        )
        if host is None:
            if scope_type == "websocket":
                await _close_websocket(send, code=WS_CLOSE_FORBIDDEN, reason="invalid host")
            else:
                await _send_json_error(
                    send,
                    status=403,
                    code="invalid_host",
                    message="Host header is not allowed",
                )
            return

        origin_values = headers.getlist("origin")
        origin_raw = origin_values[0] if len(origin_values) == 1 else None
        if len(origin_values) > 1:
            origin_raw = None
            origin_invalid = True
        else:
            origin_invalid = False

        if scope_type == "websocket":
            if (
                origin_invalid
                or origin_raw is None
                or not self._policy.validate_origin_header(origin_raw, host)
            ):
                await _close_websocket(
                    send, code=WS_CLOSE_FORBIDDEN, reason="invalid origin"
                )
                return
            await self.app(scope, receive, send)
            return

        if origin_invalid or (
            origin_raw is not None
            and not self._policy.validate_origin_header(origin_raw, host)
        ):
            await _send_json_error(
                send,
                status=403,
                code="invalid_origin",
                message="Origin is not allowed",
            )
            return

        method = str(scope.get("method", "GET")).upper()
        path = str(scope.get("path", ""))
        if (
            method not in SAFE_METHODS
            and path.startswith("/api/")
            and path != SESSION_BOOTSTRAP_PATH
        ):
            session_id = cookie_parser(headers.get("cookie", "")).get(SESSION_COOKIE)
            device = await self._manager.find_by_session(session_id)
            if device is None:
                await _send_json_error(
                    send,
                    status=409,
                    code="no_session",
                    message="open the dashboard to start a session",
                )
                return

            token = headers.get(CSRF_HEADER)
            if not token:
                await _send_json_error(
                    send,
                    status=403,
                    code="csrf_missing",
                    message=f"missing {CSRF_HEADER} header",
                )
                return
            if not constant_time_equals(token, device.csrf_token):
                await _send_json_error(
                    send,
                    status=403,
                    code="csrf_invalid",
                    message="invalid CSRF token",
                )
                return

        await self.app(scope, receive, send)


def _client_key(scope: Any) -> str:
    client = scope.get("client")
    if isinstance(client, (tuple, list)) and client:
        return str(client[0])
    return "unknown"


async def _close_websocket(send: Any, *, code: int, reason: str) -> None:
    await send({"type": "websocket.close", "code": code, "reason": reason})


async def _send_json_error(
    send: Any,
    *,
    status: int,
    code: str,
    message: str,
    extra_headers: list[tuple[bytes, bytes]] | None = None,
) -> None:
    body = json.dumps(
        {"error": {"code": code, "message": message}}, separators=(",", ":")
    ).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


__all__ = [
    "RateLimitDecision",
    "RateLimiter",
    "SecurityMiddleware",
    "SecurityPolicy",
]
