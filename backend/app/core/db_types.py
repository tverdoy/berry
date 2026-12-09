"""Пользовательские типы SQLAlchemy для PostgreSQL."""

from __future__ import annotations

from typing import Any

from sqlalchemy.engine.interfaces import Dialect
from sqlalchemy.types import UserDefinedType


class XID8(UserDefinedType[int]):
    """Тип PostgreSQL `xid8` (64-битный монотонный идентификатор транзакции)."""

    cache_ok = True

    def get_col_spec(self, **kw: Any) -> str:
        return "xid8"

    def bind_processor(self, dialect: Dialect) -> Any:
        def process(value: int | str | None) -> str | None:
            if value is None:
                return None
            return str(int(value))

        return process

    def result_processor(self, dialect: Dialect, coltype: Any) -> Any:
        def process(value: int | str | None) -> int | None:
            if value is None:
                return None
            return int(value)

        return process
