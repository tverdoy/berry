"""Передача задачи между ролями: создание шага, коды ошибок и событие (D3, D7, D11).

Проверяется сервис handoff: успешная передача закрывает текущий шаг и создаёт следующий,
каждый код ошибки отдаётся модельному слою (`handoff_not_allowed`,
`invalid_handoff_payload`, `handoff_already_done`, `task_busy`,
`step_limit_reached`), а событие `handoff.created` не содержит значений payload.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from app.core.config import get_settings
from app.office.contracts import (
    ERROR_HANDOFF_ALREADY_DONE,
    ERROR_HANDOFF_NOT_ALLOWED,
    ERROR_INVALID_HANDOFF_PAYLOAD,
    ERROR_STEP_LIMIT_REACHED,
    ERROR_TASK_BUSY,
    STEP_QUEUED,
    STEP_SOURCE_AGENT,
    STEP_SUCCEEDED,
    TASK_BLOCKED,
    TASK_DONE,
    TASK_IN_PROGRESS,
)
from app.office.events import HANDOFF_CREATED as EVENT_HANDOFF_CREATED
from app.office.handoff import (
    HANDOFF_SUMMARY_KEY,
    create_handoff,
    split_handoff_input,
)
from app.office.models import Task, TaskStep
from app.office.roles import ROLE_ANALYST, ROLE_CEO, ROLE_TEAM_LEAD
from app.office.steps import create_step
from app.office.tasks import OfficeError, create_task, office_code_of
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import read_events

TITLE = "Задача офиса"
SUMMARY = "Сводка передачи"
# Значения payload, которых не должно быть в журнале событий.
PAYLOAD_GOAL = "Разобрать требования к сервису"
PAYLOAD_CONTEXT = "Контекст, которого нет в журнале"


async def _task(
    db_session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> Task:
    """Задача проекта: база для проверок handoff."""

    return await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title=TITLE
    )


async def _steps_of(db_session: AsyncSession, task: Task) -> list[TaskStep]:
    """Шаги задачи по порядку номеров."""

    result = await db_session.execute(
        select(TaskStep).where(TaskStep.task_id == task.id).order_by(TaskStep.seq)
    )
    return list(result.scalars().all())


def _analyst_payload() -> dict[str, Any]:
    """Вход руководителя команды для аналитика по контракту."""

    return {"goal": PAYLOAD_GOAL, "questions": ["Что проверяем?"]}


async def test_handoff_creates_next_step_and_publishes_event(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Успешный handoff: шаг закрыт, следующий создан, событие опубликовано (D3, D7)."""

    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    step = await create_step(
        db_session, workspace_id=workspace_id, task=task, role_key=ROLE_TEAM_LEAD
    )
    await db_session.commit()

    result = await create_handoff(
        db_session,
        workspace_id=workspace_id,
        task=task,
        from_role=ROLE_TEAM_LEAD,
        to_role=ROLE_ANALYST,
        payload=_analyst_payload(),
        summary=SUMMARY,
        from_step=step,
    )
    await db_session.commit()

    assert step.status == STEP_SUCCEEDED
    assert step.finished_at is not None
    assert result.step.role_key == ROLE_ANALYST
    assert result.step.seq == 2
    assert result.step.from_role == ROLE_TEAM_LEAD
    assert result.step.source == STEP_SOURCE_AGENT
    assert result.step.status == STEP_QUEUED
    assert result.step.input_payload["goal"] == PAYLOAD_GOAL
    assert result.step.input_payload[HANDOFF_SUMMARY_KEY] == SUMMARY
    assert task.status == TASK_IN_PROGRESS
    assert task.current_role == ROLE_ANALYST

    events = await read_events(db_session, event_type=EVENT_HANDOFF_CREATED)
    assert len(events) == 1
    payload = events[0].payload
    assert payload["entity_id"] == str(result.step.id)
    assert payload["task_id"] == str(task.id)
    assert payload["from_step_id"] == str(step.id)
    assert payload["to_step_id"] == str(result.step.id)
    assert payload["from_role"] == ROLE_TEAM_LEAD
    assert payload["to_role"] == ROLE_ANALYST
    assert payload["payload_size"] > 0

    summary_from_input, payload_from_input = split_handoff_input(result.step.input_payload)
    assert summary_from_input == SUMMARY
    expected_size = len(
        json.dumps(payload_from_input, ensure_ascii=False, sort_keys=True).encode("utf-8")
    )
    assert payload["payload_size"] == expected_size


async def test_handoff_event_has_no_payload_values(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Значения payload в событии `handoff.created` не попадают (D11)."""

    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    step = await create_step(
        db_session, workspace_id=workspace_id, task=task, role_key=ROLE_TEAM_LEAD
    )
    await db_session.commit()

    await create_handoff(
        db_session,
        workspace_id=workspace_id,
        task=task,
        from_role=ROLE_TEAM_LEAD,
        to_role=ROLE_ANALYST,
        payload={"goal": PAYLOAD_GOAL, "questions": [PAYLOAD_CONTEXT]},
        summary=SUMMARY,
        from_step=step,
    )
    await db_session.commit()

    events = await read_events(db_session, event_type=EVENT_HANDOFF_CREATED)
    assert len(events) == 1
    dumped = json.dumps(events[0].payload, ensure_ascii=False)
    assert PAYLOAD_GOAL not in dumped
    assert PAYLOAD_CONTEXT not in dumped
    assert SUMMARY not in dumped
    assert set(events[0].payload) == {
        "entity_type",
        "entity_id",
        "workspace_id",
        "project_id",
        "task_id",
        "from_step_id",
        "to_step_id",
        "from_role",
        "to_role",
        "payload_size",
    }


async def test_handoff_of_assistant_session_creates_first_step(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Handoff из основной сессии проекта: первый шаг задачи, отправитель `ceo` (D7)."""

    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)

    result = await create_handoff(
        db_session,
        workspace_id=workspace_id,
        task=task,
        from_role=ROLE_CEO,
        to_role=ROLE_TEAM_LEAD,
        payload={"goal": PAYLOAD_GOAL},
        summary=SUMMARY,
    )
    await db_session.commit()

    assert result.step.seq == 1
    assert result.step.role_key == ROLE_TEAM_LEAD
    assert result.step.from_role == ROLE_CEO
    assert result.step.source == STEP_SOURCE_AGENT
    assert task.status == TASK_IN_PROGRESS
    assert task.current_role == ROLE_TEAM_LEAD

    events = await read_events(db_session, event_type=EVENT_HANDOFF_CREATED)
    assert len(events) == 1
    assert events[0].payload["from_step_id"] is None
    assert events[0].payload["to_step_id"] == str(result.step.id)


async def test_handoff_not_allowed_rejects_recipient(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Получатель вне списка роли: `handoff_not_allowed`, шаг не создаётся (D7)."""

    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    step = await create_step(
        db_session, workspace_id=workspace_id, task=task, role_key=ROLE_TEAM_LEAD
    )
    await db_session.commit()

    with pytest.raises(OfficeError) as excinfo:
        await create_handoff(
            db_session,
            workspace_id=workspace_id,
            task=task,
            from_role=ROLE_TEAM_LEAD,
            to_role=ROLE_CEO,
            payload={"goal": PAYLOAD_GOAL},
            summary=SUMMARY,
            from_step=step,
        )
    await db_session.commit()

    assert office_code_of(excinfo.value) == ERROR_HANDOFF_NOT_ALLOWED
    assert excinfo.value.status_code == 400
    # Текущий шаг не закрыт: проверка получателя идёт до любой записи.
    assert step.status == STEP_QUEUED
    assert len(await _steps_of(db_session, task)) == 1
    assert await read_events(db_session, event_type=EVENT_HANDOFF_CREATED) == []


async def test_invalid_payload_is_rejected(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Payload вне схемы: `invalid_handoff_payload`, шаг не создаётся (D7)."""

    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    step = await create_step(
        db_session, workspace_id=workspace_id, task=task, role_key=ROLE_TEAM_LEAD
    )
    await db_session.commit()

    with pytest.raises(OfficeError) as excinfo:
        await create_handoff(
            db_session,
            workspace_id=workspace_id,
            task=task,
            from_role=ROLE_TEAM_LEAD,
            to_role=ROLE_ANALYST,
            payload={"questions": ["Что проверяем?"]},
            summary=SUMMARY,
            from_step=step,
        )
    await db_session.commit()

    assert office_code_of(excinfo.value) == ERROR_INVALID_HANDOFF_PAYLOAD
    assert excinfo.value.status_code == 400
    assert step.status == STEP_QUEUED
    assert len(await _steps_of(db_session, task)) == 1
    assert await read_events(db_session, event_type=EVENT_HANDOFF_CREATED) == []


async def test_repeated_handoff_reports_already_done(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Второй handoff из того же шага: `handoff_already_done`, шаг не создаётся (D7)."""

    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    step = await create_step(
        db_session, workspace_id=workspace_id, task=task, role_key=ROLE_TEAM_LEAD
    )
    await db_session.commit()

    await create_handoff(
        db_session,
        workspace_id=workspace_id,
        task=task,
        from_role=ROLE_TEAM_LEAD,
        to_role=ROLE_ANALYST,
        payload=_analyst_payload(),
        summary=SUMMARY,
        from_step=step,
    )
    await db_session.commit()

    with pytest.raises(OfficeError) as excinfo:
        await create_handoff(
            db_session,
            workspace_id=workspace_id,
            task=task,
            from_role=ROLE_TEAM_LEAD,
            to_role=ROLE_ANALYST,
            payload=_analyst_payload(),
            summary=SUMMARY,
            from_step=step,
        )
    await db_session.commit()

    assert office_code_of(excinfo.value) == ERROR_HANDOFF_ALREADY_DONE
    assert excinfo.value.status_code == 409
    assert len(await _steps_of(db_session, task)) == 2
    assert len(await read_events(db_session, event_type=EVENT_HANDOFF_CREATED)) == 1


async def test_handoff_of_busy_task_reports_task_busy(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """У задачи активный шаг другой роли: `task_busy`, шаг не создаётся (D7)."""

    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    await create_step(db_session, workspace_id=workspace_id, task=task, role_key=ROLE_TEAM_LEAD)
    await db_session.commit()

    with pytest.raises(OfficeError) as excinfo:
        await create_handoff(
            db_session,
            workspace_id=workspace_id,
            task=task,
            from_role=ROLE_CEO,
            to_role=ROLE_TEAM_LEAD,
            payload={"goal": PAYLOAD_GOAL},
            summary=SUMMARY,
        )
    await db_session.commit()

    assert office_code_of(excinfo.value) == ERROR_TASK_BUSY
    assert excinfo.value.status_code == 409
    assert len(await _steps_of(db_session, task)) == 1
    assert await read_events(db_session, event_type=EVENT_HANDOFF_CREATED) == []


async def test_handoff_of_finished_task_reports_task_busy(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Задача в итоговом статусе: `task_busy`, шаг не создаётся (D7)."""

    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    task.status = TASK_DONE
    await db_session.commit()

    with pytest.raises(OfficeError) as excinfo:
        await create_handoff(
            db_session,
            workspace_id=workspace_id,
            task=task,
            from_role=ROLE_CEO,
            to_role=ROLE_TEAM_LEAD,
            payload={"goal": PAYLOAD_GOAL},
            summary=SUMMARY,
        )
    await db_session.commit()

    assert office_code_of(excinfo.value) == ERROR_TASK_BUSY
    assert excinfo.value.status_code == 409
    assert len(await _steps_of(db_session, task)) == 0
    assert await read_events(db_session, event_type=EVENT_HANDOFF_CREATED) == []


async def test_handoff_over_step_limit_blocks_task(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Лимит шагов: `step_limit_reached`, задача блокируется (D3)."""

    monkeypatch.setattr(get_settings(), "office_max_steps_per_task", 1)
    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    step = await create_step(
        db_session, workspace_id=workspace_id, task=task, role_key=ROLE_TEAM_LEAD
    )
    await db_session.commit()

    with pytest.raises(OfficeError) as excinfo:
        await create_handoff(
            db_session,
            workspace_id=workspace_id,
            task=task,
            from_role=ROLE_TEAM_LEAD,
            to_role=ROLE_ANALYST,
            payload=_analyst_payload(),
            summary=SUMMARY,
            from_step=step,
        )
    await db_session.commit()

    assert office_code_of(excinfo.value) == ERROR_STEP_LIMIT_REACHED
    assert excinfo.value.status_code == 409
    assert task.status == TASK_BLOCKED
    assert len(await _steps_of(db_session, task)) == 1
    assert await read_events(db_session, event_type=EVENT_HANDOFF_CREATED) == []
