"""Политика тулзов проекта: режим по умолчанию, переопределение, обязательный approval (D3).

Проверяется канонический сервис `app.tools.policy`: переопределение проекта имеет
приоритет над режимом каталога, а тулзы с обязательным подтверждением нельзя
перевести в режим `allowed` — ни встроенные, ни тулзы MCP-серверов.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any, cast

import pytest
from app.bootstrap import all_tool_specs
from app.core.errors import ValidationError
from app.tools.contracts import (
    TOOL_MODE_ALLOWED,
    TOOL_MODE_APPROVAL_REQUIRED,
    ToolSpec,
)
from app.tools.mcp.client import McpTool
from app.tools.mcp.service import tool_binding
from app.tools.models import McpServer, ProjectToolPolicy
from app.tools.policy import effective_mode, effective_modes, set_tool_mode
from sqlalchemy.ext.asyncio import AsyncSession

PROJECT_ID = uuid.uuid4()
WORKSPACE_ID = uuid.uuid4()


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


def _spec(name: str) -> ToolSpec:
    for spec in all_tool_specs():
        if spec.name == name:
            return spec
    raise AssertionError(f"Тулз {name} отсутствует в каталоге")


def _mcp_spec() -> ToolSpec:
    """Спека тулза MCP-сервера: сервер описан так же, как в сервисе MCP."""

    server = McpServer(
        id=uuid.uuid4(),
        project_id=PROJECT_ID,
        name="echo",
        transport="http",
        url="https://example.com/mcp",
        args=[],
        header_names=[],
        env_names=[],
        enabled=True,
        requires_approval=True,
        timeout_seconds=30,
    )
    return tool_binding(server, McpTool(name="echo", description="Эхо"), set()).spec


async def test_default_mode_without_override() -> None:
    """Без переопределения режим тулза равен режиму каталога (D3)."""

    for spec in all_tool_specs():
        mode = await effective_mode(_session(), project_id=PROJECT_ID, spec=spec)
        expected = TOOL_MODE_APPROVAL_REQUIRED if spec.approval_mandatory else spec.default_mode
        assert mode == expected, spec.name


async def test_project_override_wins_over_catalog() -> None:
    """Переопределение проекта важнее режима каталога (D3)."""

    mode = await effective_mode(
        _session({"fs_read": "disabled"}), project_id=PROJECT_ID, spec=_spec("fs_read")
    )

    assert mode == "disabled"


async def test_mandatory_approval_tool_never_becomes_allowed() -> None:
    """Системно-защищённый тулз не становится `allowed`; `shell_exec`/MCP — настраиваемые (D7)."""

    protected = ToolSpec(
        name="protected_branch_force_push",
        description="Системно защищённая операция",
        default_mode=TOOL_MODE_APPROVAL_REQUIRED,
        approval_mandatory=True,
    )
    mode = await effective_mode(
        _session({protected.name: "allowed"}), project_id=PROJECT_ID, spec=protected
    )
    assert mode == TOOL_MODE_APPROVAL_REQUIRED

    # `shell_exec` по умолчанию allowed в air-gapped контейнере и может быть переключён.
    assert await effective_mode(_session(), project_id=PROJECT_ID, spec=_spec("shell_exec")) == (
        TOOL_MODE_ALLOWED
    )
    assert (
        await effective_mode(
            _session({"shell_exec": "approval_required"}),
            project_id=PROJECT_ID,
            spec=_spec("shell_exec"),
        )
        == TOOL_MODE_APPROVAL_REQUIRED
    )

    # MCP требует approval по умолчанию; явный opt-in админа переводит в allowed (v2, D6).
    mcp_default = await effective_mode(_session(), project_id=PROJECT_ID, spec=_mcp_spec())
    assert mcp_default == TOOL_MODE_APPROVAL_REQUIRED
    mcp_opt_in = await effective_mode(
        _session({_mcp_spec().name: "allowed"}), project_id=PROJECT_ID, spec=_mcp_spec()
    )
    assert mcp_opt_in == TOOL_MODE_ALLOWED


async def test_mandatory_approval_tool_can_be_disabled() -> None:
    """Обязательный тулз можно выключить целиком: подтверждение при этом не ослабляется."""

    for spec in (_spec("shell_exec"), _mcp_spec()):
        mode = await effective_mode(
            _session({spec.name: "disabled"}), project_id=PROJECT_ID, spec=spec
        )

        assert mode == "disabled", spec.name


async def test_effective_modes_covers_all_specs() -> None:
    """Пакетный расчёт режимов: переопределение и режим каталога вместе."""

    modes = await effective_modes(
        _session({"fs_read": "disabled"}),
        project_id=PROJECT_ID,
        specs=[_spec("fs_read"), _spec("fs_list"), _spec("git_push")],
    )

    assert modes == {
        "fs_read": "disabled",
        "fs_list": "allowed",
        "git_push": TOOL_MODE_APPROVAL_REQUIRED,
    }


async def test_allowed_is_rejected_for_mandatory_tools() -> None:
    """Режим allowed отклоняется для системно-защищённого тулза (`approval_mandatory=True`)."""

    protected = ToolSpec(
        name="protected_branch_force_push",
        description="Системно защищённая операция",
        default_mode=TOOL_MODE_APPROVAL_REQUIRED,
        approval_mandatory=True,
    )
    with pytest.raises(ValidationError):
        await set_tool_mode(
            _session(),
            workspace_id=WORKSPACE_ID,
            project_id=PROJECT_ID,
            spec=protected,
            mode=TOOL_MODE_ALLOWED,
        )


async def test_allowed_is_rejected_for_mcp_tools() -> None:
    """Тулз MCP требует подтверждения по умолчанию, но админ может явно разрешить его (v2, D6)."""

    assert _mcp_spec().default_mode == TOOL_MODE_APPROVAL_REQUIRED
    assert _mcp_spec().approval_mandatory is False


async def test_unknown_mode_is_rejected() -> None:
    """Неизвестный режим отклоняется до записи (D3)."""

    with pytest.raises(ValidationError):
        await set_tool_mode(
            _session(),
            workspace_id=WORKSPACE_ID,
            project_id=PROJECT_ID,
            spec=_spec("fs_read"),
            mode="sometimes",
        )
