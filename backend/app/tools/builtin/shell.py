"""Тулз исполнения команды в песочнице (D3, D5).

Команда исполняется в контейнере песочницы: у агента нет сети, привилегий и
доступа к секретам. Тулз всегда требует подтверждения человека (D3).

Спецификация тулза объявлена в каталоге (app.tools.catalog): имена аргументов
в реализации и в схеме параметров совпадают (D3).
"""

from __future__ import annotations

from typing import Any

from app.tools.catalog import SHELL_EXEC_SPEC
from app.tools.contracts import (
    ApprovalExpired,
    ExecResult,
    ToolCancelled,
    ToolResult,
    ToolRunContext,
    ToolsError,
)

SHELL_EXEC_TOOL_NAME = SHELL_EXEC_SPEC.name

# Код ошибки команды с ненулевым кодом выхода.
ERROR_EXEC_FAILED = "sandbox_exec_failed"
# Код ошибки недоступной песочницы.
ERROR_SANDBOX_UNAVAILABLE = "sandbox_unavailable"
# Код ошибки некорректных аргументов.
ERROR_INVALID_ARGUMENTS = "invalid_arguments"


def format_output(result: ExecResult) -> str:
    """Текст результата команды: stdout и stderr, при ошибке — код выхода."""

    parts = [part for part in (result.stdout, result.stderr) if part]
    output = "\n".join(parts).strip()
    if result.exit_code != 0:
        return f"Код выхода: {result.exit_code}\n{output}".strip()
    return output


class ShellExecTool:
    """Исполнение команды в песочнице: аргументы command и timeout_seconds."""

    name = SHELL_EXEC_TOOL_NAME
    spec = SHELL_EXEC_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Исполняет команду и возвращает вывод агенту."""

        sandbox = ctx.services.sandbox
        if sandbox is None:
            return ToolResult(
                content="Песочница недоступна в этом ходе",
                is_error=True,
                error_code=ERROR_SANDBOX_UNAVAILABLE,
            )
        command = str(arguments.get("command", "")).strip()
        if not command:
            return ToolResult(
                content="Команда не указана",
                is_error=True,
                error_code=ERROR_INVALID_ARGUMENTS,
            )
        timeout = arguments.get("timeout_seconds")
        try:
            result = await sandbox.exec(
                ctx,
                command,
                timeout_seconds=float(timeout) if timeout is not None else None,
            )
        except (ToolCancelled, ApprovalExpired):
            raise
        except ToolsError as exc:
            return ToolResult(content=exc.message, is_error=True, error_code=exc.code)
        output = format_output(result)
        if result.exit_code != 0:
            return ToolResult(content=output, is_error=True, error_code=ERROR_EXEC_FAILED)
        return ToolResult(content=output)
