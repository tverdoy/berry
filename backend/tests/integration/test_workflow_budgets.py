"""Бюджет прогона, лимиты итераций и rework, circuit breaker (D12)."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import pytest
from app.agent.models import TURN_QUEUED, AgentSession, AgentTurn, AgentUsage
from app.core.config import get_settings
from app.events.models import Event
from app.office.models import Notification, Task
from app.office.notifications import get_recipient_resolver, set_recipient_resolver
from app.workflow import attempts, budgets, plans, runs
from app.workflow.catalog import PlanDefinition
from app.workflow.contracts import (
    ATTEMPT_FAILED,
    ATTEMPT_SUCCEEDED,
    ERROR_BUDGET_EXHAUSTED,
    ERROR_CIRCUIT_BREAKER_OPEN,
    ERROR_ITERATION_LIMIT_REACHED,
    ERROR_REWORK_LIMIT_REACHED,
    ERROR_TURN_TIMEOUT,
    OUTCOME_FAILURE,
    OUTCOME_REWORK,
    RUN_FAILED,
)
from app.workflow.models import NodeAttempt, WorkflowVersion
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

KNOWN_ROLES = frozenset({"team_lead", "analyst", "developer", "tester"})


class _FixedResolver:
    """Резолвер получателей уведомлений с одним адресатом."""

    def __init__(self, user_id: uuid.UUID) -> None:
        self._user_id = user_id

    async def resolve(
        self,
        session: AsyncSession,
        *,
        workspace_id: uuid.UUID,
        project_id: uuid.UUID,
        action: str,
    ) -> list[uuid.UUID]:
        return [self._user_id]


@pytest.fixture
async def notifier(db_session: AsyncSession) -> Any:
    """Участник, которому уходят уведомления о прогоне."""

    from app.identity.models import User

    user = User(username=f"owner-{uuid.uuid4().hex[:8]}", password_hash="hash")
    db_session.add(user)
    await db_session.flush()
    previous = get_recipient_resolver()
    set_recipient_resolver(_FixedResolver(user.id))
    try:
        yield user.id
    finally:
        set_recipient_resolver(previous)


def _plan(**overrides: Any) -> dict[str, Any]:
    plan: dict[str, Any] = {
        "start": "analyst",
        "nodes": [
            {"key": "analyst", "type": "agent", "title": "Аналитик", "role": "analyst"},
            {"key": "developer", "type": "agent", "title": "Разработчик", "role": "developer"},
            {"key": "approve", "type": "human_approval", "title": "Приёмка"},
        ],
        "edges": [
            {"from_key": "analyst", "to_key": "developer", "condition": "success"},
            {"from_key": "analyst", "to_key": "developer", "condition": "rework"},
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


async def _run(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    definition: dict[str, Any] | None = None,
    node_key: str = "analyst",
) -> tuple[Any, NodeAttempt]:
    """Прогон на активной версии плана и попытка указанной ноды."""

    task = await _task(db_session, workspace_id, project_id)
    version = await plans.save_version(
        db_session,
        workspace_id=workspace_id,
        task_id=task.id,
        definition=definition if definition is not None else _plan(),
        known_roles=KNOWN_ROLES,
    )
    run = await runs.create_run(db_session, workspace_id=workspace_id, task_id=task.id)
    node = PlanDefinition.model_validate(version.definition).node(node_key)
    assert node is not None
    attempt = await attempts.create_attempt(db_session, run=run, node=node)
    return run, attempt


async def _node(db_session: AsyncSession, *, run: Any) -> Any:
    """Нода разработчика текущей версии плана прогона."""

    version = await db_session.get(WorkflowVersion, run.version_id)
    assert version is not None
    node = PlanDefinition.model_validate(version.definition).node("developer")
    assert node is not None
    return node


async def _usage(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    *,
    attempt: NodeAttempt,
    cost: Decimal,
    input_tokens: int,
    output_tokens: int,
) -> AgentTurn:
    """Запись расхода хода попытки."""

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
    db_session.add(
        AgentUsage(
            session_id=agent_session.id,
            turn_id=turn.id,
            provider_type="openai",
            model_identifier="test-model",
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost=cost,
        )
    )
    await db_session.flush()
    return turn


async def _events(db_session: AsyncSession, event_type: str) -> list[Event]:
    result = await db_session.execute(
        select(Event).where(Event.type == event_type).order_by(Event.seq)
    )
    return list(result.scalars().all())


async def test_spend_counted_from_agent_usage(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Расход прогона считается по записям расхода ходов попыток (D12)."""

    run, attempt = await _run(db_session, workspace_id, project_id)
    await _usage(
        db_session,
        workspace_id,
        project_id,
        attempt=attempt,
        cost=Decimal("0.250000"),
        input_tokens=100,
        output_tokens=40,
    )

    spend = await budgets.run_spend(db_session, run=run)
    assert spend.cost_usd == Decimal("0.250000")
    assert spend.tokens == 140

    stored = await budgets.refresh_run_spend(db_session, run=run)
    assert stored.cost_usd == Decimal("0.250000")
    assert run.spent_cost_usd == Decimal("0.250000")
    assert run.spent_tokens == 140


async def test_turn_without_usage_keeps_spend(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Ход без записи расхода не меняет накопленный расход прогона (D12)."""

    run, attempt = await _run(db_session, workspace_id, project_id)
    await _usage(
        db_session,
        workspace_id,
        project_id,
        attempt=attempt,
        cost=Decimal("0.100000"),
        input_tokens=10,
        output_tokens=5,
    )
    await budgets.refresh_run_spend(db_session, run=run)

    other = await _task(db_session, workspace_id, project_id)
    assert other.id != run.task_id
    spend = await budgets.run_spend(db_session, run=run)
    assert spend.cost_usd == Decimal("0.100000")
    assert spend.tokens == 15


async def test_limits_from_settings_and_plan(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Лимиты прогона берутся из настроек, план может только снизить их (D12)."""

    settings = get_settings()
    run, _ = await _run(db_session, workspace_id, project_id)

    limits = budgets.run_limits(run)
    assert limits[budgets.LIMIT_COST_USD] == float(settings.workflow_budget_cost_usd)
    assert limits[budgets.LIMIT_TOKENS] == int(settings.workflow_budget_tokens)
    assert limits[budgets.LIMIT_MAX_ITERATIONS] == int(settings.workflow_max_iterations)
    assert limits[budgets.LIMIT_MAX_REWORK] == int(settings.workflow_max_rework)

    plan = _plan(limits={"cost_usd": 1.0, "tokens": 1000})
    lowered, _ = await _run(db_session, workspace_id, project_id, definition=plan)
    lowered_limits = budgets.run_limits(lowered)
    assert lowered_limits[budgets.LIMIT_COST_USD] == 1.0
    assert lowered_limits[budgets.LIMIT_TOKENS] == 1000


async def test_budget_blocks_new_attempt(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Достижение лимита стоимости не даёт создать новую попытку (D12)."""

    run, attempt = await _run(db_session, workspace_id, project_id)
    await _usage(
        db_session,
        workspace_id,
        project_id,
        attempt=attempt,
        cost=Decimal("0.250000"),
        input_tokens=100,
        output_tokens=40,
    )
    run.limits = {
        budgets.LIMIT_COST_USD: 0.1,
        budgets.LIMIT_TOKENS: 1_000_000,
        budgets.LIMIT_MAX_ITERATIONS: 50,
        budgets.LIMIT_MAX_REWORK: 5,
    }
    await db_session.flush()

    status = await budgets.check_budget(db_session, run=run)
    assert status.exhausted is True
    assert status.reason == ERROR_BUDGET_EXHAUSTED

    await attempts.finish_attempt(
        db_session, attempt=attempt, status=ATTEMPT_SUCCEEDED, outcome="success"
    )
    with pytest.raises(budgets.BudgetExhaustedError):
        await attempts.create_attempt(db_session, run=run, node=await _node(db_session, run=run))


async def test_budget_exhausted_stops_run(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    notifier: uuid.UUID,
) -> None:
    """Исчерпание бюджета останавливает прогон: задача блокируется, участникам уходит письмо."""

    run, attempt = await _run(db_session, workspace_id, project_id)
    await _usage(
        db_session,
        workspace_id,
        project_id,
        attempt=attempt,
        cost=Decimal("0.250000"),
        input_tokens=100,
        output_tokens=40,
    )
    run.limits = {
        budgets.LIMIT_COST_USD: 0.1,
        budgets.LIMIT_TOKENS: 1_000_000,
        budgets.LIMIT_MAX_ITERATIONS: 50,
        budgets.LIMIT_MAX_REWORK: 5,
    }
    await db_session.flush()
    await attempts.finish_attempt(
        db_session,
        attempt=attempt,
        status=ATTEMPT_FAILED,
        outcome=OUTCOME_FAILURE,
        error_code=ERROR_TURN_TIMEOUT,
    )

    result = await runs.advance_run(db_session, run=run, attempt=attempt, outcome=OUTCOME_FAILURE)

    assert result is None
    assert run.status == RUN_FAILED
    assert run.error_code == ERROR_BUDGET_EXHAUSTED

    exhausted = await _events(db_session, "workflow.budget_exhausted")
    assert len(exhausted) == 1
    assert exhausted[0].payload["reason"] == ERROR_BUDGET_EXHAUSTED

    task = await db_session.get(Task, run.task_id)
    assert task is not None
    assert task.status == "blocked"

    notifications = list(
        (await db_session.execute(select(Notification).where(Notification.task_id == run.task_id)))
        .scalars()
        .all()
    )
    assert [item.kind for item in notifications] == ["task_blocked"]


async def test_change_budget_keeps_spend(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Изменение бюджета публикует событие и не уменьшает накопленный расход (D12)."""

    run, _ = await _run(db_session, workspace_id, project_id)
    run.spent_cost_usd = Decimal("2.000000")
    run.spent_tokens = 500
    await db_session.flush()

    await budgets.change_budget(db_session, run=run, limits={"cost_usd": 9.0, "tokens": 1000})

    limits = budgets.run_limits(run)
    assert limits[budgets.LIMIT_COST_USD] == 9.0
    assert limits[budgets.LIMIT_TOKENS] == 1000
    assert run.spent_cost_usd == Decimal("2.000000")
    assert run.spent_tokens == 500

    events = await _events(db_session, "workflow.budget_changed")
    assert len(events) == 1
    payload = events[0].payload
    assert payload["limits"][budgets.LIMIT_COST_USD] == 9.0
    assert payload["previous_limits"][budgets.LIMIT_COST_USD] != 9.0
    assert payload["spent_cost_usd"] == 2.0


async def test_change_budget_removes_limit_with_null(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Явный null снимает лимит: сохранённое значение — `None` (D12)."""

    run, _ = await _run(db_session, workspace_id, project_id)
    await budgets.change_budget(db_session, run=run, limits={"cost_usd": 9.0})

    await budgets.change_budget(db_session, run=run, limits={"cost_usd": None})

    limits = budgets.run_limits(run)
    assert limits[budgets.LIMIT_COST_USD] is None
    assert limits[budgets.LIMIT_TOKENS] == int(get_settings().workflow_budget_tokens)
    assert run.limits[budgets.LIMIT_COST_USD] is None


async def test_change_budget_keeps_absent_key(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Ключа в теле нет — лимит не меняется (D12)."""

    run, _ = await _run(db_session, workspace_id, project_id)
    await budgets.change_budget(db_session, run=run, limits={"cost_usd": 9.0})

    await budgets.change_budget(db_session, run=run, limits={"tokens": 500})

    limits = budgets.run_limits(run)
    assert limits[budgets.LIMIT_COST_USD] == 9.0
    assert limits[budgets.LIMIT_TOKENS] == 500


async def test_run_limits_falls_back_to_settings_for_missing_key(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отсутствующий в сохранённых лимитах ключ — лимит настройки (D12)."""

    settings = get_settings()
    run, _ = await _run(db_session, workspace_id, project_id)
    run.limits = {budgets.LIMIT_COST_USD: 1.0}
    await db_session.flush()

    limits = budgets.run_limits(run)
    assert limits[budgets.LIMIT_COST_USD] == 1.0
    assert limits[budgets.LIMIT_TOKENS] == int(settings.workflow_budget_tokens)


async def test_removed_cost_limit_does_not_exhaust_budget(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Снятый лимит стоимости не исчерпывает бюджет (D12)."""

    run, attempt = await _run(db_session, workspace_id, project_id)
    await _usage(
        db_session,
        workspace_id,
        project_id,
        attempt=attempt,
        cost=Decimal("0.250000"),
        input_tokens=100,
        output_tokens=40,
    )
    run.limits = {
        budgets.LIMIT_COST_USD: 0.1,
        budgets.LIMIT_TOKENS: 1_000_000,
        budgets.LIMIT_MAX_ITERATIONS: 50,
        budgets.LIMIT_MAX_REWORK: 5,
    }
    await db_session.flush()

    assert (await budgets.check_budget(db_session, run=run)).exhausted is True

    await budgets.change_budget(db_session, run=run, limits={"cost_usd": None})

    status = await budgets.check_budget(db_session, run=run)
    assert status.exhausted is False
    assert status.limits[budgets.LIMIT_COST_USD] is None


async def test_removed_iteration_limit_is_not_reached(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Снятый лимит итераций не останавливает прогон (D12)."""

    run, _ = await _run(db_session, workspace_id, project_id)
    run.limits = {
        budgets.LIMIT_COST_USD: 100.0,
        budgets.LIMIT_TOKENS: 1_000_000,
        budgets.LIMIT_MAX_ITERATIONS: 2,
        budgets.LIMIT_MAX_REWORK: 5,
    }
    run.iterations = 2
    await db_session.flush()

    assert budgets.check_limits(run).iteration_limit_reached is True

    await budgets.change_budget(db_session, run=run, limits={"max_iterations": None})

    limits = budgets.check_limits(run)
    assert limits.iteration_limit_reached is False
    assert limits.limits[budgets.LIMIT_MAX_ITERATIONS] is None


async def test_iteration_limit_stops_run(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Достижение лимита итераций останавливает прогон (D12)."""

    run, attempt = await _run(db_session, workspace_id, project_id)
    run.limits = {
        budgets.LIMIT_COST_USD: 100.0,
        budgets.LIMIT_TOKENS: 1_000_000,
        budgets.LIMIT_MAX_ITERATIONS: 2,
        budgets.LIMIT_MAX_REWORK: 5,
    }
    run.iterations = 2
    await db_session.flush()

    result = await runs.advance_run(db_session, run=run, attempt=attempt, outcome="success")

    assert result is None
    assert run.status == RUN_FAILED
    assert run.error_code == ERROR_ITERATION_LIMIT_REACHED
    assert len(await _events(db_session, "workflow.limits_reached")) == 1


async def test_rework_limit_stops_run(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Достижение лимита rework останавливает прогон (D12)."""

    run, attempt = await _run(db_session, workspace_id, project_id)
    run.limits = {
        budgets.LIMIT_COST_USD: 100.0,
        budgets.LIMIT_TOKENS: 1_000_000,
        budgets.LIMIT_MAX_ITERATIONS: 50,
        budgets.LIMIT_MAX_REWORK: 1,
    }
    run.rework_count = 1
    await db_session.flush()

    result = await runs.advance_run(db_session, run=run, attempt=attempt, outcome=OUTCOME_REWORK)

    assert result is None
    assert run.status == RUN_FAILED
    assert run.error_code == ERROR_REWORK_LIMIT_REACHED


async def test_limits_not_reached_allow_transition(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Пока лимиты не достигнуты, переход к следующей ноде выполняется (D12)."""

    run, attempt = await _run(db_session, workspace_id, project_id)
    await attempts.finish_attempt(
        db_session, attempt=attempt, status=ATTEMPT_SUCCEEDED, outcome=OUTCOME_REWORK
    )

    result = await runs.advance_run(db_session, run=run, attempt=attempt, outcome=OUTCOME_REWORK)

    assert result is not None
    assert result.node_key == "developer"
    assert run.rework_count == 1


async def test_circuit_breaker_opens_after_threshold(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Одинаковый код отказа подряд включает circuit breaker (D12)."""

    run, attempt = await _run(db_session, workspace_id, project_id, node_key="developer")
    node = await _node(db_session, run=run)
    threshold = int(get_settings().workflow_breaker_threshold)

    for number in range(1, threshold + 1):
        if number > 1:
            attempt = await attempts.create_attempt(
                db_session, run=run, node=node, attempt_number=number
            )
        await attempts.finish_attempt(
            db_session,
            attempt=attempt,
            status=ATTEMPT_FAILED,
            outcome=OUTCOME_FAILURE,
            error_code=ERROR_TURN_TIMEOUT,
        )

    breaker = await budgets.circuit_breaker_status(db_session, run=run)
    assert breaker.code == ERROR_TURN_TIMEOUT
    assert breaker.repeats == threshold
    assert breaker.opened is True

    result = await runs.advance_run(db_session, run=run, attempt=attempt, outcome=OUTCOME_FAILURE)

    assert result is None
    assert run.status == RUN_FAILED
    assert run.error_code == ERROR_CIRCUIT_BREAKER_OPEN
    assert len(await _events(db_session, "workflow.limits_reached")) == 1


async def test_circuit_breaker_resets_after_success(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Успешная попытка обнуляет счётчик отказов подряд (D12)."""

    run, attempt = await _run(db_session, workspace_id, project_id, node_key="developer")
    node = await _node(db_session, run=run)
    await attempts.finish_attempt(
        db_session,
        attempt=attempt,
        status=ATTEMPT_FAILED,
        outcome=OUTCOME_FAILURE,
        error_code=ERROR_TURN_TIMEOUT,
    )
    second = await attempts.create_attempt(db_session, run=run, node=node, attempt_number=2)
    await attempts.finish_attempt(
        db_session, attempt=second, status=ATTEMPT_SUCCEEDED, outcome="success"
    )

    breaker = await budgets.circuit_breaker_status(db_session, run=run)
    assert breaker.repeats == 0
    assert breaker.opened is False
