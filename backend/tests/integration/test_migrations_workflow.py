"""Схема Phase 5: таблицы движка, столбцы и ограничения после миграций 0012 и 0013."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app.agent.models import AgentSession, AgentTurn
from app.office.contracts import APPROVAL_KIND_PLAN_CHANGE, APPROVAL_KIND_TOOL_CALL
from app.office.models import Approval, Task, TaskStep
from app.workflow.contracts import (
    ATTEMPT_QUEUED,
    ATTEMPT_RUNNING,
    ATTEMPT_SUCCEEDED,
    RUN_COMPLETED,
    RUN_RUNNING,
    RUN_WAITING_HUMAN,
    VERSION_ACTIVE,
    VERSION_PENDING_APPROVAL,
    VERSION_SUPERSEDED,
)
from app.workflow.models import NodeAttempt, WorkflowPlan, WorkflowRun, WorkflowVersion
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

NEW_TABLES = ("workflow_plans", "workflow_versions", "workflow_runs", "node_attempts")


async def _table_names(session: AsyncSession) -> set[str]:
    result = await session.execute(
        text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    )
    return {str(row[0]) for row in result}


async def _column_names(session: AsyncSession, table: str) -> set[str]:
    result = await session.execute(
        text("SELECT column_name FROM information_schema.columns WHERE table_name = :table"),
        {"table": table},
    )
    return {str(row[0]) for row in result}


def _expires_at() -> datetime:
    return datetime.now(UTC) + timedelta(minutes=10)


async def _plan_with_task(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> tuple[Task, WorkflowPlan]:
    task = Task(workspace_id=workspace_id, project_id=project_id, title="Собрать план")
    db_session.add(task)
    await db_session.flush()

    plan = WorkflowPlan(workspace_id=workspace_id, project_id=project_id, task_id=task.id)
    db_session.add(plan)
    await db_session.flush()
    return task, plan


async def _version(
    db_session: AsyncSession,
    plan: WorkflowPlan,
    *,
    version: int = 1,
    status: str = VERSION_ACTIVE,
) -> WorkflowVersion:
    row = WorkflowVersion(
        plan_id=plan.id,
        version=version,
        status=status,
        definition={"nodes": [], "edges": [], "limits": {}},
    )
    db_session.add(row)
    await db_session.flush()
    return row


async def _run(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    task: Task,
    plan: WorkflowPlan,
    version: WorkflowVersion,
    *,
    status: str = RUN_RUNNING,
) -> WorkflowRun:
    row = WorkflowRun(
        workspace_id=workspace_id,
        project_id=project_id,
        task_id=task.id,
        plan_id=plan.id,
        version_id=version.id,
        status=status,
        limits={"cost_usd": 5.0, "tokens": 2000000},
    )
    db_session.add(row)
    await db_session.flush()
    return row


async def _attempt(
    db_session: AsyncSession,
    run: WorkflowRun,
    task: Task,
    *,
    node_key: str = "analyst",
    attempt: int = 1,
    status: str = ATTEMPT_QUEUED,
) -> NodeAttempt:
    row = NodeAttempt(
        run_id=run.id,
        task_id=task.id,
        node_key=node_key,
        node_type="agent",
        role_key="analyst",
        attempt=attempt,
        status=status,
        input_payload={"goal": "Сделать вход"},
    )
    db_session.add(row)
    await db_session.flush()
    return row


async def _session_with_turn(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> tuple[AgentSession, AgentTurn]:
    agent_session = AgentSession(workspace_id=workspace_id, project_id=project_id, title="Сессия")
    db_session.add(agent_session)
    await db_session.flush()

    turn = AgentTurn(session_id=agent_session.id, status="running", attempts=[])
    db_session.add(turn)
    await db_session.flush()
    return agent_session, turn


async def test_workflow_tables_exist(db_session: AsyncSession) -> None:
    """Таблицы Phase 5 созданы миграцией 0012."""

    tables = await _table_names(db_session)

    for table in NEW_TABLES:
        assert table in tables, table


async def test_workflow_columns_exist(db_session: AsyncSession) -> None:
    """Шаг ссылается на попытку, подтверждение — на версию плана, попытка хранит lease."""

    steps = await _column_names(db_session, "task_steps")
    assert "attempt_id" in steps

    approvals = await _column_names(db_session, "approvals")
    assert "plan_version_id" in approvals

    attempts = await _column_names(db_session, "node_attempts")
    assert {
        "lease_owner",
        "lease_expires_at",
        "heartbeat_at",
        "deadline_at",
        "input_payload",
        "output_payload",
        "outcome",
    } <= attempts


async def test_second_active_version_is_rejected(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """У плана не больше одной активной версии (D7)."""

    _, plan = await _plan_with_task(db_session, workspace_id, project_id)
    await _version(db_session, plan, version=1, status=VERSION_ACTIVE)

    db_session.add(
        WorkflowVersion(plan_id=plan.id, version=2, status=VERSION_ACTIVE, definition={})
    )

    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()


async def test_superseded_version_does_not_block_the_next_active_one(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Прежняя версия уходит в историю: индекс действует только для активной."""

    _, plan = await _plan_with_task(db_session, workspace_id, project_id)
    await _version(db_session, plan, version=1, status=VERSION_SUPERSEDED)
    await _version(db_session, plan, version=2, status=VERSION_ACTIVE)

    result = await db_session.execute(text("SELECT count(*) FROM workflow_versions"))
    assert result.scalar_one() == 2


async def test_second_active_run_is_rejected(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """У задачи не больше одного активного прогона: running и waiting_human активны."""

    task, plan = await _plan_with_task(db_session, workspace_id, project_id)
    version = await _version(db_session, plan)
    await _run(db_session, workspace_id, project_id, task, plan, version, status=RUN_RUNNING)

    db_session.add(
        WorkflowRun(
            workspace_id=workspace_id,
            project_id=project_id,
            task_id=task.id,
            plan_id=plan.id,
            version_id=version.id,
            status=RUN_WAITING_HUMAN,
            limits={},
        )
    )

    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()


async def test_finished_run_does_not_block_the_next_one(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Завершённый прогон не мешает перезапуску: индекс действует только для активных."""

    task, plan = await _plan_with_task(db_session, workspace_id, project_id)
    version = await _version(db_session, plan)
    await _run(db_session, workspace_id, project_id, task, plan, version, status=RUN_COMPLETED)
    await _run(db_session, workspace_id, project_id, task, plan, version, status=RUN_RUNNING)

    result = await db_session.execute(text("SELECT count(*) FROM workflow_runs"))
    assert result.scalar_one() == 2


async def test_second_active_attempt_is_rejected(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """У прогона не больше одной активной попытки (D8)."""

    task, plan = await _plan_with_task(db_session, workspace_id, project_id)
    version = await _version(db_session, plan)
    run = await _run(db_session, workspace_id, project_id, task, plan, version)
    await _attempt(db_session, run, task, status=ATTEMPT_RUNNING)

    db_session.add(
        NodeAttempt(
            run_id=run.id,
            task_id=task.id,
            node_key="developer",
            node_type="agent",
            attempt=1,
            status=ATTEMPT_QUEUED,
        )
    )

    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()


async def test_finished_attempt_does_not_block_the_next_one(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Завершённая попытка не мешает следующей: ретрай создаёт новый номер (D13)."""

    task, plan = await _plan_with_task(db_session, workspace_id, project_id)
    version = await _version(db_session, plan)
    run = await _run(db_session, workspace_id, project_id, task, plan, version)
    await _attempt(db_session, run, task, attempt=1, status=ATTEMPT_SUCCEEDED)
    await _attempt(db_session, run, task, attempt=2, status=ATTEMPT_QUEUED)

    result = await db_session.execute(text("SELECT count(*) FROM node_attempts"))
    assert result.scalar_one() == 2


async def test_second_attempt_with_the_same_number_is_rejected(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Идемпотентность создания попытки: (run_id, node_key, attempt) уникальны."""

    task, plan = await _plan_with_task(db_session, workspace_id, project_id)
    version = await _version(db_session, plan)
    run = await _run(db_session, workspace_id, project_id, task, plan, version)
    await _attempt(db_session, run, task, attempt=1, status=ATTEMPT_SUCCEEDED)

    db_session.add(
        NodeAttempt(
            run_id=run.id,
            task_id=task.id,
            node_key="analyst",
            node_type="agent",
            attempt=1,
            status=ATTEMPT_SUCCEEDED,
        )
    )

    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()


async def test_unknown_node_type_is_rejected(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Тип ноды ограничен каталогом: неизвестный тип в таблицу не попадает (D3)."""

    task, plan = await _plan_with_task(db_session, workspace_id, project_id)
    version = await _version(db_session, plan)
    run = await _run(db_session, workspace_id, project_id, task, plan, version)

    db_session.add(
        NodeAttempt(
            run_id=run.id,
            task_id=task.id,
            node_key="analyst",
            node_type="unknown",
            attempt=1,
            status=ATTEMPT_QUEUED,
        )
    )

    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()


async def test_attempt_keeps_lease_and_step_link(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Попытка хранит владельца lease, срок и ссылку на шаг задачи (D8)."""

    task, plan = await _plan_with_task(db_session, workspace_id, project_id)
    version = await _version(db_session, plan)
    run = await _run(db_session, workspace_id, project_id, task, plan, version)

    step = TaskStep(task_id=task.id, seq=1, role_key="analyst", status="running")
    db_session.add(step)
    await db_session.flush()

    attempt = NodeAttempt(
        run_id=run.id,
        task_id=task.id,
        step_id=step.id,
        node_key="analyst",
        node_type="agent",
        role_key="analyst",
        attempt=1,
        status=ATTEMPT_RUNNING,
        input_payload={"goal": "Сделать вход"},
        lease_owner="worker-1",
        lease_expires_at=_expires_at(),
        heartbeat_at=datetime.now(UTC),
        deadline_at=_expires_at(),
    )
    db_session.add(attempt)
    await db_session.flush()

    assert attempt.step_id == step.id
    assert attempt.lease_owner == "worker-1"
    assert attempt.input_payload == {"goal": "Сделать вход"}


async def test_existing_approval_keeps_kind_and_status(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Существующие подтверждения вызовов сохраняются со своим видом и статусом."""

    agent_session, turn = await _session_with_turn(db_session, workspace_id, project_id)

    approval = Approval(
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_name="git_push",
        arguments={"branch": "agent/abc"},
        status="approved",
        expires_at=_expires_at(),
    )
    db_session.add(approval)
    await db_session.flush()

    assert approval.kind == APPROVAL_KIND_TOOL_CALL
    assert approval.plan_version_id is None

    result = await db_session.execute(
        text("SELECT count(*) FROM approvals WHERE kind = 'tool_call' AND status = 'approved'")
    )
    assert result.scalar_one() == 1


async def test_plan_change_approval_links_version(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Подтверждение вида plan_change ссылается на задачу, прогон и версию плана (D7)."""

    task, plan = await _plan_with_task(db_session, workspace_id, project_id)
    version = await _version(db_session, plan, version=2, status=VERSION_PENDING_APPROVAL)
    run = await _run(db_session, workspace_id, project_id, task, plan, version)
    agent_session, turn = await _session_with_turn(db_session, workspace_id, project_id)

    approval = Approval(
        session_id=agent_session.id,
        turn_id=turn.id,
        kind=APPROVAL_KIND_PLAN_CHANGE,
        task_id=task.id,
        plan_version_id=version.id,
        run_id=run.id,
        summary="Добавить ноду тестировщика",
        status="pending",
        expires_at=_expires_at(),
    )
    db_session.add(approval)
    await db_session.flush()

    assert approval.kind == APPROVAL_KIND_PLAN_CHANGE

    result = await db_session.execute(
        text("SELECT plan_version_id, run_id FROM approvals WHERE kind = 'plan_change'")
    )
    row = result.one()
    assert row[0] == version.id
    assert row[1] == run.id
