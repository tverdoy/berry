"""Общая основа тулзов COO: транзакция вызова и результат для модели (D13).

Тулз COO меняет состояние проекта, а не рабочую копию: песочница ему не нужна, а
изменение публикует событие в той же транзакции (D7, D11). Поэтому у вызова своя
транзакция: исполнитель держит вызов тулза вне транзакции запроса.

Доменный код ошибки COO (`invalid_findings`, `too_many_findings`) попадает в результат
вызова: модель понимает причину по коду, а запись вызова его сохраняет (D3, D13).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.coo.improvements import ERROR_INVALID_ARGUMENTS, coo_code_of
from app.core.db import session_scope
from app.tools.contracts import ToolResult

# Код ошибки слоя тулзов: модель получает его в результате вызова (D3).
ERROR_TOOL_FAILED = "tool_failed"

__all__ = [
    "ERROR_INVALID_ARGUMENTS",
    "ERROR_TOOL_FAILED",
    "coo_session",
    "tool_failure",
    "tool_success",
]


@asynccontextmanager
async def coo_session() -> AsyncIterator[AsyncSession]:
    """Транзакция вызова тулза COO: коммит при успехе, откат при любой ошибке."""

    async with session_scope() as session:
        yield session


def tool_failure(error: BaseException) -> ToolResult:
    """Результат с ошибкой: доменный код COO или код слоя тулзов (D13)."""

    code = coo_code_of(error) or ERROR_TOOL_FAILED
    message = str(error) or "Ошибка вызова тулза COO"
    return ToolResult(content=message, is_error=True, error_code=code)


def tool_success(payload: Mapping[str, Any]) -> ToolResult:
    """Результат вызова: JSON для модели без секретов и без приватных текстов."""

    return ToolResult(content=json.dumps(payload, ensure_ascii=False, default=str))
