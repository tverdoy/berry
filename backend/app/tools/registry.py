"""Реестр тулзов хода: каталог, политика проекта, набор роли и привязки MCP (D3, D8).

Реестр отвечает на два вопроса хода: какие тулзы показать модели и какой тулз
исполнить по имени. Отключённый тулз модели не предлагается, но остаётся
известным реестру: вызов отключённого тулза даёт `tool_disabled`, а не
`tool_not_found` (D3). Тулз вне набора роли в реестр не попадает вовсе: его вызов
даёт `tool_not_found` (D2).

Реализации встроенных тулзов приходят снаружи: сборка хода знает объекты,
исполняющие файловые тулзы, команды и git, и передаёт отображение имя →
реализация. Саб-агент получает урезанный реестр: тулзы родителя без
`subagent_spawn`, а при заданных `allowed_tools` — только перечисленные (D9).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.adapters import ToolDefinition
from app.office.contracts import RoleContext
from app.tools.contracts import (
    TOOL_MODE_DISABLED,
    BuiltinTool,
    McpService,
    ToolBinding,
    ToolSpec,
)
from app.tools.policy import effective_modes


class TurnToolRegistry:
    """Реестр тулзов хода: привязки по имени и описания для модели (D3).

    В реестре лежат все известные тулзы, включая отключённые: отключение
    убирает тулз из описаний для модели, но не из реестра.
    """

    __slots__ = ("_bindings", "_modes")

    def __init__(self, bindings: Mapping[str, ToolBinding], modes: Mapping[str, str]) -> None:
        self._bindings: dict[str, ToolBinding] = dict(bindings)
        self._modes: dict[str, str] = dict(modes)

    def definitions(self) -> tuple[ToolDefinition, ...]:
        """Описания тулзов для запроса к модели: без отключённых (D3)."""

        return tuple(
            binding.definition()
            for name, binding in self._bindings.items()
            if self._modes.get(name) != TOOL_MODE_DISABLED
        )

    def get(self, name: str) -> ToolBinding | None:
        """Привязка тулза по имени; None — такого тулза в реестре нет."""

        return self._bindings.get(name)

    def mode(self, name: str) -> str | None:
        """Эффективный режим тулза в реестре; None — такого тулза нет."""

        return self._modes.get(name)

    def names(self) -> tuple[str, ...]:
        """Имена всех тулзов реестра, включая отключённые."""

        return tuple(self._bindings)

    def scope(
        self, *, allowed: Sequence[str] | None = None, exclude: Sequence[str] = ()
    ) -> TurnToolRegistry:
        """Суженный реестр: перечисленные тулзы без исключённых (D9).

        Пустой список `allowed` — пустой реестр: набор сужается до явно
        перечисленных тулзов, а не до «всех, кроме».
        """

        excluded = set(exclude)
        if allowed is None:
            kept = [name for name in self._bindings if name not in excluded]
        else:
            wanted = set(allowed)
            kept = [name for name in self._bindings if name in wanted and name not in excluded]
        bindings = {name: self._bindings[name] for name in kept}
        modes = {name: self._modes[name] for name in kept if name in self._modes}
        return TurnToolRegistry(bindings, modes)


async def build_registry(
    session: AsyncSession,
    *,
    project_id: uuid.UUID,
    builtins: Mapping[str, BuiltinTool] | None = None,
    mcp: McpService | None = None,
    mcp_bindings: Sequence[ToolBinding] | None = None,
    specs: Sequence[ToolSpec] | None = None,
    role: RoleContext | None = None,
) -> TurnToolRegistry:
    """Собирает реестр хода: каталог, режимы проекта и привязки MCP (D3, D8, D11).

    Режимы тулзов берутся из политики проекта, привязки MCP — из обнаружения
    серверов (или заранее собранных вне транзакции БД `mcp_bindings`): недоступный
    сервер пропускается, ход продолжается (D8).

    Контекст роли сужает реестр до набора тулзов роли: тулз вне набора в реестр не
    попадает, и вызов такого тулза получает `tool_not_found`. Тулзы MCP-серверов
    попадают в реестр только при доступе роли к MCP (D2, D4).
    """

    # Каталог импортируется здесь: он описывает саб-агента, а тот тянет за собой
    # рантайм хода, и импорт на уровне модуля замкнул бы круг импортов.
    from app.tools.catalog import BUILTIN_SPECS

    catalog = tuple(specs) if specs is not None else BUILTIN_SPECS
    if role is not None:
        catalog = tuple(spec for spec in catalog if spec.name in role.tool_names)
    resolved_mcp: tuple[ToolBinding, ...] = ()
    if role is None or role.allow_mcp:
        if mcp_bindings is not None:
            resolved_mcp = tuple(mcp_bindings)
        elif mcp is not None:
            resolved_mcp = await mcp.discover(session)
    modes = await effective_modes(
        session,
        project_id=project_id,
        specs=(*catalog, *(binding.spec for binding in resolved_mcp)),
    )
    implementations = dict(builtins or {})
    bindings: dict[str, ToolBinding] = {
        spec.name: ToolBinding(spec=spec, builtin=implementations.get(spec.name))
        for spec in catalog
    }
    for binding in resolved_mcp:
        bindings[binding.name] = binding
    return TurnToolRegistry(bindings, modes)


def subagent_registry(
    parent: TurnToolRegistry, allowed_tools: Sequence[str] | None = None
) -> TurnToolRegistry:
    """Реестр саб-агента: тулзы родителя без `subagent_spawn` (D9).

    Глубина вложенного порождения — 1: `subagent_spawn` не попадает в реестр
    саб-агента, даже если модель перечислила его в `allowed_tools`.
    """

    from app.tools.builtin.subagent import SUBAGENT_TOOL_NAME

    return parent.scope(allowed=allowed_tools, exclude=(SUBAGENT_TOOL_NAME,))
