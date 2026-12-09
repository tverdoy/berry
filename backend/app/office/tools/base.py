"""Общая основа тулзов офиса: транзакция вызова, контекст шага и ошибки (D1, D7).

Тулзы офиса меняют состояние проекта, а не рабочую копию: песочница им не нужна, а
каждое изменение состояния публикует событие в той же транзакции (D7, D11). Поэтому у
вызова своя транзакция: исполнитель держит вызов тулза вне транзакции запроса, а
состояние и события фиксируются вместе.

Доменный код ошибки офиса попадает в результат вызова через атрибут `office_code`
исключения `OfficeError`: модель понимает причину по коду, а запись вызова его
сохраняет (D3, D11). Ошибки ожидания человека (`QuestionExpired`, `ApprovalExpired`,
`ToolCancelled`) результатом не возвращаются: их поднимает сервис ожидания, и ход
отказывает или отменяется (D5).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import AgentSession
from app.core.db import session_scope
from app.office.models import Task, TaskStep
from app.office.roles import ROLE_COORDINATOR
from app.office.tasks import OfficeValidationError, office_code_of
from app.tools.contracts import ToolResult, ToolRunContext

# Коды ошибок слоя тулзов: модель получает их в результате вызова (D3).
ERROR_INVALID_ARGUMENTS = "invalid_arguments"
ERROR_TOOL_FAILED = "tool_failed"


@dataclass(frozen=True, slots=True)
class StepContext:
    """Контекст вызова тулза офиса: сессия хода, профиль, задача, узел и legacy-шаг (v2, D1)."""

    agent_session: AgentSession
    role_key: str
    task: Task | None
    step: TaskStep | None
    node_execution_id: uuid.UUID | None = None

    @property
    def in_step(self) -> bool:
        """Вызов идёт из узла прогона или шага задачи."""

        return self.node_execution_id is not None or self.step is not None


@asynccontextmanager
async def office_session() -> AsyncIterator[AsyncSession]:
    """Транзакция вызова тулза: коммит при успехе, откат при любой ошибке."""

    async with session_scope() as session:
        yield session


async def load_step_context(session: AsyncSession, ctx: ToolRunContext) -> StepContext:
    """Контекст узла/шага по сессии хода: профиль, задача, `node_execution_id` и шаг."""

    agent_session = await session.get(AgentSession, ctx.session_id)
    if agent_session is None:
        raise OfficeValidationError("Сессия хода не найдена", office_code=ERROR_INVALID_ARGUMENTS)
    task = await session.get(Task, agent_session.task_id) if agent_session.task_id else None
    step = await session.get(TaskStep, agent_session.step_id) if agent_session.step_id else None
    return StepContext(
        agent_session=agent_session,
        role_key=agent_session.role_key or ROLE_COORDINATOR,
        task=task,
        step=step,
        node_execution_id=agent_session.node_execution_id,
    )


def parse_uuid(value: Any, *, field: str) -> uuid.UUID:
    """Идентификатор из аргумента вызова; мусор — `invalid_arguments`."""

    try:
        return uuid.UUID(str(value))
    except (AttributeError, TypeError, ValueError) as exc:
        raise OfficeValidationError(
            f"Некорректный идентификатор {field}", office_code=ERROR_INVALID_ARGUMENTS
        ) from exc


async def resolve_task(
    session: AsyncSession,
    *,
    ctx: ToolRunContext,
    step_context: StepContext,
    task_id: Any | None = None,
) -> Task:
    """Задача вызова: из шага сессии или из аргумента `task_id` (D7).

    В ходе шага задача берётся из шага; аргумент с другой задачей отклоняется, чтобы
    модель не работала с чужой задачей. Вне шага аргумент обязателен. Задача чужого
    проекта или workspace не раскрывается: `invalid_arguments`.
    """

    if step_context.task is not None:
        if task_id not in (None, ""):
            given = parse_uuid(task_id, field="task_id")
            if given != step_context.task.id:
                raise OfficeValidationError(
                    "Задача не совпадает с задачей шага",
                    office_code=ERROR_INVALID_ARGUMENTS,
                )
        return step_context.task
    if task_id in (None, ""):
        raise OfficeValidationError(
            "Укажите task_id: вызов вне шага задачи",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    task = await session.get(Task, parse_uuid(task_id, field="task_id"))
    if task is None or task.project_id != ctx.project_id or task.workspace_id != ctx.workspace_id:
        raise OfficeValidationError(
            "Задача не найдена в проекте", office_code=ERROR_INVALID_ARGUMENTS
        )
    return task


def tool_failure(error: BaseException) -> ToolResult:
    """Результат с ошибкой: доменный код офиса или код слоя тулзов (D3, D11)."""

    code = office_code_of(error) or ERROR_TOOL_FAILED
    message = str(error) or "Ошибка вызова тулза офиса"
    return ToolResult(content=message, is_error=True, error_code=code)


def tool_success(payload: Mapping[str, Any]) -> ToolResult:
    """Результат вызова: JSON для модели без секретов и без текстов задачи."""

    return ToolResult(content=json.dumps(payload, ensure_ascii=False, default=str))
