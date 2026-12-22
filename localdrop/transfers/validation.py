"""Validation for future file transfers.

Nothing here performs I/O. The rules are intentionally conservative because
filenames will eventually be written to disk on three different operating
systems.
"""

from __future__ import annotations

import re
import secrets
import unicodedata
from typing import Final

from localdrop.errors import ValidationError

#: Entropy behind a transfer identifier (128 bits, URL-safe).
TRANSFER_ID_BYTES: Final = 16
#: Longest accepted filename, in UTF-8 bytes.
MAX_FILENAME_BYTES: Final = 255

_TRANSFER_ID_PATTERN: Final = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_FORBIDDEN_FILENAME_CHARS: Final = frozenset({"/", "\\", "\x00"})
_WINDOWS_RESERVED: Final = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{index}" for index in range(1, 10)}
    | {f"lpt{index}" for index in range(1, 10)}
)


def new_transfer_id() -> str:
    """Return an unguessable transfer identifier.

    Future transfers must be authorised by knowledge of this identifier plus an
    explicit receiver approval; it is never derived from a filename or counter.
    """
    return secrets.token_urlsafe(TRANSFER_ID_BYTES)


def validate_transfer_id(value: object) -> str:
    """Validate an identifier supplied by a client."""
    if not isinstance(value, str):
        raise ValidationError("transfer_id", "must be a string")
    if not _TRANSFER_ID_PATTERN.fullmatch(value):
        raise ValidationError("transfer_id", "has an invalid format")
    return value


def validate_filename(value: object, *, max_bytes: int = MAX_FILENAME_BYTES) -> str:
    """Validate a single, relative filename component.

    Rejects path separators, traversal segments, control characters, reserved
    Windows device names and over-long names.
    """
    if not isinstance(value, str):
        raise ValidationError("filename", "must be a string")

    name = value.strip()
    if not name:
        raise ValidationError("filename", "must not be empty")
    if name in {".", ".."}:
        raise ValidationError("filename", "must not be a relative path segment")
    if any(char in _FORBIDDEN_FILENAME_CHARS for char in name):
        raise ValidationError("filename", "must not contain path separators")
    if any(unicodedata.category(char) == "Cc" for char in name):
        raise ValidationError("filename", "must not contain control characters")
    if len(name.encode("utf-8")) > max_bytes:
        raise ValidationError("filename", f"must be at most {max_bytes} bytes")

    stem = name.split(".", 1)[0].lower()
    if stem in _WINDOWS_RESERVED:
        raise ValidationError("filename", "uses a reserved device name")

    return name
