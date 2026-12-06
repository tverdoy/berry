"""Тулз `open_surface`: событие потока с deep-link поверхности и ошибки (D14).

Проверяется, что тулз публикует событие потока `surface_open` с адресом поверхности
текущего проекта, а неизвестная поверхность и задача чужого проекта дают
`invalid_surface` без события потока.
"""

from __future__ import annotations

import json
import uuid

from app.agent.models import STREAM_SURFACE_OPEN, AgentStreamEvent
from app.identity.models import Project
from app.office.contracts import ERROR_INVALID_SURFACE
from app.office.models import Task
from app.office.tasks import create_task
from app.office.tools.open_surface import OpenSurfaceTool
from app.tools.contracts import ToolResult, ToolRunContext
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.agent_helpers import ModelSpec, TurnSetup, prepare_turn

BASE_URL = "https://models.example.com/v1"
TITLE = "Задача офиса"


async def _turn(
    db_session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> TurnSetup:
    """Сессия и ход проекта: тулз пишет событие потока в свою транзакцию."""

    return await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=BASE_URL)],
        content="Открой поверхность",
    )


def _ctx(
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    setup: TurnSetup,
) -> ToolRunContext:
    """Контекст вызова тулза: проект, сессия и ход."""

    return ToolRunContext(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=setup.session_id,
        turn_id=setup.turn_id,
        tool_call_id=uuid.uuid4(),
    )


async def _surface_events(
    db_session: AsyncSession, *, session_id: uuid.UUID
) -> list[AgentStreamEvent]:
    """События потока `surface_open` сессии по порядку."""

    db_session.expire_all()
    result = await db_session.execute(
        select(AgentStreamEvent)
        .where(
            AgentStreamEvent.session_id == session_id,
            AgentStreamEvent.type == STREAM_SURFACE_OPEN,
        )
        .order_by(AgentStreamEvent.seq)
    )
    return list(result.scalars().all())


async def _call(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    setup: TurnSetup,
    arguments: dict[str, object],
) -> ToolResult:
    """Вызов тулза: у тулза своя транзакция, поэтому состояние уже зафиксировано."""

    return await OpenSurfaceTool().execute(
        arguments,
        _ctx(workspace_id=workspace_id, project_id=project_id, setup=setup),
    )


async def test_open_surface_board_publishes_stream_event(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Доска: событие потока несёт поверхность и deep-link проекта (D14)."""

    setup = await _turn(db_session, workspace_id=workspace_id, project_id=project_id)

    result = await _call(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        setup=setup,
        arguments={"surface": "board"},
    )

    assert result.is_error is False
    assert json.loads(result.content) == {
        "surface": "board",
        "path": f"/workspaces/{workspace_id}/projects/{project_id}/board",
    }
    events = await _surface_events(db_session, session_id=setup.session_id)
    assert len(events) == 1
    assert events[0].data == {
        "surface": "board",
        "path": f"/workspaces/{workspace_id}/projects/{project_id}/board",
    }


async def test_open_surface_task_uses_task_of_project(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Задача: deep-link ведёт на задачу проекта, параметр события — её идентификатор."""

    setup = await _turn(db_session, workspace_id=workspace_id, project_id=project_id)
    task = await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title=TITLE
    )
    # Идентификатор берётся до фиксации: дальше сессия теста сбрасывает кэш объектов.
    task_id = str(task.id)
    await db_session.commit()

    result = await _call(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        setup=setup,
        arguments={"surface": "task", "params": {"task_id": task_id}},
    )

    assert result.is_error is False
    path = f"/workspaces/{workspace_id}/projects/{project_id}/tasks/{task_id}"
    assert json.loads(result.content) == {"surface": "task", "path": path}
    events = await _surface_events(db_session, session_id=setup.session_id)
    assert len(events) == 1
    assert events[0].data == {"surface": "task", "path": path, "params": {"task_id": task_id}}


async def test_open_surface_tools_surface(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Настройки тулзов: третья поверхность проекта открывается без параметров."""

    setup = await _turn(db_session, workspace_id=workspace_id, project_id=project_id)

    result = await _call(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        setup=setup,
        arguments={"surface": "tools"},
    )

    assert result.is_error is False
    assert json.loads(result.content)["path"].endswith("/tools")
    assert len(await _surface_events(db_session, session_id=setup.session_id)) == 1


async def test_unknown_surface_is_rejected_without_event(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Неизвестная поверхность: `invalid_surface`, события потока нет (D14)."""

    setup = await _turn(db_session, workspace_id=workspace_id, project_id=project_id)

    result = await _call(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        setup=setup,
        arguments={"surface": "unknown"},
    )

    assert result.is_error is True
    assert result.error_code == ERROR_INVALID_SURFACE
    assert await _surface_events(db_session, session_id=setup.session_id) == []


async def test_task_of_other_project_is_rejected_without_event(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Задача чужого проекта: `invalid_surface`, события потока нет (D14)."""

    setup = await _turn(db_session, workspace_id=workspace_id, project_id=project_id)
    other = Project(workspace_id=workspace_id, name="Другой проект", visibility="workspace")
    db_session.add(other)
    await db_session.flush()
    foreign = Task(workspace_id=workspace_id, project_id=other.id, title=TITLE)
    db_session.add(foreign)
    await db_session.flush()
    foreign_id = str(foreign.id)
    await db_session.commit()

    result = await _call(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        setup=setup,
        arguments={"surface": "task", "params": {"task_id": foreign_id}},
    )

    assert result.is_error is True
    assert result.error_code == ERROR_INVALID_SURFACE
    assert await _surface_events(db_session, session_id=setup.session_id) == []


async def test_task_surface_without_task_id_is_rejected(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Поверхность задачи без идентификатора задачи: `invalid_surface`."""

    setup = await _turn(db_session, workspace_id=workspace_id, project_id=project_id)

    result = await _call(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        setup=setup,
        arguments={"surface": "task"},
    )

    assert result.is_error is True
    assert result.error_code == ERROR_INVALID_SURFACE
    assert await _surface_events(db_session, session_id=setup.session_id) == []
