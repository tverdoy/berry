"""Шов реестра тулзов: контракт живёт в `app.tools.contracts` (D11).

Модуль оставлен как точка входа для `app.agent`: runtime и цикл хода получают
реестр через него и не знают о слое `app/tools`. Пока реестр хода пуст, модель не
получает описаний тулзов, а её вызов тулза завершает ход отказом (D11 Phase 2).
"""

from __future__ import annotations

from app.tools.contracts import (
    EMPTY_TOOL_REGISTRY,
    ApprovalExpired,
    BuiltinTool,
    EmptyToolRegistry,
    ExecResult,
    GitService,
    McpService,
    SandboxDriver,
    SandboxManager,
    SandboxProcess,
    SandboxRunInfo,
    SandboxSpec,
    SubagentService,
    ToolBinding,
    ToolCallRequest,
    ToolCancelled,
    ToolExecutor,
    ToolOutcome,
    ToolRegistry,
    ToolResult,
    ToolRunContext,
    ToolsError,
    ToolServices,
    ToolSpec,
)

# Прежнее имя тулза в шве: спецификация и исполнение вызова.
Tool = BuiltinTool

__all__ = [
    "EMPTY_TOOL_REGISTRY",
    "ApprovalExpired",
    "BuiltinTool",
    "EmptyToolRegistry",
    "ExecResult",
    "GitService",
    "McpService",
    "SandboxDriver",
    "SandboxManager",
    "SandboxProcess",
    "SandboxRunInfo",
    "SandboxSpec",
    "SubagentService",
    "Tool",
    "ToolBinding",
    "ToolCallRequest",
    "ToolCancelled",
    "ToolExecutor",
    "ToolOutcome",
    "ToolRegistry",
    "ToolResult",
    "ToolRunContext",
    "ToolServices",
    "ToolSpec",
    "ToolsError",
]
