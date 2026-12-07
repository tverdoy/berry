"""Шаг попытки ноды: шаг задачи, сессия роли, ход без очереди и контекст промпта (D8).

Проверяется, что шаг попытки получает роль ноды и ссылку на попытку, сессия роли
создаётся на попытку, ход не ставится в очередь, а системный промпт хода содержит
инструкцию роли, задачу, входной payload попытки и артефакты задачи.
"""

from __future__ import annotations

import uuid
from typing import Any

from app.agent.models import SESSION_KIND_ROLE, TURN_QUEUED, AgentSession, AgentTurn
from app.office.artifacts import create_artifact
from app.office.contracts import ARTIFACT_SPEC, STEP_SOURCE_AGENT
from app.office.models import Task, TaskStep
from app.office.runner import turn_system_prompt
from app.workflow import attempts, engine
from app.workflow.catalog import PlanDefinition
from app.workflow.contracts import ERROR_TURN_TIMEOUT
from app.workflow.models import NodeAttempt, WorkflowVersion
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.agent_helpers import read_journal, read_messages
from tests.workflow_helpers import (
    TASK_TITLE,
    create_task,
    save_plan,
    start_run,
)

ANALYST_ROLE = "analyst"
ARTIFACT_TITLE = "Спецификация"
ARTIFACT_CONTENT = "Тело спецификации"


async def _attempt_with_step(
    db_session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> tuple[Any, NodeAttempt]:
    """Попытка ноды с шагом, сессией роли и ходом: их создаёт движок (D8)."""

    task = await create_task(db_session, workspace_id=workspace_id, project_id=project_id)
    version = await save_plan(db_session, workspace_id=workspace_id, task_id=task.id)
    run = await start_run(db_session, workspace_id=workspace_id, task_id=task.id)
    await db_session.commit()
    definition = PlanDefinition.model_validate(version.definition)
    node = definition.node("analyst")
    assert node is not None
    attempt = await attempts.create_attempt(
        db_session, run=run, node=node, input_payload={"goal": "Собрать спецификацию"}
    )
    await db_session.commit()
    await engine.dispatch_attempt(db_session, run=run, attempt=attempt, node=node)
    await db_session.commit()
    return run, attempt


async def test_attempt_step_has_role_link_and_role_session(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Шаг попытки: роль ноды, ссылка на попытку, сессия роли и ход без очереди (D8)."""

    _, attempt = await _attempt_with_step(
        db_session, workspace_id=workspace_id, project_id=project_id
    )

    step = await db_session.get(TaskStep, attempt.step_id)
    assert step is not None
    assert step.role_key == ANALYST_ROLE
    assert step.source == STEP_SOURCE_AGENT
    assert step.attempt_id == attempt.id
    assert step.session_id == attempt.session_id
    assert step.turn_id == attempt.turn_id

    agent_session = await db_session.get(AgentSession, attempt.session_id)
    assert agent_session is not None
    assert agent_session.kind == SESSION_KIND_ROLE
    assert agent_session.role_key == ANALYST_ROLE
    assert agent_session.step_id == step.id

    turn = await db_session.get(AgentTurn, attempt.turn_id)
    assert turn is not None
    assert turn.status == TURN_QUEUED
    # Ход попытки исполняет движок: задачи в очереди у него нет (D8).
    assert turn.job_id is None

    messages = await read_messages(db_session, session_id=agent_session.id)
    assert len(messages) == 1
    assert "analyst" in messages[0].content
    assert "попытка 1" in messages[0].content


async def test_attempt_step_publishes_step_started_event(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Шаг попытки публикует `task.step_started` (office-runner)."""

    _, attempt = await _attempt_with_step(
        db_session, workspace_id=workspace_id, project_id=project_id
    )

    step_id = attempt.step_id
    events = await read_journal(db_session, event_type="task.step_started")
    assert len(events) == 1
    payload = events[0].payload
    assert payload["entity_id"] == str(step_id)
    assert payload["role_key"] == ANALYST_ROLE
    assert payload["source"] == STEP_SOURCE_AGENT
    # Значения payload попытки в журнал не попадают (D14).
    assert "Собрать спецификацию" not in str(payload)


async def test_attempt_prompt_carries_task_payload_and_artifacts(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Системный промпт хода: инструкция роли, задача, payload попытки и артефакты (D8)."""

    run, attempt = await _attempt_with_step(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    task = await db_session.get(Task, run.task_id)
    assert task is not None
    await create_artifact(
        db_session,
        workspace_id=workspace_id,
        task=task,
        kind=ARTIFACT_SPEC,
        title=ARTIFACT_TITLE,
        content=ARTIFACT_CONTENT,
    )
    await db_session.commit()

    agent_session = await db_session.get(AgentSession, attempt.session_id)
    assert agent_session is not None
    prompt = await turn_system_prompt(db_session, agent_session=agent_session)

    assert prompt is not None
    assert TASK_TITLE in prompt
    assert "Собрать спецификацию" in prompt
    assert ARTIFACT_TITLE in prompt
    assert ARTIFACT_CONTENT in prompt


async def test_repeated_attempt_creates_new_step_and_session(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Повтор ноды: новый шаг и новая сессия роли, прежние остаются в истории (D8)."""

    from app.agent.turns import fail_turn

    run, attempt = await _attempt_with_step(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    first_step = attempt.step_id
    first_session = attempt.session_id
    turn = await db_session.get(AgentTurn, attempt.turn_id)
    assert turn is not None
    await fail_turn(db_session, turn=turn, error_code=ERROR_TURN_TIMEOUT)
    await db_session.commit()
    await engine.finish_attempt_by_turn(db_session, run=run, attempt=attempt)
    await db_session.commit()

    version = await db_session.get(WorkflowVersion, run.version_id)
    assert version is not None
    definition = PlanDefinition.model_validate(version.definition)
    node = definition.node("analyst")
    assert node is not None
    retry = await attempts.create_attempt(
        db_session, run=run, node=node, input_payload=attempt.input_payload
    )
    await db_session.commit()
    await engine.dispatch_attempt(db_session, run=run, attempt=retry, node=node)
    await db_session.commit()

    assert retry.step_id != first_step
    assert retry.session_id != first_session
    steps = (
        (await db_session.execute(select(TaskStep).where(TaskStep.task_id == run.task_id)))
        .scalars()
        .all()
    )
    assert len(steps) == 2
