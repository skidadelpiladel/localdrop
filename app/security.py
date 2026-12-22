"""Opaque token generation.

Session identifiers are the only credential a browser holds, so they must be
unguessable. They are generated server-side and never accepted from clients.
"""

from __future__ import annotations

import secrets
from typing import Final

#: Cookie that carries the session identifier. HttpOnly, so page scripts cannot read it.
SESSION_COOKIE: Final = "localdrop_session"
#: Bytes of entropy behind a session identifier.
SESSION_ID_BYTES: Final = 32
#: Bytes behind a public device identifier (shared with other clients).
DEVICE_ID_BYTES: Final = 6


def new_session_id() -> str:
    """Return a URL-safe, 256-bit session identifier."""
    return secrets.token_urlsafe(SESSION_ID_BYTES)


def new_device_id() -> str:
    """Return a short public identifier that is safe to broadcast."""
    return secrets.token_hex(DEVICE_ID_BYTES)


def constant_time_equals(left: str, right: str) -> bool:
    """Compare two secrets without leaking length-independent timing."""
    return secrets.compare_digest(left.encode("utf-8"), right.encode("utf-8"))
