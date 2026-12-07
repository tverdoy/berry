"""Тулз `open_surface`: событие потока с deep-link поверхности и ошибки (D11, D14).

Проверяется, что тулз проверяет вид и параметры поверхности по реестру поверхностей,
публикует событие потока `surface_open` с адресом поверхности текущего проекта, а
неизвестная поверхность, чужой проект и недостаток права дают `invalid_surface` без
события потока.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator

import pytest
from app.agent.models import STREAM_SURFACE_OPEN, AgentSession, AgentStreamEvent
from app.coo.contracts import SEVERITY_INFO
from app.coo.models import Improvement
from app.identity.models import Membership, Project, User
from app.identity.recipients import ProjectRecipientResolver
from app.identity.roles import Role
from app.office.artifacts import create_artifact
from app.office.contracts import ERROR_INVALID_SURFACE
from app.office.models import Task
from app.office.notifications import get_recipient_resolver, set_recipient_resolver
from app.office.tasks import create_task
from app.office.tools.open_surface import OpenSurfaceTool
from app.tools.contracts import ToolResult, ToolRunContext
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from tests.agent_helpers import ModelSpec, TurnSetup, prepare_turn

BASE_URL = "https://models.example.com/v1"
TITLE = "Задача офиса"


@pytest.fixture(autouse=True)
def recipient_resolver() -> Iterator[None]:
    """Резолвер получателей: право на поверхность проверяет он (D1)."""

    previous = get_recipient_resolver()
    set_recipient_resolver(ProjectRecipientResolver())
    yield
    set_recipient_resolver(previous)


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


async def _turn_with_actor(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    created_by: uuid.UUID,
) -> TurnSetup:
    """Ход с субъектом: автор сессии определяет, чьим правом открывается поверхность."""

    setup = await _turn(db_session, workspace_id=workspace_id, project_id=project_id)
    await db_session.execute(
        update(AgentSession)
        .where(AgentSession.id == setup.session_id)
        .values(created_by=created_by)
    )
    await db_session.commit()
    return setup


async def _member(
    db_session: AsyncSession, *, workspace_id: uuid.UUID, username: str = "participant"
) -> uuid.UUID:
    """Участник workspace: у него есть право читать поверхности проекта."""

    user = User(username=username, password_hash="hash")
    db_session.add(user)
    await db_session.flush()
    db_session.add(Membership(workspace_id=workspace_id, user_id=user.id, role=Role.MEMBER.value))
    await db_session.commit()
    return user.id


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


async def test_open_surface_workflow_uses_task_of_project(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Граф воркфлоу: deep-link ведёт на граф задачи проекта."""

    setup = await _turn(db_session, workspace_id=workspace_id, project_id=project_id)
    task = await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title=TITLE
    )
    task_id = str(task.id)
    await db_session.commit()

    result = await _call(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        setup=setup,
        arguments={"surface": "workflow", "params": {"task_id": task_id}},
    )

    assert result.is_error is False
    path = f"/workspaces/{workspace_id}/projects/{project_id}/tasks/{task_id}/workflow"
    assert json.loads(result.content) == {"surface": "workflow", "path": path}
    assert len(await _surface_events(db_session, session_id=setup.session_id)) == 1


async def test_open_surface_artifact_uses_task_and_artifact(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Артефакт: deep-link ведёт на артефакт задачи, параметры — задача и артефакт."""

    setup = await _turn(db_session, workspace_id=workspace_id, project_id=project_id)
    task = await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title=TITLE
    )
    artifact = await create_artifact(
        db_session,
        workspace_id=workspace_id,
        task=task,
        kind="report",
        title="Отчёт",
        content="Содержимое отчёта",
    )
    task_id = str(task.id)
    artifact_id = str(artifact.id)
    await db_session.commit()

    result = await _call(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        setup=setup,
        arguments={
            "surface": "artifact",
            "params": {"task_id": task_id, "artifact_id": artifact_id},
        },
    )

    assert result.is_error is False
    path = (
        f"/workspaces/{workspace_id}/projects/{project_id}/tasks/{task_id}/artifacts/{artifact_id}"
    )
    assert json.loads(result.content) == {"surface": "artifact", "path": path}
    events = await _surface_events(db_session, session_id=setup.session_id)
    assert events[0].data == {
        "surface": "artifact",
        "path": path,
        "params": {"task_id": task_id, "artifact_id": artifact_id},
    }


async def test_open_surface_queue_surfaces(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Очереди человека: поверхности уровня workspace открываются без параметров."""

    setup = await _turn(db_session, workspace_id=workspace_id, project_id=project_id)

    questions = await _call(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        setup=setup,
        arguments={"surface": "questions"},
    )
    approvals = await _call(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        setup=setup,
        arguments={"surface": "approvals"},
    )

    base = f"/workspaces/{workspace_id}/projects/{project_id}"
    assert json.loads(questions.content)["path"] == f"{base}/queues/questions"
    assert json.loads(approvals.content)["path"] == f"{base}/queues/approvals"
    assert len(await _surface_events(db_session, session_id=setup.session_id)) == 2


async def test_open_surface_settings_surface(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Настройки проекта: третья поверхность проекта открывается без параметров."""

    setup = await _turn(db_session, workspace_id=workspace_id, project_id=project_id)

    result = await _call(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        setup=setup,
        arguments={"surface": "settings"},
    )

    assert result.is_error is False
    assert json.loads(result.content)["path"].endswith("/settings")
    assert len(await _surface_events(db_session, session_id=setup.session_id)) == 1


async def test_open_surface_coo_and_improvements_surfaces(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Поверхности COO и списка предложений открываются без параметров (Phase 7)."""

    setup = await _turn(db_session, workspace_id=workspace_id, project_id=project_id)

    coo = await _call(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        setup=setup,
        arguments={"surface": "coo"},
    )
    improvements = await _call(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        setup=setup,
        arguments={"surface": "improvements"},
    )

    base = f"/workspaces/{workspace_id}/projects/{project_id}"
    assert json.loads(coo.content)["path"] == f"{base}/coo"
    assert json.loads(improvements.content)["path"] == f"{base}/improvements"
    assert len(await _surface_events(db_session, session_id=setup.session_id)) == 2


async def test_open_surface_improvement_uses_imp_of_project(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Карточка IMP: deep-link ведёт на предложение проекта, параметр — его идентификатор."""

    setup = await _turn(db_session, workspace_id=workspace_id, project_id=project_id)
    improvement = Improvement(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Сократить ожидание человека",
        summary="Отвечать на вопросы быстрее",
        problem="Вопросы ждут ответа дольше суток",
        severity=SEVERITY_INFO,
    )
    db_session.add(improvement)
    await db_session.flush()
    imp_id = str(improvement.id)
    await db_session.commit()

    result = await _call(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        setup=setup,
        arguments={"surface": "improvement", "params": {"imp_id": imp_id}},
    )

    assert result.is_error is False
    path = f"/workspaces/{workspace_id}/projects/{project_id}/improvements/{imp_id}"
    assert json.loads(result.content) == {"surface": "improvement", "path": path}
    events = await _surface_events(db_session, session_id=setup.session_id)
    assert events[0].data == {
        "surface": "improvement",
        "path": path,
        "params": {"imp_id": imp_id},
    }


async def test_improvement_of_other_project_is_rejected_without_event(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Предложение чужого проекта: `invalid_surface`, события потока нет (D14)."""

    setup = await _turn(db_session, workspace_id=workspace_id, project_id=project_id)
    other = Project(workspace_id=workspace_id, name="Другой проект", visibility="workspace")
    db_session.add(other)
    await db_session.flush()
    foreign = Improvement(
        workspace_id=workspace_id,
        project_id=other.id,
        title="Чужое предложение",
        summary="Сводка чужого предложения",
        problem="Проблема чужого проекта",
        severity=SEVERITY_INFO,
    )
    db_session.add(foreign)
    await db_session.flush()
    foreign_id = str(foreign.id)
    await db_session.commit()

    result = await _call(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        setup=setup,
        arguments={"surface": "improvement", "params": {"imp_id": foreign_id}},
    )

    assert result.is_error is True
    assert result.error_code == ERROR_INVALID_SURFACE
    assert await _surface_events(db_session, session_id=setup.session_id) == []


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


async def test_legacy_tools_surface_is_rejected(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Поверхности вне реестра нет: старый экран настроек тулзов заменён поверхностью настроек."""

    setup = await _turn(db_session, workspace_id=workspace_id, project_id=project_id)

    result = await _call(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        setup=setup,
        arguments={"surface": "tools"},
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


async def test_artifact_of_other_project_is_rejected_without_event(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Артефакт чужого проекта: `invalid_surface`, события потока нет."""

    setup = await _turn(db_session, workspace_id=workspace_id, project_id=project_id)
    other = Project(workspace_id=workspace_id, name="Другой проект", visibility="workspace")
    db_session.add(other)
    await db_session.flush()
    foreign_task = Task(workspace_id=workspace_id, project_id=other.id, title=TITLE)
    db_session.add(foreign_task)
    await db_session.flush()
    artifact = await create_artifact(
        db_session,
        workspace_id=workspace_id,
        task=foreign_task,
        kind="report",
        title="Отчёт",
        content="Содержимое отчёта",
    )
    artifact_id = str(artifact.id)
    await db_session.commit()

    result = await _call(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        setup=setup,
        arguments={
            "surface": "artifact",
            "params": {"task_id": str(foreign_task.id), "artifact_id": artifact_id},
        },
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


async def test_artifact_surface_without_artifact_id_is_rejected(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Поверхность артефакта без идентификатора артефакта: `invalid_surface`."""

    setup = await _turn(db_session, workspace_id=workspace_id, project_id=project_id)
    task = await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title=TITLE
    )
    task_id = str(task.id)
    await db_session.commit()

    result = await _call(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        setup=setup,
        arguments={"surface": "artifact", "params": {"task_id": task_id}},
    )

    assert result.is_error is True
    assert result.error_code == ERROR_INVALID_SURFACE
    assert await _surface_events(db_session, session_id=setup.session_id) == []


async def test_surface_without_right_is_rejected_without_event(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Нет права на поверхности проекта: `invalid_surface`, события потока нет (D11)."""

    user_id = await _member(db_session, workspace_id=workspace_id)
    restricted = Project(workspace_id=workspace_id, name="Закрытый проект", visibility="restricted")
    db_session.add(restricted)
    await db_session.flush()
    restricted_id = restricted.id
    await db_session.commit()

    setup = await _turn_with_actor(
        db_session,
        workspace_id=workspace_id,
        project_id=restricted_id,
        created_by=user_id,
    )

    result = await _call(
        db_session,
        workspace_id=workspace_id,
        project_id=restricted_id,
        setup=setup,
        arguments={"surface": "board"},
    )

    assert result.is_error is True
    assert result.error_code == ERROR_INVALID_SURFACE
    assert await _surface_events(db_session, session_id=setup.session_id) == []


async def test_surface_of_project_with_right_is_opened(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Участник проекта с правом открывает поверхность."""

    user_id = await _member(db_session, workspace_id=workspace_id)
    setup = await _turn_with_actor(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        created_by=user_id,
    )

    result = await _call(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        setup=setup,
        arguments={"surface": "board"},
    )

    assert result.is_error is False
    assert len(await _surface_events(db_session, session_id=setup.session_id)) == 1
