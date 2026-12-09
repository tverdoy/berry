"""Тулзы офиса для задач: создание, комментарий и handoff (D7).

Все три тулза меняют состояние проекта в своей транзакции и возвращают модели
идентификаторы. Доменный код ошибки офиса (`task_busy`, `handoff_not_allowed`,
`invalid_handoff_payload`, `handoff_already_done`, `step_limit_reached`) попадает в
результат вызова и сохраняется в записи вызова.

Handoff из основной сессии проекта идёт с ролью отправителя `ceo` и без шага
отправителя: у задачи без активного шага он создаёт первый шаг (D7).
"""

from __future__ import annotations

from typing import Any

from app.office.contracts import ERROR_STEP_LIMIT_REACHED
from app.office.handoff import create_handoff
from app.office.runner import start_step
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


class TaskCreateTool:
    """Создаёт задачу проекта: автор — агент, первый шаг не создаётся (D7)."""

    name = "task_create"
    spec = TASK_CREATE_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Создаёт задачу со статусом `new` в проекте хода."""

        try:
            title = str(arguments.get("title") or "").strip()
            if not title:
                raise OfficeValidationError(
                    "Название задачи не может быть пустым",
                    office_code=ERROR_INVALID_ARGUMENTS,
                )
            description = str(arguments.get("description") or "")
            async with office_session() as session:
                task = await create_task(
                    session,
                    workspace_id=ctx.workspace_id,
                    project_id=ctx.project_id,
                    title=title,
                    description=description,
                )
                return tool_success({"task_id": str(task.id), "status": task.status})
        except OfficeError as exc:
            return tool_failure(exc)


class TaskCommentTool:
    """Добавляет комментарий к задаче: задача берётся из шага или из аргумента."""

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
    """Передаёт задачу другой роли: один handoff на шаг (D7)."""

    name = "handoff"
    spec = HANDOFF_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Создаёт следующий шаг задачи; ошибки handoff сохраняют доменный код.

        Лимит шагов блокирует задачу в той же транзакции, поэтому ошибка
        `step_limit_reached` фиксируется вместе с состоянием задачи, а остальные
        ошибки откатывают транзакцию вызова.
        """

        try:
            async with office_session() as session:
                step_context = await load_step_context(session, ctx)
                task = await resolve_task(
                    session,
                    ctx=ctx,
                    step_context=step_context,
                    task_id=arguments.get("task_id"),
                )
                payload = arguments.get("payload") or {}
                if not isinstance(payload, dict):
                    raise OfficeValidationError(
                        "Payload handoff должен быть объектом",
                        office_code=ERROR_INVALID_ARGUMENTS,
                    )
                try:
                    result = await create_handoff(
                        session,
                        workspace_id=ctx.workspace_id,
                        task=task,
                        from_role=step_context.role_key,
                        to_role=str(arguments.get("to_role") or "").strip(),
                        payload=payload,
                        summary=str(arguments.get("summary") or ""),
                        from_step=step_context.step,
                    )
                except OfficeConflictError as exc:
                    if exc.office_code != ERROR_STEP_LIMIT_REACHED:
                        raise
                    # Лимит шагов блокирует задачу в этой же транзакции: возврат из блока
                    # фиксирует состояние вместе с ошибкой (D3).
                    return tool_failure(exc)
                # Следующий шаг сразу получает сессию роли и ход: без модели передача
                # не имеет смысла, поэтому отказ откатывает handoff целиком (D3, D4).
                await start_step(session, workspace_id=ctx.workspace_id, step=result.step)
                return tool_success(
                    {
                        "task_id": str(task.id),
                        "step_id": str(result.step.id),
                        "from_role": result.from_role,
                        "to_role": result.to_role,
                        "seq": result.step.seq,
                    }
                )
        except OfficeError as exc:
            return tool_failure(exc)
