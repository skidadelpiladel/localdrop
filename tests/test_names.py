"""Display-name validation."""

from __future__ import annotations

import pytest

from localdrop.devices.validation import default_display_name, normalize_display_name
from localdrop.errors import ValidationError


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Alice", "Alice"),
        ("  Alice  ", "Alice"),
        ("Alice   Smith", "Alice Smith"),
        ("Bob\t\tLaptop", "Bob Laptop"),
        ("Renée's MacBook", "Renée's MacBook"),
        ("Pixel 9 Pro", "Pixel 9 Pro"),
        ("a", "a"),
        ("x" * 32, "x" * 32),
        ("日本語の端末", "日本語の端末"),
    ],
)
def test_accepts_and_normalizes(raw: str, expected: str) -> None:
    assert normalize_display_name(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "\t\n",
        "x" * 33,
        "Alice\x00",
        "Alice\x1b[31m",
        "zero\u200bwidth",
        "bidi\u202eoverride",
        "soft\u00adhyphen",
    ],
)
def test_rejects_bad_names(raw: str) -> None:
    with pytest.raises(ValidationError):
        normalize_display_name(raw)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Alice\nBob", "Alice Bob"),
        ("line\u2028sep", "line sep"),
        ("para\u2029sep", "para sep"),
    ],
)
def test_line_breaks_are_collapsed_not_preserved(raw: str, expected: str) -> None:
    assert normalize_display_name(raw) == expected


@pytest.mark.parametrize("raw", [None, 42, 3.5, ["Alice"], {"name": "Alice"}, b"Alice"])
def test_rejects_non_strings(raw: object) -> None:
    with pytest.raises(ValidationError):
        normalize_display_name(raw)


def test_respects_max_length() -> None:
    with pytest.raises(ValidationError):
        normalize_display_name("abcdef", max_length=5)
    assert normalize_display_name("abcde", max_length=5) == "abcde"


def test_length_is_measured_in_characters_not_bytes() -> None:
    name = "é" * 32  # 64 UTF-8 bytes, 32 characters
    assert normalize_display_name(name) == name


def test_default_name_is_derived_from_device_id() -> None:
    assert default_display_name("ab12cd34ef56") == "Device AB12"
