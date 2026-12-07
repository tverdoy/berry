"""Фиктивный провайдер обслуживает сценарии рантайма через настоящий адаптер.

Транспорт не подменяется: адаптер делает настоящий HTTP-запрос к серверу из
`scripts/fake_provider.py`, поэтому проверяется весь путь — адрес, заголовки, разбор
кадров и нормализация ошибок.
"""

from __future__ import annotations

import asyncio
import socket
import uuid
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
import uvicorn
from app.agent.connection import check_connection
from app.agent.models import (
    MESSAGE_ROLE_ASSISTANT,
    STREAM_DELTA,
    STREAM_SURFACE_OPEN,
    STREAM_TOOL_CALL_STARTED,
    TURN_FAILED,
    TURN_SUCCEEDED,
)
from app.agent.runtime import execute_turn
from app.core.config import get_settings
from app.office.artifacts import create_artifact
from app.office.contracts import ERROR_INVALID_SURFACE
from app.office.tasks import create_task
from app.office.tools.open_surface import OpenSurfaceTool
from app.tools.catalog import OPEN_SURFACE_SPEC, TASK_CREATE_SPEC
from app.tools.contracts import (
    TOOL_CALL_FAILED,
    TOOL_MODE_ALLOWED,
    ToolBinding,
    ToolResult,
    ToolRunContext,
)
from app.tools.executor import TurnToolExecutor
from app.tools.models import AgentToolCall
from app.tools.registry import TurnToolRegistry
from scripts.fake_provider import ANSWER_PREFIX, DEFAULT_API_KEY, create_app
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.agent_helpers import (
    ModelSpec,
    prepare_turn,
    read_messages,
    read_stream_events,
    read_turn,
    stream_text,
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest_asyncio.fixture
async def fake_provider_url(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """Поднимает фиктивный провайдер и разрешает его приватный адрес."""

    port = _free_port()
    config = uvicorn.Config(
        create_app(chunk_delay=0.01),
        host="127.0.0.1",
        port=port,
        log_level="warning",
        lifespan="off",
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:  # noqa: ASYNC110 - короткое ожидание старта сервера
        await asyncio.sleep(0.05)

    monkeypatch.setattr(get_settings(), "agent_allow_private_provider_urls", True)

    async def resolve_loopback(host: str) -> list[str]:
        return ["127.0.0.1"]

    monkeypatch.setattr("app.agent.urls.resolve_host", resolve_loopback)
    try:
        yield f"http://127.0.0.1:{port}/v1"
    finally:
        server.should_exit = True
        await task


async def test_fake_provider_streams_deterministic_answer(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    fake_provider_url: str,
) -> None:
    """Поток из нескольких фрагментов собирается в детерминированный ответ."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[
            ModelSpec(
                base_url=fake_provider_url,
                input_price=Decimal("3"),
                output_price=Decimal("15"),
            )
        ],
        content="Привет, провайдер",
        api_key=DEFAULT_API_KEY,
    )

    result = await execute_turn(turn_id=setup.turn_id, job_id=setup.job_id)

    assert result == TURN_SUCCEEDED
    events = await read_stream_events(db_session, setup.session_id)
    deltas = [event for event in events if event.type == STREAM_DELTA]
    assert len(deltas) > 1
    # Текст читается до следующего чтения: оно сбрасывает атрибуты ORM-объектов.
    text = stream_text(events)
    assert text == f"{ANSWER_PREFIX}Привет, провайдер"
    messages = await read_messages(db_session, setup.session_id)
    assert messages[-1].role == MESSAGE_ROLE_ASSISTANT
    assert messages[-1].content == text
    turn = await read_turn(db_session, setup.turn_id)
    assert turn.attempts[0]["result"] == "success"


async def test_fake_provider_failure_switches_to_next_model(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    fake_provider_url: str,
) -> None:
    """Отказ первой модели до первого фрагмента переводит ход на следующую."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[
            ModelSpec(base_url=fake_provider_url, model_id="fake-fail-unavailable"),
            ModelSpec(base_url=fake_provider_url, model_id="fake-gpt"),
        ],
        api_key=DEFAULT_API_KEY,
    )

    result = await execute_turn(turn_id=setup.turn_id, job_id=setup.job_id)

    assert result == TURN_SUCCEEDED
    turn = await read_turn(db_session, setup.turn_id)
    assert turn.model_id == setup.model_ids[1]
    assert [
        (attempt["model_identifier"], attempt["result"], attempt["error_code"])
        for attempt in turn.attempts
    ] == [
        ("fake-fail-unavailable", "error", "provider_unavailable"),
        ("fake-gpt", "success", None),
    ]


async def test_fake_provider_tool_call_fails_turn(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    fake_provider_url: str,
) -> None:
    """Вызов тулза при пустом реестре завершает ход отказом."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[
            ModelSpec(
                base_url=fake_provider_url,
                model_id="fake-tool-call",
                supports_tools=True,
            )
        ],
        api_key=DEFAULT_API_KEY,
    )

    result = await execute_turn(turn_id=setup.turn_id, job_id=setup.job_id)

    assert result == TURN_FAILED
    turn = await read_turn(db_session, setup.turn_id)
    assert turn.error_code == "unexpected_tool_call"


async def test_fake_provider_serves_model_without_streaming(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    fake_provider_url: str,
) -> None:
    """Модель без потока отвечает обычным вызовом: один фрагмент текста."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[
            ModelSpec(
                base_url=fake_provider_url,
                model_id="fake-gpt",
                supports_streaming=False,
            )
        ],
        content="Без потока",
        api_key=DEFAULT_API_KEY,
    )

    result = await execute_turn(turn_id=setup.turn_id, job_id=setup.job_id)

    assert result == TURN_SUCCEEDED
    events = await read_stream_events(db_session, setup.session_id)
    assert len([event for event in events if event.type == STREAM_DELTA]) == 1
    assert stream_text(events) == f"{ANSWER_PREFIX}Без потока"


async def test_fake_provider_rejects_wrong_key(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    fake_provider_url: str,
) -> None:
    """Ключ провайдера в БД не совпадает с ключом сервера: ход отказывает с кодом авторизации."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=fake_provider_url)],
    )

    result = await execute_turn(turn_id=setup.turn_id, job_id=setup.job_id)

    assert result == TURN_FAILED
    turn = await read_turn(db_session, setup.turn_id)
    assert turn.error_code == "provider_auth"


async def test_connection_check_against_fake_provider(fake_provider_url: str) -> None:
    """Проверка подключения берёт список моделей: без ключа провайдер отвечает 401."""

    ok = await check_connection(
        provider_type="openai_compatible",
        base_url=fake_provider_url,
        api_key=DEFAULT_API_KEY,
    )
    rejected = await check_connection(
        provider_type="openai_compatible",
        base_url=fake_provider_url,
        api_key="wrong-key",
    )

    assert ok.ok is True
    assert rejected.ok is False
    assert rejected.error == "provider_auth"


class _StubTaskCreateTool:
    """Заглушка тулза офиса: провайдер отдаёт вызов, исполнитель его записывает."""

    name = "task_create"
    spec = TASK_CREATE_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        return ToolResult(content="Задача создана")


async def test_fake_provider_office_scenario_runs_tool_call(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    fake_provider_url: str,
) -> None:
    """Офисный сценарий отдаёт вызов тулза через настоящий адаптер: ход его исполняет."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=fake_provider_url, supports_tools=True)],
        content="Создай задачу: [office:task_create]",
        api_key=DEFAULT_API_KEY,
    )
    registry = TurnToolRegistry(
        {"task_create": ToolBinding(spec=TASK_CREATE_SPEC, builtin=_StubTaskCreateTool())},
        {"task_create": TOOL_MODE_ALLOWED},
    )

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        registry=registry,
        executor_factory=lambda scope: TurnToolExecutor(scope=scope),
    )

    assert result == TURN_SUCCEEDED
    events = await read_stream_events(db_session, setup.session_id)
    started = [event for event in events if event.type == STREAM_TOOL_CALL_STARTED]
    assert [event.data["name"] for event in started] == ["task_create"]


def _surface_registry() -> TurnToolRegistry:
    """Реестр хода с настоящим тулзом открытия поверхности."""

    return TurnToolRegistry(
        {"open_surface": ToolBinding(spec=OPEN_SURFACE_SPEC, builtin=OpenSurfaceTool())},
        {"open_surface": TOOL_MODE_ALLOWED},
    )


async def _tool_calls(db_session: AsyncSession, session_id: uuid.UUID) -> list[AgentToolCall]:
    """Вызовы тулзов сессии по порядку."""

    db_session.expire_all()
    result = await db_session.execute(
        select(AgentToolCall)
        .where(AgentToolCall.session_id == session_id)
        .order_by(AgentToolCall.seq)
    )
    return list(result.scalars().all())


async def test_fake_provider_open_surface_publishes_deep_link(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    fake_provider_url: str,
) -> None:
    """Сценарий провайдера открывает очередь: событие потока несёт deep-link (D14)."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=fake_provider_url, supports_tools=True)],
        content="Открой очередь вопросов [office:open_surface_questions]",
        api_key=DEFAULT_API_KEY,
    )

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        registry=_surface_registry(),
        executor_factory=lambda scope: TurnToolExecutor(scope=scope),
    )

    assert result == TURN_SUCCEEDED
    events = await read_stream_events(db_session, setup.session_id)
    opened = [event for event in events if event.type == STREAM_SURFACE_OPEN]
    assert len(opened) == 1
    assert opened[0].data == {
        "surface": "questions",
        "path": f"/workspaces/{workspace_id}/projects/{project_id}/queues/questions",
    }


async def test_fake_provider_open_surface_workflow_uses_task(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    fake_provider_url: str,
) -> None:
    """Граф воркфлоу: сценарий открывает поверхность задачи проекта."""

    task = await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title="Задача офиса"
    )
    task_id = str(task.id)
    await db_session.commit()

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=fake_provider_url, supports_tools=True)],
        content=(
            f'Открой граф [office:open_surface_workflow {{"params": {{"task_id": "{task_id}"}}}}]'
        ),
        api_key=DEFAULT_API_KEY,
    )

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        registry=_surface_registry(),
        executor_factory=lambda scope: TurnToolExecutor(scope=scope),
    )

    assert result == TURN_SUCCEEDED
    events = await read_stream_events(db_session, setup.session_id)
    opened = [event for event in events if event.type == STREAM_SURFACE_OPEN]
    assert len(opened) == 1
    assert opened[0].data == {
        "surface": "workflow",
        "path": f"/workspaces/{workspace_id}/projects/{project_id}/tasks/{task_id}/workflow",
        "params": {"task_id": task_id},
    }


async def test_fake_provider_open_surface_artifact_uses_task_and_artifact(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    fake_provider_url: str,
) -> None:
    """Артефакт: сценарий открывает поверхность артефакта задачи."""

    task = await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title="Задача офиса"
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

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=fake_provider_url, supports_tools=True)],
        content=(
            f"Открой артефакт [office:open_surface_artifact "
            f'{{"params": {{"task_id": "{task_id}", "artifact_id": "{artifact_id}"}}}}]'
        ),
        api_key=DEFAULT_API_KEY,
    )

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        registry=_surface_registry(),
        executor_factory=lambda scope: TurnToolExecutor(scope=scope),
    )

    assert result == TURN_SUCCEEDED
    events = await read_stream_events(db_session, setup.session_id)
    opened = [event for event in events if event.type == STREAM_SURFACE_OPEN]
    assert len(opened) == 1
    assert opened[0].data == {
        "surface": "artifact",
        "path": (
            f"/workspaces/{workspace_id}/projects/{project_id}"
            f"/tasks/{task_id}/artifacts/{artifact_id}"
        ),
        "params": {"task_id": task_id, "artifact_id": artifact_id},
    }


async def test_fake_provider_unknown_surface_is_rejected(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    fake_provider_url: str,
) -> None:
    """Неизвестная поверхность: `invalid_surface`, события потока нет (D14)."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=fake_provider_url, supports_tools=True)],
        content='Открой поверхность [office:open_surface {"surface": "unknown"}]',
        api_key=DEFAULT_API_KEY,
    )

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        registry=_surface_registry(),
        executor_factory=lambda scope: TurnToolExecutor(scope=scope),
    )

    assert result == TURN_SUCCEEDED
    calls = await _tool_calls(db_session, setup.session_id)
    assert [(call.name, call.status, call.error_code) for call in calls] == [
        ("open_surface", TOOL_CALL_FAILED, ERROR_INVALID_SURFACE)
    ]
    events = await read_stream_events(db_session, setup.session_id)
    assert [event for event in events if event.type == STREAM_SURFACE_OPEN] == []
