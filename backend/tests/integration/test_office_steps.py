"""Шаги задачи: создание, запуск человеком, завершение по итогу хода и лимит (D3, D11).

Проверяется сервис шагов: второй активный шаг не создаётся, неизвестная роль и задача в
итоговом статусе отклоняются, шаг без handoff проваливается с кодом `no_handoff` и
блокирует задачу, а лимит шагов даёт ошибку `step_limit_reached`.
"""

from __future__ import annotations

import uuid

import pytest
from app.core.config import get_settings
from app.core.errors import ConflictError, ValidationError
from app.office.contracts import (
    ERROR_NO_HANDOFF,
    ERROR_STEP_LIMIT_REACHED,
    ERROR_TASK_BUSY,
    STEP_FAILED,
    STEP_QUEUED,
    STEP_SOURCE_AGENT,
    STEP_SOURCE_HUMAN,
    STEP_SUCCEEDED,
    TASK_BLOCKED,
    TASK_DONE,
    TASK_IN_PROGRESS,
)
from app.office.events import (
    TASK_STEP_FINISHED as EVENT_TASK_STEP_FINISHED,
)
from app.office.events import (
    TASK_STEP_STARTED as EVENT_TASK_STEP_STARTED,
)
from app.office.models import Task, TaskStep
from app.office.roles import ROLE_ANALYST, ROLE_DEVELOPER, ROLE_TEAM_LEAD
from app.office.steps import (
    create_step,
    finish_step,
    finish_step_by_turn,
    start_human_step,
)
from app.office.tasks import create_task, office_code_of
from prometheus_client import REGISTRY
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import read_events

TITLE = "Задача офиса"
INPUT_PAYLOAD = {"goal": "Разобрать требования"}


def _counter(name: str, **labels: str) -> float:
    """Текущее значение счётчика метрики: 0, если серия ещё не создана."""

    value = REGISTRY.get_sample_value(name, labels)
    return 0.0 if value is None else float(value)


async def _task(
    db_session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> Task:
    """Задача проекта: база для проверок шагов."""

    return await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title=TITLE
    )


async def test_step_started_moves_task_to_in_progress(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Шаг запущен: статус `queued`, событие и переход задачи в `in_progress` (D3)."""

    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    step = await create_step(
        db_session,
        workspace_id=workspace_id,
        task=task,
        role_key=ROLE_TEAM_LEAD,
        source=STEP_SOURCE_AGENT,
        from_role=None,
        input_payload=INPUT_PAYLOAD,
    )
    await db_session.commit()

    assert step.seq == 1
    assert step.status == STEP_QUEUED
    assert step.role_key == ROLE_TEAM_LEAD
    assert step.source == STEP_SOURCE_AGENT
    assert step.input_payload == INPUT_PAYLOAD
    assert step.finished_at is None
    assert task.status == TASK_IN_PROGRESS
    assert task.current_role == ROLE_TEAM_LEAD

    events = await read_events(db_session, event_type=EVENT_TASK_STEP_STARTED)
    assert len(events) == 1
    payload = events[0].payload
    assert payload["entity_id"] == str(step.id)
    assert payload["task_id"] == str(task.id)
    assert payload["seq"] == 1
    assert payload["role_key"] == ROLE_TEAM_LEAD
    assert payload["source"] == STEP_SOURCE_AGENT
    assert "goal" not in str(payload)


async def test_second_active_step_conflicts(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Второй активный шаг не создаётся: 409 с кодом `task_busy` (D3)."""

    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    await create_step(db_session, workspace_id=workspace_id, task=task, role_key=ROLE_TEAM_LEAD)
    await db_session.commit()

    with pytest.raises(ConflictError) as excinfo:
        await create_step(db_session, workspace_id=workspace_id, task=task, role_key=ROLE_ANALYST)
    await db_session.commit()

    assert excinfo.value.status_code == 409
    assert office_code_of(excinfo.value) == ERROR_TASK_BUSY
    steps = await db_session.execute(select(TaskStep).where(TaskStep.task_id == task.id))
    assert len(list(steps.scalars().all())) == 1


async def test_unknown_role_is_rejected(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Роль вне каталога — 400, шаг не создаётся (D3)."""

    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)

    with pytest.raises(ValidationError) as excinfo:
        await create_step(db_session, workspace_id=workspace_id, task=task, role_key="not_a_role")
    await db_session.commit()

    assert excinfo.value.status_code == 400
    assert await read_events(db_session, event_type=EVENT_TASK_STEP_STARTED) == []


async def test_step_of_task_in_final_status_conflicts(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Задача в итоговом статусе — 409, шаг не создаётся (D3)."""

    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    task.status = TASK_DONE
    await db_session.commit()

    with pytest.raises(ConflictError) as excinfo:
        await create_step(db_session, workspace_id=workspace_id, task=task, role_key=ROLE_ANALYST)
    await db_session.commit()

    assert excinfo.value.status_code == 409
    assert await read_events(db_session, event_type=EVENT_TASK_STEP_STARTED) == []


async def test_step_limit_reached_blocks_task(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Лимит шагов: ошибка `step_limit_reached`, задача блокируется (D3)."""

    monkeypatch.setattr(get_settings(), "office_max_steps_per_task", 1)
    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    first = await create_step(
        db_session, workspace_id=workspace_id, task=task, role_key=ROLE_TEAM_LEAD
    )
    await finish_step(db_session, workspace_id=workspace_id, step=first, status=STEP_SUCCEEDED)
    await db_session.commit()

    with pytest.raises(ConflictError) as excinfo:
        await create_step(db_session, workspace_id=workspace_id, task=task, role_key=ROLE_ANALYST)
    await db_session.commit()

    assert excinfo.value.status_code == 409
    assert office_code_of(excinfo.value) == ERROR_STEP_LIMIT_REACHED
    assert task.status == TASK_BLOCKED
    steps = await read_events(db_session, event_type=EVENT_TASK_STEP_STARTED)
    assert len(steps) == 1


async def test_step_without_handoff_fails_and_blocks_task(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Ход без handoff и без приёмки: шаг `failed` с кодом `no_handoff` (D3)."""

    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    step = await create_step(
        db_session, workspace_id=workspace_id, task=task, role_key=ROLE_TEAM_LEAD
    )
    await finish_step_by_turn(
        db_session,
        workspace_id=workspace_id,
        step=step,
        turn_succeeded=True,
    )
    await db_session.commit()

    assert step.status == STEP_FAILED
    assert step.error_code == ERROR_NO_HANDOFF
    assert step.finished_at is not None
    assert task.status == TASK_BLOCKED

    events = await read_events(db_session, event_type=EVENT_TASK_STEP_FINISHED)
    assert len(events) == 1
    payload = events[0].payload
    assert payload["entity_id"] == str(step.id)
    assert payload["role_key"] == ROLE_TEAM_LEAD
    assert payload["status"] == STEP_FAILED
    assert payload["error_code"] == ERROR_NO_HANDOFF
    assert payload["duration_ms"] is not None


async def test_step_with_handoff_succeeds(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Ход с handoff: шаг `succeeded`, задача не блокируется (D3)."""

    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    step = await create_step(
        db_session, workspace_id=workspace_id, task=task, role_key=ROLE_TEAM_LEAD
    )
    await finish_step_by_turn(
        db_session,
        workspace_id=workspace_id,
        step=step,
        turn_succeeded=True,
        handoff_created=True,
    )
    await db_session.commit()

    assert step.status == STEP_SUCCEEDED
    assert step.error_code is None
    assert task.status == TASK_IN_PROGRESS


async def test_failed_turn_finishes_step_with_turn_error_code(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отказ хода: шаг `failed` с кодом причины, задача блокируется (D3)."""

    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    step = await create_step(
        db_session, workspace_id=workspace_id, task=task, role_key=ROLE_DEVELOPER
    )
    await finish_step_by_turn(
        db_session,
        workspace_id=workspace_id,
        step=step,
        turn_succeeded=False,
        error_code="turn_failed",
    )
    await db_session.commit()

    assert step.status == STEP_FAILED
    assert step.error_code == "turn_failed"
    assert task.status == TASK_BLOCKED


async def test_human_step_has_human_source(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Запуск шага человеком: источник `human` и событие `task.step_started` (D3)."""

    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    step = await start_human_step(
        db_session,
        workspace_id=workspace_id,
        task=task,
        role_key=ROLE_ANALYST,
        input_payload=INPUT_PAYLOAD,
    )
    await db_session.commit()

    assert step.source == STEP_SOURCE_HUMAN
    assert step.status == STEP_QUEUED
    assert task.status == TASK_IN_PROGRESS
    assert task.current_role == ROLE_ANALYST

    events = await read_events(db_session, event_type=EVENT_TASK_STEP_STARTED)
    assert len(events) == 1
    assert events[0].payload["source"] == STEP_SOURCE_HUMAN


async def test_human_step_conflicts_with_active_step(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Запуск шага человеком при активном шаге — 409 (D3)."""

    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    await create_step(db_session, workspace_id=workspace_id, task=task, role_key=ROLE_TEAM_LEAD)
    await db_session.commit()

    with pytest.raises(ConflictError) as excinfo:
        await start_human_step(
            db_session, workspace_id=workspace_id, task=task, role_key=ROLE_ANALYST
        )
    await db_session.commit()

    assert excinfo.value.status_code == 409
    assert office_code_of(excinfo.value) == ERROR_TASK_BUSY


async def test_step_metrics_count_result_and_duration(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Завершение шага считает метрики роли и результата (D11)."""

    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    step = await create_step(
        db_session, workspace_id=workspace_id, task=task, role_key=ROLE_ANALYST
    )
    before = _counter("office_task_steps_total", role=ROLE_ANALYST, result=STEP_FAILED)
    await finish_step_by_turn(
        db_session,
        workspace_id=workspace_id,
        step=step,
        turn_succeeded=True,
    )
    await db_session.commit()

    assert _counter("office_task_steps_total", role=ROLE_ANALYST, result=STEP_FAILED) == before + 1


async def test_repeated_finish_keeps_step_state(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Повторное завершение шага не меняет итог и не плодит события (D3)."""

    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    step = await create_step(
        db_session, workspace_id=workspace_id, task=task, role_key=ROLE_ANALYST
    )
    await finish_step_by_turn(
        db_session,
        workspace_id=workspace_id,
        step=step,
        turn_succeeded=True,
        handoff_created=True,
    )
    await finish_step_by_turn(
        db_session,
        workspace_id=workspace_id,
        step=step,
        turn_succeeded=True,
        handoff_created=True,
    )
    await db_session.commit()

    assert step.status == STEP_SUCCEEDED
    events = await read_events(db_session, event_type=EVENT_TASK_STEP_FINISHED)
    assert len(events) == 1
