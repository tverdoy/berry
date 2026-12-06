"""Артефакты задачи: создание, список, чтение и тулзы роли (D9, D11).

Проверяется сервис артефактов и тулзы `artifact_create` и `artifact_list`: артефакт
сохраняется со связью с задачей и шагом, без содержимого и без адреса модель получает
ошибку `invalid_arguments`, список артефактов идёт в порядке появления, а само
содержимое не попадает ни в события журнала, ни в метрики.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

import pytest
from app.agent.models import AgentTurn
from app.agent.sessions import create_role_session, create_session
from app.core.errors import NotFoundError
from app.observability.metrics import render_metrics
from app.office.artifacts import (
    create_artifact,
    get_artifact,
    list_task_artifacts,
)
from app.office.contracts import ARTIFACT_LINK, ARTIFACT_REPORT, ARTIFACT_SPEC
from app.office.events import ARTIFACT_CREATED
from app.office.models import Task, TaskStep
from app.office.roles import ROLE_ANALYST
from app.office.tasks import OfficeValidationError, create_task
from app.office.tools.artifacts import ArtifactCreateTool, ArtifactListTool
from app.tools.contracts import ToolRunContext, ToolServices
from prometheus_client import REGISTRY
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import read_events

TITLE = "Спецификация API заказов"
CONTENT = "Секретное содержимое артефакта: token=super-secret-value"
URL = "https://example.test/specs/orders"


def _counter(name: str, **labels: str) -> float:
    """Текущее значение счётчика метрики: 0, если серия ещё не создана."""

    value = REGISTRY.get_sample_value(name, labels)
    return 0.0 if value is None else float(value)


async def _task_and_step(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> tuple[Task, TaskStep]:
    """Задача и её шаг: артефакт связан с задачей и шагом (D9)."""

    task = await create_task(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        title="Собрать спецификацию",
    )
    step = TaskStep(task_id=task.id, seq=1, role_key=ROLE_ANALYST)
    db_session.add(step)
    await db_session.flush()
    return task, step


async def test_create_artifact_links_task_step_and_publishes_event(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Артефакт сохраняется со связью с задачей и шагом, событие — без содержимого."""

    before = _counter("office_artifacts_total", kind=ARTIFACT_SPEC)
    task, step = await _task_and_step(db_session, workspace_id=workspace_id, project_id=project_id)
    artifact = await create_artifact(
        db_session,
        workspace_id=workspace_id,
        task=task,
        step=step,
        kind=ARTIFACT_SPEC,
        title=TITLE,
        content=CONTENT,
        metadata={"language": "ru"},
    )
    await db_session.commit()

    assert artifact.task_id == task.id
    assert artifact.step_id == step.id
    assert artifact.kind == ARTIFACT_SPEC
    assert artifact.title == TITLE
    assert artifact.content == CONTENT
    assert artifact.metadata_ == {"language": "ru"}

    events = await read_events(db_session, event_type=ARTIFACT_CREATED)
    assert len(events) == 1
    payload = events[0].payload
    assert payload["entity_id"] == str(artifact.id)
    assert payload["workspace_id"] == str(workspace_id)
    assert payload["task_id"] == str(task.id)
    assert payload["step_id"] == str(step.id)
    assert payload["kind"] == ARTIFACT_SPEC
    assert payload["content_length"] == len(CONTENT)
    assert CONTENT not in str(payload)
    assert _counter("office_artifacts_total", kind=ARTIFACT_SPEC) == before + 1


async def test_create_artifact_without_content_and_url_is_invalid(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Артефакт без содержимого и без адреса — ошибка `invalid_arguments` (D9)."""

    task, step = await _task_and_step(db_session, workspace_id=workspace_id, project_id=project_id)
    with pytest.raises(OfficeValidationError) as failure:
        await create_artifact(
            db_session,
            workspace_id=workspace_id,
            task=task,
            step=step,
            kind=ARTIFACT_SPEC,
            title=TITLE,
        )
    assert failure.value.office_code == "invalid_arguments"

    with pytest.raises(OfficeValidationError) as failure:
        await create_artifact(
            db_session,
            workspace_id=workspace_id,
            task=task,
            step=step,
            kind=ARTIFACT_SPEC,
            title=TITLE,
            content="   ",
            url="  ",
        )
    assert failure.value.office_code == "invalid_arguments"

    await db_session.commit()
    assert await read_events(db_session, event_type=ARTIFACT_CREATED) == []


async def test_create_artifact_rejects_unknown_kind(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Вид артефакта — только из контракта офиса."""

    task, _ = await _task_and_step(db_session, workspace_id=workspace_id, project_id=project_id)
    with pytest.raises(OfficeValidationError) as failure:
        await create_artifact(
            db_session,
            workspace_id=workspace_id,
            task=task,
            kind="unknown_kind",
            title=TITLE,
            content=CONTENT,
        )
    assert failure.value.office_code == "invalid_arguments"


async def test_create_artifact_honors_explicit_creation_time(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Явное время появления артефакта уважается как есть."""

    task, _ = await _task_and_step(db_session, workspace_id=workspace_id, project_id=project_id)
    moment = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
    artifact = await create_artifact(
        db_session,
        workspace_id=workspace_id,
        task=task,
        kind=ARTIFACT_SPEC,
        title=TITLE,
        content=CONTENT,
        now=moment,
    )
    await db_session.commit()
    assert artifact.created_at == moment


async def test_create_artifact_rejects_non_object_metadata(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Метаданные артефакта — объект с JSON-значениями."""

    task, _ = await _task_and_step(db_session, workspace_id=workspace_id, project_id=project_id)
    with pytest.raises(OfficeValidationError) as failure:
        await create_artifact(
            db_session,
            workspace_id=workspace_id,
            task=task,
            kind=ARTIFACT_SPEC,
            title=TITLE,
            content=CONTENT,
            metadata=["not", "an", "object"],  # type: ignore[arg-type]
        )
    assert failure.value.office_code == "invalid_arguments"


async def test_list_task_artifacts_returns_creation_order(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Список артефактов задачи идёт в порядке появления (D9)."""

    task, step = await _task_and_step(db_session, workspace_id=workspace_id, project_id=project_id)
    first = await create_artifact(
        db_session,
        workspace_id=workspace_id,
        task=task,
        step=step,
        kind=ARTIFACT_SPEC,
        title=TITLE,
        content=CONTENT,
    )
    second = await create_artifact(
        db_session,
        workspace_id=workspace_id,
        task=task,
        step=step,
        kind=ARTIFACT_REPORT,
        title="Отчёт по продажам",
        url=URL,
    )
    await db_session.commit()

    artifacts = await list_task_artifacts(db_session, workspace_id=workspace_id, task_id=task.id)
    assert [artifact.id for artifact in artifacts] == [first.id, second.id]
    assert [artifact.kind for artifact in artifacts] == [ARTIFACT_SPEC, ARTIFACT_REPORT]
    assert artifacts[1].url == URL


async def test_list_task_artifacts_hides_other_workspace(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Артефакты чужого workspace в списке задачи не появляются."""

    task, step = await _task_and_step(db_session, workspace_id=workspace_id, project_id=project_id)
    await create_artifact(
        db_session,
        workspace_id=workspace_id,
        task=task,
        step=step,
        kind=ARTIFACT_SPEC,
        title=TITLE,
        content=CONTENT,
    )
    await db_session.commit()

    other_workspace = uuid.uuid4()
    assert (
        await list_task_artifacts(db_session, workspace_id=other_workspace, task_id=task.id) == []
    )


async def test_get_artifact_hides_other_workspace(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Артефакт чужого workspace не раскрывается: 404 без утечки существования."""

    task, step = await _task_and_step(db_session, workspace_id=workspace_id, project_id=project_id)
    artifact = await create_artifact(
        db_session,
        workspace_id=workspace_id,
        task=task,
        step=step,
        kind=ARTIFACT_SPEC,
        title=TITLE,
        content=CONTENT,
    )
    await db_session.commit()

    found = await get_artifact(db_session, workspace_id=workspace_id, artifact_id=artifact.id)
    assert found.id == artifact.id

    with pytest.raises(NotFoundError):
        await get_artifact(db_session, workspace_id=uuid.uuid4(), artifact_id=artifact.id)


async def test_artifact_content_absent_from_events_and_metrics(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Содержимое артефакта не попадает в журнал событий и в метрики (D11)."""

    task, step = await _task_and_step(db_session, workspace_id=workspace_id, project_id=project_id)
    await create_artifact(
        db_session,
        workspace_id=workspace_id,
        task=task,
        step=step,
        kind=ARTIFACT_LINK,
        title=TITLE,
        url=URL,
    )
    await db_session.commit()

    events = await read_events(db_session, event_type=ARTIFACT_CREATED)
    assert len(events) == 1
    assert CONTENT not in str(events[0].payload)

    body, _ = render_metrics()
    assert CONTENT.encode("utf-8") not in body


async def _tool_context(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    task: Task,
    step: TaskStep,
) -> ToolRunContext:
    """Сессия роли и контекст вызова тулза: ход идёт в шаге задачи."""

    role_session = await create_role_session(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        role_key=ROLE_ANALYST,
        task_id=task.id,
        step_id=step.id,
    )
    turn = AgentTurn(session_id=role_session.id)
    db_session.add(turn)
    await db_session.flush()
    await db_session.commit()
    return ToolRunContext(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=role_session.id,
        turn_id=turn.id,
        tool_call_id=uuid.uuid4(),
        services=ToolServices(),
    )


async def test_artifact_create_tool_returns_identifier(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Тулз `artifact_create` создаёт артефакт и отдаёт модели его идентификатор."""

    task, step = await _task_and_step(db_session, workspace_id=workspace_id, project_id=project_id)
    ctx = await _tool_context(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        task=task,
        step=step,
    )

    result = await ArtifactCreateTool().execute(
        {"kind": ARTIFACT_SPEC, "title": TITLE, "content": CONTENT},
        ctx,
    )

    assert not result.is_error
    payload = json.loads(result.content)
    artifact_id = uuid.UUID(payload["artifact_id"])
    assert payload["kind"] == ARTIFACT_SPEC
    assert payload["task_id"] == str(task.id)
    assert payload["content_length"] == len(CONTENT)

    artifact = await get_artifact(db_session, workspace_id=workspace_id, artifact_id=artifact_id)
    assert artifact.task_id == task.id
    assert artifact.step_id == step.id
    assert artifact.content == CONTENT


async def test_artifact_create_tool_without_content_and_url_is_invalid(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Тулз без содержимого и без адреса возвращает `invalid_arguments` (D9)."""

    task, step = await _task_and_step(db_session, workspace_id=workspace_id, project_id=project_id)
    ctx = await _tool_context(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        task=task,
        step=step,
    )

    result = await ArtifactCreateTool().execute(
        {"kind": ARTIFACT_SPEC, "title": TITLE},
        ctx,
    )

    assert result.is_error
    assert result.error_code == "invalid_arguments"


async def test_artifact_list_tool_returns_kind_title_and_size(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Тулз `artifact_list` отдаёт вид, название и размер содержимого (D9)."""

    task, step = await _task_and_step(db_session, workspace_id=workspace_id, project_id=project_id)
    artifact = await create_artifact(
        db_session,
        workspace_id=workspace_id,
        task=task,
        step=step,
        kind=ARTIFACT_SPEC,
        title=TITLE,
        content=CONTENT,
    )
    await db_session.commit()
    ctx = await _tool_context(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        task=task,
        step=step,
    )

    result = await ArtifactListTool().execute({}, ctx)

    assert not result.is_error
    payload = json.loads(result.content)
    assert payload["task_id"] == str(task.id)
    assert len(payload["artifacts"]) == 1
    item = payload["artifacts"][0]
    assert item["artifact_id"] == str(artifact.id)
    assert item["kind"] == ARTIFACT_SPEC
    assert item["title"] == TITLE
    assert item["content_length"] == len(CONTENT)
    assert CONTENT not in result.content


async def test_artifact_list_tool_outside_step_uses_task_argument(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Вне шага задачи тулз берёт задачу из аргумента `task_id` (D7)."""

    task, _ = await _task_and_step(db_session, workspace_id=workspace_id, project_id=project_id)
    await create_artifact(
        db_session,
        workspace_id=workspace_id,
        task=task,
        kind=ARTIFACT_SPEC,
        title=TITLE,
        content=CONTENT,
    )
    main_session = await create_session(
        db_session, workspace_id=workspace_id, project_id=project_id, created_by=None
    )
    turn = AgentTurn(session_id=main_session.id)
    db_session.add(turn)
    await db_session.flush()
    await db_session.commit()
    ctx = ToolRunContext(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=main_session.id,
        turn_id=turn.id,
        tool_call_id=uuid.uuid4(),
        services=ToolServices(),
    )

    result = await ArtifactListTool().execute({"task_id": str(task.id)}, ctx)

    assert not result.is_error
    payload = json.loads(result.content)
    assert payload["task_id"] == str(task.id)
    assert len(payload["artifacts"]) == 1
    assert payload["artifacts"][0]["title"] == TITLE


async def test_artifact_create_tool_outside_step_requires_task_id(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Вне шага задачи без `task_id` тулз отвечает `invalid_arguments`."""

    main_session = await create_session(
        db_session, workspace_id=workspace_id, project_id=project_id, created_by=None
    )
    turn = AgentTurn(session_id=main_session.id)
    db_session.add(turn)
    await db_session.flush()
    await db_session.commit()
    ctx = ToolRunContext(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=main_session.id,
        turn_id=turn.id,
        tool_call_id=uuid.uuid4(),
        services=ToolServices(),
    )

    result = await ArtifactCreateTool().execute(
        {"kind": ARTIFACT_SPEC, "title": TITLE, "content": CONTENT},
        ctx,
    )

    assert result.is_error
    assert result.error_code == "invalid_arguments"
