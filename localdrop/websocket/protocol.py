"""Inbound WebSocket message parsing and validation.

The protocol is deliberately tiny and strict: unknown message types are
rejected, payloads are size-capped before decoding, and nothing a client sends
is trusted to identify itself.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Final, Literal, NoReturn

from localdrop.errors import WS_CLOSE_MESSAGE_TOO_BIG, ProtocolError

SUPPORTED_TYPES: Final = frozenset({"ping", "pong", "rename"})


@dataclass(frozen=True, slots=True)
class Ping:
    """Client-initiated heartbeat. The server answers with ``pong``."""


@dataclass(frozen=True, slots=True)
class Pong:
    """Reply to a server-initiated ``ping``."""


@dataclass(frozen=True, slots=True)
class Rename:
    """Request to change this connection's display name."""

    name: str


ClientMessage = Ping | Pong | Rename


def parse_client_message(raw: str, *, max_bytes: int) -> ClientMessage:
    """Parse one inbound frame.

    Raises:
        ProtocolError: for oversized, malformed or unsupported messages.
    """
    size = len(raw.encode("utf-8", "surrogatepass"))
    if size > max_bytes:
        raise ProtocolError(
            "message_too_large",
            f"message exceeds {max_bytes} bytes",
            close_code=WS_CLOSE_MESSAGE_TOO_BIG,
        )

    try:
        payload = json.loads(raw, parse_constant=_reject_constant)
    except (json.JSONDecodeError, RecursionError, ValueError):
        raise ProtocolError("invalid_json", "message must be a JSON object") from None

    if not isinstance(payload, dict):
        raise ProtocolError("invalid_message", "message must be a JSON object")

    message_type = payload.get("type")
    if not isinstance(message_type, str):
        raise ProtocolError("missing_type", "message requires a string 'type'")
    if message_type not in SUPPORTED_TYPES:
        raise ProtocolError("unknown_type", f"unsupported message type {message_type!r}")

    if message_type == "ping":
        return Ping()
    if message_type == "pong":
        return Pong()

    name = payload.get("name")
    if not isinstance(name, str):
        raise ProtocolError("invalid_name", "'name' must be a string")
    return Rename(name=name)


def error_payload(code: str, message: str) -> dict[str, str]:
    """Build the canonical error frame."""
    return {"type": "error", "code": code, "message": message}


def _reject_constant(value: Literal["NaN", "Infinity", "-Infinity"]) -> NoReturn:
    raise ValueError(f"unsupported JSON constant {value}")
