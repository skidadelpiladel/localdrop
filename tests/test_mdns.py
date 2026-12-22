"""mDNS advertisement, driven entirely through fakes.

No real multicast socket is opened: ``Zeroconf`` and ``ServiceInfo`` are
injected, so these tests run on CI and on machines without a LAN.
"""

from __future__ import annotations

import pytest

from localdrop.config import Settings
from localdrop.discovery.mdns import SERVICE_TYPE, MdnsAdvertiser
from localdrop.errors import DiscoveryError


class FakeZeroconf:
    """Records registration calls instead of touching the network."""

    def __init__(self) -> None:
        self.registered: list[tuple[object, bool]] = []
        self.unregistered: list[object] = []
        self.closed = False

    def register_service(self, info: object, allow_name_change: bool = False) -> None:
        self.registered.append((info, allow_name_change))

    def unregister_service(self, info: object) -> None:
        self.unregistered.append(info)

    def close(self) -> None:
        self.closed = True


def make_advertiser(
    *,
    settings: Settings | None = None,
    zeroconf: FakeZeroconf | None = None,
    addresses: list[str] | None = None,
    captured: dict[str, object] | None = None,
) -> tuple[MdnsAdvertiser, FakeZeroconf, dict[str, object]]:
    settings = settings or Settings(host="192.168.1.10", port=8123)
    zeroconf = zeroconf or FakeZeroconf()
    captured = captured if captured is not None else {}
    address_list = addresses if addresses is not None else ["192.168.1.10"]

    def service_info_factory(**kwargs: object) -> object:
        captured.update(kwargs)
        return object()

    advertiser = MdnsAdvertiser(
        settings,
        zeroconf_factory=lambda: zeroconf,
        service_info_factory=service_info_factory,
        address_provider=lambda: address_list,
        hostname="test-host",
    )
    return advertiser, zeroconf, captured


def test_start_registers_the_expected_service() -> None:
    advertiser, zeroconf, captured = make_advertiser()

    assert advertiser.is_running is False
    advertiser.start()

    assert advertiser.is_running is True
    assert captured["type_"] == SERVICE_TYPE
    assert captured["name"] == f"LocalDrop.{SERVICE_TYPE}"
    assert captured["port"] == 8123
    assert captured["server"] == "test-host.local."
    assert captured["properties"] == {
        "version": "0.1.0",
        "path": "/",
        "service": "LocalDrop",
    }
    assert len(zeroconf.registered) == 1
    info, allow_name_change = zeroconf.registered[0]
    assert info is not None
    assert allow_name_change is True


def test_start_is_idempotent() -> None:
    advertiser, zeroconf, _ = make_advertiser()
    advertiser.start()
    advertiser.start()
    assert len(zeroconf.registered) == 1


def test_stop_unregisters_and_closes() -> None:
    advertiser, zeroconf, _ = make_advertiser()
    advertiser.start()
    info, _ = zeroconf.registered[0]

    advertiser.stop()

    assert advertiser.is_running is False
    assert zeroconf.unregistered == [info]
    assert zeroconf.closed is True


def test_stop_is_idempotent_and_safe_before_start() -> None:
    advertiser, zeroconf, _ = make_advertiser()
    advertiser.stop()
    advertiser.stop()
    assert zeroconf.closed is False
    assert advertiser.is_running is False


def test_start_without_an_address_fails_clearly() -> None:
    advertiser, zeroconf, _ = make_advertiser(addresses=[])
    with pytest.raises(DiscoveryError, match="no usable IPv4 address"):
        advertiser.start()
    assert advertiser.is_running is False
    assert zeroconf.closed is False


def test_socket_failure_is_wrapped() -> None:
    def broken_factory() -> FakeZeroconf:
        raise OSError("no multicast")

    advertiser = MdnsAdvertiser(
        Settings(host="192.168.1.10"),
        zeroconf_factory=broken_factory,
        service_info_factory=lambda **_: object(),
        address_provider=lambda: ["192.168.1.10"],
    )
    with pytest.raises(DiscoveryError, match="could not open mDNS socket"):
        advertiser.start()
    assert advertiser.is_running is False


def test_registration_failure_closes_the_socket() -> None:
    zeroconf = FakeZeroconf()

    def broken_register(info: object, allow_name_change: bool = False) -> None:
        raise RuntimeError("name conflict")

    zeroconf.register_service = broken_register  # type: ignore[method-assign]
    advertiser, _, _ = make_advertiser(zeroconf=zeroconf)

    with pytest.raises(DiscoveryError, match="could not register"):
        advertiser.start()
    assert zeroconf.closed is True
    assert advertiser.is_running is False


def test_shutdown_survives_unregister_failure() -> None:
    zeroconf = FakeZeroconf()
    advertiser, _, _ = make_advertiser(zeroconf=zeroconf)
    advertiser.start()

    def broken_unregister(info: object) -> None:
        raise RuntimeError("already gone")

    zeroconf.unregister_service = broken_unregister  # type: ignore[method-assign]
    advertiser.stop()  # must not raise

    assert zeroconf.closed is True
    assert advertiser.is_running is False


def test_instance_name_is_sanitised() -> None:
    advertiser, _, captured = make_advertiser(
        settings=Settings(host="192.168.1.10", service_name="  My..Drop/Box  ")
    )
    advertiser.start()
    assert captured["name"] == f"My--Drop-Box.{SERVICE_TYPE}"
    assert "/" not in str(captured["name"])
