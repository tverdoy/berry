"""Планы и версии: первая версия, отказ невалидному плану, неизменяемость и границы workspace."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from app.core.errors import NotFoundError
from app.events.models import Event
from app.office.models import Task
from app.workflow import plans
from app.workflow.contracts import (
    RUN_RUNNING,
    VERSION_ACTIVE,
    VERSION_PENDING_APPROVAL,
    VERSION_SUPERSEDED,
)
from app.workflow.models import ExecutionRun, WorkflowVersion
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

KNOWN_ROLES = frozenset({"team_lead", "analyst", "developer", "tester"})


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
        ],
        "limits": {},
    }
    plan.update(overrides)
    return plan


async def _task(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> Task:
    task = Task(workspace_id=workspace_id, project_id=project_id, title="Собрать план")
    db_session.add(task)
    await db_session.flush()
    return task


async def _events(db_session: AsyncSession, event_type: str) -> list[Event]:
    result = await db_session.execute(
        select(Event).where(Event.type == event_type).order_by(Event.seq)
    )
    return list(result.scalars().all())


async def _version_count(db_session: AsyncSession) -> int:
    return int(
        (await db_session.execute(select(func.count()).select_from(WorkflowVersion))).scalar_one()
    )


async def test_first_version_is_active_and_publishes_events(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Первая версия валидного плана становится активной и публикует события плана и версии."""

    task = await _task(db_session, workspace_id, project_id)

    version = await plans.save_version(
        db_session,
        workspace_id=workspace_id,
        task_id=task.id,
        definition=_plan(),
        known_roles=KNOWN_ROLES,
    )

    assert version.version == 1
    assert version.status == VERSION_ACTIVE
    assert version.definition["start"] == "analyst"

    plan_events = await _events(db_session, "workflow.plan_created")
    version_events = await _events(db_session, "workflow.version_created")
    assert len(plan_events) == 1
    assert len(version_events) == 1

    payload = version_events[0].payload
    assert payload["task_id"] == str(task.id)
    assert payload["plan_id"] == str(version.plan_id)
    assert payload["version"] == 1
    assert payload["status"] == VERSION_ACTIVE
    assert payload["node_count"] == 3
    assert payload["edge_count"] == 2
    # Содержимое плана в журнал не попадает (D14).
    assert "nodes" not in payload
    assert "edges" not in payload
    assert "Аналитик" not in str(payload)


async def test_invalid_plan_creates_no_version(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Невалидный план не сохраняется: вызывающий получает invalid_plan со списком проблем."""

    task = await _task(db_session, workspace_id, project_id)
    plan = _plan()
    plan["nodes"][0]["role"] = "designer"

    with pytest.raises(plans.InvalidPlanError) as error:
        await plans.save_version(
            db_session,
            workspace_id=workspace_id,
            task_id=task.id,
            definition=plan,
            known_roles=KNOWN_ROLES,
        )

    assert error.value.code == "invalid_plan"
    assert [problem.code for problem in error.value.problems] == ["unknown_role"]
    assert error.value.details["problems"][0]["node_key"] == "analyst"
    assert await _version_count(db_session) == 0
    assert await _events(db_session, "workflow.version_created") == []


async def test_new_version_supersedes_previous_and_keeps_it_immutable(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Изменение плана создаёт новую версию: прежняя уходит в историю и не меняется (D7)."""

    task = await _task(db_session, workspace_id, project_id)
    first = await plans.save_version(
        db_session,
        workspace_id=workspace_id,
        task_id=task.id,
        definition=_plan(),
        known_roles=KNOWN_ROLES,
    )
    first_definition = dict(first.definition)

    changed = _plan()
    changed["nodes"].append(
        {"key": "tester", "type": "agent", "title": "Тестировщик", "role": "tester"}
    )
    changed["edges"] = [
        {"from_key": "analyst", "to_key": "developer", "condition": "success"},
        {"from_key": "developer", "to_key": "tester", "condition": "success"},
        {"from_key": "tester", "to_key": "approve", "condition": "success"},
    ]

    second = await plans.save_version(
        db_session,
        workspace_id=workspace_id,
        task_id=task.id,
        definition=changed,
        known_roles=KNOWN_ROLES,
    )

    assert second.version == 2
    assert second.status == VERSION_ACTIVE
    assert second.plan_id == first.plan_id

    await db_session.refresh(first)
    assert first.status == VERSION_SUPERSEDED
    assert first.definition == first_definition

    task_plan = await plans.get_plan(db_session, workspace_id=workspace_id, task_id=task.id)
    assert task_plan.active_version is not None
    assert task_plan.active_version.id == second.id
    assert [version.version for version in task_plan.versions] == [1, 2]
    assert [version.status for version in task_plan.versions] == [
        VERSION_SUPERSEDED,
        VERSION_ACTIVE,
    ]


async def test_version_during_active_run_waits_for_approval(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Во время прогона новая версия не становится активной: прогон продолжает прежнюю (D7)."""

    task = await _task(db_session, workspace_id, project_id)
    first = await plans.save_version(
        db_session,
        workspace_id=workspace_id,
        task_id=task.id,
        definition=_plan(),
        known_roles=KNOWN_ROLES,
    )
    db_session.add(
        ExecutionRun(
            workspace_id=workspace_id,
            project_id=project_id,
            task_id=task.id,
            plan_id=first.plan_id,
            version_id=first.id,
            status=RUN_RUNNING,
            limits={},
        )
    )
    await db_session.flush()

    second = await plans.save_version(
        db_session,
        workspace_id=workspace_id,
        task_id=task.id,
        definition=_plan(),
        known_roles=KNOWN_ROLES,
    )

    assert second.version == 2
    assert second.status == VERSION_PENDING_APPROVAL

    await db_session.refresh(first)
    assert first.status == VERSION_ACTIVE


async def test_missing_plan_is_not_found(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """У задачи без плана чтение плана отвечает 404."""

    task = await _task(db_session, workspace_id, project_id)

    with pytest.raises(NotFoundError):
        await plans.get_plan(db_session, workspace_id=workspace_id, task_id=task.id)


async def test_task_of_another_workspace_is_not_found(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Задача чужого workspace не раскрывается ни при чтении, ни при сохранении версии."""

    task = await _task(db_session, workspace_id, project_id)
    await plans.save_version(
        db_session,
        workspace_id=workspace_id,
        task_id=task.id,
        definition=_plan(),
        known_roles=KNOWN_ROLES,
    )
    other_workspace = uuid.uuid4()

    with pytest.raises(NotFoundError):
        await plans.get_plan(db_session, workspace_id=other_workspace, task_id=task.id)

    with pytest.raises(NotFoundError):
        await plans.save_version(
            db_session,
            workspace_id=other_workspace,
            task_id=task.id,
            definition=_plan(),
            known_roles=KNOWN_ROLES,
        )

    assert await _version_count(db_session) == 1
