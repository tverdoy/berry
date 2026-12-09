"""Unit-тесты композитного курсора `(txid, seq)` и ASCII-валидации `Last-Event-ID`."""

from __future__ import annotations

import pytest
from app.events.cursor import ZERO_CURSOR, EventCursor, parse_ascii_int


def test_event_cursor_format_and_ordering() -> None:
    first = EventCursor(txid=100, seq=2)
    second = EventCursor(txid=101, seq=1)

    assert first.format() == "100:2"
    assert first < second
    assert ZERO_CURSOR < first


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0:0", EventCursor(0, 0)),
        ("12345:67", EventCursor(12345, 67)),
        (" 42:99 ", EventCursor(42, 99)),
    ],
)
def test_event_cursor_parse_valid_ascii(raw: str, expected: EventCursor) -> None:
    assert EventCursor.parse(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "latest",
        "123",
        "1:2:3",
        "-1:2",
        "1:-2",
        "²:1",
        "1:²",
        "٢٣:45",
        "abc:def",
        "1 : 2",
    ],
)
def test_event_cursor_parse_rejects_invalid_and_non_ascii(raw: str) -> None:
    assert EventCursor.parse(raw) is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0", 0),
        ("42", 42),
        (" 999999 ", 999999),
    ],
)
def test_parse_ascii_int_valid(raw: str, expected: int) -> None:
    assert parse_ascii_int(raw) == expected


@pytest.mark.parametrize("raw", ["", "-1", "²", "٢٣", "12:34", "abc", "1.5"])
def test_parse_ascii_int_rejects_non_ascii_and_garbage(raw: str) -> None:
    assert parse_ascii_int(raw) is None
