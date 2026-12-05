"""Шов реестра тулзов: в Phase 2 реестр пуст (D11).

Loop получает реестр через интерфейс и передаёт модели описания тулзов из него. Пока
реестр пуст, модель не получает описаний, а её вызов тулза завершает ход отказом.
Phase 3 заменит пустой реестр исполнением тулзов в песочнице.
"""

from __future__ import annotations

from typing import Any, Protocol

from app.agent.adapters import ToolDefinition


class Tool(Protocol):
    """Тулз: описание для модели и исполнение вызова."""

    definition: ToolDefinition

    async def execute(self, arguments: dict[str, Any]) -> str: ...


class ToolRegistry(Protocol):
    """Реестр тулзов: описания для запроса и поиск по имени."""

    def definitions(self) -> tuple[ToolDefinition, ...]: ...

    def get(self, name: str) -> Tool | None: ...


class EmptyToolRegistry:
    """Пустой реестр: описаний нет, любой вызов тулза неизвестен."""

    def definitions(self) -> tuple[ToolDefinition, ...]:
        return ()

    def get(self, name: str) -> Tool | None:
        return None


EMPTY_TOOL_REGISTRY = EmptyToolRegistry()
