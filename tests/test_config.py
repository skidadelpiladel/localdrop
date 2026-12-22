"""Configuration parsing and validation."""

from __future__ import annotations

import pytest

from localdrop.config import DEFAULT_HOST, DEFAULT_PORT, Settings
from localdrop.errors import ConfigurationError


def test_defaults_are_safe() -> None:
    settings = Settings()
    assert settings.host == DEFAULT_HOST == "127.0.0.1"
    assert settings.port == DEFAULT_PORT == 8000
    assert settings.is_loopback is True
    assert settings.mdns_advertised is False
    assert settings.log_format == "json"


def test_from_env_reads_every_supported_variable() -> None:
    env = {
        "LOCALDROP_HOST": "0.0.0.0",
        "LOCALDROP_PORT": "9000",
        "LOCALDROP_SERVICE_NAME": "Drop",
        "LOCALDROP_DEVICE_TTL": "12.5",
        "LOCALDROP_OFFLINE_RETENTION": "60",
        "LOCALDROP_SWEEP_INTERVAL": "1.5",
        "LOCALDROP_MAX_MESSAGE_BYTES": "2048",
        "LOCALDROP_MAX_DEVICES": "8",
        "LOCALDROP_MAX_NAME_LENGTH": "12",
        "LOCALDROP_TRUSTED_HOSTS": "drop.local, 192.168.1.20 , [2001:db8::1]",
        "LOCALDROP_RATE_LIMIT_REQUESTS": "25",
        "LOCALDROP_RATE_LIMIT_WINDOW": "30",
        "LOCALDROP_MAX_PENDING_OFFERS_PER_SESSION": "4",
        "LOCALDROP_MDNS": "false",
        "LOCALDROP_LOG_LEVEL": "debug",
        "LOCALDROP_LOG_FORMAT": "TEXT",
    }
    settings = Settings.from_env(env)
    assert settings.host == "0.0.0.0"
    assert settings.port == 9000
    assert settings.service_name == "Drop"
    assert settings.device_ttl_seconds == 12.5
    assert settings.offline_retention_seconds == 60.0
    assert settings.sweep_interval_seconds == 1.5
    assert settings.max_message_bytes == 2048
    assert settings.max_devices == 8
    assert settings.max_name_length == 12
    assert settings.trusted_hosts == ("drop.local", "192.168.1.20", "2001:db8::1")
    assert settings.rate_limit_requests == 25
    assert settings.rate_limit_window_seconds == 30.0
    assert settings.max_pending_offers_per_session == 4
    assert settings.mdns_enabled is False
    assert settings.log_level == "DEBUG"
    assert settings.log_format == "text"
    assert settings.is_loopback is False


def test_from_env_ignores_unknown_variables() -> None:
    assert Settings.from_env({"LOCALDROP_NOPE": "1"}).port == DEFAULT_PORT


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("LOCALDROP_PORT", "not-a-number"),
        ("LOCALDROP_PORT", "0"),
        ("LOCALDROP_PORT", "70000"),
        ("LOCALDROP_DEVICE_TTL", "abc"),
        ("LOCALDROP_DEVICE_TTL", "0"),
        ("LOCALDROP_DEVICE_TTL", "-1"),
        ("LOCALDROP_MDNS", "maybe"),
        ("LOCALDROP_MAX_MESSAGE_BYTES", "1"),
        ("LOCALDROP_MAX_DEVICES", "0"),
        ("LOCALDROP_MAX_NAME_LENGTH", "0"),
        ("LOCALDROP_TRUSTED_HOSTS", "*"),
        ("LOCALDROP_TRUSTED_HOSTS", "https://drop.local"),
        ("LOCALDROP_RATE_LIMIT_REQUESTS", "0"),
        ("LOCALDROP_RATE_LIMIT_REQUESTS", "nope"),
        ("LOCALDROP_RATE_LIMIT_WINDOW", "0"),
        ("LOCALDROP_RATE_LIMIT_WINDOW", "-2"),
        ("LOCALDROP_RATE_LIMIT_WINDOW", "nan"),
        ("LOCALDROP_RATE_LIMIT_WINDOW", "inf"),
        ("LOCALDROP_MAX_PENDING_OFFERS_PER_SESSION", "0"),
        ("LOCALDROP_LOG_LEVEL", "LOUD"),
        ("LOCALDROP_LOG_FORMAT", "xml"),
        ("LOCALDROP_HOST", ""),
        ("LOCALDROP_HOST", "   "),
        ("LOCALDROP_HOST", "http://example.com"),
        ("LOCALDROP_HOST", "my host"),
    ],
)
def test_invalid_environment_values_raise(name: str, value: str) -> None:
    with pytest.raises(ConfigurationError):
        Settings.from_env({name: value})


def test_retention_must_cover_ttl() -> None:
    with pytest.raises(ConfigurationError):
        Settings(device_ttl_seconds=100.0, offline_retention_seconds=50.0)


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost", "LOCALHOST"])
def test_loopback_detection(host: str) -> None:
    assert Settings(host=host).is_loopback is True


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.20", "::", "my-pc.local"])
def test_non_loopback_detection(host: str) -> None:
    assert Settings(host=host).is_loopback is False


def test_mdns_is_skipped_on_loopback_even_when_enabled() -> None:
    assert Settings(host="127.0.0.1", mdns_enabled=True).mdns_advertised is False
    assert Settings(host="0.0.0.0", mdns_enabled=True).mdns_advertised is True


def test_bind_url_brackets_ipv6() -> None:
    assert Settings(host="::1", port=9000).bind_url == "http://[::1]:9000"
    assert Settings(host="127.0.0.1", port=9000).bind_url == "http://127.0.0.1:9000"


def test_settings_are_immutable() -> None:
    settings = Settings()
    with pytest.raises(AttributeError):
        settings.port = 1  # type: ignore[misc]


def test_with_overrides_validates_and_rejects_unknown_fields() -> None:
    settings = Settings().with_overrides(port=9100, host="0.0.0.0")
    assert settings.port == 9100
    assert settings.is_loopback is False
    with pytest.raises(ConfigurationError):
        Settings().with_overrides(nope=True)
    with pytest.raises(ConfigurationError):
        Settings().with_overrides(port=0)


def test_trusted_hosts_are_normalized_and_deduplicated() -> None:
    settings = Settings(trusted_hosts=("Drop.Local", "drop.local.", "[::1]"))
    assert settings.trusted_hosts == ("drop.local", "::1")
    assert Settings.from_env({"LOCALDROP_TRUSTED_HOSTS": " , "}).trusted_hosts == ()
    with pytest.raises(ConfigurationError):
        Settings(trusted_hosts=("*",))
    with pytest.raises(ConfigurationError):
        Settings(trusted_hosts=("",))


def test_host_is_canonicalized_and_rejects_wildcards() -> None:
    assert Settings(host="LOCALHOST.").host == "localhost"
    assert Settings(host="[::1]").host == "::1"
    assert Settings(host="0.0.0.0").is_loopback is False
    with pytest.raises(ConfigurationError):
        Settings(host="*")
    with pytest.raises(ConfigurationError):
        Settings(host="*.local")
