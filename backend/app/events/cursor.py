"""Составной курсор журнала событий `(txid, seq)` и строгая ASCII-валидация (v2, D10)."""

from __future__ import annotations

import re
from dataclasses import dataclass

ASCII_DIGITS_RE = re.compile(r"^[0-9]+$")
ASCII_COMPOSITE_CURSOR_RE = re.compile(r"^[0-9]+:[0-9]+$")


@dataclass(frozen=True, slots=True, order=True)
class EventCursor:
    """Монотонный составной курсор журнала событий `(txid, seq)`."""

    txid: int
    seq: int

    def format(self) -> str:
        """Сериализует курсор в канонический формат `<txid>:<seq>`."""

        return f"{self.txid}:{self.seq}"

    @classmethod
    def parse(cls, raw: str) -> EventCursor | None:
        """Разбирает композитный курсор `<txid>:<seq>` только из ASCII-цифр."""

        value = raw.strip()
        if not ASCII_COMPOSITE_CURSOR_RE.fullmatch(value):
            return None
        txid_part, seq_part = value.split(":", 1)
        return cls(txid=int(txid_part), seq=int(seq_part))


ZERO_CURSOR = EventCursor(txid=0, seq=0)


def parse_ascii_int(raw: str) -> int | None:
    """Разбирает неотрицательное целое число строго из ASCII-цифр `[0-9]+`.

    В отличие от `str.isdigit()`, отклоняет надстрочные символы (`²`) и не-ASCII цифры.
    """

    value = raw.strip()
    if not ASCII_DIGITS_RE.fullmatch(value):
        return None
    return int(value)
