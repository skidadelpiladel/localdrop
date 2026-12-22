"""WebSocket message parsing."""

from __future__ import annotations

import json

import pytest

from localdrop.errors import WS_CLOSE_MESSAGE_TOO_BIG, WS_CLOSE_POLICY_VIOLATION, ProtocolError
from localdrop.websocket.protocol import Ping, Pong, Rename, parse_client_message


def test_parses_ping() -> None:
    assert parse_client_message('{"type":"ping"}', max_bytes=1024) == Ping()


def test_parses_pong() -> None:
    assert parse_client_message('{"type":"pong"}', max_bytes=1024) == Pong()


def test_parses_rename() -> None:
    message = parse_client_message('{"type":"rename","name":"Kitchen PC"}', max_bytes=1024)
    assert message == Rename(name="Kitchen PC")


def test_ping_is_rejected_for_empty_object() -> None:
    with pytest.raises(ProtocolError) as info:
        parse_client_message("{}", max_bytes=1024)
    assert info.value.code == "missing_type"
    assert info.value.close_code == WS_CLOSE_POLICY_VIOLATION


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "not json",
        "{",
        "null",
        "[]",
        '"string"',
        "123",
        '{"type": 5}',
        '{"type": "shutdown"}',
        '{"type": "constructor"}',
        '{"type": "rename"}',
        '{"type": "rename", "name": 7}',
        '{"type": "rename", "name": null}',
        '{"type": "rename", "name": ["x"]}',
    ],
)
def test_rejects_malformed_messages(raw: str) -> None:
    with pytest.raises(ProtocolError):
        parse_client_message(raw, max_bytes=1024)


def test_rejects_non_finite_json_constants() -> None:
    for constant in ("NaN", "Infinity", "-Infinity"):
        raw = '{"type":"rename","name":' + constant + "}"
        with pytest.raises(ProtocolError) as info:
            parse_client_message(raw, max_bytes=1024)
        assert info.value.code == "invalid_json"


def test_oversized_message_reports_its_own_close_code() -> None:
    raw = json.dumps({"type": "rename", "name": "x" * 500})
    with pytest.raises(ProtocolError) as info:
        parse_client_message(raw, max_bytes=256)
    assert info.value.code == "message_too_large"
    assert info.value.close_code == WS_CLOSE_MESSAGE_TOO_BIG


def test_size_is_measured_in_utf8_bytes() -> None:
    raw = json.dumps({"type": "rename", "name": "é" * 100}, ensure_ascii=False)
    # 130 characters, 230 bytes: accepted by a character limit, rejected by a byte limit.
    assert len(raw) == 130
    assert len(raw.encode("utf-8")) == 230
    with pytest.raises(ProtocolError):
        parse_client_message(raw, max_bytes=200)


def test_deeply_nested_json_does_not_crash() -> None:
    raw = "[" * 5000 + "]" * 5000
    with pytest.raises(ProtocolError):
        parse_client_message(raw, max_bytes=100_000)
