"""Cross-platform server configuration.

Configuration is resolved from ``LOCALDROP_*`` environment variables, validated
on construction and frozen afterwards. Nothing here touches the network or the
filesystem, so the module stays importable in tests and tooling.
"""

from __future__ import annotations

import ipaddress
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, fields
from typing import Any, Final

from localdrop.errors import ConfigurationError
from localdrop.security import normalize_host

#: Loopback by default: the server is never reachable from the network unless
#: the operator explicitly opts in with ``LOCALDROP_HOST=0.0.0.0``.
DEFAULT_HOST: Final = "127.0.0.1"
DEFAULT_PORT: Final = 8000

LOG_LEVELS: Final = frozenset({"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"})
LOG_FORMATS: Final = frozenset({"json", "text"})

_BOOL_TRUE: Final = frozenset({"1", "true", "yes", "on"})
_BOOL_FALSE: Final = frozenset({"0", "false", "no", "off"})


def _read_str(env: Mapping[str, str], name: str, default: str) -> str:
    raw = env.get(name)
    return default if raw is None else raw


def _read_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None:
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be an integer, got {raw!r}") from exc


def _read_float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name)
    if raw is None:
        return default
    try:
        return float(raw.strip())
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be a number, got {raw!r}") from exc


def _read_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in _BOOL_TRUE:
        return True
    if value in _BOOL_FALSE:
        return False
    raise ConfigurationError(f"{name} must be a boolean, got {raw!r}")


def _read_list(env: Mapping[str, str], name: str) -> tuple[str, ...]:
    raw = env.get(name)
    if raw is None:
        return ()
    return tuple(part.strip() for part in raw.split(",") if part.strip())


@dataclass(frozen=True, slots=True)
class Settings:
    """Validated, immutable runtime configuration."""

    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    service_name: str = "LocalDrop"
    #: A device is marked offline once it has not been heard from for this long.
    #: Three heartbeat intervals: enough to miss two pings without flapping.
    device_ttl_seconds: float = 45.0
    #: Offline devices are forgotten after this long, so the list cannot grow forever.
    offline_retention_seconds: float = 300.0
    #: How often the background sweeper looks for stale devices.
    sweep_interval_seconds: float = 5.0
    #: Hard ceiling for a single inbound WebSocket message, in bytes.
    max_message_bytes: int = 8_192
    #: Hard ceiling for tracked devices; protects memory against session floods.
    max_devices: int = 64
    #: Maximum display-name length in characters.
    max_name_length: int = 32
    #: Additional hostnames/IPs accepted in Host and Origin headers.
    trusted_hosts: tuple[str, ...] = ()
    #: Per-client HTTP/WebSocket request budget within ``rate_limit_window_seconds``.
    rate_limit_requests: int = 120
    #: Sliding window for the per-client request limiter, in seconds.
    rate_limit_window_seconds: float = 60.0
    #: Per-session cap on pending transfer offers (enforced once offers exist).
    max_pending_offers_per_session: int = 8
    transfer_root: str = "~/LocalDrop"
    max_file_size_bytes: int = 2_147_483_648
    max_concurrent_transfers: int = 4
    max_storage_bytes: int = 10_737_418_240
    #: Advertise the service over mDNS (only effective on a non-loopback bind).
    mdns_enabled: bool = True
    log_level: str = "INFO"
    log_format: str = "json"

    def __post_init__(self) -> None:
        host = self.host.strip()
        if not host:
            raise ConfigurationError("host must not be empty")
        if any(char.isspace() for char in host) or "/" in host or "://" in host:
            raise ConfigurationError(f"host must be a bare address, got {self.host!r}")
        try:
            canonical_host = normalize_host(host)
        except ValueError as exc:
            raise ConfigurationError(
                f"host must be a bare hostname or IP address, got {self.host!r}"
            ) from exc
        object.__setattr__(self, "host", canonical_host)

        if isinstance(self.port, bool) or not isinstance(self.port, int):
            raise ConfigurationError("port must be an integer")
        if not 1 <= self.port <= 65535:
            raise ConfigurationError("port must be between 1 and 65535")

        service_name = self.service_name.strip()
        if not service_name or len(service_name) > 63:
            raise ConfigurationError("service_name must be 1-63 characters")
        object.__setattr__(self, "service_name", service_name)

        _require_positive("device_ttl_seconds", self.device_ttl_seconds)
        _require_positive("offline_retention_seconds", self.offline_retention_seconds)
        _require_positive("sweep_interval_seconds", self.sweep_interval_seconds)
        if self.offline_retention_seconds < self.device_ttl_seconds:
            raise ConfigurationError("offline_retention_seconds must be >= device_ttl_seconds")

        if self.max_message_bytes < 256:
            raise ConfigurationError("max_message_bytes must be at least 256")
        if not 1 <= self.max_devices <= 4096:
            raise ConfigurationError("max_devices must be between 1 and 4096")
        if not 1 <= self.max_name_length <= 128:
            raise ConfigurationError("max_name_length must be between 1 and 128")

        if isinstance(self.trusted_hosts, str):
            raw_trusted_hosts: tuple[object, ...] = (self.trusted_hosts,)
        else:
            raw_trusted_hosts = tuple(self.trusted_hosts)
        trusted_hosts: list[str] = []
        for raw_host in raw_trusted_hosts:
            if not isinstance(raw_host, str) or not raw_host.strip():
                raise ConfigurationError("trusted_hosts entries must be non-empty strings")
            try:
                normalized_host = normalize_host(raw_host)
            except ValueError as exc:
                raise ConfigurationError(f"invalid trusted host {raw_host!r}: {exc}") from exc
            if normalized_host not in trusted_hosts:
                trusted_hosts.append(normalized_host)
        object.__setattr__(self, "trusted_hosts", tuple(trusted_hosts))

        if isinstance(self.rate_limit_requests, bool) or not isinstance(
            self.rate_limit_requests, int
        ):
            raise ConfigurationError("rate_limit_requests must be an integer")
        if not 1 <= self.rate_limit_requests <= 100_000:
            raise ConfigurationError("rate_limit_requests must be between 1 and 100000")
        _require_positive("rate_limit_window_seconds", self.rate_limit_window_seconds)
        if self.rate_limit_window_seconds > 86_400:
            raise ConfigurationError("rate_limit_window_seconds must be at most 86400")
        if isinstance(self.max_pending_offers_per_session, bool) or not isinstance(
            self.max_pending_offers_per_session, int
        ):
            raise ConfigurationError("max_pending_offers_per_session must be an integer")
        if not 1 <= self.max_pending_offers_per_session <= 1024:
            raise ConfigurationError("max_pending_offers_per_session must be between 1 and 1024")
        if not self.transfer_root.strip():
            raise ConfigurationError("transfer_root must not be empty")
        for name in ("max_file_size_bytes", "max_concurrent_transfers", "max_storage_bytes"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ConfigurationError(f"{name} must be a positive integer")

        log_level = self.log_level.strip().upper()
        if log_level not in LOG_LEVELS:
            raise ConfigurationError(
                f"log_level must be one of {sorted(LOG_LEVELS)}, got {self.log_level!r}"
            )
        object.__setattr__(self, "log_level", log_level)

        log_format = self.log_format.strip().lower()
        if log_format not in LOG_FORMATS:
            raise ConfigurationError(
                f"log_format must be one of {sorted(LOG_FORMATS)}, got {self.log_format!r}"
            )
        object.__setattr__(self, "log_format", log_format)

    # -- derived values ---------------------------------------------------

    @property
    def is_loopback(self) -> bool:
        """True when the bind address cannot be reached from another machine."""
        return _is_loopback(self.host)

    @property
    def mdns_advertised(self) -> bool:
        """mDNS is pointless (and misleading) when the server is loopback-only."""
        return self.mdns_enabled and not self.is_loopback

    @property
    def bind_url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}"

    @property
    def session_cookie_secure(self) -> bool:
        """Cookies are plain HTTP on a LAN, so ``Secure`` cannot be set."""
        return False

    def with_overrides(self, **overrides: Any) -> Settings:
        """Return a copy with validated overrides applied."""
        unknown = set(overrides) - {field.name for field in fields(self)}
        if unknown:
            raise ConfigurationError(f"unknown settings: {sorted(unknown)}")
        return Settings(**{**{f.name: getattr(self, f.name) for f in fields(self)}, **overrides})

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if environ is None else environ
        return cls(
            host=_read_str(env, "LOCALDROP_HOST", DEFAULT_HOST),
            port=_read_int(env, "LOCALDROP_PORT", DEFAULT_PORT),
            service_name=_read_str(env, "LOCALDROP_SERVICE_NAME", "LocalDrop"),
            device_ttl_seconds=_read_float(env, "LOCALDROP_DEVICE_TTL", 45.0),
            offline_retention_seconds=_read_float(env, "LOCALDROP_OFFLINE_RETENTION", 300.0),
            sweep_interval_seconds=_read_float(env, "LOCALDROP_SWEEP_INTERVAL", 5.0),
            max_message_bytes=_read_int(env, "LOCALDROP_MAX_MESSAGE_BYTES", 8_192),
            max_devices=_read_int(env, "LOCALDROP_MAX_DEVICES", 64),
            max_name_length=_read_int(env, "LOCALDROP_MAX_NAME_LENGTH", 32),
            trusted_hosts=_read_list(env, "LOCALDROP_TRUSTED_HOSTS"),
            rate_limit_requests=_read_int(env, "LOCALDROP_RATE_LIMIT_REQUESTS", 120),
            rate_limit_window_seconds=_read_float(
                env, "LOCALDROP_RATE_LIMIT_WINDOW", 60.0
            ),
            max_pending_offers_per_session=_read_int(
                env, "LOCALDROP_MAX_PENDING_OFFERS_PER_SESSION", 8
            ),
            transfer_root=_read_str(env, "LOCALDROP_TRANSFER_ROOT", "~/LocalDrop"),
            max_file_size_bytes=_read_int(env, "LOCALDROP_MAX_FILE_SIZE_BYTES", 2_147_483_648),
            max_concurrent_transfers=_read_int(env, "LOCALDROP_MAX_CONCURRENT_TRANSFERS", 4),
            max_storage_bytes=_read_int(env, "LOCALDROP_MAX_STORAGE_BYTES", 10_737_418_240),
            mdns_enabled=_read_bool(env, "LOCALDROP_MDNS", True),
            log_level=_read_str(env, "LOCALDROP_LOG_LEVEL", "INFO"),
            log_format=_read_str(env, "LOCALDROP_LOG_FORMAT", "json"),
        )


def _require_positive(name: str, value: float) -> None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ConfigurationError(f"{name} must be a number")
    if not math.isfinite(value) or value <= 0:
        raise ConfigurationError(f"{name} must be greater than zero")


def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback
