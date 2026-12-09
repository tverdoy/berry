"""Прогон плана: запуск, выбор ноды, ожидание человека, отмена и перезапуск (D10, D12)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Sequence
from decimal import Decimal
from typing import Any

import pytest
from app.agent.models import TURN_CANCELLED, TURN_QUEUED, AgentSession, AgentTurn
from app.core.errors import ConflictError, NotFoundError
from app.events.models import Event
from app.identity.models import User
from app.office.contracts import (
    TASK_AWAITING_ACCEPTANCE,
    TASK_BLOCKED,
    TASK_DONE,
    TASK_IN_PROGRESS,
)
from app.office.models import Notification, Task
from app.office.notifications import get_recipient_resolver, set_recipient_resolver
from app.workflow import attempts, plans, runs
from app.workflow.catalog import PlanDefinition
from app.workflow.contracts import (
    ATTEMPT_CANCELLED,
    ATTEMPT_FAILED,
    ATTEMPT_SUCCEEDED,
    ATTEMPT_WAITING_HUMAN,
    ERROR_NO_ROUTE,
    OUTCOME_FAILURE,
    OUTCOME_HUMAN_REJECT,
    OUTCOME_SUCCESS,
    RUN_CANCELLED,
    RUN_COMPLETED,
    RUN_FAILED,
    RUN_RUNNING,
    RUN_WAITING_HUMAN,
    VERSION_ACTIVE,
)
from app.workflow.models import ExecutionRun, NodeExecution, WorkflowVersion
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
    ) -> Sequence[uuid.UUID]:
        return (self._user_id,)


@pytest.fixture
async def notifier(db_session: AsyncSession) -> AsyncIterator[uuid.UUID]:
    """Участник, которому уходят уведомления о прогоне."""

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
            {"from_key": "developer", "to_key": "approve", "condition": "success"},
            {"from_key": "analyst", "to_key": "developer", "condition": "rework"},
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


async def _attempts(db_session: AsyncSession, run: ExecutionRun) -> list[NodeExecution]:
    return await attempts.list_attempts(db_session, run=run)


async def test_run_started_and_second_run_rejected(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Первый прогон стартует и публикует событие, второй активный прогон не создаётся."""

    task = await _task(db_session, workspace_id, project_id)
    await _version(db_session, workspace_id, task.id)

    run = await runs.create_run(db_session, workspace_id=workspace_id, task_id=task.id)

    assert run.status == RUN_RUNNING
    assert run.current_node_key == "analyst"
    assert run.iterations == 0
    await db_session.refresh(task)
    assert task.status == TASK_IN_PROGRESS

    events = await _events(db_session, "workflow.run_started")
    assert len(events) == 1
    payload = events[0].payload
    assert payload["task_id"] == str(task.id)
    assert payload["run_id"] == str(run.id)
    assert payload["start_node_key"] == "analyst"
    assert payload["status"] == RUN_RUNNING
    # Содержимое плана в журнал не попадает (D14).
    assert "nodes" not in payload
    assert "edges" not in payload

    with pytest.raises(ConflictError):
        await runs.create_run(db_session, workspace_id=workspace_id, task_id=task.id)


async def test_start_run_for_version_starts_first_version_only(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Прогон запускает только первая версия плана: повторный вызов и поздние версии — нет."""

    task = await _task(db_session, workspace_id, project_id)
    version = await _version(db_session, workspace_id, task.id)

    run = await runs.start_run_for_version(
        db_session, workspace_id=workspace_id, task_id=task.id, version=version
    )

    assert run is not None
    assert run.status == RUN_RUNNING
    assert run.version_id == version.id

    repeated = await runs.start_run_for_version(
        db_session, workspace_id=workspace_id, task_id=task.id, version=version
    )
    assert repeated is None

    await runs.fail_run(db_session, run=run, error_code=ERROR_NO_ROUTE)
    second = await _version(db_session, workspace_id, task.id)

    assert second.version == 2
    assert second.status == VERSION_ACTIVE
    later = await runs.start_run_for_version(
        db_session, workspace_id=workspace_id, task_id=task.id, version=second
    )
    assert later is None

    db_session.expire_all()
    stored = list((await db_session.execute(select(ExecutionRun))).scalars().all())
    assert len(stored) == 1


async def test_run_without_plan_is_plan_not_found(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """У задачи без плана прогон не создаётся: ошибка plan_not_found."""

    task = await _task(db_session, workspace_id, project_id)

    with pytest.raises(runs.PlanNotFoundError) as error:
        await runs.create_run(db_session, workspace_id=workspace_id, task_id=task.id)

    assert error.value.code == "plan_not_found"
    assert error.value.status_code == 404
    assert await _events(db_session, "workflow.run_started") == []


async def test_task_of_another_workspace_is_not_found(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Задача чужого workspace не раскрывается ни при запуске, ни при чтении прогона."""

    task = await _task(db_session, workspace_id, project_id)
    await _version(db_session, workspace_id, task.id)
    other_workspace = uuid.uuid4()

    with pytest.raises(NotFoundError):
        await runs.create_run(db_session, workspace_id=other_workspace, task_id=task.id)

    with pytest.raises(NotFoundError):
        await runs.get_run(db_session, workspace_id=other_workspace, task_id=task.id)


async def test_next_node_by_outcome(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Ребро плана выбирает следующую ноду по исходу попытки."""

    task = await _task(db_session, workspace_id, project_id)
    version = await _version(db_session, workspace_id, task.id)
    run = await runs.create_run(db_session, workspace_id=workspace_id, task_id=task.id)
    definition = PlanDefinition.model_validate(version.definition)
    node = definition.node("analyst")
    assert node is not None

    attempt = await attempts.create_attempt(
        db_session, run=run, node=node, input_payload={"brief": "задача"}
    )
    await attempts.finish_attempt(
        db_session,
        attempt=attempt,
        status=ATTEMPT_SUCCEEDED,
        outcome=OUTCOME_SUCCESS,
        output_payload={"result": "готово"},
    )

    next_attempt = await runs.advance_run(
        db_session, run=run, attempt=attempt, outcome=OUTCOME_SUCCESS
    )

    assert next_attempt is not None
    assert next_attempt.node_key == "developer"
    assert next_attempt.attempt == 1
    assert next_attempt.input_payload == {"result": "готово"}
    assert run.current_node_key == "developer"
    assert run.iterations == 2


async def test_no_route_fails_run_and_blocks_task(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    notifier: uuid.UUID,
) -> None:
    """Исход без исходящего ребра завершает прогон отказом no_route."""

    task = await _task(db_session, workspace_id, project_id)
    version = await _version(db_session, workspace_id, task.id)
    run = await runs.create_run(db_session, workspace_id=workspace_id, task_id=task.id)
    definition = PlanDefinition.model_validate(version.definition)
    node = definition.node("developer")
    assert node is not None

    attempt = await attempts.create_attempt(db_session, run=run, node=node)
    await attempts.finish_attempt(
        db_session,
        attempt=attempt,
        status=ATTEMPT_FAILED,
        outcome=OUTCOME_FAILURE,
        error_code="model_not_configured",
    )

    result = await runs.advance_run(db_session, run=run, attempt=attempt, outcome=OUTCOME_FAILURE)

    assert result is None
    assert run.status == RUN_FAILED
    assert run.error_code == ERROR_NO_ROUTE
    await db_session.refresh(task)
    assert task.status == TASK_BLOCKED

    finished = await _events(db_session, "workflow.run_finished")
    assert len(finished) == 1
    assert finished[0].payload["error_code"] == ERROR_NO_ROUTE

    notifications = list(
        (await db_session.execute(select(Notification).where(Notification.task_id == task.id)))
        .scalars()
        .all()
    )
    assert [item.kind for item in notifications] == ["task_blocked"]


async def test_repeated_signal_creates_no_second_attempt(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Повторный сигнал о той же попытке не создаёт вторую попытку."""

    task = await _task(db_session, workspace_id, project_id)
    version = await _version(db_session, workspace_id, task.id)
    run = await runs.create_run(db_session, workspace_id=workspace_id, task_id=task.id)
    definition = PlanDefinition.model_validate(version.definition)
    node = definition.node("analyst")
    assert node is not None

    attempt = await attempts.create_attempt(db_session, run=run, node=node)
    await attempts.finish_attempt(
        db_session, attempt=attempt, status=ATTEMPT_SUCCEEDED, outcome=OUTCOME_SUCCESS
    )

    first = await runs.advance_run(db_session, run=run, attempt=attempt, outcome=OUTCOME_SUCCESS)
    second = await runs.advance_run(db_session, run=run, attempt=attempt, outcome=OUTCOME_SUCCESS)

    assert first is not None
    assert second is None
    assert len(await _attempts(db_session, run=run)) == 2
    assert run.iterations == 2
    assert run.rework_count == 0


async def test_waiting_human_and_resume(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Вопрос и приёмка переводят прогон в ожидание человека и возвращают в работу."""

    task = await _task(db_session, workspace_id, project_id)
    version = await _version(db_session, workspace_id, task.id)
    run = await runs.create_run(db_session, workspace_id=workspace_id, task_id=task.id)
    definition = PlanDefinition.model_validate(version.definition)
    node = definition.node("approve")
    assert node is not None

    attempt = await attempts.create_attempt(db_session, run=run, node=node)

    await attempts.mark_waiting_human(db_session, attempt=attempt)
    from app.office.approvals import create_approval
    from app.office.contracts import APPROVAL_KIND_TASK_ACCEPTANCE

    approval = await create_approval(
        db_session,
        workspace_id=workspace_id,
        kind=APPROVAL_KIND_TASK_ACCEPTANCE,
        task_id=task.id,
        execution_run_id=run.id,
        node_execution_id=attempt.id,
        summary="Проверка приёмки",
    )
    await runs.recompute_run_and_task_status(db_session, run=run)

    assert run.status == RUN_WAITING_HUMAN
    assert attempt.status == ATTEMPT_WAITING_HUMAN
    await db_session.refresh(task)
    assert task.status == TASK_AWAITING_ACCEPTANCE

    approval.status = "approved"
    attempt.status = ATTEMPT_SUCCEEDED
    await db_session.flush()
    await runs.recompute_run_and_task_status(db_session, run=run)
    assert run.status == RUN_RUNNING


async def test_complete_run_finishes_task(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    notifier: uuid.UUID,
) -> None:
    """Принятая приёмка завершает прогон и задачу."""

    task = await _task(db_session, workspace_id, project_id)
    await _version(db_session, workspace_id, task.id)
    run = await runs.create_run(db_session, workspace_id=workspace_id, task_id=task.id)

    await runs.complete_run(db_session, run=run)

    assert run.status == RUN_COMPLETED
    assert run.finished_at is not None
    await db_session.refresh(task)
    assert task.status == TASK_DONE

    notifications = list(
        (await db_session.execute(select(Notification).where(Notification.task_id == task.id)))
        .scalars()
        .all()
    )
    assert [item.kind for item in notifications] == ["task_done"]


async def test_human_reject_without_edge_fails_run(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отклонение приёмки без ребра human_reject завершает прогон отказом no_route."""

    task = await _task(db_session, workspace_id, project_id)
    version = await _version(db_session, workspace_id, task.id)
    run = await runs.create_run(db_session, workspace_id=workspace_id, task_id=task.id)
    definition = PlanDefinition.model_validate(version.definition)
    node = definition.node("approve")
    assert node is not None

    attempt = await attempts.create_attempt(db_session, run=run, node=node)
    await attempts.finish_attempt(
        db_session,
        attempt=attempt,
        status=ATTEMPT_SUCCEEDED,
        outcome=OUTCOME_HUMAN_REJECT,
    )

    result = await runs.advance_run(
        db_session, run=run, attempt=attempt, outcome=OUTCOME_HUMAN_REJECT
    )

    assert result is None
    assert run.status == RUN_FAILED
    assert run.error_code == ERROR_NO_ROUTE


async def test_cancel_run_cancels_attempt_and_turn(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отмена прогона отменяет попытку и просит отменить ход."""

    task = await _task(db_session, workspace_id, project_id)
    version = await _version(db_session, workspace_id, task.id)
    run = await runs.create_run(db_session, workspace_id=workspace_id, task_id=task.id)
    definition = PlanDefinition.model_validate(version.definition)
    node = definition.node("analyst")
    assert node is not None

    agent_session = AgentSession(
        workspace_id=workspace_id, project_id=project_id, title="Роль", kind="role"
    )
    db_session.add(agent_session)
    await db_session.flush()
    turn = AgentTurn(session_id=agent_session.id, status=TURN_QUEUED)
    db_session.add(turn)
    await db_session.flush()

    attempt = await attempts.create_attempt(db_session, run=run, node=node)
    attempt.session_id = agent_session.id
    attempt.turn_id = turn.id
    await db_session.flush()

    await runs.cancel_run(db_session, workspace_id=workspace_id, run=run)

    assert run.status == RUN_CANCELLED
    assert attempt.status == ATTEMPT_CANCELLED
    await db_session.refresh(turn)
    assert turn.cancel_requested is True
    assert turn.status == TURN_CANCELLED

    with pytest.raises(ConflictError):
        await runs.cancel_run(db_session, workspace_id=workspace_id, run=run)


async def test_restart_run_keeps_node_payload_and_spend(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Перезапуск начинает прогон с ноды остановки, с тем же payload и расходом (D12)."""

    task = await _task(db_session, workspace_id, project_id)
    version = await _version(db_session, workspace_id, task.id)
    run = await runs.create_run(db_session, workspace_id=workspace_id, task_id=task.id)
    definition = PlanDefinition.model_validate(version.definition)
    node = definition.node("developer")
    assert node is not None

    attempt = await attempts.create_attempt(
        db_session, run=run, node=node, input_payload={"brief": "текст задачи"}
    )
    await attempts.finish_attempt(
        db_session, attempt=attempt, status=ATTEMPT_FAILED, error_code=ERROR_NO_ROUTE
    )
    run.spent_cost_usd = Decimal("1.500000")
    run.spent_tokens = 1200
    await db_session.flush()
    await runs.fail_run(db_session, run=run, error_code=ERROR_NO_ROUTE)

    new_run = await runs.restart_run(db_session, workspace_id=workspace_id, run=run)

    assert new_run.id != run.id
    assert new_run.status == RUN_RUNNING
    assert new_run.current_node_key == "developer"
    assert new_run.spent_cost_usd == Decimal("1.500000")
    assert new_run.spent_tokens == 1200

    restarted = await _attempts(db_session, run=new_run)
    assert len(restarted) == 1
    assert restarted[0].node_key == "developer"
    assert restarted[0].attempt == 1
    assert restarted[0].input_payload == {"brief": "текст задачи"}


async def test_run_view_matches_route_contract(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Ответ чтения содержит поля прогона и попыток по контракту маршрута (D10)."""

    task = await _task(db_session, workspace_id, project_id)
    version = await _version(db_session, workspace_id, task.id)
    run = await runs.create_run(db_session, workspace_id=workspace_id, task_id=task.id)
    definition = PlanDefinition.model_validate(version.definition)
    node = definition.node("analyst")
    assert node is not None
    attempt = await attempts.create_attempt(db_session, run=run, node=node)

    view = runs.run_view(run)
    assert set(view) == {
        "id",
        "task_id",
        "plan_id",
        "version_id",
        "playbook_slug",
        "status",
        "current_node_key",
        "waiting_nodes_count",
        "iterations",
        "rework_count",
        "spent_cost_usd",
        "spent_tokens",
        "limits",
        "error_code",
        "started_at",
        "finished_at",
    }
    assert set(view["limits"]) == {
        "cost_usd",
        "tokens",
        "max_iterations",
        "max_rework",
    }

    response = runs.run_response(run, [attempt])
    assert response["run"]["id"] == str(run.id)
    assert response["attempts"][0]["attempt_number"] == 1
    assert response["attempts"][0]["node_key"] == "analyst"
    assert response["attempts"][0]["status"] == "queued"


async def test_restart_of_active_run_is_rejected(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Активный прогон перезапустить нельзя: 409."""

    task = await _task(db_session, workspace_id, project_id)
    await _version(db_session, workspace_id, task.id)
    run = await runs.create_run(db_session, workspace_id=workspace_id, task_id=task.id)

    with pytest.raises(ConflictError):
        await runs.restart_run(db_session, workspace_id=workspace_id, run=run)
