"""Саб-агенты: урезанный реестр тулзов и разбор аргументов порождения (D9)."""

from __future__ import annotations

from app.agent.subagents.runner import (
    SUBAGENT_TOOL_NAME,
    _allowed_tools,
    build_subagent_registry,
)
from app.tools.builtin.subagent import SUBAGENT_SPEC, SubagentSpawnTool

from tests.agent_tool_helpers import FakeRegistry, FakeTool


def _parent_registry() -> FakeRegistry:
    return FakeRegistry(
        [
            FakeTool(name=SUBAGENT_TOOL_NAME, spec=SUBAGENT_SPEC, builtin=SubagentSpawnTool()),
            FakeTool(name="fs_read"),
            FakeTool(name="fs_write"),
        ]
    )


def test_subagent_registry_excludes_spawn_tool() -> None:
    """Глубина 1: саб-агент не может породить ещё одного саб-агента (D9)."""

    registry = build_subagent_registry(_parent_registry())

    assert [item.name for item in registry.definitions()] == ["fs_read", "fs_write"]
    assert registry.get(SUBAGENT_TOOL_NAME) is None


def test_subagent_registry_keeps_parent_tools_without_allowed_list() -> None:
    """Без списка разрешённых саб-агент получает тулзы родителя (D9)."""

    registry = build_subagent_registry(_parent_registry(), allowed=None)

    assert [item.name for item in registry.definitions()] == ["fs_read", "fs_write"]


def test_subagent_registry_narrows_to_allowed_tools() -> None:
    """Список разрешённых сужает реестр саб-агента (D9)."""

    registry = build_subagent_registry(_parent_registry(), allowed=["fs_read"])

    assert [item.name for item in registry.definitions()] == ["fs_read"]
    assert registry.get("fs_write") is None


def test_subagent_registry_ignores_unknown_allowed_tools() -> None:
    """Тулз, которого нет у родителя, в реестр саб-агента не попадает."""

    registry = build_subagent_registry(_parent_registry(), allowed=["fs_read", "shell_exec"])

    assert [item.name for item in registry.definitions()] == ["fs_read"]


def test_allowed_tools_parsing() -> None:
    """Аргумент allowed_tools: список строк, обрезка лишнего, неверный тип."""

    assert _allowed_tools({}) is None
    assert _allowed_tools({"allowed_tools": None}) is None
    assert _allowed_tools({"allowed_tools": [" fs_read ", "", 7]}) == ["fs_read"]
    assert _allowed_tools({"allowed_tools": "fs_read"}) == []
