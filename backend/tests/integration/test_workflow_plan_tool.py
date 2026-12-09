"""Тулз планирования: сохранение версии плана, отказ невалидному плану и режимы тулза.

Проверяется тулз `workflow_plan` роли `team_lead`: он сохраняет версию плана и отдаёт
модели её номер, статус и ключ стартовой ноды; невалидный план не создаёт версию, а модель
получает ошибку `invalid_plan` со списком проблем. Отдельно проверяются режимы тулза:
у роли без `workflow_plan` вызов даёт `tool_not_found`, а отключённый политикой проекта
тулз — `tool_disabled` (D2, D7).
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from app.agent.models import (
    SESSION_ACTIVE,
    SESSION_KIND_ROLE,
    TURN_RUNNING,
    AgentSession,
    AgentTurn,
)
from app.office.contracts import TASK_IN_PROGRESS
from app.office.models import Task
from app.office.roles import ROLE_CEO, ROLE_TEAM_LEAD, get_role
from app.tools.contracts import (
    TOOL_MODE_DISABLED,
    ToolCallRequest,
    ToolRunContext,
    ToolServices,
    TurnToolScope,
)
from app.tools.executor import ERROR_TOOL_DISABLED, ERROR_TOOL_NOT_FOUND, TurnToolExecutor
from app.tools.models import ProjectToolPolicy
from app.tools.registry import build_registry
from app.tools.wiring import builtin_tools
from app.worker.models import Job
from app.workflow.contracts import RUN_RUNNING, VERSION_ACTIVE, VERSION_PENDING_APPROVAL
from app.workflow.models import ExecutionRun, WorkflowVersion
from app.workflow.tools.plan import WorkflowPlanTool
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import read_events

TOOL_NAME = "workflow_plan"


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


async def _task(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> Task:
    """Задача офиса: план сохраняется для неё."""

    task = Task(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Собрать план задачи",
        description="",
    )
    db_session.add(task)
    await db_session.flush()
    await db_session.commit()
    return task


async def _role_session(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    task_id: uuid.UUID,
    role_key: str,
) -> tuple[AgentSession, AgentTurn]:
    """Сессия роли с задачей и ходом: тулз исполняется в её шаге (D4)."""

    agent_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Шаг планирования",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_ROLE,
        role_key=role_key,
        task_id=task_id,
    )
    db_session.add(agent_session)
    await db_session.flush()
    turn = AgentTurn(session_id=agent_session.id, status=TURN_RUNNING)
    db_session.add(turn)
    await db_session.flush()
    await db_session.commit()
    return agent_session, turn


def _context(
    agent_session: AgentSession,
    turn: AgentTurn,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> ToolRunContext:
    """Контекст вызова тулза: сессия роли, ход и проект."""

    return ToolRunContext(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=agent_session.id,
        turn_id=turn.id,
        tool_call_id=uuid.uuid4(),
        services=ToolServices(),
    )


async def test_tool_saves_plan_and_returns_version(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Валидный план сохраняется: модель получает номер версии, статус и стартовую ноду."""

    task = await _task(db_session, workspace_id, project_id)
    agent_session, turn = await _role_session(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        task_id=task.id,
        role_key=ROLE_TEAM_LEAD,
    )

    result = await WorkflowPlanTool().execute(
        {"plan": _plan(), "summary": "Первый план задачи"},
        _context(
            agent_session,
            turn,
            workspace_id=workspace_id,
            project_id=project_id,
        ),
    )

    assert result.is_error is False, result.content
    payload = json.loads(result.content)
    assert payload["version"] == 1
    assert payload["status"] == VERSION_ACTIVE
    assert payload["start_node_key"] == "analyst"
    assert payload["approval_id"] is None

    db_session.expire_all()
    versions = list((await db_session.execute(select(WorkflowVersion))).scalars().all())
    assert len(versions) == 1
    assert versions[0].definition["start"] == "analyst"
    assert versions[0].status == VERSION_ACTIVE

    events = await read_events(db_session, event_type="workflow.version_created")
    assert len(events) == 1
    assert events[0].payload["version"] == 1
    # Содержимое плана и описание изменений в журнал не попадают (D14).
    assert "nodes" not in events[0].payload
    assert "Первый план задачи" not in str(events[0].payload)


async def test_invalid_plan_returns_problems_and_saves_nothing(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Невалидный план не создаёт версию: модель получает invalid_plan со списком проблем."""

    task = await _task(db_session, workspace_id, project_id)
    agent_session, turn = await _role_session(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        task_id=task.id,
        role_key=ROLE_TEAM_LEAD,
    )
    plan = _plan()
    plan["nodes"][0]["role"] = "designer"

    result = await WorkflowPlanTool().execute(
        {"plan": plan},
        _context(
            agent_session,
            turn,
            workspace_id=workspace_id,
            project_id=project_id,
        ),
    )

    assert result.is_error is True
    assert result.error_code == "invalid_plan"
    payload = json.loads(result.content)
    assert [problem["code"] for problem in payload["problems"]] == ["unknown_role"]

    db_session.expire_all()
    versions = list((await db_session.execute(select(WorkflowVersion))).scalars().all())
    assert versions == []
    assert await read_events(db_session, event_type="workflow.version_created") == []


async def test_tool_is_unknown_for_role_without_planning_right(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Роль без workflow_plan не получает тулз: вызов даёт tool_not_found (D2)."""

    task = await _task(db_session, workspace_id, project_id)
    agent_session, turn = await _role_session(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        task_id=task.id,
        role_key=ROLE_CEO,
    )
    role = get_role(ROLE_CEO)
    assert role is not None

    registry = await build_registry(
        db_session,
        project_id=project_id,
        builtins=builtin_tools(),
        role=role.to_context(),
    )
    assert registry.get(TOOL_NAME) is None

    executor = TurnToolExecutor(
        scope=TurnToolScope(
            workspace_id=workspace_id,
            project_id=project_id,
            session_id=agent_session.id,
            turn_id=turn.id,
            registry=registry,
        )
    )
    outcome = await executor.execute(
        ToolCallRequest(
            name=TOOL_NAME,
            arguments={"plan": _plan()},
            iteration=1,
            position=1,
            call_id="call_1",
        )
    )
    await executor.aclose()

    assert outcome.error_code == ERROR_TOOL_NOT_FOUND
    db_session.expire_all()
    assert list((await db_session.execute(select(WorkflowVersion))).scalars().all()) == []


async def test_disabled_tool_returns_tool_disabled(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отключённый политикой проекта тулз известен реестру, но его вызов даёт tool_disabled."""

    task = await _task(db_session, workspace_id, project_id)
    agent_session, turn = await _role_session(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        task_id=task.id,
        role_key=ROLE_TEAM_LEAD,
    )
    db_session.add(
        ProjectToolPolicy(
            project_id=project_id,
            tool_name=TOOL_NAME,
            mode=TOOL_MODE_DISABLED,
        )
    )
    await db_session.commit()
    role = get_role(ROLE_TEAM_LEAD)
    assert role is not None

    registry = await build_registry(
        db_session,
        project_id=project_id,
        builtins=builtin_tools(),
        role=role.to_context(),
    )
    assert registry.get(TOOL_NAME) is not None
    assert registry.mode(TOOL_NAME) == TOOL_MODE_DISABLED

    executor = TurnToolExecutor(
        scope=TurnToolScope(
            workspace_id=workspace_id,
            project_id=project_id,
            session_id=agent_session.id,
            turn_id=turn.id,
            registry=registry,
        )
    )
    outcome = await executor.execute(
        ToolCallRequest(
            name=TOOL_NAME,
            arguments={"plan": _plan()},
            iteration=1,
            position=1,
            call_id="call_1",
        )
    )
    await executor.aclose()

    assert outcome.error_code == ERROR_TOOL_DISABLED
    db_session.expire_all()
    assert list((await db_session.execute(select(WorkflowVersion))).scalars().all()) == []


async def test_first_version_starts_run(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Первая версия плана запускает прогон: событие, статус задачи и задача продвижения."""

    task = await _task(db_session, workspace_id, project_id)
    task_id = task.id
    agent_session, turn = await _role_session(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        task_id=task_id,
        role_key=ROLE_TEAM_LEAD,
    )

    result = await WorkflowPlanTool().execute(
        {"plan": _plan()},
        _context(
            agent_session,
            turn,
            workspace_id=workspace_id,
            project_id=project_id,
        ),
    )

    assert result.is_error is False, result.content
    payload = json.loads(result.content)
    assert payload["run_id"] is not None

    db_session.expire_all()
    stored = list((await db_session.execute(select(ExecutionRun))).scalars().all())
    assert len(stored) == 1
    run = stored[0]
    assert run.status == RUN_RUNNING
    assert run.task_id == task_id
    assert str(run.version_id) == payload["version_id"]
    assert run.current_node_key == "analyst"

    task_row = await db_session.get(Task, task_id)
    assert task_row is not None
    assert task_row.status == TASK_IN_PROGRESS

    events = await read_events(db_session, event_type="workflow.run_started")
    assert len(events) == 1
    assert events[0].payload["run_id"] == str(run.id)
    # Содержимое плана в событие прогона не попадает (D14).
    assert "nodes" not in events[0].payload

    jobs = list(
        (await db_session.execute(select(Job).where(Job.type == "execution.tick"))).scalars()
    )
    assert len(jobs) == 1
    assert jobs[0].payload["run_id"] == str(run.id)


async def test_second_version_during_run_does_not_start_second_run(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Версия во время прогона ждёт подтверждения и второй прогон не создаёт (D7)."""

    task = await _task(db_session, workspace_id, project_id)
    agent_session, turn = await _role_session(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        task_id=task.id,
        role_key=ROLE_TEAM_LEAD,
    )
    context = _context(
        agent_session,
        turn,
        workspace_id=workspace_id,
        project_id=project_id,
    )

    first = await WorkflowPlanTool().execute({"plan": _plan()}, context)
    assert first.is_error is False, first.content
    second = await WorkflowPlanTool().execute(
        {"plan": _plan(), "summary": "Добавлена нода проверки"},
        context,
    )

    assert second.is_error is False, second.content
    payload = json.loads(second.content)
    assert payload["version"] == 2
    assert payload["status"] == VERSION_PENDING_APPROVAL
    assert payload["approval_id"] is not None
    assert payload["run_id"] is None

    db_session.expire_all()
    assert len(list((await db_session.execute(select(ExecutionRun))).scalars().all())) == 1
