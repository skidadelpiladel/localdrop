"""Display-name validation.

Names are untrusted input that ends up in other users' browsers, so validation
is strict: no control characters, no bidi/zero-width formatting characters, a
hard length cap and whitespace normalisation.
"""

from __future__ import annotations

import unicodedata
from typing import Final

from localdrop.errors import ValidationError

#: Unicode categories that must never appear in a display name.
_FORBIDDEN_CATEGORIES: Final = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})


def normalize_display_name(raw: object, *, max_length: int = 32) -> str:
    """Validate and normalise a user-supplied display name.

    Raises:
        ValidationError: when the value is not a usable display name.
    """
    if not isinstance(raw, str):
        raise ValidationError("name", "must be a string")

    collapsed = " ".join(raw.split())
    if not collapsed:
        raise ValidationError("name", "must not be empty")

    for char in collapsed:
        if unicodedata.category(char) in _FORBIDDEN_CATEGORIES:
            raise ValidationError("name", "must not contain control or formatting characters")

    if len(collapsed) > max_length:
        raise ValidationError("name", f"must be at most {max_length} characters")

    return collapsed


def default_display_name(device_id: str) -> str:
    """Return the placeholder name shown until the user picks one."""
    return f"Device {device_id[:4].upper()}"
