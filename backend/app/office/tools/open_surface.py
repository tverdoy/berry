"""Тулз `open_surface`: событие потока с deep-link поверхности проекта (D11, D14).

Поверхность открывается без перезагрузки страницы: тулз не меняет состояние задачи, а
добавляет в поток сессии событие `surface_open` с адресом поверхности текущего проекта.

Вид и параметры поверхности проверяются по реестру `app/office/surfaces.py` — тот же
список, что у маршрута `GET /projects/{project_id}/surfaces` и у клиентского роутера
поверхностей (D11). Неизвестная поверхность, задача или артефакт чужого проекта и
недостаток права дают `invalid_surface`, и событие потока при ошибке не публикуется.

Право проверяет резолвер получателей: офисный слой не знает, как устроены роли, и
получает участников проекта с правом через контракт (D1).
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import STREAM_SURFACE_OPEN, AgentSession
from app.agent.stream import append_event, surface_open_data
from app.office.contracts import ERROR_INVALID_SURFACE
from app.office.models import Artifact, Task
from app.office.notifications import RecipientResolver, get_recipient_resolver
from app.office.surfaces import (
    ACTION_SURFACE_READ,
    SurfaceDefinition,
    surface_definition,
    surface_path,
)
from app.office.tasks import OfficeError, OfficeValidationError
from app.office.tools.base import office_session, parse_uuid, tool_failure, tool_success
from app.office.tools.specs import OPEN_SURFACE_SPEC
from app.tools.contracts import ToolResult, ToolRunContext


class OpenSurfaceTool:
    """Открывает поверхность проекта в правой панели."""

    name = "open_surface"
    spec = OPEN_SURFACE_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Публикует событие потока `surface_open`; при ошибке события нет (D14)."""

        try:
            async with office_session() as session:
                surface = str(arguments.get("surface") or "").strip()
                definition = surface_definition(surface)
                if definition is None:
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
                values = await _resolve_params(
                    session, ctx=ctx, definition=definition, params=params or {}
                )
                await _check_access(session, ctx=ctx, definition=definition)
                path = surface_path(
                    surface,
                    workspace_id=ctx.workspace_id,
                    project_id=ctx.project_id,
                    task_id=values.get("task_id"),
                    artifact_id=values.get("artifact_id"),
                    imp_id=values.get("imp_id"),
                )
                if path is None:
                    raise OfficeValidationError(
                        f"Неизвестная поверхность: {surface}",
                        office_code=ERROR_INVALID_SURFACE,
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
                            params=values or None,
                        )
                    ),
                )
                return tool_success({"surface": surface, "path": path})
        except OfficeError as exc:
            return tool_failure(exc)


async def _resolve_params(
    session: AsyncSession,
    *,
    ctx: ToolRunContext,
    definition: SurfaceDefinition,
    params: dict[str, Any],
) -> dict[str, str]:
    """Значения параметров поверхности: задача, артефакт и предложение улучшения (D11).

    Параметры сверяются с реестром: лишний или недостающий параметр — неверная
    поверхность. Задача, артефакт и предложение принадлежат проекту вызова: чужие не
    раскрываются.
    """

    unknown = set(params) - set(definition.params)
    if unknown:
        raise OfficeValidationError(
            f"Неизвестные параметры поверхности: {', '.join(sorted(unknown))}",
            office_code=ERROR_INVALID_SURFACE,
        )

    values: dict[str, str] = {}
    for name in definition.params:
        raw = params.get(name)
        if raw in (None, ""):
            raise OfficeValidationError(
                f"Поверхность требует параметр {name}",
                office_code=ERROR_INVALID_SURFACE,
            )
        values[name] = await _resolve_param(session, ctx=ctx, name=name, raw=raw)
    return values


async def _resolve_param(
    session: AsyncSession,
    *,
    ctx: ToolRunContext,
    name: str,
    raw: Any,
) -> str:
    """Идентификатор параметра поверхности, проверенный на принадлежность проекту."""

    if name == "task_id":
        task = await session.get(Task, parse_uuid(raw, field="task_id"))
        if (
            task is None
            or task.project_id != ctx.project_id
            or task.workspace_id != ctx.workspace_id
        ):
            raise OfficeValidationError(
                "Задача не найдена в проекте",
                office_code=ERROR_INVALID_SURFACE,
            )
        return str(task.id)

    if name == "imp_id":
        # Локальный импорт: слой офиса не импортирует слой COO на уровне модуля.
        from app.coo.models import Improvement

        improvement = await session.get(Improvement, parse_uuid(raw, field="imp_id"))
        if (
            improvement is None
            or improvement.project_id != ctx.project_id
            or improvement.workspace_id != ctx.workspace_id
        ):
            raise OfficeValidationError(
                "Предложение улучшения не найдено в проекте",
                office_code=ERROR_INVALID_SURFACE,
            )
        return str(improvement.id)

    artifact = await session.get(Artifact, parse_uuid(raw, field="artifact_id"))
    if artifact is None or artifact.workspace_id != ctx.workspace_id:
        raise OfficeValidationError(
            "Артефакт не найден в проекте",
            office_code=ERROR_INVALID_SURFACE,
        )
    task = await session.get(Task, artifact.task_id)
    if task is None or task.project_id != ctx.project_id:
        raise OfficeValidationError(
            "Артефакт не найден в проекте",
            office_code=ERROR_INVALID_SURFACE,
        )
    return str(artifact.id)


async def _check_access(
    session: AsyncSession,
    *,
    ctx: ToolRunContext,
    definition: SurfaceDefinition,
) -> None:
    """Проверяет, что субъект хода может читать поверхности проекта (D11, D14).

    Субъект хода — автор сессии агента. Сессия без субъекта (системная) ограничений
    не имеет, а участник проекта без права на поверхность получает `invalid_surface`.
    """

    agent_session = await session.get(AgentSession, ctx.session_id)
    user_id = agent_session.created_by if agent_session is not None else None
    if user_id is None:
        return

    resolver = get_recipient_resolver()
    if resolver is None:
        raise OfficeValidationError(
            "Проверка права на поверхность недоступна",
            office_code=ERROR_INVALID_SURFACE,
        )
    allowed = await _allowed_users(session, resolver=resolver, ctx=ctx, definition=definition)
    if user_id not in allowed:
        raise OfficeValidationError(
            "Нет права на чтение поверхности",
            office_code=ERROR_INVALID_SURFACE,
        )


async def _allowed_users(
    session: AsyncSession,
    *,
    resolver: RecipientResolver,
    ctx: ToolRunContext,
    definition: SurfaceDefinition,
) -> set[uuid.UUID]:
    """Участники проекта с правом на поверхность.

    Право поверхности — имя действия policy-слоя. Действия, которого policy-слой ещё
    не знает (граф воркфлоу появится вместе с движком), не различает ролей: тогда
    проверяется право на реестр поверхностей.
    """

    try:
        recipients = await resolver.resolve(
            session,
            workspace_id=ctx.workspace_id,
            project_id=ctx.project_id,
            action=definition.read_permission,
        )
    except ValueError:
        recipients = await resolver.resolve(
            session,
            workspace_id=ctx.workspace_id,
            project_id=ctx.project_id,
            action=ACTION_SURFACE_READ,
        )
    return set(recipients)
