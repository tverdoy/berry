"""Реестр тулзов хода: каталог, политика проекта, набор роли и привязки MCP (v2, D7).

Модуль не импортирует `app.office`, `app.workflow` и `app.coo`: ограничение
ролью передаётся через структурный протокол `ToolRoleScope`, а спецификации
берутся из зарегистрированных провайдеров `ToolProvider` (или явного аргумента `specs`).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.adapters import ToolDefinition
from app.tools.contracts import (
    TOOL_MODE_DISABLED,
    BuiltinTool,
    McpService,
    ToolBinding,
    ToolRoleScope,
    ToolSpec,
)
from app.tools.hooks import registered_tool_specs
from app.tools.policy import CommandRuleSet, effective_policies


class TurnToolRegistry:
    """Реестр тулзов хода: привязки по имени, кэш политик и описания для модели (D3, D7)."""

    __slots__ = ("_bindings", "_command_rules", "_modes")

    def __init__(
        self,
        bindings: Mapping[str, ToolBinding],
        modes: Mapping[str, str],
        command_rules: Mapping[str, CommandRuleSet | None] | None = None,
    ) -> None:
        self._bindings: dict[str, ToolBinding] = dict(bindings)
        self._modes: dict[str, str] = dict(modes)
        self._command_rules: dict[str, CommandRuleSet | None] = (
            dict(command_rules) if command_rules is not None else {}
        )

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

    def command_rules(self, name: str) -> CommandRuleSet | None:
        """Кэшированные правила команд тулза; None — правил нет."""

        return self._command_rules.get(name)

    def names(self) -> tuple[str, ...]:
        """Имена всех тулзов реестра, включая отключённые."""

        return tuple(self._bindings)

    def scope(
        self, *, allowed: Sequence[str] | None = None, exclude: Sequence[str] = ()
    ) -> TurnToolRegistry:
        """Суженный реестр: перечисленные тулзы без исключённых (D9)."""

        excluded = set(exclude)
        if allowed is None:
            kept = [name for name in self._bindings if name not in excluded]
        else:
            wanted = set(allowed)
            kept = [name for name in self._bindings if name in wanted and name not in excluded]
        bindings = {name: self._bindings[name] for name in kept}
        modes = {name: self._modes[name] for name in kept if name in self._modes}
        rules = {name: self._command_rules[name] for name in kept if name in self._command_rules}
        return TurnToolRegistry(bindings, modes, rules)


async def build_registry(
    session: AsyncSession,
    *,
    project_id: uuid.UUID,
    builtins: Mapping[str, BuiltinTool] | None = None,
    mcp: McpService | None = None,
    mcp_bindings: Sequence[ToolBinding] | None = None,
    specs: Sequence[ToolSpec] | None = None,
    role: ToolRoleScope | None = None,
) -> TurnToolRegistry:
    """Собирает реестр хода: провайдеры, режимы проекта за 1 SQL-запрос и привязки MCP."""

    if specs is not None:
        catalog = tuple(specs)
    else:
        provider_specs = registered_tool_specs()
        if provider_specs:
            catalog = provider_specs
        else:
            from app.tools.catalog import CORE_BUILTIN_SPECS

            catalog = CORE_BUILTIN_SPECS
    if role is not None:
        catalog = tuple(spec for spec in catalog if spec.name in role.tool_names)
    resolved_mcp: tuple[ToolBinding, ...] = ()
    if role is None or role.allow_mcp:
        if mcp_bindings is not None:
            resolved_mcp = tuple(mcp_bindings)
        elif mcp is not None:
            resolved_mcp = await mcp.discover(session)
    all_specs = (*catalog, *(binding.spec for binding in resolved_mcp))
    decisions = await effective_policies(
        session,
        project_id=project_id,
        specs=all_specs,
    )
    modes = {name: decision.mode for name, decision in decisions.items()}
    command_rules = {name: decision.command_rules for name, decision in decisions.items()}
    implementations = dict(builtins or {})
    bindings: dict[str, ToolBinding] = {
        spec.name: ToolBinding(spec=spec, builtin=implementations.get(spec.name))
        for spec in catalog
    }
    for binding in resolved_mcp:
        bindings[binding.name] = binding
    return TurnToolRegistry(bindings, modes, command_rules)


def subagent_registry(
    parent: TurnToolRegistry, allowed_tools: Sequence[str] | None = None
) -> TurnToolRegistry:
    """Реестр саб-агента: тулзы родителя без `subagent_spawn` (D9)."""

    from app.tools.builtin.subagent import SUBAGENT_TOOL_NAME

    return parent.scope(allowed=allowed_tools, exclude=(SUBAGENT_TOOL_NAME,))
