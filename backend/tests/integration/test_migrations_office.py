"""Схема Phase 4: таблицы, столбцы и ограничения после миграций 0010 и 0011."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app.agent.models import SESSION_KIND_ROLE, AgentSession, AgentTurn
from app.identity.models import User
from app.office.contracts import (
    APPROVAL_KIND_TASK_ACCEPTANCE,
    APPROVAL_KIND_TOOL_CALL,
    QUESTION_CANCELLED,
    QUESTION_PENDING,
    STEP_QUEUED,
    STEP_RUNNING,
    STEP_SUCCEEDED,
)
from app.office.models import (
    Artifact,
    Notification,
    Question,
    Task,
    TaskComment,
    TaskStep,
)
from app.tools.models import ToolApproval
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

NEW_TABLES = (
    "tasks",
    "task_steps",
    "task_comments",
    "questions",
    "artifacts",
    "notifications",
    "approvals",
)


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


async def _task_with_step(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> tuple[Task, TaskStep, AgentSession, AgentTurn]:
    """Задача с шагом, сессией роли и ходом: минимальный контекст для вопроса и приёмки."""

    task = Task(workspace_id=workspace_id, project_id=project_id, title="Сделать вход")
    db_session.add(task)
    await db_session.flush()

    agent_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Сессия роли",
        kind=SESSION_KIND_ROLE,
        role_key="analyst",
        task_id=task.id,
    )
    db_session.add(agent_session)
    await db_session.flush()

    turn = AgentTurn(session_id=agent_session.id, status="running", attempts=[])
    db_session.add(turn)
    await db_session.flush()

    step = TaskStep(
        task_id=task.id,
        seq=1,
        role_key="analyst",
        status=STEP_RUNNING,
        session_id=agent_session.id,
        turn_id=turn.id,
    )
    db_session.add(step)
    await db_session.flush()

    agent_session.step_id = step.id
    await db_session.flush()

    return task, step, agent_session, turn


def _expires_at() -> datetime:
    return datetime.now(UTC) + timedelta(minutes=10)


async def test_office_tables_exist(db_session: AsyncSession) -> None:
    """Таблицы Phase 4 созданы миграциями 0010 и 0011."""

    tables = await _table_names(db_session)

    for table in NEW_TABLES:
        assert table in tables, table
    # Подтверждения переехали в единую таблицу approvals (D6).
    assert "tool_approvals" not in tables


async def test_office_columns_exist(db_session: AsyncSession) -> None:
    """Расширены agent_sessions, model_assignments и approvals."""

    sessions = await _column_names(db_session, "agent_sessions")
    assert {"role_key", "task_id", "step_id"} <= sessions

    assignments = await _column_names(db_session, "model_assignments")
    assert "role_key" in assignments

    approvals = await _column_names(db_session, "approvals")
    assert {"kind", "task_id", "step_id", "summary"} <= approvals


async def test_role_session_is_allowed(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Сессия роли: kind = role со ссылками на задачу и шаг (D4)."""

    task, step, agent_session, _ = await _task_with_step(db_session, workspace_id, project_id)

    assert agent_session.kind == SESSION_KIND_ROLE
    assert agent_session.role_key == "analyst"
    assert agent_session.task_id == task.id
    assert agent_session.step_id == step.id


async def test_second_active_step_is_rejected(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Частичный уникальный индекс не даёт создать второй активный шаг (D3)."""

    task = Task(workspace_id=workspace_id, project_id=project_id, title="Сделать вход")
    db_session.add(task)
    await db_session.flush()

    db_session.add(TaskStep(task_id=task.id, seq=1, role_key="analyst", status=STEP_RUNNING))
    await db_session.flush()

    db_session.add(TaskStep(task_id=task.id, seq=2, role_key="developer", status=STEP_QUEUED))

    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()


async def test_finished_step_does_not_block_the_next_one(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Завершённый шаг не мешает следующему: индекс действует только для активных."""

    task = Task(workspace_id=workspace_id, project_id=project_id, title="Сделать вход")
    db_session.add(task)
    await db_session.flush()

    db_session.add(TaskStep(task_id=task.id, seq=1, role_key="analyst", status=STEP_SUCCEEDED))
    db_session.add(TaskStep(task_id=task.id, seq=2, role_key="developer", status=STEP_QUEUED))
    await db_session.flush()

    result = await db_session.execute(text("SELECT count(*) FROM task_steps"))
    assert result.scalar_one() == 2


async def test_second_pending_question_in_step_is_rejected(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """В шаге не больше одного ожидающего вопроса (D5)."""

    task, step, agent_session, turn = await _task_with_step(db_session, workspace_id, project_id)

    db_session.add(
        Question(
            workspace_id=workspace_id,
            project_id=project_id,
            task_id=task.id,
            step_id=step.id,
            session_id=agent_session.id,
            turn_id=turn.id,
            question="Какой порт занять?",
            status=QUESTION_PENDING,
            expires_at=_expires_at(),
        )
    )
    await db_session.flush()

    db_session.add(
        Question(
            workspace_id=workspace_id,
            project_id=project_id,
            task_id=task.id,
            step_id=step.id,
            session_id=agent_session.id,
            turn_id=turn.id,
            question="Второй вопрос",
            status=QUESTION_PENDING,
            expires_at=_expires_at(),
        )
    )

    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()


async def test_closed_question_does_not_block_the_next_one(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Закрытый вопрос не мешает новому: индекс действует только для ожидающих."""

    task, step, agent_session, turn = await _task_with_step(db_session, workspace_id, project_id)

    for status in (QUESTION_CANCELLED, QUESTION_PENDING):
        db_session.add(
            Question(
                workspace_id=workspace_id,
                project_id=project_id,
                task_id=task.id,
                step_id=step.id,
                session_id=agent_session.id,
                turn_id=turn.id,
                question="Какой порт занять?",
                status=status,
                expires_at=_expires_at(),
            )
        )
    await db_session.flush()

    result = await db_session.execute(text("SELECT count(*) FROM questions"))
    assert result.scalar_one() == 2


async def test_tool_call_approval_keeps_its_kind(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Подтверждение вызова тулза без явного вида получает kind = tool_call (D6)."""

    agent_session = AgentSession(workspace_id=workspace_id, project_id=project_id, title="Сессия")
    db_session.add(agent_session)
    await db_session.flush()

    turn = AgentTurn(session_id=agent_session.id, status="running", attempts=[])
    db_session.add(turn)
    await db_session.flush()

    approval = ToolApproval(
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_name="git_push",
        arguments={"branch": "agent/abc"},
        status="pending",
        expires_at=_expires_at(),
    )
    db_session.add(approval)
    await db_session.flush()

    assert approval.kind == APPROVAL_KIND_TOOL_CALL


async def test_task_acceptance_approvals_have_no_tool_call(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """У приёмки задачи вызова нет: частичный индекс по tool_call_id ей не мешает."""

    task, step, agent_session, turn = await _task_with_step(db_session, workspace_id, project_id)

    for _ in range(2):
        db_session.add(
            ToolApproval(
                session_id=agent_session.id,
                turn_id=turn.id,
                kind=APPROVAL_KIND_TASK_ACCEPTANCE,
                task_id=task.id,
                step_id=step.id,
                summary="Готово: вход работает",
                status="pending",
                expires_at=_expires_at(),
            )
        )
    await db_session.flush()

    result = await db_session.execute(
        text("SELECT count(*) FROM approvals WHERE kind = 'task_acceptance'")
    )
    assert result.scalar_one() == 2


async def test_office_state_tables_accept_rows(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Комментарий, артефакт и уведомление сохраняются со ссылками на задачу."""

    task, step, _, _ = await _task_with_step(db_session, workspace_id, project_id)

    user = User(username=f"member-{uuid.uuid4().hex[:8]}", password_hash="hash")
    db_session.add(user)
    await db_session.flush()

    db_session.add(TaskComment(task_id=task.id, author_id=user.id, content="Согласовано"))
    db_session.add(
        Artifact(
            workspace_id=workspace_id,
            task_id=task.id,
            step_id=step.id,
            kind="report",
            title="Отчёт",
            content="Готово",
        )
    )
    db_session.add(
        Notification(
            workspace_id=workspace_id,
            user_id=user.id,
            kind="task_done",
            task_id=task.id,
        )
    )
    await db_session.flush()

    comments = await db_session.execute(text("SELECT count(*) FROM task_comments"))
    assert comments.scalar_one() == 1

    artifacts = await db_session.execute(text("SELECT count(*) FROM artifacts"))
    assert artifacts.scalar_one() == 1

    notifications = await db_session.execute(text("SELECT count(*) FROM notifications"))
    assert notifications.scalar_one() == 1
