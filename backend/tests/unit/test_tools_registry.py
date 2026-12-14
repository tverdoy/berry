"""Реестр хода: отключённый тулз скрыт от модели, но известен реестру (D3, D9).

Проверяется сборка реестра из каталога, политики проекта и привязок MCP, сужение
реестра до набора тулзов роли и доступ роли к MCP, а также область саб-агента: тулзы
родителя без `subagent_spawn` и только перечисленные при заданных `allowed_tools`.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any, cast

from app.office.contracts import RoleContext
from app.office.roles import (
    ROLE_ANALYST,
    ROLE_CEO,
    ROLE_COO,
    ROLE_DEVELOPER,
    ROLE_TEAM_LEAD,
    ROLE_TESTER,
    get_role,
)
from app.tools.contracts import (
    TOOL_KIND_MCP,
    TOOL_MODE_ALLOWED,
    TOOL_MODE_APPROVAL_REQUIRED,
    ToolBinding,
    ToolResult,
    ToolRunContext,
    ToolSpec,
)
from app.tools.models import ProjectToolPolicy
from app.tools.registry import TurnToolRegistry, build_registry, subagent_registry
from sqlalchemy.ext.asyncio import AsyncSession

PROJECT_ID = uuid.uuid4()


class FakeScalars:
    """Строки результата запроса политик."""

    def __init__(self, policies: list[ProjectToolPolicy]) -> None:
        self._policies = policies

    def all(self) -> list[ProjectToolPolicy]:
        return list(self._policies)


class FakeResult:
    """Результат запроса политики: одна строка или их список."""

    def __init__(self, policies: list[ProjectToolPolicy]) -> None:
        self._policies = policies

    def scalar_one_or_none(self) -> ProjectToolPolicy | None:
        return self._policies[0] if self._policies else None

    def scalars(self) -> FakeScalars:
        return FakeScalars(self._policies)


class FakeSession:
    """Сессия под тест: отдаёт заранее заданные режимы тулзов."""

    def __init__(self, modes: Mapping[str, str] | None = None) -> None:
        self._modes = dict(modes or {})

    async def execute(self, statement: Any) -> FakeResult:
        names = _tool_names(statement.compile().params)
        found = [
            ProjectToolPolicy(project_id=PROJECT_ID, tool_name=name, mode=mode)
            for name, mode in self._modes.items()
            if name in names
        ]
        return FakeResult(found)


def _tool_names(params: Mapping[str, Any]) -> list[str]:
    """Имена тулзов из параметров скомпилированного запроса."""

    names: list[str] = []
    for key, value in params.items():
        if not key.startswith("tool_name"):
            continue
        if isinstance(value, (list, tuple)):
            names.extend(str(item) for item in value)
        else:
            names.append(str(value))
    return names


def _session(modes: Mapping[str, str] | None = None) -> AsyncSession:
    """Сессия под тест в виде сессии SQLAlchemy."""

    return cast(AsyncSession, FakeSession(modes))


class FakeBuiltin:
    """Встроенный тулз под тест: возвращает заранее заданный результат."""

    def __init__(self, spec: ToolSpec) -> None:
        self.name = spec.name
        self.spec = spec

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        return ToolResult(content="результат тулза")


class FakeMcpService:
    """MCP-сервис под тест: отдаёт одну привязку тулза сервера."""

    def __init__(self, binding: ToolBinding) -> None:
        self._binding = binding
        self.discovered = 0

    async def discover(self, session: AsyncSession) -> tuple[ToolBinding, ...]:
        self.discovered += 1
        return (self._binding,)

    async def call(
        self, binding: ToolBinding, arguments: dict[str, Any], ctx: ToolRunContext
    ) -> ToolResult:
        return ToolResult(content="результат MCP-тулза")

    async def aclose(self) -> None:
        return None


def _mcp_binding() -> ToolBinding:
    """Привязка тулза MCP-сервера: имя с префиксом сервера, обязательный approval."""

    spec = ToolSpec(
        name="mcp__echo__echo",
        description="Эхо",
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        kind=TOOL_KIND_MCP,
        default_mode=TOOL_MODE_APPROVAL_REQUIRED,
        approval_mandatory=True,
    )
    return ToolBinding(spec=spec, mcp_server_id=uuid.uuid4(), mcp_tool_name="echo")


def _names(registry: TurnToolRegistry) -> set[str]:
    """Имена тулзов в описаниях для модели."""

    return {definition.name for definition in registry.definitions()}


def _role(role_key: str) -> RoleContext:
    """Контекст роли офиса по ключу каталога ролей (D2)."""

    definition = get_role(role_key)
    assert definition is not None, f"Роли {role_key} нет в каталоге"
    return definition.to_context()


def _role_tools(role_key: str) -> frozenset[str]:
    """Набор тулзов роли по ключу каталога ролей (D2)."""

    return _role(role_key).tool_names


async def test_definitions_contain_builtin_tools() -> None:
    """Реестр хода предлагает модели тулзы каталога (D3)."""

    registry = await build_registry(_session(), project_id=PROJECT_ID)

    names = _names(registry)
    assert "fs_read" in names
    assert "shell_exec" in names
    assert "subagent_spawn" in names


async def test_disabled_tool_is_hidden_but_still_known() -> None:
    """Отключённый тулз не предлагается модели, но остаётся в реестре (D3)."""

    registry = await build_registry(_session({"fs_read": "disabled"}), project_id=PROJECT_ID)

    assert "fs_read" not in _names(registry)
    binding = registry.get("fs_read")
    assert binding is not None
    assert binding.name == "fs_read"
    assert registry.mode("fs_read") == "disabled"


async def test_unknown_tool_has_no_binding() -> None:
    """Неизвестное имя — тулза в реестре нет."""

    registry = await build_registry(_session(), project_id=PROJECT_ID)

    assert registry.get("no_such_tool") is None


async def test_mcp_bindings_are_included() -> None:
    """Привязки MCP-серверов входят в реестр хода (D8)."""

    binding = _mcp_binding()
    registry = await build_registry(_session(), project_id=PROJECT_ID, mcp=FakeMcpService(binding))

    assert "mcp__echo__echo" in _names(registry)
    found = registry.get("mcp__echo__echo")
    assert found is not None
    assert found.mcp_server_id == binding.mcp_server_id
    assert registry.mode("mcp__echo__echo") == TOOL_MODE_APPROVAL_REQUIRED


async def test_builtin_implementations_are_bound() -> None:
    """Реализации встроенных тулзов приходят снаружи и попадают в привязку."""

    spec = ToolSpec(name="fs_read", description="Чтение файла")
    implementation = FakeBuiltin(spec)

    registry = await build_registry(
        _session(), project_id=PROJECT_ID, builtins={"fs_read": implementation}
    )

    binding = registry.get("fs_read")
    assert binding is not None
    assert binding.builtin is implementation


async def test_subagent_scope_drops_subagent_spawn() -> None:
    """Реестр саб-агента: тулзы родителя без порождения саб-агентов (D9)."""

    parent = await build_registry(_session(), project_id=PROJECT_ID)

    child = subagent_registry(parent)

    names = _names(child)
    assert "subagent_spawn" not in names
    assert "fs_read" in names
    assert "shell_exec" in names


async def test_subagent_scope_keeps_only_allowed_tools() -> None:
    """При заданных allowed_tools реестр саб-агента сужается до них (D9)."""

    parent = await build_registry(_session(), project_id=PROJECT_ID)

    child = subagent_registry(parent, ["fs_read"])

    assert _names(child) == {"fs_read"}


async def test_subagent_scope_excludes_spawn_even_when_allowed() -> None:
    """Вложенное порождение запрещено: subagent_spawn исключён всегда (D9)."""

    parent = await build_registry(_session(), project_id=PROJECT_ID)

    child = subagent_registry(parent, ["fs_read", "subagent_spawn"])

    assert _names(child) == {"fs_read"}


async def test_registry_is_limited_to_role_tool_set() -> None:
    """Реестр роли содержит только тулзы набора роли (D2, D4)."""

    registry = await build_registry(_session(), project_id=PROJECT_ID, role=_role(ROLE_CEO))

    assert _names(registry) == set(_role_tools(ROLE_CEO))
    assert "shell_exec" not in _names(registry)


async def test_assistant_role_set_has_no_sandbox_tools() -> None:
    """Набор ассистента (`coordinator`/`ceo`): тулзы офиса + read-only репо без записи/shell."""

    registry = await build_registry(_session(), project_id=PROJECT_ID, role=_role(ROLE_CEO))

    names = _names(registry)
    assert {"task_create", "task_comment", "handoff", "artifact_list", "open_surface"} <= names
    assert {"read_file", "grep_search", "glob_files", "git_status", "git_diff", "git_log"} <= names
    assert not names & {
        "edit_file",
        "write_file",
        "fs_write",
        "shell_exec",
        "git_commit",
        "subagent_spawn",
    }


async def test_tool_outside_role_set_is_unknown_to_registry() -> None:
    """Тулз вне набора роли в реестре отсутствует: вызов получит tool_not_found (D2)."""

    registry = await build_registry(_session(), project_id=PROJECT_ID, role=_role(ROLE_CEO))

    assert registry.get("shell_exec") is None
    assert registry.get("write_file") is None


async def test_role_registry_keeps_role_tools_without_implementation() -> None:
    """Тулз офиса без исполнителя в реестре роли есть: он привязан, но не реализован (D7)."""

    registry = await build_registry(_session(), project_id=PROJECT_ID, role=_role(ROLE_CEO))

    binding = registry.get("handoff")
    assert binding is not None
    assert binding.builtin is None


async def test_mcp_tools_are_absent_for_role_without_mcp_access() -> None:
    """Роль без доступа к MCP не получает тулзы MCP-серверов (D2)."""

    mcp = FakeMcpService(_mcp_binding())
    registry = await build_registry(
        _session(), project_id=PROJECT_ID, mcp=mcp, role=_role(ROLE_CEO)
    )

    assert "mcp__echo__echo" not in _names(registry)
    assert registry.get("mcp__echo__echo") is None


async def test_mcp_is_not_discovered_for_role_without_mcp_access() -> None:
    """Роль без доступа к MCP не поднимает серверы: обнаружения не было (D2, D8)."""

    mcp = FakeMcpService(_mcp_binding())
    await build_registry(_session(), project_id=PROJECT_ID, mcp=mcp, role=_role(ROLE_CEO))

    assert mcp.discovered == 0


async def test_mcp_tools_are_present_for_role_with_mcp_access() -> None:
    """Роль с доступом к MCP получает тулзы серверов в реестр (D2)."""

    mcp = FakeMcpService(_mcp_binding())
    registry = await build_registry(
        _session(), project_id=PROJECT_ID, mcp=mcp, role=_role(ROLE_DEVELOPER)
    )

    assert "mcp__echo__echo" in _names(registry)
    assert mcp.discovered == 1


async def test_team_lead_registry_contains_planning_tool() -> None:
    """Набор роли team_lead содержит тулз планирования (D6)."""

    registry = await build_registry(_session(), project_id=PROJECT_ID, role=_role(ROLE_TEAM_LEAD))

    assert "workflow_plan" in _names(registry)
    binding = registry.get("workflow_plan")
    assert binding is not None
    assert binding.builtin is None


async def test_planning_tool_is_absent_for_role_without_it() -> None:
    """Роль без права планирования не получает тулз: вызов даст tool_not_found (D6)."""

    registry = await build_registry(_session(), project_id=PROJECT_ID, role=_role(ROLE_ANALYST))

    assert registry.get("workflow_plan") is None
    assert "workflow_plan" not in _names(registry)


async def test_coo_role_registry_contains_imp_create() -> None:
    """У роли COO в реестре хода есть тулз создания предложения (D12, D13)."""

    registry = await build_registry(_session(), project_id=PROJECT_ID, role=_role(ROLE_COO))

    assert "imp_create" in _names(registry)
    binding = registry.get("imp_create")
    assert binding is not None
    assert binding.spec.default_mode == TOOL_MODE_ALLOWED
    assert binding.spec.requires_sandbox is False


async def test_imp_create_is_absent_for_roles_without_it() -> None:
    """У ролей без права тулза в реестре нет: вызов получит tool_not_found (D2, D12)."""

    for role_key in (ROLE_CEO, ROLE_TEAM_LEAD, ROLE_ANALYST, ROLE_DEVELOPER, ROLE_TESTER):
        registry = await build_registry(_session(), project_id=PROJECT_ID, role=_role(role_key))

        assert "imp_create" not in _names(registry), role_key
        assert registry.get("imp_create") is None, role_key


async def test_subagent_scope_of_role_registry_is_role_set_without_spawn() -> None:
    """Реестр саб-агента роли: набор роли без порождения саб-агентов (D2, D9)."""

    parent = await build_registry(_session(), project_id=PROJECT_ID, role=_role(ROLE_DEVELOPER))

    child = subagent_registry(parent)

    names = _names(child)
    assert names == set(_role_tools(ROLE_DEVELOPER)) - {"subagent_spawn"}
    assert "shell_exec" in names
    assert "subagent_spawn" not in names
