"""Сервис очередей человека: ожидающие вопросы, подтверждения и счётчики (D7, D8).

Проверяется сервисный слой `app/office/queues.py`: выборка ожидающих вопросов и
подтверждений workspace, фильтры по проекту и виду, предел очереди и счётчики,
совпадающие с числом элементов списков.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app.agent.models import (
    SESSION_ACTIVE,
    SESSION_KIND_ROLE,
    TURN_RUNNING,
    AgentSession,
    AgentTurn,
)
from app.core.config import get_settings
from app.office.contracts import (
    APPROVAL_KIND_TASK_ACCEPTANCE,
    APPROVAL_KIND_TOOL_CALL,
    APPROVAL_PENDING,
    QUESTION_PENDING,
    STEP_RUNNING,
    TASK_AWAITING_ACCEPTANCE,
)
from app.office.models import Approval, Question, Task, TaskStep
from app.office.questions import create_question
from app.office.queues import (
    action_statuses,
    pending_approvals,
    pending_questions,
    queue_limit,
    workspace_queues,
)
from sqlalchemy.ext.asyncio import AsyncSession

# Срок ожидания подтверждения: решение принимается.
DEFAULT_EXPIRY = timedelta(minutes=10)


@pytest.fixture(autouse=True)
def office_context(request_context: None) -> None:
    """Контекст выполнения: события публикуются с субъектом и correlation_id."""


async def _task_with_step(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> tuple[Task, TaskStep]:
    """Задача со шагом: основа для вопроса и подтверждения приёмки."""

    task = Task(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Задача очередей",
        description="",
        status=TASK_AWAITING_ACCEPTANCE,
    )
    db_session.add(task)
    await db_session.flush()
    step = TaskStep(task_id=task.id, seq=1, role_key="analyst", status=STEP_RUNNING)
    db_session.add(step)
    await db_session.flush()
    return task, step


async def _role_session(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    task: Task,
    step: TaskStep,
) -> tuple[AgentSession, AgentTurn]:
    """Сессия роли и её ход: в них живут вопросы и подтверждения."""

    agent_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Шаг задачи",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_ROLE,
        role_key="analyst",
        task_id=task.id,
        step_id=step.id,
    )
    db_session.add(agent_session)
    await db_session.flush()
    turn = AgentTurn(session_id=agent_session.id, status=TURN_RUNNING)
    db_session.add(turn)
    await db_session.flush()
    return agent_session, turn


async def _ask(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task: Task,
    step: TaskStep,
    session_id: uuid.UUID,
    turn_id: uuid.UUID,
    text: str,
    asked_at: datetime | None = None,
) -> Question:
    """Вопрос роли человеку: создаётся сервисом вопросов."""

    question = await create_question(
        db_session,
        workspace_id=workspace_id,
        task=task,
        step=step,
        session_id=session_id,
        turn_id=turn_id,
        question=text,
    )
    if asked_at is not None:
        question.asked_at = asked_at
    await db_session.commit()
    return question


async def _approval(
    db_session: AsyncSession,
    *,
    session_id: uuid.UUID,
    turn_id: uuid.UUID,
    kind: str,
    task_id: uuid.UUID | None = None,
    step_id: uuid.UUID | None = None,
    requested_at: datetime | None = None,
) -> Approval:
    """Ожидающее подтверждение: строка очереди подтверждений."""

    approval = Approval(
        session_id=session_id,
        turn_id=turn_id,
        task_id=task_id,
        step_id=step_id,
        kind=kind,
        status=APPROVAL_PENDING,
        summary="Результат готов к проверке",
        requested_at=requested_at or datetime.now(UTC),
        expires_at=datetime.now(UTC) + DEFAULT_EXPIRY,
    )
    db_session.add(approval)
    await db_session.commit()
    return approval


async def test_pending_questions_are_newest_first_and_filtered_by_project(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    """Ожидающие вопросы workspace: от более ранних к более поздним, фильтр по проекту (D7)."""

    task, step = await _task_with_step(db_session, workspace_id=workspace_id, project_id=project_id)
    agent_session, turn = await _role_session(
        db_session, workspace_id=workspace_id, project_id=project_id, task=task, step=step
    )
    older = await _ask(
        db_session,
        workspace_id=workspace_id,
        task=task,
        step=step,
        session_id=agent_session.id,
        turn_id=turn.id,
        text="Старый вопрос",
        asked_at=datetime(2026, 1, 1, tzinfo=UTC),
    )

    # Второй вопрос ждёт другого шага: в шаге может быть только один ожидающий вопрос.
    second_task, second_step = await _task_with_step(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    second_session, second_turn = await _role_session(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        task=second_task,
        step=second_step,
    )
    newer = await _ask(
        db_session,
        workspace_id=workspace_id,
        task=second_task,
        step=second_step,
        session_id=second_session.id,
        turn_id=second_turn.id,
        text="Новый вопрос",
        asked_at=datetime(2026, 1, 2, tzinfo=UTC),
    )

    pending = await pending_questions(db_session, workspace_id=workspace_id)

    # Очередь идёт от более ранних к более поздним: первым тот, кто ждёт дольше.
    assert [question.id for question in pending] == [older.id, newer.id]
    assert all(question.status == QUESTION_PENDING for question in pending)

    scoped = await pending_questions(db_session, workspace_id=workspace_id, project_id=project_id)
    assert {question.id for question in scoped} == {older.id, newer.id}


async def test_pending_questions_of_other_workspace_are_not_returned(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    """Чужой workspace не раскрывается: выборка идёт по workspace (D7)."""

    task, step = await _task_with_step(db_session, workspace_id=workspace_id, project_id=project_id)
    agent_session, turn = await _role_session(
        db_session, workspace_id=workspace_id, project_id=project_id, task=task, step=step
    )
    await _ask(
        db_session,
        workspace_id=workspace_id,
        task=task,
        step=step,
        session_id=agent_session.id,
        turn_id=turn.id,
        text="Вопрос нашей команды",
    )

    foreign = await pending_questions(db_session, workspace_id=uuid.uuid4())

    assert foreign == []


async def test_pending_approvals_carry_project_and_filter_by_kind(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    """Очередь подтверждений: проект из сессии, фильтр по виду (D6, D7)."""

    task, step = await _task_with_step(db_session, workspace_id=workspace_id, project_id=project_id)
    agent_session, turn = await _role_session(
        db_session, workspace_id=workspace_id, project_id=project_id, task=task, step=step
    )
    acceptance = await _approval(
        db_session,
        session_id=agent_session.id,
        turn_id=turn.id,
        kind=APPROVAL_KIND_TASK_ACCEPTANCE,
        task_id=task.id,
        step_id=step.id,
    )
    tool_call = await _approval(
        db_session,
        session_id=agent_session.id,
        turn_id=turn.id,
        kind=APPROVAL_KIND_TOOL_CALL,
    )

    pending = await pending_approvals(db_session, workspace_id=workspace_id)

    assert {entry.approval.id for entry in pending} == {acceptance.id, tool_call.id}
    assert {entry.project_id for entry in pending} == {project_id}

    only_acceptance = await pending_approvals(
        db_session, workspace_id=workspace_id, kind=APPROVAL_KIND_TASK_ACCEPTANCE
    )
    assert [entry.approval.id for entry in only_acceptance] == [acceptance.id]

    foreign = await pending_approvals(db_session, workspace_id=uuid.uuid4())
    assert foreign == []


async def test_workspace_queues_counts_match_lists(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    """Счётчики совпадают с числом элементов списков, по видам — с числом подтверждений (D7)."""

    task, step = await _task_with_step(db_session, workspace_id=workspace_id, project_id=project_id)
    agent_session, turn = await _role_session(
        db_session, workspace_id=workspace_id, project_id=project_id, task=task, step=step
    )
    await _ask(
        db_session,
        workspace_id=workspace_id,
        task=task,
        step=step,
        session_id=agent_session.id,
        turn_id=turn.id,
        text="Вопрос роли",
    )
    await _approval(
        db_session,
        session_id=agent_session.id,
        turn_id=turn.id,
        kind=APPROVAL_KIND_TASK_ACCEPTANCE,
        task_id=task.id,
        step_id=step.id,
    )
    await _approval(
        db_session,
        session_id=agent_session.id,
        turn_id=turn.id,
        kind=APPROVAL_KIND_TOOL_CALL,
    )

    queues = await workspace_queues(db_session, workspace_id=workspace_id)

    assert queues.counts.questions == len(queues.questions) == 1
    assert queues.counts.approvals == len(queues.approvals) == 2
    assert queues.counts.approvals_by_kind == {
        APPROVAL_KIND_TASK_ACCEPTANCE: 1,
        APPROVAL_KIND_TOOL_CALL: 1,
    }
    assert sum(queues.counts.approvals_by_kind.values()) == queues.counts.approvals


async def test_workspace_queues_respect_limit(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    """Предел очереди ограничивает списки и счётчики (D7)."""

    task, step = await _task_with_step(db_session, workspace_id=workspace_id, project_id=project_id)
    agent_session, turn = await _role_session(
        db_session, workspace_id=workspace_id, project_id=project_id, task=task, step=step
    )
    await _ask(
        db_session,
        workspace_id=workspace_id,
        task=task,
        step=step,
        session_id=agent_session.id,
        turn_id=turn.id,
        text="Первый вопрос роли",
    )
    second_task, second_step = await _task_with_step(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    second_session, second_turn = await _role_session(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        task=second_task,
        step=second_step,
    )
    await _ask(
        db_session,
        workspace_id=workspace_id,
        task=second_task,
        step=second_step,
        session_id=second_session.id,
        turn_id=second_turn.id,
        text="Второй вопрос роли",
    )

    queues = await workspace_queues(db_session, workspace_id=workspace_id, limit=1)

    assert len(queues.questions) == 1
    assert queues.counts.questions == len(queues.questions)


def test_queue_limit_is_bounded_by_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Предел очереди задаёт настройка `BERRY_SURFACE_QUEUE_LIMIT` (D7)."""

    settings = get_settings()
    monkeypatch.setattr(settings, "surface_queue_limit", 2)

    assert queue_limit() == 2
    assert queue_limit(1) == 1
    assert queue_limit(10) == 2


async def test_action_statuses_read_step_and_task(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    """Статусы шага и задачи после действия человека читаются из состояния (D8)."""

    task, step = await _task_with_step(db_session, workspace_id=workspace_id, project_id=project_id)

    statuses = await action_statuses(db_session, task_id=task.id, step_id=step.id)

    assert statuses.step_id == step.id
    assert statuses.step_status == STEP_RUNNING
    assert statuses.task_id == task.id
    assert statuses.task_status == TASK_AWAITING_ACCEPTANCE

    empty = await action_statuses(db_session, task_id=None, step_id=None)
    assert empty.step_status is None
    assert empty.task_status is None
