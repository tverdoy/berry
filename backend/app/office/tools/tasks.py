"""Тулзы офиса для задач: создание, комментарий и запуск/передача вне прогона (v2, D1, D7).

Все переходы задач идут через единый DAG-движок (`app.workflow`), подключённый
инверсией зависимостей (`set_task_execution_starter` в `app/bootstrap.py`), чтобы
слой `app.office` не импортировал `app.workflow`.
- `task_create`: создаёт задачу и при указании `playbook_slug` сразу запускает прогон плейбука.
- `task_comment`: добавляет комментарий к задаче.
- `handoff` (вне прогона, например из `Coordinator`): запускает прогон по `playbook_slug`
  или одноузловой прогон для профиля `to_role` (с проверкой `task_busy`).
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.office.contracts import ERROR_TASK_BUSY
from app.office.models import Task
from app.office.tasks import (
    OfficeConflictError,
    OfficeError,
    OfficeValidationError,
    add_comment,
    create_task,
)
from app.office.tools.base import (
    ERROR_INVALID_ARGUMENTS,
    load_step_context,
    office_session,
    resolve_task,
    tool_failure,
    tool_success,
)
from app.office.tools.specs import HANDOFF_SPEC, TASK_COMMENT_SPEC, TASK_CREATE_SPEC
from app.tools.contracts import ToolResult, ToolRunContext


@dataclass(frozen=True, slots=True)
class StartedTaskExecution:
    """Результат запуска задачи через единый DAG-движок."""

    run_id: uuid.UUID
    version_id: uuid.UUID
    playbook_slug: str | None = None
    start_node_key: str | None = None
    to_role: str | None = None


TaskExecutionStarter = Callable[
    ...,
    Awaitable[StartedTaskExecution],
]

_task_execution_starter: TaskExecutionStarter | None = None


def set_task_execution_starter(starter: TaskExecutionStarter | None) -> None:
    """Регистрирует обработчик запуска `ExecutionRun` из композиционного корня `app.bootstrap`."""

    global _task_execution_starter
    _task_execution_starter = starter


def get_task_execution_starter() -> TaskExecutionStarter | None:
    return _task_execution_starter


async def _start_execution(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task: Task,
    playbook_slug: str | None = None,
    to_role: str | None = None,
    from_role: str | None = None,
    input_payload: dict[str, Any] | None = None,
) -> StartedTaskExecution:
    starter = _task_execution_starter
    if starter is None:
        raise OfficeConflictError(
            "Движок исполнения задач не инициализирован",
            office_code=ERROR_TASK_BUSY,
        )
    return await starter(
        session,
        workspace_id=workspace_id,
        task=task,
        playbook_slug=playbook_slug,
        to_role=to_role,
        from_role=from_role,
        input_payload=input_payload,
    )


class TaskCreateTool:
    """Создаёт задачу проекта (опционально с немедленным запуском плейбука) (v2, D1)."""

    name = "task_create"
    spec = TASK_CREATE_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Создаёт задачу со статусом `new` и при `playbook_slug` запускает `ExecutionRun`."""

        try:
            title = str(arguments.get("title") or "").strip()
            if not title:
                raise OfficeValidationError(
                    "Название задачи не может быть пустым",
                    office_code=ERROR_INVALID_ARGUMENTS,
                )
            description = str(arguments.get("description") or "")
            raw_slug = arguments.get("playbook_slug")
            playbook_slug = (
                str(raw_slug).strip() if isinstance(raw_slug, str) and raw_slug.strip() else None
            )

            async with office_session() as session:
                task = await create_task(
                    session,
                    workspace_id=ctx.workspace_id,
                    project_id=ctx.project_id,
                    title=title,
                    description=description,
                )
                result_payload: dict[str, Any] = {
                    "task_id": str(task.id),
                    "status": task.status,
                }
                if playbook_slug is not None:
                    started = await _start_execution(
                        session,
                        workspace_id=ctx.workspace_id,
                        task=task,
                        playbook_slug=playbook_slug,
                    )
                    result_payload["run_id"] = str(started.run_id)
                    result_payload["playbook_slug"] = started.playbook_slug
                    result_payload["status"] = task.status
                return tool_success(result_payload)
        except OfficeError as exc:
            return tool_failure(exc)
        except Exception as exc:
            return tool_failure(exc)


class TaskCommentTool:
    """Добавляет комментарий к задаче: задача берётся из узла или из аргумента."""

    name = "task_comment"
    spec = TASK_COMMENT_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Сохраняет комментарий задачи; пустой текст — `invalid_arguments`."""

        try:
            content = str(arguments.get("content") or "")
            if not content.strip():
                raise OfficeValidationError(
                    "Комментарий не может быть пустым",
                    office_code=ERROR_INVALID_ARGUMENTS,
                )
            async with office_session() as session:
                step_context = await load_step_context(session, ctx)
                task = await resolve_task(
                    session,
                    ctx=ctx,
                    step_context=step_context,
                    task_id=arguments.get("task_id"),
                )
                comment = await add_comment(
                    session, workspace_id=ctx.workspace_id, task=task, content=content
                )
                return tool_success({"comment_id": str(comment.id), "task_id": str(task.id)})
        except OfficeError as exc:
            return tool_failure(exc)


class HandoffTool:
    """Передача задачи из основной сессии (`Coordinator`) в единый DAG-движок (v2, D1)."""

    name = "handoff"
    spec = HANDOFF_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Запускает плейбук или одноузловой `ExecutionRun` для задачи вне активного прогона."""

        try:
            async with office_session() as session:
                step_context = await load_step_context(session, ctx)
                task = await resolve_task(
                    session,
                    ctx=ctx,
                    step_context=step_context,
                    task_id=arguments.get("task_id"),
                )
                to_role = str(arguments.get("to_role") or "").strip() or None
                playbook_slug = str(arguments.get("playbook_slug") or "").strip() or None
                if not to_role and not playbook_slug:
                    raise OfficeValidationError(
                        "Укажите `playbook_slug` или `to_role` для запуска задачи",
                        office_code=ERROR_INVALID_ARGUMENTS,
                    )
                raw_details = arguments.get("details")
                raw_payload = arguments.get("payload")
                merged_payload: dict[str, Any] = {}
                if isinstance(raw_payload, dict):
                    merged_payload.update(raw_payload)
                if isinstance(raw_details, dict):
                    merged_payload.update(raw_details)
                summary = str(arguments.get("summary") or "").strip()
                if summary:
                    merged_payload["summary"] = summary
                if isinstance(arguments.get("artifacts"), list):
                    merged_payload["artifacts"] = [str(item) for item in arguments["artifacts"]]
                if isinstance(arguments.get("git_ref"), str) and arguments["git_ref"].strip():
                    merged_payload["git_ref"] = arguments["git_ref"].strip()

                started = await _start_execution(
                    session,
                    workspace_id=ctx.workspace_id,
                    task=task,
                    playbook_slug=playbook_slug,
                    to_role=to_role,
                    from_role=step_context.role_key,
                    input_payload=merged_payload,
                )
                return tool_success(
                    {
                        "task_id": str(task.id),
                        "run_id": str(started.run_id),
                        "version_id": str(started.version_id),
                        "from_role": step_context.role_key,
                        "to_role": started.to_role or to_role,
                        "playbook_slug": started.playbook_slug,
                        "start_node_key": started.start_node_key,
                    }
                )
        except OfficeError as exc:
            return tool_failure(exc)
        except Exception as exc:
            return tool_failure(exc)
