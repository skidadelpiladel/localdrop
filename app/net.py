"""Local network address helpers.

Used to print a helpful "open this URL" hint and to tell mDNS which addresses
to advertise. The UDP socket trick asks the kernel which source address it
*would* use; no packets are actually sent.
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Final

_PROBE_TARGETS: Final = ("192.0.2.1", "198.51.100.1", "203.0.113.1")


def primary_lan_address() -> str | None:
    """Best-effort routable address of this machine, or ``None`` when offline."""
    for target in _PROBE_TARGETS:
        for family in (socket.AF_INET, socket.AF_INET6):
            sock = socket.socket(family, socket.SOCK_DGRAM)
            try:
                sock.connect((target, 9))
                address = sock.getsockname()[0]
            except OSError:
                continue
            finally:
                sock.close()
            if _is_usable(address):
                return address
    return None


def local_ipv4_addresses() -> list[str]:
    """Every usable IPv4 address on this host, primary interface first."""
    found: list[str] = []

    def remember(address: str) -> None:
        if _is_usable(address) and _is_ipv4(address) and address not in found:
            found.append(address)

    primary = primary_lan_address()
    if primary is not None:
        remember(primary)

    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        infos = []
    for info in infos:
        remember(str(info[4][0]))

    return found


def _is_ipv4(address: str) -> bool:
    try:
        return ipaddress.ip_address(address.split("%", 1)[0]).version == 4
    except ValueError:
        return False


def _is_usable(address: str) -> bool:
    try:
        parsed = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    return not (parsed.is_loopback or parsed.is_unspecified or parsed.is_link_local)
