"""mDNS service advertisement.

Browsers cannot browse arbitrary mDNS services, so advertisement only makes the
host discoverable to native tools (``avahi-browse``, Bonjour Browser, phone
mDNS scanners). The dashboard is always reachable by typing the LAN URL.
"""

from __future__ import annotations

import socket
from collections.abc import Callable, Sequence
from typing import Final

from zeroconf import ServiceInfo, Zeroconf

from localdrop import __version__
from localdrop.config import Settings
from localdrop.errors import DiscoveryError
from localdrop.logging_setup import get_logger
from localdrop.net import local_ipv4_addresses

logger = get_logger("discovery.mdns")

#: Registered service type. Mirrors the ``_localdrop._tcp`` convention.
SERVICE_TYPE: Final = "_localdrop._tcp.local."

AddressProvider = Callable[[], Sequence[str]]


class MdnsAdvertiser:
    """Owns the Zeroconf registration for the server's lifetime."""

    def __init__(
        self,
        settings: Settings,
        *,
        zeroconf_factory: Callable[[], Zeroconf] = Zeroconf,
        service_info_factory: Callable[..., ServiceInfo] = ServiceInfo,
        address_provider: AddressProvider = local_ipv4_addresses,
        hostname: str | None = None,
    ) -> None:
        self._settings = settings
        self._zeroconf_factory = zeroconf_factory
        self._service_info_factory = service_info_factory
        self._address_provider = address_provider
        self._hostname = _sanitize_label(hostname or socket.gethostname()) or "localdrop-host"
        self._zeroconf: Zeroconf | None = None
        self._info: ServiceInfo | None = None

    @property
    def is_running(self) -> bool:
        return self._zeroconf is not None

    @property
    def instance_name(self) -> str:
        return _sanitize_label(self._settings.service_name) or "LocalDrop"

    @property
    def service_type(self) -> str:
        return SERVICE_TYPE

    def start(self) -> None:
        """Register the service. Idempotent.

        Raises:
            DiscoveryError: when mDNS could not be started. Callers treat this
                as degraded operation, not a fatal error.
        """
        if self._zeroconf is not None:
            return

        addresses = [address for address in self._address_provider() if address]
        if not addresses:
            raise DiscoveryError("no usable IPv4 address available for mDNS advertisement")

        try:
            zeroconf = self._zeroconf_factory()
        except Exception as exc:
            raise DiscoveryError(f"could not open mDNS socket: {exc}") from exc

        try:
            info = self._service_info_factory(
                type_=SERVICE_TYPE,
                name=f"{self.instance_name}.{SERVICE_TYPE}",
                addresses=[socket.inet_aton(address) for address in addresses],
                port=self._settings.port,
                properties={
                    "version": __version__,
                    "path": "/",
                    "service": self._settings.service_name,
                },
                server=f"{self._hostname}.local.",
            )
            zeroconf.register_service(info, allow_name_change=True)
        except Exception as exc:
            zeroconf.close()
            raise DiscoveryError(f"could not register mDNS service: {exc}") from exc

        self._zeroconf = zeroconf
        self._info = info
        logger.info(
            "mdns.started",
            extra={"service": SERVICE_TYPE, "port": self._settings.port, "addresses": addresses},
        )

    def stop(self) -> None:
        """Unregister and close. Idempotent and never raises."""
        zeroconf, info = self._zeroconf, self._info
        self._zeroconf = None
        self._info = None
        if zeroconf is None:
            return
        try:
            if info is not None:
                zeroconf.unregister_service(info)
        except Exception:  # noqa: BLE001 - shutdown must not fail
            logger.warning("mdns.unregister_failed")
        finally:
            try:
                zeroconf.close()
            except Exception:  # noqa: BLE001 - shutdown must not fail
                logger.warning("mdns.close_failed")
        logger.info("mdns.stopped", extra={"service": SERVICE_TYPE})


def _sanitize_label(value: str) -> str:
    """Reduce arbitrary text to something safe inside an mDNS instance name."""
    cleaned = "".join(char if char.isalnum() or char in "-_ " else "-" for char in value)
    return cleaned.strip().strip(".")[:63]
