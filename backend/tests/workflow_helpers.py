"""Помощники тестов движка workflow: задача, план, прогон и попытка (D8, D10)."""

from __future__ import annotations

from typing import Any

from app.agent.models import AgentTurn
from app.agent.turns import complete_turn, mark_running
from app.office.models import Task
from app.office.roles import ROLE_KEYS
from app.workflow import engine, plans, runs
from app.workflow.models import ExecutionRun, NodeExecution, WorkflowVersion
from sqlalchemy.ext.asyncio import AsyncSession

# Роли офиса, доступные плану теста (канонические профили v2 + алиасы совместимости).
KNOWN_ROLES = frozenset(ROLE_KEYS)

# План теста: аналитик -> разработчик -> приёмка.
DEFAULT_PLAN: dict[str, Any] = {
    "start": "analyst",
    "nodes": [
        {"key": "analyst", "type": "agent", "title": "Аналитик", "role": "analyst"},
        {"key": "developer", "type": "agent", "title": "Разработчик", "role": "developer"},
        {"key": "approve", "type": "human_approval", "title": "Приёмка"},
    ],
    "edges": [
        {"from_key": "analyst", "to_key": "developer", "condition": "success"},
        {"from_key": "developer", "to_key": "approve", "condition": "success"},
    ],
    "limits": {},
}

TASK_TITLE = "Собрать спецификацию"


def plan(**overrides: Any) -> dict[str, Any]:
    """План теста с изменениями: ноды и рёбра копируются, верхний уровень заменяется."""

    result: dict[str, Any] = {
        "start": DEFAULT_PLAN["start"],
        "nodes": [dict(item) for item in DEFAULT_PLAN["nodes"]],
        "edges": [dict(item) for item in DEFAULT_PLAN["edges"]],
        "limits": {},
    }
    result.update(overrides)
    return result


async def create_task(
    db_session: AsyncSession,
    *,
    workspace_id: Any,
    project_id: Any,
    title: str = TASK_TITLE,
) -> Task:
    """Задача проекта: основа прогона."""

    task = Task(workspace_id=workspace_id, project_id=project_id, title=title)
    db_session.add(task)
    await db_session.flush()
    return task


async def save_plan(
    db_session: AsyncSession,
    *,
    workspace_id: Any,
    task_id: Any,
    definition: dict[str, Any] | None = None,
) -> WorkflowVersion:
    """Версия плана задачи: первая версия становится активной."""

    return await plans.save_version(
        db_session,
        workspace_id=workspace_id,
        task_id=task_id,
        definition=definition if definition is not None else plan(),
        known_roles=KNOWN_ROLES,
    )


async def finish_attempt_with_turn(
    db_session: AsyncSession,
    *,
    run: ExecutionRun,
    attempt: NodeExecution,
    outcome: str,
    payload: dict[str, Any] | None = None,
) -> NodeExecution:
    """Завершает попытку по итогу её хода: исход и payload пишет handoff (D4)."""

    attempt.outcome = outcome
    if payload is not None:
        attempt.output_payload = payload
    await db_session.flush()
    turn = await db_session.get(AgentTurn, attempt.turn_id)
    assert turn is not None
    await mark_running(db_session, turn=turn)
    await complete_turn(db_session, turn=turn)
    await db_session.commit()
    finished = await engine.finish_attempt_by_turn(db_session, run=run, attempt=attempt)
    await db_session.commit()
    return finished


async def start_run(db_session: AsyncSession, *, workspace_id: Any, task_id: Any) -> ExecutionRun:
    """Прогон плана на задаче."""

    return await runs.create_run(db_session, workspace_id=workspace_id, task_id=task_id)
