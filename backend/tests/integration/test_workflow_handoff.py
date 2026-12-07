"""Handoff по плану: выбор ребра, коды ошибок и исход попытки ноды (D5, D4).

Проверяется, что handoff в прогоне пишет исход и payload в попытку и возвращает
ключ следующей ноды, что план отклоняет handoff без ребра и без роли получателя,
что коды ошибок доходят до модели и сохраняются в записи вызова, а исход попытки
определяется handoff, отсутствием handoff или отказом хода.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from app.agent.adapters import Done, TextDelta, ToolCall
from app.agent.assignments import replace_chain
from app.agent.models import AgentTurn
from app.agent.turns import complete_turn, fail_turn, mark_running
from app.office.roles import ROLE_ANALYST
from app.tools.contracts import ToolRunContext
from app.tools.models import AgentToolCall
from app.workflow import attempts, engine
from app.workflow.catalog import PlanDefinition
from app.workflow.contracts import (
    ATTEMPT_FAILED,
    ATTEMPT_SUCCEEDED,
    ERROR_HANDOFF_NOT_IN_PLAN,
    ERROR_INVALID_HANDOFF_PAYLOAD,
    ERROR_NO_HANDOFF,
    ERROR_OUTCOME_REQUIRED,
    OUTCOME_FAILURE,
    OUTCOME_SUCCESS,
)
from app.workflow.models import NodeAttempt, WorkflowRun
from app.workflow.tools.handoff import WorkflowHandoffTool
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.agent_helpers import ModelSpec, ScriptedAdapter, seed_model_chain
from tests.workflow_helpers import create_task, save_plan, start_run

WORKSPACE_URL = "https://models.example.com/v1"
DEVELOPER_ROLE = "developer"


async def _attempt_with_turn(
    db_session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> tuple[WorkflowRun, NodeAttempt, ToolRunContext]:
    """Попытка ноды с шагом и ходом: контекст вызова тулза для прогона (D5)."""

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
    session_id = attempt.session_id
    turn_id = attempt.turn_id
    assert session_id is not None
    assert turn_id is not None
    ctx = ToolRunContext(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=session_id,
        turn_id=turn_id,
        tool_call_id=uuid.uuid4(),
    )
    return run, attempt, ctx


async def test_handoff_in_run_records_outcome_and_payload(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Handoff в прогоне пишет исход и payload в попытку и даёт ключ следующей ноды (D5)."""

    _, attempt, ctx = await _attempt_with_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )

    result = await WorkflowHandoffTool().execute(
        {
            "to_role": DEVELOPER_ROLE,
            "outcome": "success",
            "payload": {"goal": "Собрать спецификацию"},
        },
        ctx,
    )

    assert result.is_error is False
    answer = json.loads(result.content)
    assert answer["next_node_key"] == "developer"
    assert answer["outcome"] == "success"

    attempt_id = attempt.id
    db_session.expire_all()
    stored = await attempts.get_attempt(db_session, attempt_id=attempt_id)
    assert stored.outcome == "success"
    assert stored.output_payload is not None
    # Payload приводится к контракту роли-получателя: значения по умолчанию дописываются.
    assert stored.output_payload["goal"] == "Собрать спецификацию"
    assert stored.output_payload["constraints"] == []


async def test_handoff_to_node_without_model_is_allowed(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Ребро ведёт в ноду приёмки: handoff пишет исход и payload, роль не проверяется (D5)."""

    task = await create_task(db_session, workspace_id=workspace_id, project_id=project_id)
    version = await save_plan(db_session, workspace_id=workspace_id, task_id=task.id)
    run = await start_run(db_session, workspace_id=workspace_id, task_id=task.id)
    await db_session.commit()
    definition = PlanDefinition.model_validate(version.definition)
    node = definition.node("developer")
    assert node is not None
    attempt = await attempts.create_attempt(
        db_session, run=run, node=node, input_payload={"goal": "Собрать спецификацию"}
    )
    await db_session.commit()
    await engine.dispatch_attempt(db_session, run=run, attempt=attempt, node=node)
    await db_session.commit()
    session_id = attempt.session_id
    turn_id = attempt.turn_id
    assert session_id is not None
    assert turn_id is not None
    ctx = ToolRunContext(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=session_id,
        turn_id=turn_id,
        tool_call_id=uuid.uuid4(),
    )

    result = await WorkflowHandoffTool().execute(
        {
            "to_role": "ceo",
            "outcome": "success",
            "payload": {"result": "Спецификация собрана"},
        },
        ctx,
    )

    assert result.is_error is False, result.content
    answer = json.loads(result.content)
    assert answer["next_node_key"] == "approve"
    assert answer["outcome"] == OUTCOME_SUCCESS

    attempt_id = attempt.id
    db_session.expire_all()
    stored = await attempts.get_attempt(db_session, attempt_id=attempt_id)
    assert stored.outcome == OUTCOME_SUCCESS
    # У ноды без модели контракта получателя нет: payload сохраняется как переданный объект.
    assert stored.output_payload == {"result": "Спецификация собрана"}


async def test_handoff_without_outcome_returns_outcome_required(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Handoff без исхода отклоняется: код `outcome_required`, исход не пишется (D5)."""

    _, attempt, ctx = await _attempt_with_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )

    result = await WorkflowHandoffTool().execute(
        {"to_role": DEVELOPER_ROLE, "payload": {"goal": "Собрать"}},
        ctx,
    )

    assert result.is_error is True
    assert result.error_code == ERROR_OUTCOME_REQUIRED
    attempt_id = attempt.id
    db_session.expire_all()
    stored = await attempts.get_attempt(db_session, attempt_id=attempt_id)
    assert stored.outcome is None


async def test_handoff_without_edge_returns_handoff_not_in_plan(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Ребра в плане нет: код `handoff_not_in_plan`, исход не пишется (D5)."""

    _, attempt, ctx = await _attempt_with_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )

    result = await WorkflowHandoffTool().execute(
        {
            "to_role": DEVELOPER_ROLE,
            "outcome": "rework",
            "payload": {"goal": "Собрать"},
        },
        ctx,
    )

    assert result.is_error is True
    assert result.error_code == ERROR_HANDOFF_NOT_IN_PLAN
    attempt_id = attempt.id
    db_session.expire_all()
    stored = await attempts.get_attempt(db_session, attempt_id=attempt_id)
    assert stored.outcome is None


async def test_handoff_with_foreign_role_returns_handoff_not_in_plan(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Ребро ведёт в другую роль: код `handoff_not_in_plan` (D5)."""

    _, _attempt, ctx = await _attempt_with_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )

    result = await WorkflowHandoffTool().execute(
        {
            "to_role": "tester",
            "outcome": "success",
            "payload": {"summary": "Готово"},
        },
        ctx,
    )

    assert result.is_error is True
    assert result.error_code == ERROR_HANDOFF_NOT_IN_PLAN


async def test_handoff_with_invalid_payload_returns_invalid_payload_code(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Payload не проходит контракт получателя: код `invalid_handoff_payload` (D5)."""

    _, attempt, ctx = await _attempt_with_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )

    result = await WorkflowHandoffTool().execute(
        {
            "to_role": DEVELOPER_ROLE,
            "outcome": "success",
            "payload": {"unknown": "значение"},
        },
        ctx,
    )

    assert result.is_error is True
    assert result.error_code == ERROR_INVALID_HANDOFF_PAYLOAD
    attempt_id = attempt.id
    db_session.expire_all()
    stored = await attempts.get_attempt(db_session, attempt_id=attempt_id)
    assert stored.outcome is None


async def test_attempt_outcome_is_taken_from_handoff(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Исход попытки берётся из handoff: попытка успешна с исходом `success` (D4)."""

    run, attempt, ctx = await _attempt_with_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    await WorkflowHandoffTool().execute(
        {
            "to_role": DEVELOPER_ROLE,
            "outcome": "success",
            "payload": {"goal": "Собрать спецификацию"},
        },
        ctx,
    )
    turn = await db_session.get(AgentTurn, attempt.turn_id)
    assert turn is not None
    await mark_running(db_session, turn=turn)
    await complete_turn(db_session, turn=turn)
    await db_session.commit()

    finished = await engine.finish_attempt_by_turn(db_session, run=run, attempt=attempt)

    assert finished.status == ATTEMPT_SUCCEEDED
    assert finished.outcome == OUTCOME_SUCCESS
    assert finished.error_code is None


async def test_attempt_without_handoff_fails_with_no_handoff(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Успешный ход без handoff: попытка отказывает с кодом `no_handoff` (D4)."""

    run, attempt, _ = await _attempt_with_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    turn = await db_session.get(AgentTurn, attempt.turn_id)
    assert turn is not None
    await mark_running(db_session, turn=turn)
    await complete_turn(db_session, turn=turn)
    await db_session.commit()

    finished = await engine.finish_attempt_by_turn(db_session, run=run, attempt=attempt)

    assert finished.status == ATTEMPT_FAILED
    assert finished.error_code == ERROR_NO_HANDOFF
    assert finished.outcome == OUTCOME_FAILURE


async def test_attempt_keeps_turn_error_code(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отказ хода: попытка отказывает с кодом причины хода (D4)."""

    run, attempt, _ = await _attempt_with_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    turn = await db_session.get(AgentTurn, attempt.turn_id)
    assert turn is not None
    await fail_turn(db_session, turn=turn, error_code="provider_unavailable")
    await db_session.commit()

    finished = await engine.finish_attempt_by_turn(db_session, run=run, attempt=attempt)

    assert finished.status == ATTEMPT_FAILED
    assert finished.error_code == "provider_unavailable"
    assert finished.outcome == OUTCOME_FAILURE


async def test_handoff_error_code_saved_in_tool_call(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: Any,
) -> None:
    """Код ошибки handoff сохраняется в записи вызова тулза (D11)."""

    model_ids = await seed_model_chain(
        db_session, workspace_id=workspace_id, models=[ModelSpec(base_url=WORKSPACE_URL)]
    )
    await replace_chain(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        model_ids=model_ids,
        role_key=ROLE_ANALYST,
    )
    _, attempt, _ = await _attempt_with_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )

    adapter = ScriptedAdapter(
        [
            ToolCall(
                id="call_1",
                name="handoff",
                arguments={"to_role": DEVELOPER_ROLE, "payload": {"goal": "Собрать"}},
            ),
            Done("tool_calls"),
        ],
        [TextDelta("Готово"), Done("stop")],
    )
    monkeypatch.setattr(
        "app.agent.loop.build_adapter",
        lambda resolved, *, factory=None, timeout_seconds=None: adapter,
    )

    job = await engine.enqueue_node(db_session, attempt=attempt)
    await engine.workflow_node_handler(db_session, job)
    await db_session.commit()

    calls = (
        (
            await db_session.execute(
                select(AgentToolCall).where(AgentToolCall.turn_id == attempt.turn_id)
            )
        )
        .scalars()
        .all()
    )
    assert len(calls) == 1
    assert calls[0].name == "handoff"
    assert calls[0].error_code == ERROR_OUTCOME_REQUIRED
