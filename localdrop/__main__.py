"""Console entry point: ``localdrop`` and ``python -m localdrop``."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from typing import Any

import uvicorn

from localdrop import __version__
from localdrop.config import Settings
from localdrop.errors import ConfigurationError, LocalDropError
from localdrop.main import create_app
from localdrop.net import local_ipv4_addresses


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="localdrop",
        description="LocalDrop — LAN device presence dashboard (file transfer arrives in 0.2).",
    )
    parser.add_argument(
        "--host",
        help="interface to bind (default 127.0.0.1; use 0.0.0.0 to accept LAN connections)",
    )
    parser.add_argument("--port", type=int, help="TCP port to listen on (default 8000)")
    parser.add_argument(
        "--trusted-host",
        action="append",
        dest="trusted_hosts",
        metavar="HOST",
        help="extra hostname or IP allowed in Host/Origin headers (repeatable)",
    )
    parser.add_argument("--no-mdns", action="store_true", help="disable mDNS advertisement")
    parser.add_argument("--log-level", help="DEBUG, INFO, WARNING, ERROR or CRITICAL")
    parser.add_argument("--log-format", choices=["json", "text"], help="log output format")
    parser.add_argument("--version", action="version", version=f"LocalDrop {__version__}")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    overrides: dict[str, Any] = {}
    if args.host is not None:
        overrides["host"] = args.host
    if args.port is not None:
        overrides["port"] = args.port
    if args.trusted_hosts:
        overrides["trusted_hosts"] = tuple(args.trusted_hosts)
    if args.no_mdns:
        overrides["mdns_enabled"] = False
    if args.log_level is not None:
        overrides["log_level"] = args.log_level
    if args.log_format is not None:
        overrides["log_format"] = args.log_format

    try:
        settings = Settings.from_env().with_overrides(**overrides)
        app = create_app(settings)
    except ConfigurationError as exc:
        print(f"localdrop: configuration error: {exc}", file=sys.stderr)
        return 2
    except LocalDropError as exc:
        print(f"localdrop: {exc}", file=sys.stderr)
        return 1

    _print_banner(settings)
    uvicorn.run(app, host=settings.host, port=settings.port, log_config=None)
    return 0


def _print_banner(settings: Settings) -> None:
    lines = [f"LocalDrop {__version__}", f"  Dashboard  {settings.bind_url}"]
    if settings.is_loopback:
        lines.append("  Network    loopback only — rerun with --host 0.0.0.0 for LAN access")
    else:
        for address in local_ipv4_addresses():
            lines.append(f"  Network    http://{address}:{settings.port}")
    if settings.mdns_advertised:
        lines.append("  Discovery  mDNS _localdrop._tcp.local.")
    lines.append("  File transfer is not implemented in this milestone.")
    print("\n".join(lines), flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
