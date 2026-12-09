"""Ноды без модели: gate, question и human_approval (D9, D6).

Проверяется, что gate считает проверки по артефактам задачи и завершает попытку без
lease, что question и human_approval создают запись и ждут человека без слота
воркера, а приёмка ноды human_approval создаёт подтверждение с описанием результата
и уведомлением, а решение человека завершает прогон.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from app.identity.models import User
from app.office.approvals import DECISION_APPROVE, DECISION_DENY, decide_approval
from app.office.artifacts import create_artifact
from app.office.contracts import (
    APPROVAL_KIND_TASK_ACCEPTANCE,
    ARTIFACT_SPEC,
    NOTIFICATION_ACCEPTANCE_REQUESTED,
    TASK_AWAITING_ACCEPTANCE,
    TASK_BLOCKED_ON_HUMAN,
    TASK_DONE,
    TASK_IN_PROGRESS,
)
from app.office.models import Approval, Notification, Question, Task
from app.office.notifications import get_recipient_resolver, set_recipient_resolver
from app.office.questions import answer_question
from app.workflow import attempts, engine
from app.workflow.contracts import (
    ATTEMPT_FAILED,
    ATTEMPT_QUEUED,
    ATTEMPT_SUCCEEDED,
    ATTEMPT_WAITING_HUMAN,
    ERROR_NO_ROUTE,
    OUTCOME_FAILURE,
    OUTCOME_HUMAN_REJECT,
    OUTCOME_SUCCESS,
    RUN_COMPLETED,
    RUN_FAILED,
    RUN_WAITING_HUMAN,
)
from app.workflow.models import ExecutionRun
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.workflow_helpers import (
    create_task,
    finish_attempt_with_turn,
    save_plan,
    start_run,
)

ARTIFACT_TITLE = "Спецификация"
ARTIFACT_CONTENT = "Тело спецификации"
QUESTION_TEXT = "Какой период?"

GATE_PLAN: dict[str, Any] = {
    "start": "check",
    "nodes": [
        {
            "key": "check",
            "type": "gate",
            "title": "Проверка",
            "checks": [{"kind": "artifact_exists", "artifact_kind": "spec"}],
        },
        {"key": "approve", "type": "human_approval", "title": "Приёмка"},
    ],
    "edges": [{"from_key": "check", "to_key": "approve", "condition": "success"}],
    "limits": {},
}

COUNT_GATE_PLAN: dict[str, Any] = {
    "start": "check",
    "nodes": [
        {
            "key": "check",
            "type": "gate",
            "title": "Проверка",
            "checks": [{"kind": "artifact_count_min", "artifact_kind": "spec", "min_count": 2}],
        },
        {"key": "approve", "type": "human_approval", "title": "Приёмка"},
    ],
    "edges": [{"from_key": "check", "to_key": "approve", "condition": "success"}],
    "limits": {},
}

QUESTION_PLAN: dict[str, Any] = {
    "start": "ask",
    "nodes": [
        {
            "key": "ask",
            "type": "question",
            "title": "Вопрос",
            "question": QUESTION_TEXT,
        },
        {"key": "approve", "type": "human_approval", "title": "Приёмка"},
    ],
    "edges": [{"from_key": "ask", "to_key": "approve", "condition": "success"}],
    "limits": {},
}

APPROVAL_PLAN: dict[str, Any] = {
    "start": "analyst",
    "nodes": [
        {"key": "analyst", "type": "agent", "title": "Аналитик", "role": "analyst"},
        {"key": "approve", "type": "human_approval", "title": "Приёмка"},
    ],
    "edges": [{"from_key": "analyst", "to_key": "approve", "condition": "success"}],
    "limits": {},
}

# План с возвратом работы после отказа: ребро human_reject ведёт к ноде аналитика.
REJECT_PLAN: dict[str, Any] = {
    "start": "analyst",
    "nodes": [
        {"key": "analyst", "type": "agent", "title": "Аналитик", "role": "analyst"},
        {"key": "approve", "type": "human_approval", "title": "Приёмка"},
    ],
    "edges": [
        {"from_key": "analyst", "to_key": "approve", "condition": "success"},
        {"from_key": "approve", "to_key": "analyst", "condition": "human_reject"},
    ],
    "limits": {},
}


class _FixedResolver:
    """Резолвер получателей под тест: один участник с любым правом (D10)."""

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


async def _run_with_plan(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    definition: dict[str, Any],
) -> ExecutionRun:
    """Прогон с планом: первая попытка создаётся продвижением."""

    task = await create_task(db_session, workspace_id=workspace_id, project_id=project_id)
    await save_plan(db_session, workspace_id=workspace_id, task_id=task.id, definition=definition)
    run = await start_run(db_session, workspace_id=workspace_id, task_id=task.id)
    await db_session.commit()
    await engine.workflow_advance_handler(
        db_session, await engine.enqueue_advance(db_session, run=run, task_id=run.task_id)
    )
    await db_session.commit()
    return run


async def _run_of(db_session: AsyncSession, *, run: ExecutionRun) -> ExecutionRun:
    """Прогон заново: движок менял его состояние в своих транзакциях."""

    stored = await db_session.get(ExecutionRun, run.id, populate_existing=True)
    assert stored is not None
    return stored


async def test_gate_passes_with_artifact(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Gate с артефактом проходит: попытка успешна, прогон идёт дальше (D9)."""

    task = await create_task(db_session, workspace_id=workspace_id, project_id=project_id)
    await save_plan(db_session, workspace_id=workspace_id, task_id=task.id, definition=GATE_PLAN)
    run = await start_run(db_session, workspace_id=workspace_id, task_id=task.id)
    await create_artifact(
        db_session,
        workspace_id=workspace_id,
        task=task,
        kind=ARTIFACT_SPEC,
        title=ARTIFACT_TITLE,
        content=ARTIFACT_CONTENT,
    )
    await db_session.commit()

    await engine.workflow_advance_handler(
        db_session, await engine.enqueue_advance(db_session, run=run, task_id=run.task_id)
    )
    await db_session.commit()

    created = await attempts.list_attempts(db_session, run=run)
    gate = next(item for item in created if item.node_key == "check")
    assert gate.node_type == "gate"
    assert gate.status == ATTEMPT_SUCCEEDED
    assert gate.outcome == OUTCOME_SUCCESS
    # Узлы без модели не держат lease и не создают сессию/ход.
    assert gate.lease_owner is None
    assert gate.session_id is None
    assert gate.turn_id is None


async def test_gate_fails_without_artifact(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Gate без артефакта не проходит: исход `failure`, прогон встаёт с `no_route` (D9)."""

    run = await _run_with_plan(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        definition=GATE_PLAN,
    )

    created = await attempts.list_attempts(db_session, run=run)
    gate = next(item for item in created if item.node_key == "check")
    assert gate.status == ATTEMPT_FAILED
    assert gate.outcome == OUTCOME_FAILURE

    stored = await _run_of(db_session, run=run)
    assert stored.status == RUN_FAILED
    assert stored.error_code == ERROR_NO_ROUTE


async def test_gate_counts_artifacts(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Проверка `artifact_count_min` считает артефакты задачи (D9)."""

    task = await create_task(db_session, workspace_id=workspace_id, project_id=project_id)
    await save_plan(
        db_session, workspace_id=workspace_id, task_id=task.id, definition=COUNT_GATE_PLAN
    )
    run = await start_run(db_session, workspace_id=workspace_id, task_id=task.id)
    await create_artifact(
        db_session,
        workspace_id=workspace_id,
        task=task,
        kind=ARTIFACT_SPEC,
        title=ARTIFACT_TITLE,
        content=ARTIFACT_CONTENT,
    )
    await db_session.commit()

    await engine.workflow_advance_handler(
        db_session, await engine.enqueue_advance(db_session, run=run, task_id=run.task_id)
    )
    await db_session.commit()

    created = await attempts.list_attempts(db_session, run=run)
    gate = next(item for item in created if item.node_key == "check")
    assert gate.outcome == OUTCOME_FAILURE

    await create_artifact(
        db_session,
        workspace_id=workspace_id,
        task=task,
        kind=ARTIFACT_SPEC,
        title="Вторая спецификация",
        content="Тело",
    )
    await db_session.commit()


async def test_question_waits_for_human(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Вопрос ноды ждёт человека: запись создана, прогон и попытка ждут (D9)."""

    run = await _run_with_plan(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        definition=QUESTION_PLAN,
    )

    question = (
        await db_session.execute(select(Question).where(Question.task_id == run.task_id))
    ).scalar_one()
    assert question.question == QUESTION_TEXT
    assert question.status == "pending"

    created = await attempts.list_attempts(db_session, run=run)
    assert created[0].status == ATTEMPT_WAITING_HUMAN
    assert created[0].lease_owner is None

    stored = await _run_of(db_session, run=run)
    assert stored.status == RUN_WAITING_HUMAN

    task = await db_session.get(Task, run.task_id, populate_existing=True)
    assert task is not None
    assert task.status == TASK_BLOCKED_ON_HUMAN


async def test_question_answer_moves_run_forward(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Ответ человека возвращает прогон в работу и ведёт к следующей ноде (D9)."""

    run = await _run_with_plan(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        definition=QUESTION_PLAN,
    )
    question = (
        await db_session.execute(select(Question).where(Question.task_id == run.task_id))
    ).scalar_one()
    await answer_question(db_session, question=question, answer="За вчера")
    await db_session.commit()

    await engine.workflow_advance_handler(
        db_session, await engine.enqueue_advance(db_session, run=run, task_id=run.task_id)
    )
    await db_session.commit()

    created = await attempts.list_attempts(db_session, run=run)
    assert created[0].status == ATTEMPT_SUCCEEDED
    assert created[0].outcome == OUTCOME_SUCCESS
    assert len(created) == 2
    assert created[1].node_key == "approve"


async def test_human_approval_creates_acceptance_and_waits(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Нода приёмки создаёт подтверждение с описанием и ждёт человека (D6, D9)."""

    user = User(username=f"owner-{uuid.uuid4().hex[:8]}", password_hash="hash")
    db_session.add(user)
    await db_session.flush()
    user_id = user.id
    previous = get_recipient_resolver()
    set_recipient_resolver(_FixedResolver(user_id))
    try:
        task = await create_task(db_session, workspace_id=workspace_id, project_id=project_id)
        await save_plan(
            db_session,
            workspace_id=workspace_id,
            task_id=task.id,
            definition=APPROVAL_PLAN,
        )
        run = await start_run(db_session, workspace_id=workspace_id, task_id=task.id)
        await db_session.commit()

        await engine.workflow_advance_handler(
            db_session, await engine.enqueue_advance(db_session, run=run, task_id=run.task_id)
        )
        await db_session.commit()
        created = await attempts.list_attempts(db_session, run=run)
        attempt = created[0]
        await finish_attempt_with_turn(
            db_session,
            run=run,
            attempt=attempt,
            outcome=OUTCOME_SUCCESS,
            payload={"goal": "Собрать спецификацию"},
        )
        await create_artifact(
            db_session,
            workspace_id=workspace_id,
            task=task,
            kind=ARTIFACT_SPEC,
            title=ARTIFACT_TITLE,
            content=ARTIFACT_CONTENT,
        )
        await db_session.commit()

        await engine.workflow_advance_handler(
            db_session, await engine.enqueue_advance(db_session, run=run, task_id=run.task_id)
        )
        await db_session.commit()

        approval = (
            await db_session.execute(select(Approval).where(Approval.task_id == task.id))
        ).scalar_one()
        assert approval.kind == APPROVAL_KIND_TASK_ACCEPTANCE
        assert approval.status == "pending"
        assert approval.task_id == task.id
        assert approval.step_id is None
        assert approval.session_id is None
        assert approval.turn_id is None
        assert approval.node_execution_id is not None
        # Описание результата: вход попытки и артефакты задачи (D6).
        assert approval.summary is not None
        assert "Собрать спецификацию" in approval.summary
        assert ARTIFACT_TITLE in approval.summary

        notifications = (
            (await db_session.execute(select(Notification).where(Notification.task_id == task.id)))
            .scalars()
            .all()
        )
        assert len(notifications) == 1
        assert notifications[0].kind == NOTIFICATION_ACCEPTANCE_REQUESTED
        assert notifications[0].approval_id == approval.id

        stored = await _run_of(db_session, run=run)
        assert stored.status == RUN_WAITING_HUMAN
        task_row = await db_session.get(Task, task.id, populate_existing=True)
        assert task_row is not None
        assert task_row.status == TASK_AWAITING_ACCEPTANCE

        created = await attempts.list_attempts(db_session, run=run)
        assert created[1].status == ATTEMPT_WAITING_HUMAN
    finally:
        set_recipient_resolver(previous)


async def test_human_approval_approved_completes_run(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Принятая приёмка завершает прогон: задача переходит в `done` (D6, D10)."""

    user = User(username=f"owner-{uuid.uuid4().hex[:8]}", password_hash="hash")
    db_session.add(user)
    await db_session.flush()
    user_id = user.id
    task = await create_task(db_session, workspace_id=workspace_id, project_id=project_id)
    await save_plan(
        db_session, workspace_id=workspace_id, task_id=task.id, definition=APPROVAL_PLAN
    )
    run = await start_run(db_session, workspace_id=workspace_id, task_id=task.id)
    await db_session.commit()

    await engine.workflow_advance_handler(
        db_session, await engine.enqueue_advance(db_session, run=run, task_id=run.task_id)
    )
    await db_session.commit()
    attempt = (await attempts.list_attempts(db_session, run=run))[0]
    await finish_attempt_with_turn(
        db_session,
        run=run,
        attempt=attempt,
        outcome=OUTCOME_SUCCESS,
        payload={"goal": "Собрать спецификацию"},
    )
    await engine.workflow_advance_handler(
        db_session, await engine.enqueue_advance(db_session, run=run, task_id=run.task_id)
    )
    await db_session.commit()

    approval = (
        await db_session.execute(select(Approval).where(Approval.task_id == task.id))
    ).scalar_one()
    await decide_approval(
        db_session,
        workspace_id=workspace_id,
        approval=approval,
        decision=DECISION_APPROVE,
        decided_by=user_id,
    )
    await db_session.commit()

    await engine.workflow_advance_handler(
        db_session, await engine.enqueue_advance(db_session, run=run, task_id=run.task_id)
    )
    await db_session.commit()

    stored = await _run_of(db_session, run=run)
    assert stored.status == RUN_COMPLETED
    task_row = await db_session.get(Task, task.id, populate_existing=True)
    assert task_row is not None
    assert task_row.status == TASK_DONE


async def test_human_approval_denied_returns_work_to_node(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отклонённая приёмка: исход human_reject, задача в работе, прогон идёт по ребру (D6, D10)."""

    user = User(username=f"owner-{uuid.uuid4().hex[:8]}", password_hash="hash")
    db_session.add(user)
    await db_session.flush()
    user_id = user.id
    task = await create_task(db_session, workspace_id=workspace_id, project_id=project_id)
    await save_plan(db_session, workspace_id=workspace_id, task_id=task.id, definition=REJECT_PLAN)
    run = await start_run(db_session, workspace_id=workspace_id, task_id=task.id)
    await db_session.commit()

    await engine.workflow_advance_handler(
        db_session, await engine.enqueue_advance(db_session, run=run, task_id=run.task_id)
    )
    await db_session.commit()
    attempt = (await attempts.list_attempts(db_session, run=run))[0]
    await finish_attempt_with_turn(
        db_session,
        run=run,
        attempt=attempt,
        outcome=OUTCOME_SUCCESS,
        payload={"goal": "Собрать спецификацию"},
    )
    await engine.workflow_advance_handler(
        db_session, await engine.enqueue_advance(db_session, run=run, task_id=run.task_id)
    )
    await db_session.commit()

    approval = (
        await db_session.execute(select(Approval).where(Approval.task_id == task.id))
    ).scalar_one()
    await decide_approval(
        db_session,
        workspace_id=workspace_id,
        approval=approval,
        decision=DECISION_DENY,
        decided_by=user_id,
    )
    await db_session.commit()

    await engine.workflow_advance_handler(
        db_session, await engine.enqueue_advance(db_session, run=run, task_id=run.task_id)
    )
    await db_session.commit()

    created = await attempts.list_attempts(db_session, run=run)
    approval_attempt = next(item for item in created if item.node_key == "approve")
    assert approval_attempt.status == ATTEMPT_FAILED
    assert approval_attempt.outcome == OUTCOME_HUMAN_REJECT
    # Прогон следует ребру human_reject: работа возвращается ноде аналитика.
    again = next(item for item in created if item.node_key == "analyst" and item.attempt == 2)
    assert again.status == ATTEMPT_QUEUED
    assert again.turn_id is not None
    task_row = await db_session.get(Task, task.id, populate_existing=True)
    assert task_row is not None
    assert task_row.status == TASK_IN_PROGRESS
