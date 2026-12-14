"""Наблюдаемость движка workflow: span попытки, счётчики бюджета и отсутствие содержимого.

Проверяется, что задача `workflow.node` создаёт span `workflow.node` с типом ноды, её ключом
и номером попытки (D14), что события бюджета сохраняют лимит и накопленный расход токенов
после редакции секретов (D12), и что содержимое плана и значения payload попытки не попадают
в события, метрики, логи и спаны.
"""

from __future__ import annotations

import logging
import uuid
from decimal import Decimal
from typing import Any

import pytest
from app.agent.models import TURN_SUCCEEDED, AgentTurn
from app.agent.turns import complete_turn, mark_running
from app.core.config import Settings
from app.core.db import session_scope
from app.core.redaction import MASK
from app.observability.diagnostics import clear_span_buffer, span_records
from app.observability.tracing import configure_tracing, start_span
from app.worker.models import Job
from app.worker.queue import enqueue
from app.workflow import attempts, budgets, engine
from app.workflow.contracts import ERROR_BUDGET_EXHAUSTED
from app.workflow.events import BUDGET_CHANGED, BUDGET_EXHAUSTED
from app.workflow.models import ExecutionRun, NodeExecution
from prometheus_client import REGISTRY, generate_latest
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import TEST_DATABASE_URL
from tests.helpers import read_events
from tests.workflow_helpers import create_task, plan, save_plan, start_run

# Содержимое плана и значения payload попытки: в наблюдаемость не попадают (D14).
PLAN_NODE_TITLE = "Секретное название ноды плана"
INPUT_PAYLOAD_VALUE = "Секретная цель входного payload"
OUTPUT_PAYLOAD_VALUE = "Секретный результат handoff"
SECRETS = (PLAN_NODE_TITLE, INPUT_PAYLOAD_VALUE, OUTPUT_PAYLOAD_VALUE)

TRACED_SETTINGS = Settings(
    environment="test",
    otel_enabled=True,
    log_level="INFO",
    database_url=TEST_DATABASE_URL,
    otel_service_name="berry-test",
)


@pytest.fixture(scope="module", autouse=True)
def enable_tracing() -> None:
    """Включает трассировку для модуля: провайдер создаётся один раз на процесс."""

    configure_tracing(TRACED_SETTINGS)


def _secret_plan() -> dict[str, Any]:
    """План теста с названием ноды, которое не должно попасть в наблюдаемость."""

    return plan(
        nodes=[
            {"key": "analyst", "type": "agent", "title": PLAN_NODE_TITLE, "role": "analyst"},
            {"key": "developer", "type": "agent", "title": "Разработчик", "role": "developer"},
            {"key": "approve", "type": "human_approval", "title": "Приёмка"},
        ],
        limits={"tokens": 1000},
    )


async def _advance_job(db_session: AsyncSession, *, run: ExecutionRun) -> Job:
    return await enqueue(
        db_session,
        type=engine.WORKFLOW_ADVANCE_JOB,
        payload={"run_id": str(run.id), "task_id": str(run.task_id)},
    )


async def _node_job(db_session: AsyncSession, *, attempt: NodeExecution) -> Job:
    return await enqueue(
        db_session,
        type=engine.WORKFLOW_NODE_JOB,
        payload={"attempt_id": str(attempt.id)},
        queue="agent",
    )


async def _prepared_attempt(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    definition: dict[str, Any] | None = None,
) -> tuple[ExecutionRun, NodeExecution]:
    """Прогон с планом и первой попыткой: шаг и ход созданы движком (D8, D10)."""

    task = await create_task(db_session, workspace_id=workspace_id, project_id=project_id)
    await save_plan(
        db_session,
        workspace_id=workspace_id,
        task_id=task.id,
        definition=definition if definition is not None else _secret_plan(),
    )
    run = await start_run(db_session, workspace_id=workspace_id, task_id=task.id)
    await db_session.commit()
    await engine.workflow_advance_handler(db_session, await _advance_job(db_session, run=run))
    await db_session.commit()
    created = await attempts.list_attempts(db_session, run=run)
    assert len(created) == 1
    return run, created[0]


def _patch_execute_turn(monkeypatch: Any) -> None:
    """Подменяет исполнение хода: ход завершается без обращения к провайдеру модели."""

    async def _fake_execute_turn(*, turn_id: uuid.UUID, **kwargs: Any) -> str:
        async with session_scope() as session:
            turn = await session.get(AgentTurn, turn_id)
            assert turn is not None
            await mark_running(session, turn=turn)
            await complete_turn(session, turn=turn)
        return TURN_SUCCEEDED

    monkeypatch.setattr("app.workflow.engine.execute_turn", _fake_execute_turn)


async def _run_node_attempt(
    db_session: AsyncSession, *, attempt: NodeExecution
) -> tuple[str, list[dict[str, Any]]]:
    """Исполняет попытку ноды внутри родительского спана и возвращает его trace и спаны."""

    clear_span_buffer()
    with start_span("test.node") as parent:
        trace_id = f"{parent.get_span_context().trace_id:032x}"
        job = await _node_job(db_session, attempt=attempt)
        await engine.workflow_node_handler(db_session, job)
    await db_session.commit()
    return trace_id, span_records([trace_id])


async def test_node_span_carries_node_identifiers_without_content(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: Any,
) -> None:
    """Спан `workflow.node` содержит тип ноды, её ключ и номер попытки (D14)."""

    _, attempt = await _prepared_attempt(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    attempt.input_payload = {"goal": INPUT_PAYLOAD_VALUE}
    attempt.output_payload = {"result": OUTPUT_PAYLOAD_VALUE}
    await db_session.flush()
    _patch_execute_turn(monkeypatch)

    _, spans = await _run_node_attempt(db_session, attempt=attempt)

    node_spans = [record for record in spans if record["name"] == "workflow.node"]
    assert len(node_spans) == 1
    attributes = node_spans[0]["attributes"]
    assert set(attributes) == {"workflow.node_type", "workflow.node_key", "workflow.attempt"}
    assert attributes["workflow.node_type"] == "agent"
    assert attributes["workflow.node_key"] == "analyst"
    assert attributes["workflow.attempt"] == 1
    for secret in SECRETS:
        assert secret not in str(attributes)


async def test_budget_events_keep_token_counters_after_redaction(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """События бюджета сохраняют лимит и накопленный расход токенов после редакции (D12)."""

    run, _ = await _prepared_attempt(db_session, workspace_id=workspace_id, project_id=project_id)
    run.spent_cost_usd = Decimal("1.500000")
    run.spent_tokens = 1200
    await db_session.flush()

    await budgets.change_budget(db_session, run=run, limits={"cost_usd": 9.0, "tokens": 500000})
    await budgets.publish_stop(db_session, run=run, error_code=ERROR_BUDGET_EXHAUSTED)
    await db_session.commit()

    changed = await read_events(db_session, event_type=BUDGET_CHANGED)
    assert len(changed) == 1
    payload = changed[0].payload
    assert payload["spent_tokens"] == 1200
    assert payload["spent_cost_usd"] == 1.5
    assert payload["limits"]["tokens"] == 500000
    assert MASK not in str(payload)

    exhausted = await read_events(db_session, event_type=BUDGET_EXHAUSTED)
    assert len(exhausted) == 1
    assert exhausted[0].payload["spent_tokens"] == 1200
    assert exhausted[0].payload["limits"]["tokens"] == 500000
    assert MASK not in str(exhausted[0].payload)


async def test_plan_contents_and_attempt_payload_stay_out_of_observability(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Содержимое плана и значения payload попытки не попадают в события, метрики, логи и спаны."""

    caplog.set_level(logging.INFO)
    _, attempt = await _prepared_attempt(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    attempt.input_payload = {"goal": INPUT_PAYLOAD_VALUE}
    attempt.output_payload = {"result": OUTPUT_PAYLOAD_VALUE}
    await db_session.flush()
    _patch_execute_turn(monkeypatch)

    _, spans = await _run_node_attempt(db_session, attempt=attempt)

    events = await read_events(db_session)
    assert events
    exposition = generate_latest(REGISTRY).decode("utf-8")
    assert spans
    for secret in SECRETS:
        for event in events:
            assert secret not in str(event.payload)
        assert secret not in exposition
        assert secret not in caplog.text
        for record in spans:
            assert secret not in str(record["attributes"])
