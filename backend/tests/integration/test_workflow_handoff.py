"""Граф-осознанный handoff v2: универсальный конверт, `output_schema` и защита от дубля.

Проверяется, что handoff фиксирует исход и универсальный конверт в `NodeExecution`,
поддерживает переходы в безмодельные узлы без `to_role`, отклоняет повторный вызов с
`handoff_already_done`, проверяет `output_schema` с возвратом `loc`, сохраняет код ошибки
в `AgentToolCall`, а исход узла определяется handoff, его отсутствием или отказом хода.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from app.agent.adapters import Done, TextDelta, ToolCall
from app.agent.assignments import replace_chain
from app.agent.models import AgentTurn
from app.agent.turns import complete_turn, fail_turn, mark_running
from app.office.contracts import (
    ERROR_HANDOFF_ALREADY_DONE,
    ERROR_HANDOFF_NOT_ALLOWED,
    ERROR_INVALID_HANDOFF_PAYLOAD,
)
from app.office.roles import ROLE_ANALYST
from app.tools.contracts import ToolRunContext
from app.tools.models import AgentToolCall
from app.workflow import attempts, engine
from app.workflow.catalog import AgentNode, PlanDefinition
from app.workflow.contracts import (
    ATTEMPT_FAILED,
    ATTEMPT_SUCCEEDED,
    ERROR_NO_HANDOFF,
    ERROR_OUTCOME_REQUIRED,
    OUTCOME_FAILURE,
    OUTCOME_SUCCESS,
)
from app.workflow.models import ExecutionRun, NodeExecution
from app.workflow.tools.handoff import WorkflowHandoffTool
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.agent_helpers import ModelSpec, ScriptedAdapter, seed_model_chain
from tests.workflow_helpers import create_task, plan, save_plan, start_run

WORKSPACE_URL = "https://models.example.com/v1"
DEVELOPER_ROLE = "developer"


async def _attempt_with_turn(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    node_key: str = "analyst",
    definition: dict[str, Any] | None = None,
) -> tuple[ExecutionRun, NodeExecution, ToolRunContext]:
    """Исполнение узла с `AgentSession` и `AgentTurn`: контекст вызова тулза."""

    task = await create_task(db_session, workspace_id=workspace_id, project_id=project_id)
    version = await save_plan(
        db_session, workspace_id=workspace_id, task_id=task.id, definition=definition
    )
    run = await start_run(db_session, workspace_id=workspace_id, task_id=task.id)
    await db_session.commit()
    parsed = PlanDefinition.model_validate(version.definition)
    node = parsed.node(node_key)
    assert isinstance(node, AgentNode)
    attempt = await attempts.create_attempt(
        db_session, run=run, node=node, input_payload={"goal": "Собрать спецификацию"}
    )
    await engine._prepare_agent_execution(db_session, run=run, execution=attempt, node=node)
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


async def test_handoff_in_run_records_outcome_and_envelope(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Handoff в прогоне пишет исход и универсальный конверт и возвращает следующий узел."""

    _, attempt, ctx = await _attempt_with_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )

    result = await WorkflowHandoffTool().execute(
        {
            "outcome": "success",
            "summary": "Спецификация готова",
            "details": {"goal": "Собрать спецификацию"},
        },
        ctx,
    )

    assert result.is_error is False, result.content
    answer = json.loads(result.content)
    assert answer["next_node_key"] == "developer"
    assert answer["outcome"] == "success"
    assert answer["to_role"] == DEVELOPER_ROLE

    attempt_id = attempt.id
    db_session.expire_all()
    stored = await attempts.get_attempt(db_session, attempt_id=attempt_id)
    assert stored.outcome == "success"
    assert stored.output_payload is not None
    assert stored.output_payload["summary"] == "Спецификация готова"
    assert stored.output_payload["details"]["goal"] == "Собрать спецификацию"


async def test_handoff_to_node_without_model_works_without_to_role(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Ребро ведёт в безмодельный узел `human_approval`: `to_role` не требуется."""

    _, attempt, ctx = await _attempt_with_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        node_key="developer",
    )

    result = await WorkflowHandoffTool().execute(
        {
            "outcome": "success",
            "summary": "Спецификация собрана",
            "details": {"result": "Спецификация собрана"},
        },
        ctx,
    )

    assert result.is_error is False, result.content
    answer = json.loads(result.content)
    assert answer["next_node_key"] == "approve"
    assert answer["outcome"] == OUTCOME_SUCCESS
    assert answer["to_role"] is None

    attempt_id = attempt.id
    db_session.expire_all()
    stored = await attempts.get_attempt(db_session, attempt_id=attempt_id)
    assert stored.outcome == OUTCOME_SUCCESS
    assert stored.output_payload is not None
    assert stored.output_payload["details"] == {"result": "Спецификация собрана"}


async def test_handoff_second_call_returns_handoff_already_done(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Повторный вызов `handoff` в том же узле отклоняется с `handoff_already_done`."""

    _, attempt, ctx = await _attempt_with_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )

    first = await WorkflowHandoffTool().execute(
        {"outcome": "success", "summary": "Первый вызов"}, ctx
    )
    assert first.is_error is False

    second = await WorkflowHandoffTool().execute(
        {"outcome": "success", "summary": "Второй вызов"}, ctx
    )
    assert second.is_error is True
    assert second.error_code == ERROR_HANDOFF_ALREADY_DONE

    attempt_id = attempt.id
    db_session.expire_all()
    stored = await attempts.get_attempt(db_session, attempt_id=attempt_id)
    assert stored.output_payload is not None
    assert stored.output_payload["summary"] == "Первый вызов"


async def test_handoff_without_outcome_returns_outcome_required(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Handoff без исхода отклоняется: код `outcome_required`, исход не пишется."""

    _, attempt, ctx = await _attempt_with_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )

    result = await WorkflowHandoffTool().execute(
        {"summary": "Без исхода", "details": {"goal": "Собрать"}},
        ctx,
    )

    assert result.is_error is True
    assert result.error_code == ERROR_OUTCOME_REQUIRED
    attempt_id = attempt.id
    db_session.expire_all()
    stored = await attempts.get_attempt(db_session, attempt_id=attempt_id)
    assert stored.outcome is None


async def test_handoff_without_edge_returns_handoff_not_allowed(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Исхода нет среди исходящих рёбер узла: код `handoff_not_allowed`, исход не пишется."""

    _, attempt, ctx = await _attempt_with_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )

    result = await WorkflowHandoffTool().execute(
        {"outcome": "rework", "summary": "Недопустимый исход"},
        ctx,
    )

    assert result.is_error is True
    assert result.error_code == ERROR_HANDOFF_NOT_ALLOWED
    attempt_id = attempt.id
    db_session.expire_all()
    stored = await attempts.get_attempt(db_session, attempt_id=attempt_id)
    assert stored.outcome is None


async def test_handoff_with_foreign_role_returns_handoff_not_allowed(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Явно переданный `to_role` противоречит профилю целевого узла: `handoff_not_allowed`."""

    _, _attempt, ctx = await _attempt_with_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )

    result = await WorkflowHandoffTool().execute(
        {"to_role": "tester", "outcome": "success", "summary": "Готово"},
        ctx,
    )

    assert result.is_error is True
    assert result.error_code == ERROR_HANDOFF_NOT_ALLOWED


async def test_handoff_with_invalid_output_schema_returns_loc(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """`details` не проходит `node.output_schema`: `invalid_handoff_payload` и точные `loc`."""

    definition = plan()
    definition["nodes"][0]["output_schema"] = {
        "type": "object",
        "required": ["goal"],
        "properties": {"goal": {"type": "string", "minLength": 3}},
        "additionalProperties": False,
    }
    _, attempt, ctx = await _attempt_with_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        definition=definition,
    )

    result = await WorkflowHandoffTool().execute(
        {"outcome": "success", "details": {"unknown": "значение"}},
        ctx,
    )

    assert result.is_error is True
    assert result.error_code == ERROR_INVALID_HANDOFF_PAYLOAD
    body = json.loads(result.content)
    assert body["error"] == ERROR_INVALID_HANDOFF_PAYLOAD
    assert any(problem["loc"] == ["details"] for problem in body["problems"])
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
    """Исход узла берётся из handoff: узел успешен с исходом `success`."""

    run, attempt, ctx = await _attempt_with_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    await WorkflowHandoffTool().execute(
        {"outcome": "success", "details": {"goal": "Собрать спецификацию"}},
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
    """Успешный ход без handoff: узел отказывает с кодом `no_handoff`."""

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
    """Отказ хода: узел отказывает с кодом причины хода."""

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
    """Код ошибки handoff сохраняется в записи вызова тулза."""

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
                arguments={"outcome": "success", "to_role": "tester", "summary": "Чужая роль"},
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
    await engine.execution_run_node_handler(db_session, job)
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
    assert calls[0].error_code == ERROR_HANDOFF_NOT_ALLOWED
