"""Security primitives shared by configuration and HTTP/WebSocket handling.

Session identifiers and CSRF tokens are generated server-side and never accepted
from clients. Host and Origin parsing is deliberately strict and lives here so
the same rules drive trusted-host configuration and request validation.
"""

from __future__ import annotations

import ipaddress
import re
import secrets
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlsplit

#: Cookie that carries the session identifier. HttpOnly, so page scripts cannot read it.
SESSION_COOKIE: Final = "localdrop_session"
#: Header that carries the per-session CSRF token on mutating HTTP requests.
CSRF_HEADER: Final = "X-CSRF-Token"
#: Bytes of entropy behind a session identifier.
SESSION_ID_BYTES: Final = 32
#: Bytes of entropy behind a per-session CSRF token.
CSRF_TOKEN_BYTES: Final = 32
#: Bytes behind a public device identifier (shared with other clients).
DEVICE_ID_BYTES: Final = 6
#: Methods that must not change server state and therefore need no CSRF token.
SAFE_METHODS: Final = frozenset({"GET", "HEAD", "OPTIONS"})

_HOST_LABEL = re.compile(r"^[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?$")


@dataclass(frozen=True, slots=True)
class HostPort:
    """A canonical hostname/IP and TCP port parsed from a Host header."""

    host: str
    port: int


@dataclass(frozen=True, slots=True)
class Origin:
    """A canonical origin parsed from an Origin header."""

    scheme: str
    host: str
    port: int


def new_session_id() -> str:
    """Return a URL-safe, 256-bit session identifier."""
    return secrets.token_urlsafe(SESSION_ID_BYTES)


def new_csrf_token() -> str:
    """Return a URL-safe, 256-bit per-session CSRF token."""
    return secrets.token_urlsafe(CSRF_TOKEN_BYTES)


def new_device_id() -> str:
    """Return a short public identifier that is safe to broadcast."""
    return secrets.token_hex(DEVICE_ID_BYTES)


def constant_time_equals(left: str, right: str) -> bool:
    """Compare two secrets without leaking length-independent timing."""
    return secrets.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def normalize_host(value: str) -> str:
    """Return a canonical lowercase hostname or IP literal.

    Raises:
        ValueError: the value is not a bare hostname or IP address.
    """
    if not isinstance(value, str):
        raise ValueError("host must be a string")
    raw = value.strip()
    if not raw or len(raw) > 253:
        raise ValueError("host must be 1-253 characters")
    if any(char.isspace() for char in raw):
        raise ValueError("host must not contain whitespace")
    if any(char in raw for char in "/\\@?#,*"):
        raise ValueError("host contains a forbidden character")
    if raw.startswith("[") or raw.endswith("]"):
        if not (raw.startswith("[") and raw.endswith("]")):
            raise ValueError("host brackets are unbalanced")
        try:
            address = ipaddress.ip_address(raw[1:-1])
        except ValueError:
            raise ValueError("brackets must surround an IPv6 address") from None
        if address.version != 6:
            raise ValueError("brackets must surround an IPv6 address")
        return address.compressed

    lower = raw.lower()
    try:
        return ipaddress.ip_address(lower).compressed
    except ValueError:
        pass

    if ":" in lower:
        raise ValueError("host contains a forbidden character")
    if lower.endswith("."):
        lower = lower[:-1]
    if not lower:
        raise ValueError("host must not be empty")

    labels = lower.split(".")
    if any(not _HOST_LABEL.fullmatch(label) for label in labels):
        raise ValueError("host label is invalid")
    return lower


def parse_host_header(value: str | None) -> HostPort | None:
    """Parse a Host header value, returning ``None`` when it is malformed.

    IPv6 literals must be bracketed (``[::1]:8000``), matching RFC 3986. The
    formal HTTP default port is 80 when no port is present.
    """
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    return _parse_hostport(raw, default_port=80)


def parse_origin_header(value: str | None) -> Origin | None:
    """Parse a serialized Origin header, returning ``None`` when malformed."""
    if not isinstance(value, str) or not value:
        return None
    if value.strip() != value or any(ord(char) < 0x20 for char in value):
        return None
    if value == "null":
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if parts.path or parts.query or parts.fragment:
        return None
    if not parts.netloc:
        return None
    default_port = 80 if scheme == "http" else 443
    hostport = _parse_hostport(parts.netloc, default_port=default_port)
    if hostport is None:
        return None
    return Origin(scheme=scheme, host=hostport.host, port=hostport.port)


class TrustedHostSet:
    """Canonical set of hostnames/IPs accepted in Host and Origin headers."""

    def __init__(self, hosts: Iterable[str]) -> None:
        normalized: set[str] = set()
        for host in hosts:
            try:
                normalized.add(normalize_host(host))
            except ValueError as exc:
                raise ValueError(f"invalid trusted host {host!r}: {exc}") from exc
        self._hosts = frozenset(normalized)

    def __contains__(self, host: object) -> bool:
        if not isinstance(host, str):
            return False
        try:
            return normalize_host(host) in self._hosts
        except ValueError:
            return False

    @property
    def hosts(self) -> frozenset[str]:
        return self._hosts


def _parse_hostport(value: str, *, default_port: int) -> HostPort | None:
    if not value or any(char in value for char in " \t\r\n/@\\?#,"):
        return None

    if value.startswith("["):
        end = value.find("]")
        if end <= 1:
            return None
        host_text = value[1:end]
        rest = value[end + 1 :]
        if "[" in rest or "]" in rest:
            return None
        if "%" in host_text:
            # Zone identifiers are not accepted in browser-facing headers.
            return None
        try:
            address = ipaddress.ip_address(host_text)
        except ValueError:
            return None
        if address.version != 6:
            return None
        host = address.compressed
        if rest:
            if not rest.startswith(":"):
                return None
            port = _parse_port(rest[1:])
        else:
            port = default_port
    else:
        if "[" in value or "]" in value:
            return None
        if value.count(":") > 1:
            return None
        if ":" in value:
            host_text, port_text = value.rsplit(":", 1)
            port = _parse_port(port_text)
        else:
            host_text, port = value, default_port
        try:
            host = normalize_host(host_text)
        except ValueError:
            return None

    if port is None or not 1 <= port <= 65535:
        return None
    return HostPort(host=host, port=port)


def _parse_port(value: str) -> int | None:
    if not value or not value.isascii() or not value.isdigit() or len(value) > 5:
        return None
    port = int(value)
    return port if 1 <= port <= 65535 else None


__all__ = [
    "CSRF_HEADER",
    "CSRF_TOKEN_BYTES",
    "DEVICE_ID_BYTES",
    "SAFE_METHODS",
    "SESSION_COOKIE",
    "SESSION_ID_BYTES",
    "HostPort",
    "Origin",
    "TrustedHostSet",
    "constant_time_equals",
    "new_csrf_token",
    "new_device_id",
    "new_session_id",
    "normalize_host",
    "parse_host_header",
    "parse_origin_header",
]
