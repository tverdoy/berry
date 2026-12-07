"""Задачи офиса: создание, статусы, комментарии, карточка с таймлайном и отмена (D3, D11).

Проверяется сервис задач: пустое название отклоняется, переход из итогового статуса
даёт конфликт, чужая задача не раскрывается, а тексты названия, описания и комментария
не попадают в события журнала.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app.agent.models import (
    SESSION_ACTIVE,
    SESSION_KIND_MAIN,
    TURN_RUNNING,
    AgentSession,
    AgentTurn,
)
from app.core.config import get_settings
from app.core.errors import ConflictError, NotFoundError, ValidationError
from app.identity.models import User, Workspace
from app.office.contracts import (
    APPROVAL_CANCELLED,
    APPROVAL_KIND_TASK_ACCEPTANCE,
    APPROVAL_PENDING,
    ARTIFACT_REPORT,
    QUESTION_CANCELLED,
    QUESTION_PENDING,
    STEP_CANCELLED,
    STEP_SOURCE_AGENT,
    STEP_SOURCE_HUMAN,
    STEP_SUCCEEDED,
    TASK_CANCELLED,
    TASK_DONE,
    TASK_IN_PROGRESS,
    TASK_NEW,
)
from app.office.events import (
    TASK_CANCELLED as EVENT_TASK_CANCELLED,
)
from app.office.events import (
    TASK_COMMENT_ADDED as EVENT_TASK_COMMENT_ADDED,
)
from app.office.events import (
    TASK_CREATED as EVENT_TASK_CREATED,
)
from app.office.events import (
    TASK_STATUS_CHANGED as EVENT_TASK_STATUS_CHANGED,
)
from app.office.models import Approval, Artifact, Question, Task
from app.office.roles import ROLE_ANALYST, ROLE_TEAM_LEAD
from app.office.steps import create_step, finish_step
from app.office.tasks import (
    add_comment,
    cancel_task,
    change_task_status,
    create_task,
    get_task,
    get_task_card,
    list_project_tasks,
)
from prometheus_client import REGISTRY
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import read_events

TITLE = "Собрать отчёт по продажам"
DESCRIPTION = "Описание задачи с деталями"
COMMENT = "Комментарий участника"


def _counter(name: str, **labels: str) -> float:
    """Текущее значение счётчика метрики: 0, если серия ещё не создана."""

    value = REGISTRY.get_sample_value(name, labels)
    return 0.0 if value is None else float(value)


async def _other_workspace(db_session: AsyncSession) -> uuid.UUID:
    """Чужой workspace: его задачи не должны открываться (404)."""

    user = User(username=f"other-{uuid.uuid4().hex[:8]}", password_hash="hash")
    db_session.add(user)
    await db_session.flush()
    workspace = Workspace(name="Other", slug=f"other-{uuid.uuid4().hex[:8]}", created_by=user.id)
    db_session.add(workspace)
    await db_session.flush()
    return workspace.id


async def _session_and_turn(
    db_session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> tuple[AgentSession, AgentTurn]:
    """Сессия и ход: вопросы и подтверждения ссылаются на них (D5, D6)."""

    agent_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Сессия задачи",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_MAIN,
    )
    db_session.add(agent_session)
    await db_session.flush()
    turn = AgentTurn(session_id=agent_session.id, status=TURN_RUNNING)
    db_session.add(turn)
    await db_session.flush()
    return agent_session, turn


async def test_create_task_stores_new_status_and_publishes_event(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Создание задачи: статус `new`, событие `task.created` и длина названия (D3)."""

    before = _counter("office_tasks_total", result="created")
    task = await create_task(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        title=TITLE,
        description=DESCRIPTION,
    )
    await db_session.commit()

    assert task.status == TASK_NEW
    assert task.title == TITLE
    assert task.description == DESCRIPTION

    events = await read_events(db_session, event_type=EVENT_TASK_CREATED)
    assert len(events) == 1
    payload = events[0].payload
    assert payload["entity_id"] == str(task.id)
    assert payload["workspace_id"] == str(workspace_id)
    assert payload["project_id"] == str(project_id)
    assert payload["status"] == TASK_NEW
    assert payload["title_length"] == len(TITLE)
    assert TITLE not in str(payload)
    assert DESCRIPTION not in str(payload)
    assert _counter("office_tasks_total", result="created") == before + 1


async def test_create_task_rejects_empty_title(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Пустое название — 400, задача не создаётся (D3)."""

    with pytest.raises(ValidationError):
        await create_task(
            db_session,
            workspace_id=workspace_id,
            project_id=project_id,
            title="   ",
        )
    await db_session.commit()

    result = await db_session.execute(select(Task).where(Task.project_id == project_id))
    assert list(result.scalars().all()) == []
    assert await read_events(db_session, event_type=EVENT_TASK_CREATED) == []


async def test_comment_event_contains_length_without_text(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Комментарий: событие с длиной текста и без самого текста (D3, D11)."""

    task = await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title=TITLE
    )
    comment = await add_comment(db_session, workspace_id=workspace_id, task=task, content=COMMENT)
    await db_session.commit()

    assert comment.content == COMMENT
    events = await read_events(db_session, event_type=EVENT_TASK_COMMENT_ADDED)
    assert len(events) == 1
    payload = events[0].payload
    assert payload["entity_id"] == str(comment.id)
    assert payload["task_id"] == str(task.id)
    assert payload["workspace_id"] == str(workspace_id)
    assert payload["project_id"] == str(project_id)
    assert payload["content_length"] == len(COMMENT)
    assert COMMENT not in str(payload)


async def test_office_events_do_not_contain_task_text(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """В событиях офиса нет текста названия, описания и комментария (D11)."""

    task = await create_task(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        title=TITLE,
        description=DESCRIPTION,
    )
    await add_comment(db_session, workspace_id=workspace_id, task=task, content=COMMENT)
    await db_session.commit()

    events = await read_events(
        db_session,
        types=[
            EVENT_TASK_CREATED,
            EVENT_TASK_STATUS_CHANGED,
            EVENT_TASK_COMMENT_ADDED,
        ],
    )
    assert events
    for event in events:
        assert TITLE not in str(event.payload)
        assert DESCRIPTION not in str(event.payload)
        assert COMMENT not in str(event.payload)


async def test_status_change_publishes_event(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Переход статуса публикует прежний и новый статус (D3)."""

    task = await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title=TITLE
    )
    await change_task_status(
        db_session,
        workspace_id=workspace_id,
        task=task,
        new_status=TASK_IN_PROGRESS,
        current_role=ROLE_TEAM_LEAD,
    )
    await db_session.commit()

    assert task.status == TASK_IN_PROGRESS
    events = await read_events(db_session, event_type=EVENT_TASK_STATUS_CHANGED)
    assert len(events) == 1
    payload = events[0].payload
    assert payload["entity_id"] == str(task.id)
    assert payload["previous_status"] == TASK_NEW
    assert payload["status"] == TASK_IN_PROGRESS
    assert payload["current_role"] == ROLE_TEAM_LEAD


async def test_status_change_from_final_status_conflicts(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Переход из итогового статуса — 409, статус не меняется (D3)."""

    task = await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title=TITLE
    )
    await change_task_status(db_session, workspace_id=workspace_id, task=task, new_status=TASK_DONE)
    await db_session.commit()

    with pytest.raises(ConflictError):
        await change_task_status(
            db_session, workspace_id=workspace_id, task=task, new_status=TASK_IN_PROGRESS
        )
    await db_session.commit()

    assert task.status == TASK_DONE


async def test_task_of_other_workspace_is_not_found(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Задача чужого workspace не раскрывается: 404 (D3)."""

    task = await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title=TITLE
    )
    other_workspace_id = await _other_workspace(db_session)
    await db_session.commit()

    with pytest.raises(NotFoundError):
        await get_task(db_session, workspace_id=other_workspace_id, task_id=task.id)
    with pytest.raises(NotFoundError):
        await get_task_card(db_session, workspace_id=other_workspace_id, task_id=task.id)

    summaries = await list_project_tasks(
        db_session, workspace_id=other_workspace_id, project_id=project_id
    )
    assert summaries == []


async def test_project_task_list_contains_summary(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Список задач проекта: статус, текущая роль и активный шаг (D3)."""

    task = await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title=TITLE
    )
    step = await create_step(
        db_session,
        workspace_id=workspace_id,
        task=task,
        role_key=ROLE_ANALYST,
        source=STEP_SOURCE_HUMAN,
    )
    await db_session.commit()

    summaries = await list_project_tasks(
        db_session, workspace_id=workspace_id, project_id=project_id
    )

    assert len(summaries) == 1
    summary = summaries[0]
    assert summary.id == task.id
    assert summary.title == TITLE
    assert summary.status == TASK_IN_PROGRESS
    assert summary.current_role == ROLE_ANALYST
    assert summary.active_step is not None
    assert summary.active_step.id == step.id
    assert summary.updated_at is not None


async def test_task_card_contains_timeline(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Карточка: шаги, handoff, вопросы, подтверждения, артефакты и комментарии (D3)."""

    task = await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title=TITLE
    )
    first = await create_step(
        db_session,
        workspace_id=workspace_id,
        task=task,
        role_key=ROLE_TEAM_LEAD,
        source=STEP_SOURCE_AGENT,
    )
    await finish_step(db_session, workspace_id=workspace_id, step=first, status=STEP_SUCCEEDED)
    second = await create_step(
        db_session,
        workspace_id=workspace_id,
        task=task,
        role_key=ROLE_ANALYST,
        source=STEP_SOURCE_AGENT,
        from_role=ROLE_TEAM_LEAD,
    )
    agent_session, turn = await _session_and_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    question = Question(
        workspace_id=workspace_id,
        project_id=project_id,
        task_id=task.id,
        step_id=second.id,
        session_id=agent_session.id,
        turn_id=turn.id,
        question="Нужен выбор?",
        status=QUESTION_PENDING,
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    db_session.add(question)
    approval = Approval(
        session_id=agent_session.id,
        turn_id=turn.id,
        kind=APPROVAL_KIND_TASK_ACCEPTANCE,
        task_id=task.id,
        step_id=second.id,
        status=APPROVAL_PENDING,
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    db_session.add(approval)
    artifact = Artifact(
        workspace_id=workspace_id,
        task_id=task.id,
        step_id=second.id,
        kind=ARTIFACT_REPORT,
        title="Отчёт",
        content="Текст отчёта",
    )
    db_session.add(artifact)
    await db_session.flush()
    await add_comment(db_session, workspace_id=workspace_id, task=task, content=COMMENT)
    await db_session.commit()

    card = await get_task_card(db_session, workspace_id=workspace_id, task_id=task.id)

    assert card.task.id == task.id
    assert [step.seq for step in card.steps] == [1, 2]
    assert [step.role_key for step in card.steps] == [ROLE_TEAM_LEAD, ROLE_ANALYST]
    assert len(card.handoffs) == 1
    assert card.handoffs[0].from_step_id == first.id
    assert card.handoffs[0].from_role == ROLE_TEAM_LEAD
    assert card.handoffs[0].to_step_id == second.id
    assert card.handoffs[0].to_role == ROLE_ANALYST
    assert [item.id for item in card.questions] == [question.id]
    assert [item.id for item in card.approvals] == [approval.id]
    assert [item.id for item in card.artifacts] == [artifact.id]
    assert [item.id for item in card.comments] == [card.comments[0].id]
    kinds = [entry.kind for entry in card.timeline]
    assert kinds.count("step") == 2
    assert kinds.count("handoff") == 1
    assert kinds.count("question") == 1
    assert kinds.count("approval") == 1
    assert kinds.count("artifact") == 1
    assert kinds.count("comment") == 1
    assert card.timeline == sorted(
        card.timeline, key=lambda entry: (entry.created_at, entry.kind, str(entry.id))
    )


async def test_cancel_task_cancels_step_question_and_approval(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отмена задачи переводит шаг, вопрос и подтверждение в `cancelled` (D3)."""

    task = await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title=TITLE
    )
    step = await create_step(
        db_session,
        workspace_id=workspace_id,
        task=task,
        role_key=ROLE_ANALYST,
        source=STEP_SOURCE_HUMAN,
    )
    agent_session, turn = await _session_and_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    question = Question(
        workspace_id=workspace_id,
        project_id=project_id,
        task_id=task.id,
        step_id=step.id,
        session_id=agent_session.id,
        turn_id=turn.id,
        question="Нужен выбор?",
        status=QUESTION_PENDING,
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    db_session.add(question)
    approval = Approval(
        session_id=agent_session.id,
        turn_id=turn.id,
        kind=APPROVAL_KIND_TASK_ACCEPTANCE,
        task_id=task.id,
        step_id=step.id,
        status=APPROVAL_PENDING,
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    db_session.add(approval)
    await db_session.flush()

    await cancel_task(db_session, workspace_id=workspace_id, task=task)
    await db_session.commit()

    assert task.status == TASK_CANCELLED
    await db_session.refresh(step)
    assert step.status == STEP_CANCELLED
    await db_session.refresh(question)
    assert question.status == QUESTION_CANCELLED
    await db_session.refresh(approval)
    assert approval.status == APPROVAL_CANCELLED

    events = await read_events(db_session, event_type=EVENT_TASK_CANCELLED)
    assert len(events) == 1
    payload = events[0].payload
    assert payload["entity_id"] == str(task.id)
    assert payload["status"] == TASK_CANCELLED
    assert payload["previous_status"] == TASK_IN_PROGRESS


async def test_repeated_cancel_conflicts(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Повторная отмена — 409, статус не меняется (D3)."""

    task = await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title=TITLE
    )
    await cancel_task(db_session, workspace_id=workspace_id, task=task)
    await db_session.commit()

    with pytest.raises(ConflictError):
        await cancel_task(db_session, workspace_id=workspace_id, task=task)
    await db_session.commit()

    assert task.status == TASK_CANCELLED


async def test_cancel_of_done_task_conflicts(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отмена завершённой задачи — 409 (D3)."""

    task = await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title=TITLE
    )
    await change_task_status(db_session, workspace_id=workspace_id, task=task, new_status=TASK_DONE)
    await db_session.commit()

    with pytest.raises(ConflictError):
        await cancel_task(db_session, workspace_id=workspace_id, task=task)
    await db_session.commit()

    assert task.status == TASK_DONE


async def test_task_settings_limit_is_read_from_configuration(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Лимит шагов задаётся настройкой `BERRY_OFFICE_MAX_STEPS_PER_TASK` (D3)."""

    assert get_settings().office_max_steps_per_task == 20
