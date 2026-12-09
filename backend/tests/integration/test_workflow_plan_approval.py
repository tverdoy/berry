"""Подтверждение версии плана: запрос в прогоне, решение человека и истечение срока.

Проверяется, что версия во время прогона получает статус `pending_approval`, подтверждение
вида `plan_change` со ссылками на задачу, прогон и версию, а участникам с правом решения
уходит уведомление (D7). Решение человека переводит версию в `active` (прежняя уходит в
`superseded`) или в `rejected`; истёкший срок отклоняет версию и даёт 409, а повторное
решение — 409 без изменения версии.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from app.office.contracts import (
    APPROVAL_APPROVED,
    APPROVAL_DENIED,
    APPROVAL_EXPIRED,
    APPROVAL_KIND_PLAN_CHANGE,
    APPROVAL_PENDING,
    NOTIFICATION_ACCEPTANCE_REQUESTED,
)
from app.office.models import Approval, Notification, Task
from app.office.roles import ROLES
from app.workflow import plans
from app.workflow.contracts import (
    RUN_RUNNING,
    VERSION_ACTIVE,
    VERSION_EXPIRED,
    VERSION_PENDING_APPROVAL,
    VERSION_REJECTED,
    VERSION_SUPERSEDED,
)
from app.workflow.models import ExecutionRun, WorkflowVersion
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory, Team, create_team, csrf_headers, read_events

KNOWN_ROLES = frozenset(ROLES)


def _plan() -> dict[str, Any]:
    """Валидный план задачи: аналитик -> разработчик -> приёмка."""

    return {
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


async def _create_project(team: Team, *, name: str = "Product") -> uuid.UUID:
    """Проект workspace команды: подтверждения создаются по проекту."""

    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": name, "visibility": "workspace"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return uuid.UUID(str(response.json()["id"]))


async def _task(db_session: AsyncSession, *, team: Team, project_id: uuid.UUID) -> Task:
    """Задача офиса: её план версионируется."""

    task = Task(
        workspace_id=team.workspace_id,
        project_id=project_id,
        title="Задача с планом",
        description="",
    )
    db_session.add(task)
    await db_session.flush()
    await db_session.commit()
    return task


async def _version_with_run(
    db_session: AsyncSession,
    *,
    team: Team,
    project_id: uuid.UUID,
    task: Task,
    summary: str = "Добавлена нода проверки",
) -> tuple[WorkflowVersion, WorkflowVersion, ExecutionRun]:
    """Первая версия плана, активный прогон и новая версия, ждущая подтверждения."""

    first = await plans.save_version(
        db_session,
        workspace_id=team.workspace_id,
        task_id=task.id,
        definition=_plan(),
        known_roles=KNOWN_ROLES,
    )
    run = ExecutionRun(
        workspace_id=team.workspace_id,
        project_id=project_id,
        task_id=task.id,
        plan_id=first.plan_id,
        version_id=first.id,
        status=RUN_RUNNING,
        limits={},
    )
    db_session.add(run)
    await db_session.flush()
    second = await plans.save_version(
        db_session,
        workspace_id=team.workspace_id,
        task_id=task.id,
        definition=_plan(),
        known_roles=KNOWN_ROLES,
        summary=summary,
    )
    await db_session.commit()
    return first, second, run


async def test_version_during_run_creates_approval_and_notification(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Версия во время прогона ждёт подтверждения, а участники с правом решения получают
    уведомление (D7)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task = await _task(db_session, team=team, project_id=project_id)
    first, second, run = await _version_with_run(
        db_session, team=team, project_id=project_id, task=task
    )

    assert second.status == VERSION_PENDING_APPROVAL
    assert second.approval_id is not None

    approval = await db_session.get(Approval, second.approval_id)
    assert approval is not None
    assert approval.kind == APPROVAL_KIND_PLAN_CHANGE
    assert approval.status == APPROVAL_PENDING
    assert approval.task_id == task.id
    assert (approval.execution_run_id or approval.run_id) == run.id
    assert approval.plan_version_id == second.id
    assert approval.session_id is None
    assert approval.turn_id is None
    assert approval.summary == "Добавлена нода проверки"

    # Прежняя версия остаётся активной: прогон продолжает исполнять её (D7).
    await db_session.refresh(first)
    assert first.status == VERSION_ACTIVE

    notifications = list(
        (
            await db_session.execute(
                select(Notification).where(Notification.approval_id == approval.id)
            )
        )
        .scalars()
        .all()
    )
    assert [notification.user_id for notification in notifications] == [team.owner.user_id]
    assert notifications[0].kind == NOTIFICATION_ACCEPTANCE_REQUESTED

    # Описание изменений в журнал событий не попадает (D14).
    events = await read_events(db_session, event_type="approval.requested")
    assert len(events) == 1
    assert events[0].payload["kind"] == APPROVAL_KIND_PLAN_CHANGE
    assert "Добавлена нода проверки" not in str(events[0].payload)


async def test_queue_shows_plan_change_approval(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Подтверждение версии плана видно в очереди: у него нет сессии и хода (D7)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task = await _task(db_session, team=team, project_id=project_id)
    _first, second, run = await _version_with_run(
        db_session, team=team, project_id=project_id, task=task
    )

    response = await team.owner.client.get("/api/approvals")

    assert response.status_code == 200, response.text
    items = response.json()["approvals"]
    assert len(items) == 1
    item = items[0]
    assert item["id"] == str(second.approval_id)
    assert item["kind"] == APPROVAL_KIND_PLAN_CHANGE
    assert item["status"] == APPROVAL_PENDING
    assert item["session_id"] is None
    assert item["turn_id"] is None
    assert item["task_id"] == str(task.id)
    assert item["run_id"] == str(run.id)
    assert item["plan_version_id"] == str(second.id)
    assert item["project_id"] == str(project_id)


async def test_approval_activates_version_and_supersedes_previous(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Подтверждение версии: новая версия активна, прежняя ушла в историю (D7)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task = await _task(db_session, team=team, project_id=project_id)
    first, second, _run = await _version_with_run(
        db_session, team=team, project_id=project_id, task=task
    )

    response = await team.owner.client.post(
        f"/api/approvals/{second.approval_id}/decide",
        json={"decision": "approve", "comment": "план подходит"},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == APPROVAL_APPROVED

    db_session.expire_all()
    await db_session.refresh(second)
    await db_session.refresh(first)
    assert second.status == VERSION_ACTIVE
    assert second.decided_by == team.owner.user_id
    assert second.decided_at is not None
    assert first.status == VERSION_SUPERSEDED

    events = await read_events(db_session, event_type="workflow.version_approved")
    assert len(events) == 1
    assert events[0].payload["version"] == second.version
    assert events[0].payload["status"] == VERSION_ACTIVE
    assert events[0].payload["previous_version_id"] == str(first.id)
    assert events[0].payload["approval_id"] == str(second.approval_id)


async def test_denial_rejects_version(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Отклонение подтверждения: версия отклонена, прогон исполняет прежнюю версию (D7)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task = await _task(db_session, team=team, project_id=project_id)
    first, second, _run = await _version_with_run(
        db_session, team=team, project_id=project_id, task=task
    )

    response = await team.owner.client.post(
        f"/api/approvals/{second.approval_id}/decide",
        json={"decision": "deny", "comment": "нужен другой маршрут"},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == APPROVAL_DENIED

    db_session.expire_all()
    await db_session.refresh(second)
    await db_session.refresh(first)
    assert second.status == VERSION_REJECTED
    assert first.status == VERSION_ACTIVE

    events = await read_events(db_session, event_type="workflow.version_rejected")
    assert len(events) == 1
    assert events[0].payload["version"] == second.version
    assert events[0].payload["status"] == VERSION_REJECTED


async def test_expired_approval_rejects_version_and_conflicts(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Истёкший срок подтверждения: версия отклонена, решение не принимается (D7)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task = await _task(db_session, team=team, project_id=project_id)
    _first, second, _run = await _version_with_run(
        db_session, team=team, project_id=project_id, task=task
    )
    approval = await db_session.get(Approval, second.approval_id)
    assert approval is not None
    approval.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    await db_session.commit()

    response = await team.owner.client.post(
        f"/api/approvals/{second.approval_id}/decide",
        json={"decision": "approve"},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 409, response.text
    db_session.expire_all()
    await db_session.refresh(second)
    await db_session.refresh(approval)
    assert second.status == VERSION_EXPIRED
    assert approval.status == APPROVAL_EXPIRED

    events = await read_events(db_session, event_type="workflow.version_expired")
    assert len(events) == 1


async def test_second_decision_conflicts_and_keeps_version(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Повторное решение: 409, версия не меняется (D7)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task = await _task(db_session, team=team, project_id=project_id)
    _first, second, _run = await _version_with_run(
        db_session, team=team, project_id=project_id, task=task
    )

    first_decision = await team.owner.client.post(
        f"/api/approvals/{second.approval_id}/decide",
        json={"decision": "approve"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert first_decision.status_code == 200, first_decision.text

    second_decision = await team.owner.client.post(
        f"/api/approvals/{second.approval_id}/decide",
        json={"decision": "deny"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert second_decision.status_code == 409, second_decision.text

    db_session.expire_all()
    await db_session.refresh(second)
    assert second.status == VERSION_ACTIVE
    assert len(await read_events(db_session, event_type="workflow.version_approved")) == 1
    assert await read_events(db_session, event_type="workflow.version_rejected") == []
