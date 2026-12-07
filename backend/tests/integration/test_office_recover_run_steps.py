"""Шаги попыток прогона в `office.recover`: активный прогон пропускается (D1, D11)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from app.agent.models import (
    SESSION_ACTIVE,
    SESSION_KIND_ROLE,
    TURN_QUEUED,
    AgentSession,
    AgentTurn,
)
from app.office.contracts import (
    STEP_FAILED,
    STEP_RUNNING,
    TASK_BLOCKED,
    TASK_IN_PROGRESS,
)
from app.office.models import Task, TaskStep
from app.office.recover import TURN_EXECUTOR_LOST_CODE, recover_steps
from app.office.roles import ROLE_ANALYST
from app.workflow.contracts import (
    ATTEMPT_RUNNING,
    NODE_TYPE_AGENT,
    RUN_FAILED,
    RUN_RUNNING,
    VERSION_ACTIVE,
)
from app.workflow.models import NodeAttempt, WorkflowPlan, WorkflowRun, WorkflowVersion
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import read_events


async def _attempt_step(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    run_status: str = RUN_RUNNING,
) -> tuple[Task, TaskStep]:
    """Задача с активным шагом попытки ноды `agent` и ходом без задачи в очереди."""

    task = Task(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Задача офиса",
        description="",
        status=TASK_IN_PROGRESS,
        current_role=ROLE_ANALYST,
    )
    session.add(task)
    await session.flush()
    plan = WorkflowPlan(workspace_id=workspace_id, project_id=project_id, task_id=task.id)
    session.add(plan)
    await session.flush()
    version = WorkflowVersion(
        plan_id=plan.id,
        version=1,
        status=VERSION_ACTIVE,
        definition={"start": "analysis", "nodes": [], "edges": []},
    )
    session.add(version)
    await session.flush()
    run = WorkflowRun(
        workspace_id=workspace_id,
        project_id=project_id,
        task_id=task.id,
        plan_id=plan.id,
        version_id=version.id,
        status=run_status,
    )
    if run_status == RUN_FAILED:
        run.finished_at = datetime.now(UTC)
    session.add(run)
    await session.flush()
    step = TaskStep(task_id=task.id, seq=1, role_key=ROLE_ANALYST, status=STEP_RUNNING)
    session.add(step)
    await session.flush()
    attempt = NodeAttempt(
        run_id=run.id,
        task_id=task.id,
        step_id=step.id,
        node_key="analysis",
        node_type=NODE_TYPE_AGENT,
        role_key=ROLE_ANALYST,
        attempt=1,
        status=ATTEMPT_RUNNING,
    )
    session.add(attempt)
    await session.flush()
    agent_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Шаг задачи",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_ROLE,
        role_key=ROLE_ANALYST,
        task_id=task.id,
        step_id=step.id,
    )
    session.add(agent_session)
    await session.flush()
    turn = AgentTurn(session_id=agent_session.id, status=TURN_QUEUED)
    session.add(turn)
    await session.flush()
    step.attempt_id = attempt.id
    step.session_id = agent_session.id
    step.turn_id = turn.id
    await session.commit()
    return task, step


async def test_recover_skips_step_of_active_run(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Шаг попытки активного прогона не трогается: его ведёт `workflow.recover`."""

    task, step = await _attempt_step(db_session, workspace_id=workspace_id, project_id=project_id)
    task_id, step_id = task.id, step.id
    events_before = len(await read_events(db_session))

    recovered = await recover_steps(db_session)
    await db_session.commit()

    assert recovered == 0
    stored = await db_session.get(TaskStep, step_id, populate_existing=True)
    assert stored is not None
    assert stored.status == STEP_RUNNING
    task_row = await db_session.get(Task, task_id, populate_existing=True)
    assert task_row is not None
    assert task_row.status == TASK_IN_PROGRESS
    assert len(await read_events(db_session)) == events_before


async def test_recover_closes_step_of_finished_run(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Шаг попытки завершённого прогона закрывается по итогу хода."""

    task, step = await _attempt_step(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        run_status=RUN_FAILED,
    )
    task_id, step_id = task.id, step.id

    recovered = await recover_steps(db_session)
    await db_session.commit()

    assert recovered == 1
    stored = await db_session.get(TaskStep, step_id, populate_existing=True)
    assert stored is not None
    assert stored.status == STEP_FAILED
    assert stored.error_code == TURN_EXECUTOR_LOST_CODE
    task_row = await db_session.get(Task, task_id, populate_existing=True)
    assert task_row is not None
    assert task_row.status == TASK_BLOCKED
