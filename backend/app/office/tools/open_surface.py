"""Тулз `open_surface`: событие потока с deep-link поверхности проекта (D14).

Поверхность открывается без перезагрузки страницы: тулз не меняет состояние задачи, а
добавляет в поток сессии событие `surface_open` с адресом поверхности текущего проекта.
Неизвестная поверхность и задача чужого проекта дают `invalid_surface`, и событие потока
при ошибке не публикуется.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import STREAM_SURFACE_OPEN
from app.agent.stream import append_event, surface_open_data
from app.office.contracts import ERROR_INVALID_SURFACE
from app.office.models import Task
from app.office.tasks import OfficeError, OfficeValidationError
from app.office.tools.base import office_session, parse_uuid, tool_failure, tool_success
from app.tools.catalog import OPEN_SURFACE_SPEC
from app.tools.contracts import ToolResult, ToolRunContext

# Поверхности проекта: доска, задача и настройки тулзов (D14).
SURFACE_BOARD = "board"
SURFACE_TASK = "task"
SURFACE_TOOLS = "tools"
SURFACES = (SURFACE_BOARD, SURFACE_TASK, SURFACE_TOOLS)


def surface_path(
    *,
    workspace_id: uuid.UUID | str,
    project_id: uuid.UUID | str,
    surface: str,
    task_id: str | None,
) -> str:
    """Адрес поверхности проекта: совпадает с маршрутами фронтенда (D14)."""

    base = f"/workspaces/{workspace_id}/projects/{project_id}"
    if surface == SURFACE_TASK and task_id is not None:
        return f"{base}/tasks/{task_id}"
    return f"{base}/{surface}"


class OpenSurfaceTool:
    """Открывает поверхность проекта в правой панели."""

    name = "open_surface"
    spec = OPEN_SURFACE_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Публикует событие потока `surface_open`; при ошибке события нет (D14)."""

        try:
            async with office_session() as session:
                surface = str(arguments.get("surface") or "").strip()
                if surface not in SURFACES:
                    raise OfficeValidationError(
                        f"Неизвестная поверхность: {surface or '(пусто)'}",
                        office_code=ERROR_INVALID_SURFACE,
                    )
                params = arguments.get("params")
                if params is not None and not isinstance(params, dict):
                    raise OfficeValidationError(
                        "Параметры поверхности должны быть объектом",
                        office_code=ERROR_INVALID_SURFACE,
                    )
                task_id = await _task_id(session, ctx=ctx, surface=surface, params=params or {})
                path = surface_path(
                    workspace_id=ctx.workspace_id,
                    project_id=ctx.project_id,
                    surface=surface,
                    task_id=task_id,
                )
                await append_event(
                    session,
                    session_id=ctx.session_id,
                    turn_id=ctx.turn_id,
                    type=STREAM_SURFACE_OPEN,
                    data=dict(
                        surface_open_data(
                            surface=surface,
                            path=path,
                            params={"task_id": task_id} if task_id is not None else None,
                        )
                    ),
                )
                return tool_success({"surface": surface, "path": path})
        except OfficeError as exc:
            return tool_failure(exc)


async def _task_id(
    session: AsyncSession,
    *,
    ctx: ToolRunContext,
    surface: str,
    params: dict[str, Any],
) -> str | None:
    """Идентификатор задачи поверхности: обязателен для `task` и принадлежит проекту."""

    raw = params.get("task_id")
    if surface != SURFACE_TASK:
        if raw in (None, ""):
            return None
    elif raw in (None, ""):
        raise OfficeValidationError(
            "Поверхность задачи требует params.task_id",
            office_code=ERROR_INVALID_SURFACE,
        )
    task = await session.get(Task, parse_uuid(raw, field="task_id"))
    if task is None or task.project_id != ctx.project_id or task.workspace_id != ctx.workspace_id:
        raise OfficeValidationError(
            "Задача не найдена в проекте",
            office_code=ERROR_INVALID_SURFACE,
        )
    return str(task.id)
