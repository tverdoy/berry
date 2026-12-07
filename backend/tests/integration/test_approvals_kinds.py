"""Виды подтверждений: смена версии плана без сессии и хода, ссылки на прогон и версию (D7)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from app.core.errors import ValidationError
from app.identity.models import Workspace
from app.office.approvals import DECISION_APPROVE, create_approval, decide_approval
from app.office.contracts import (
    APPROVAL_APPROVED,
    APPROVAL_KIND_PLAN_CHANGE,
    APPROVAL_KIND_TOOL_CALL,
)
from app.office.events import (
    APPROVAL_APPROVED as EVENT_APPROVAL_APPROVED,
)
from app.office.events import (
    APPROVAL_REQUESTED as EVENT_APPROVAL_REQUESTED,
)
from app.office.models import Task
from app.workflow.contracts import RUN_RUNNING, VERSION_ACTIVE, VERSION_PENDING_APPROVAL
from app.workflow.models import WorkflowPlan, WorkflowRun, WorkflowVersion
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import read_events


async def _plan_run(
    db_session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> tuple[Task, WorkflowVersion, WorkflowRun]:
    """Задача с планом, активной и ожидающей версиями и прогоном (D7)."""

    task = Task(workspace_id=workspace_id, project_id=project_id, title="Собрать план")
    db_session.add(task)
    await db_session.flush()
    plan = WorkflowPlan(workspace_id=workspace_id, project_id=project_id, task_id=task.id)
    db_session.add(plan)
    await db_session.flush()
    active = WorkflowVersion(
        plan_id=plan.id,
        version=1,
        status=VERSION_ACTIVE,
        definition={"nodes": [], "edges": [], "limits": {}},
    )
    pending = WorkflowVersion(
        plan_id=plan.id,
        version=2,
        status=VERSION_PENDING_APPROVAL,
        definition={"nodes": [], "edges": [], "limits": {}},
    )
    db_session.add_all([active, pending])
    await db_session.flush()
    run = WorkflowRun(
        workspace_id=workspace_id,
        project_id=project_id,
        task_id=task.id,
        plan_id=plan.id,
        version_id=active.id,
        status=RUN_RUNNING,
        limits={"cost_usd": 5.0},
    )
    db_session.add(run)
    await db_session.flush()
    return task, pending, run


async def test_plan_change_approval_without_session_links_run_and_version(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Подтверждение версии плана создаётся без сессии и хода и ссылается на прогон (D7)."""

    task, version, run = await _plan_run(
        db_session, workspace_id=workspace_id, project_id=project_id
    )

    approval = await create_approval(
        db_session,
        workspace_id=workspace_id,
        kind=APPROVAL_KIND_PLAN_CHANGE,
        task_id=task.id,
        run_id=run.id,
        plan_version_id=version.id,
        summary="Добавить ноду тестировщика",
        now=datetime.now(UTC),
    )

    assert approval.session_id is None
    assert approval.turn_id is None
    assert approval.run_id == run.id
    assert approval.plan_version_id == version.id

    requested = await read_events(db_session, event_type=EVENT_APPROVAL_REQUESTED)
    assert len(requested) == 1
    payload = requested[0].payload
    assert payload["kind"] == APPROVAL_KIND_PLAN_CHANGE
    assert payload["project_id"] == str(project_id)
    assert payload["run_id"] == str(run.id)
    assert payload["plan_version_id"] == str(version.id)
    assert payload["session_id"] is None
    assert payload["turn_id"] is None
    assert "summary" not in payload


async def test_plan_change_decision_publishes_ids(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Решение по подтверждению версии публикует прогон, версию и проект (D7)."""

    task, version, run = await _plan_run(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    approval = await create_approval(
        db_session,
        workspace_id=workspace_id,
        kind=APPROVAL_KIND_PLAN_CHANGE,
        task_id=task.id,
        run_id=run.id,
        plan_version_id=version.id,
    )
    workspace = await db_session.get(Workspace, workspace_id)
    assert workspace is not None
    assert workspace.created_by is not None

    decided = await decide_approval(
        db_session,
        workspace_id=workspace_id,
        approval=approval,
        decision=DECISION_APPROVE,
        decided_by=workspace.created_by,
    )

    assert decided.status == APPROVAL_APPROVED
    resolved = await read_events(db_session, event_type=EVENT_APPROVAL_APPROVED)
    assert len(resolved) == 1
    payload = resolved[0].payload
    assert payload["project_id"] == str(project_id)
    assert payload["run_id"] == str(run.id)
    assert payload["plan_version_id"] == str(version.id)
    assert payload["decided_by"] == str(workspace.created_by)


async def test_plan_change_approval_requires_run_and_version(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Без прогона и версии подтверждение версии плана не создаётся."""

    task, version, _ = await _plan_run(db_session, workspace_id=workspace_id, project_id=project_id)

    with pytest.raises(ValidationError):
        await create_approval(
            db_session,
            workspace_id=workspace_id,
            kind=APPROVAL_KIND_PLAN_CHANGE,
            task_id=task.id,
            plan_version_id=version.id,
        )


async def test_tool_call_approval_requires_session_and_turn(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
) -> None:
    """Подтверждение вызова тулза без сессии и хода не создаётся."""

    with pytest.raises(ValidationError):
        await create_approval(
            db_session,
            workspace_id=workspace_id,
            kind=APPROVAL_KIND_TOOL_CALL,
            tool_call_id=uuid.uuid4(),
        )
