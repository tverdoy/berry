"""Попытка ноды: создание, lease, heartbeat, срок, ретраи и идемпотентность (D8, D13)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from app.agent.models import TURN_QUEUED, AgentSession, AgentTurn
from app.events.models import Event
from app.office.models import Task
from app.workflow import attempts, plans, runs
from app.workflow.catalog import PlanDefinition
from app.workflow.contracts import (
    ATTEMPT_FAILED,
    ATTEMPT_QUEUED,
    ATTEMPT_RUNNING,
    ATTEMPT_SUCCEEDED,
    ERROR_EXECUTOR_LOST,
    ERROR_NO_HANDOFF,
    ERROR_NODE_TIMEOUT,
    ERROR_TURN_TIMEOUT,
    OUTCOME_SUCCESS,
)
from app.workflow.models import NodeAttempt, WorkflowVersion
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

KNOWN_ROLES = frozenset({"team_lead", "analyst", "developer", "tester"})


def _plan(**overrides: Any) -> dict[str, Any]:
    plan: dict[str, Any] = {
        "start": "analyst",
        "nodes": [
            {"key": "analyst", "type": "agent", "title": "Аналитик", "role": "analyst"},
            {
                "key": "developer",
                "type": "agent",
                "title": "Разработчик",
                "role": "developer",
                "max_attempts": 2,
            },
            {"key": "approve", "type": "human_approval", "title": "Приёмка"},
        ],
        "edges": [
            {"from_key": "analyst", "to_key": "developer", "condition": "success"},
            {"from_key": "developer", "to_key": "approve", "condition": "success"},
        ],
        "limits": {},
    }
    plan.update(overrides)
    return plan


async def _task(db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID) -> Task:
    task = Task(workspace_id=workspace_id, project_id=project_id, title="Собрать план")
    db_session.add(task)
    await db_session.flush()
    return task


async def _version(
    db_session: AsyncSession, workspace_id: uuid.UUID, task_id: uuid.UUID
) -> WorkflowVersion:
    return await plans.save_version(
        db_session,
        workspace_id=workspace_id,
        task_id=task_id,
        definition=_plan(),
        known_roles=KNOWN_ROLES,
    )


async def _events(db_session: AsyncSession, event_type: str) -> list[Event]:
    result = await db_session.execute(
        select(Event).where(Event.type == event_type).order_by(Event.seq)
    )
    return list(result.scalars().all())


async def _run_with_node(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    node_key: str = "developer",
) -> tuple[Any, NodeAttempt]:
    """Прогон с активной версией плана и попыткой указанной ноды."""

    task = await _task(db_session, workspace_id, project_id)
    version = await _version(db_session, workspace_id, task.id)
    run = await runs.create_run(db_session, workspace_id=workspace_id, task_id=task.id)
    definition = PlanDefinition.model_validate(version.definition)
    node = definition.node(node_key)
    assert node is not None
    attempt = await attempts.create_attempt(
        db_session, run=run, node=node, input_payload={"brief": "задача"}
    )
    return run, attempt


async def test_attempt_created_with_number_and_event(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Попытка создаётся с номером и входным payload, событие не содержит значений (D8, D14)."""

    _, attempt = await _run_with_node(db_session, workspace_id, project_id)

    assert attempt.status == ATTEMPT_QUEUED
    assert attempt.attempt == 1
    assert attempt.node_key == "developer"
    assert attempt.node_type == "agent"
    assert attempt.role_key == "developer"
    assert attempt.input_payload == {"brief": "задача"}

    events = await _events(db_session, "workflow.attempt_started")
    assert len(events) == 1
    payload = events[0].payload
    assert payload["node_key"] == "developer"
    assert payload["attempt_number"] == 1
    assert payload["status"] == ATTEMPT_QUEUED
    assert payload["payload_size"] > 0
    # Значения payload в журнал не попадают (D14).
    assert "brief" not in str(payload)
    assert "задача" not in str(payload)


async def test_second_active_attempt_is_rejected(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Пока у прогона есть активная попытка, вторая не создаётся."""

    run, _ = await _run_with_node(db_session, workspace_id, project_id)
    definition = await _definition_of(db_session, run=run)
    node = definition.node("analyst")
    assert node is not None

    with pytest.raises(attempts.AttemptConflictError):
        await attempts.create_attempt(db_session, run=run, node=node)

    assert len(await attempts.list_attempts(db_session, run=run)) == 1


async def test_lease_claim_and_heartbeat(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Исполнитель берёт попытку под lease и продлевает его heartbeat'ом (D8)."""

    _, attempt = await _run_with_node(db_session, workspace_id, project_id)

    claimed = await attempts.claim_attempt(db_session, attempt=attempt, owner="worker-1")

    assert claimed.status == ATTEMPT_RUNNING
    assert claimed.lease_owner == "worker-1"
    lease = claimed.lease_expires_at
    deadline = claimed.deadline_at
    assert lease is not None
    assert deadline is not None

    await attempts.heartbeat_attempt(db_session, attempt=claimed)

    renewed = claimed.lease_expires_at
    assert renewed is not None
    assert renewed >= lease
    assert claimed.heartbeat_at is not None

    await attempts.release_attempt(db_session, attempt=claimed)
    released = await attempts.get_attempt(db_session, attempt_id=claimed.id)
    assert released.lease_owner is None
    assert released.lease_expires_at is None


async def test_executor_lost_after_lease_expired(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Истёкший lease означает потерю исполнителя: попытка отказывает (D8)."""

    _, attempt = await _run_with_node(db_session, workspace_id, project_id)
    await attempts.claim_attempt(db_session, attempt=attempt, owner="worker-1")
    attempt.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.flush()

    lost = await attempts.lose_executor(db_session, attempt=attempt)

    assert lost.status == ATTEMPT_FAILED
    assert lost.error_code == ERROR_EXECUTOR_LOST
    events = await _events(db_session, "workflow.attempt_finished")
    assert len(events) == 1
    assert events[0].payload["error_code"] == ERROR_EXECUTOR_LOST


async def test_node_timeout_requests_turn_cancel(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Срок ноды истёк: попытка отказывает с node_timeout, ход получает запрос отмены (D8)."""

    _, attempt = await _run_with_node(db_session, workspace_id, project_id)
    agent_session = AgentSession(
        workspace_id=workspace_id, project_id=project_id, title="Роль", kind="role"
    )
    db_session.add(agent_session)
    await db_session.flush()
    turn = AgentTurn(session_id=agent_session.id, status=TURN_QUEUED)
    db_session.add(turn)
    await db_session.flush()
    attempt.session_id = agent_session.id
    attempt.turn_id = turn.id
    await db_session.flush()
    await attempts.claim_attempt(db_session, attempt=attempt, owner="worker-1")

    expired = await attempts.expire_attempt(db_session, attempt=attempt)

    assert expired.status == ATTEMPT_FAILED
    assert expired.error_code == ERROR_NODE_TIMEOUT
    await db_session.refresh(turn)
    assert turn.cancel_requested is True


async def test_retry_repeats_node_until_limit(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Повторяемый отказ повторяет ноду с тем же payload, пока не исчерпан предел (D13)."""

    run, attempt = await _run_with_node(db_session, workspace_id, project_id)
    definition = await _definition_of(db_session, run=run)
    node = definition.node("developer")
    assert node is not None

    await attempts.finish_attempt(
        db_session,
        attempt=attempt,
        status=ATTEMPT_FAILED,
        error_code=ERROR_TURN_TIMEOUT,
    )

    assert attempts.should_retry(attempt=attempt, node=node, error_code=ERROR_TURN_TIMEOUT)
    second = await attempts.create_attempt(
        db_session, run=run, node=node, input_payload=attempt.input_payload
    )
    assert second.attempt == 2
    assert second.input_payload == attempt.input_payload

    await attempts.finish_attempt(
        db_session,
        attempt=second,
        status=ATTEMPT_FAILED,
        error_code=ERROR_TURN_TIMEOUT,
    )

    assert not attempts.should_retry(attempt=second, node=node, error_code=ERROR_TURN_TIMEOUT)


async def test_non_retryable_failure_is_not_repeated(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Неповторяемый отказ не повторяется: следующая попытка не создаётся (D13)."""

    run, attempt = await _run_with_node(db_session, workspace_id, project_id)
    definition = await _definition_of(db_session, run=run)
    node = definition.node("developer")
    assert node is not None

    await attempts.finish_attempt(
        db_session,
        attempt=attempt,
        status=ATTEMPT_FAILED,
        error_code=ERROR_NO_HANDOFF,
    )

    assert not attempts.should_retry(attempt=attempt, node=node, error_code=ERROR_NO_HANDOFF)
    assert len(await attempts.list_attempts(db_session, run=run)) == 1


async def test_create_and_finish_are_idempotent(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Повторное создание и повторное завершение не меняют состояние и не дублируют события."""

    run, attempt = await _run_with_node(db_session, workspace_id, project_id)
    definition = await _definition_of(db_session, run=run)
    node = definition.node("developer")
    assert node is not None

    again = await attempts.create_attempt(
        db_session,
        run=run,
        node=node,
        input_payload={"brief": "задача"},
        attempt_number=attempt.attempt,
    )
    assert again.id == attempt.id
    assert len(await _events(db_session, "workflow.attempt_started")) == 1

    await attempts.finish_attempt(
        db_session, attempt=attempt, status=ATTEMPT_SUCCEEDED, outcome=OUTCOME_SUCCESS
    )
    await attempts.finish_attempt(
        db_session,
        attempt=attempt,
        status=ATTEMPT_FAILED,
        error_code=ERROR_EXECUTOR_LOST,
    )

    assert attempt.status == ATTEMPT_SUCCEEDED
    assert attempt.error_code is None
    assert len(await _events(db_session, "workflow.attempt_finished")) == 1


async def _definition_of(db_session: AsyncSession, *, run: Any) -> PlanDefinition:
    version = await db_session.get(WorkflowVersion, run.version_id)
    assert version is not None
    return PlanDefinition.model_validate(version.definition)
