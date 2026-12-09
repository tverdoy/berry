"""Тулз исполнения команды в изолированной песочнице v2 (D4, D7).

Команда исполняется в контейнере песочницы без сети и секретов:
- поддерживает `command`, опциональный `cwd` и `timeout_seconds` (1..600с);
- при наличии `berry-sandbox-agent` стримит отредактированные чанки в
  `STREAM_TOOL_OUTPUT_CHUNK` и применяет head+tail усечение;
- разделяет `stdout` и `stderr` и никогда не обрезает вывод молча.
"""

from __future__ import annotations

import shlex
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
from app.tools.sandbox.agent_client import (
    DEFAULT_SHELL_MAX_OUTPUT_BYTES,
    DEFAULT_SHELL_TIMEOUT_SECONDS,
    MAX_SHELL_TIMEOUT_SECONDS,
    MIN_SHELL_TIMEOUT_SECONDS,
    SandboxAgentClient,
    validate_workspace_relative_path,
)

SHELL_EXEC_TOOL_NAME = SHELL_EXEC_SPEC.name

ERROR_EXEC_FAILED = "sandbox_exec_failed"
ERROR_SANDBOX_UNAVAILABLE = "sandbox_unavailable"
ERROR_INVALID_ARGUMENTS = "invalid_arguments"


def format_output(result: ExecResult) -> str:
    """Форматирует вывод команды с раздельными `stdout`/`stderr` и кодом выхода."""

    sections: list[str] = []
    stdout = result.stdout.strip("\n")
    stderr = result.stderr.strip("\n")
    if stdout and stderr:
        sections.append(f"[stdout]\n{stdout}")
        sections.append(f"[stderr]\n{stderr}")
    elif stdout:
        sections.append(stdout)
    elif stderr:
        sections.append(f"[stderr]\n{stderr}")
    output = "\n".join(sections).strip()
    if result.exit_code != 0:
        header = f"Код выхода: {result.exit_code}"
        return f"{header}\n{output}".strip()
    return output


def format_agent_shell_output(
    *,
    exit_code: int,
    stdout: str,
    stderr: str,
    truncated: bool,
    omitted_bytes: int,
    timed_out: bool,
) -> str:
    """Форматирует структурированный результат `berry-sandbox-agent` с явным маркером усечения."""

    base = format_output(
        ExecResult(exit_code=exit_code, stdout=stdout, stderr=stderr, truncated=truncated)
    )
    notes: list[str] = []
    if timed_out:
        notes.append("[timed out]")
    if truncated and "[... omitted" not in base:
        notes.append(f"[... truncated: omitted {omitted_bytes} bytes ...]")
    if notes:
        suffix = "\n".join(notes)
        return f"{base}\n{suffix}".strip()
    return base


class ShellExecTool:
    """Исполнение команды в песочнице: `command`, `cwd`, `timeout_seconds` (1..600с)."""

    name = SHELL_EXEC_TOOL_NAME
    spec = SHELL_EXEC_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Исполняет команду с потоковым выводом и head+tail усечением."""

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
        raw_cwd = arguments.get("cwd")
        cwd: str | None = None
        if raw_cwd is not None and str(raw_cwd).strip():
            try:
                cwd = validate_workspace_relative_path(str(raw_cwd).strip(), allow_root=True)
            except ToolsError as exc:
                return ToolResult(content=exc.message, is_error=True, error_code=exc.code)

        timeout_arg = arguments.get("timeout_seconds")
        timeout_seconds: float | None = None
        if timeout_arg is not None:
            timeout_seconds = float(timeout_arg)
            if (
                timeout_seconds < MIN_SHELL_TIMEOUT_SECONDS
                or timeout_seconds > MAX_SHELL_TIMEOUT_SECONDS
            ):
                return ToolResult(
                    content=(
                        f"timeout_seconds должен быть в диапазоне "
                        f"{int(MIN_SHELL_TIMEOUT_SECONDS)}..{int(MAX_SHELL_TIMEOUT_SECONDS)}"
                    ),
                    is_error=True,
                    error_code=ERROR_INVALID_ARGUMENTS,
                )

        try:
            getter = getattr(sandbox, "agent_client", None)
            agent = await getter(ctx) if callable(getter) else None
            if isinstance(agent, SandboxAgentClient):
                agent_res = await agent.shell_exec(
                    command,
                    cwd=cwd,
                    timeout_seconds=(
                        timeout_seconds
                        if timeout_seconds is not None
                        else DEFAULT_SHELL_TIMEOUT_SECONDS
                    ),
                    max_output_bytes=DEFAULT_SHELL_MAX_OUTPUT_BYTES,
                    stream=ctx.emit_output_chunk is not None,
                    on_chunk=ctx.emit_output_chunk,
                )
                output = format_agent_shell_output(
                    exit_code=agent_res.exit_code,
                    stdout=agent_res.stdout,
                    stderr=agent_res.stderr,
                    truncated=agent_res.truncated,
                    omitted_bytes=agent_res.omitted_bytes,
                    timed_out=agent_res.timed_out,
                )
                full_len = len(output) + max(0, agent_res.omitted_bytes)
                if agent_res.exit_code != 0:
                    return ToolResult(
                        content=output,
                        is_error=True,
                        error_code=ERROR_EXEC_FAILED,
                        truncated=agent_res.truncated,
                        full_length=full_len,
                        preserve_tail=True,
                    )
                return ToolResult(
                    content=output,
                    truncated=agent_res.truncated,
                    full_length=full_len,
                    preserve_tail=True,
                )

            effective_cmd = command
            if cwd and cwd != ".":
                effective_cmd = f"cd -- {shlex.quote(cwd)} && {command}"
            result = await sandbox.exec(
                ctx,
                effective_cmd,
                timeout_seconds=timeout_seconds,
            )
            if ctx.emit_output_chunk is not None:
                if result.stdout:
                    await ctx.emit_output_chunk("stdout", result.stdout)
                if result.stderr:
                    await ctx.emit_output_chunk("stderr", result.stderr)
        except (ToolCancelled, ApprovalExpired):
            raise
        except ToolsError as exc:
            return ToolResult(content=exc.message, is_error=True, error_code=exc.code)

        output = format_output(result)
        if result.truncated and "[... truncated" not in output:
            output = f"{output}\n[... truncated: вывод команды был усечён драйвером песочницы ...]"
        if result.exit_code != 0:
            return ToolResult(
                content=output,
                is_error=True,
                error_code=ERROR_EXEC_FAILED,
                truncated=result.truncated,
                preserve_tail=True,
            )
        return ToolResult(content=output, truncated=result.truncated, preserve_tail=True)
