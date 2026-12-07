"""Шаг попытки ноды: шаг задачи, сессия роли и ход без постановки в очередь (D8, D9).

Шаг попытки — запись офиса о ноде плана: роль ноды, ссылка на попытку и входной
payload попытки. Сессия роли создаётся на попытку, а ход — без задачи в очереди:
ход попытки исполняет задача `workflow.node` движка, иначе воркер исполнил бы его
повторно (D8).

Ноды без модели (`question`, `human_approval`) тоже получают шаг: вопрос и
подтверждение приёмки ссылаются на шаг, сессию и ход (D9). Их ход модель не
исполняет — он несёт ссылку на ожидание человека.

Лимит шагов задачи и правило «не больше одного активного шага» живут в офисе:
движок проверяет их до создания попытки, чтобы попытка не появилась там, где шаг
создать нельзя (office-runner).

Модуль импортирует `app.office` (шаги, роли) и `app.agent` (сессии и ходы):
направление зависимостей — движок знает офис, офис о движке не знает (D1).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.sessions import create_role_session
from app.agent.turns import cancel_turn, create_step_turn
from app.core.config import get_settings
from app.office.contracts import STEP_ACTIVE_STATUSES, STEP_SOURCE_AGENT
from app.office.models import Task, TaskStep
from app.office.roles import get_role
from app.office.steps import create_step
from app.workflow.models import NodeAttempt, WorkflowRun

# Роль офиса для нод без модели, у которых нет предыдущей роли-исполнителя.
DEFAULT_NODE_ROLE = "ceo"


async def count_task_steps(session: AsyncSession, *, task_id: uuid.UUID) -> int:
    """Число шагов задачи: по нему считается лимит `BERRY_OFFICE_MAX_STEPS_PER_TASK`."""

    result = await session.execute(
        select(func.count()).select_from(TaskStep).where(TaskStep.task_id == task_id)
    )
    return int(result.scalar_one())


async def active_task_step(session: AsyncSession, *, task_id: uuid.UUID) -> TaskStep | None:
    """Активный шаг задачи: у задачи не больше одного такого шага (office-runner)."""

    result = await session.execute(
        select(TaskStep).where(
            TaskStep.task_id == task_id,
            TaskStep.status.in_(STEP_ACTIVE_STATUSES),
        )
    )
    return result.scalars().first()


async def step_budget_exhausted(session: AsyncSession, *, task: Task) -> bool:
    """Исчерпан ли лимит шагов задачи: новый шаг создать уже нельзя."""

    limit = int(get_settings().office_max_steps_per_task)
    return await count_task_steps(session, task_id=task.id) >= limit


async def create_attempt_step(
    session: AsyncSession,
    *,
    run: WorkflowRun,
    attempt: NodeAttempt,
    task: Task,
    role_key: str,
    from_role: str | None = None,
    input_payload: Mapping[str, Any] | None = None,
    model_runs: bool = True,
) -> TaskStep:
    """Создаёт шаг попытки: шаг задачи, сессию роли и ход без постановки в очередь (D8).

    Шаг получает роль ноды, ссылку на попытку и входной payload попытки, а его
    `task.step_started` публикуется в той же транзакции (D11). Сессия роли создаётся
    на попытку, ход — без задачи в очереди: его исполняет задача `workflow.node`.

    `model_runs` — исполняется ли ход моделью: у нод без модели ход только несёт
    ссылку на ожидание человека, поэтому он сразу отменяется (D9).
    """

    role = get_role(role_key)
    step = await create_step(
        session,
        workspace_id=run.workspace_id,
        task=task,
        role_key=role_key,
        source=STEP_SOURCE_AGENT,
        from_role=from_role,
        input_payload=input_payload if input_payload is not None else attempt.input_payload,
    )
    agent_session = await create_role_session(
        session,
        workspace_id=run.workspace_id,
        project_id=run.project_id,
        role_key=role_key,
        task_id=task.id,
        step_id=step.id,
        title=f"{role.name if role is not None else role_key}: нода {attempt.node_key}",
    )
    turn = await create_step_turn(
        session,
        agent_session=agent_session,
        content=attempt_message(attempt=attempt, role_key=role_key, model_runs=model_runs),
    )
    step.attempt_id = attempt.id
    step.session_id = agent_session.id
    step.turn_id = turn.id
    attempt.step_id = step.id
    attempt.session_id = agent_session.id
    attempt.turn_id = turn.id
    await session.flush()
    if not model_runs:
        # Ход ноды без модели не исполняется: он несёт ссылку на ожидание человека.
        await cancel_turn(session, turn=turn)
    return step


def attempt_message(*, attempt: NodeAttempt, role_key: str, model_runs: bool) -> str:
    """Сообщение-контекст попытки: нода, номер попытки и способ завершения (D8).

    Тексты задачи и значения payload попытки в сообщение не попадают: они уже в
    системном промпте хода, а история сессии должна содержать только контекст (D11).
    """

    lines = [f"Нода плана `{attempt.node_key}`, попытка {attempt.attempt}."]
    if model_runs:
        lines.append(f"Роль ноды: {role_key}.")
        lines.append(
            "Заверши работу передачей задачи через handoff: в прогоне укажи исход "
            "(success, rework или failure) и роль-получателя."
        )
    else:
        lines.append("Нода без модели: работа не выполняется, нода ждёт человека.")
    return "\n".join(lines)
