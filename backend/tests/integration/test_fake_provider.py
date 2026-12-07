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
    STREAM_TOOL_CALL_STARTED,
    TURN_FAILED,
    TURN_SUCCEEDED,
)
from app.agent.runtime import execute_turn
from app.core.config import get_settings
from app.tools.catalog import HANDOFF_SPEC, TASK_CREATE_SPEC
from app.tools.contracts import TOOL_MODE_ALLOWED, ToolBinding, ToolResult, ToolRunContext
from app.tools.executor import TurnToolExecutor
from app.tools.registry import TurnToolRegistry
from app.workflow.tools.plan import WORKFLOW_PLAN_SPEC
from scripts.fake_provider import ANSWER_PREFIX, DEFAULT_API_KEY, create_app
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


class _StubHandoffTool:
    """Заглушка handoff: провайдер отдаёт вызов с исходом, исполнитель его записывает."""

    name = "handoff"
    spec = HANDOFF_SPEC

    def __init__(self) -> None:
        self.arguments: dict[str, Any] = {}

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        self.arguments = arguments
        return ToolResult(content="Передача принята")


class _StubPlanTool:
    """Заглушка планирования: провайдер отдаёт вызов с планом, исполнитель его записывает."""

    name = "workflow_plan"
    spec = WORKFLOW_PLAN_SPEC

    def __init__(self) -> None:
        self.arguments: dict[str, Any] = {}

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        self.arguments = arguments
        return ToolResult(content="План сохранён")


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


async def test_fake_provider_serves_handoff_with_outcome(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    fake_provider_url: str,
) -> None:
    """Модель сценария прогона отдаёт handoff с исходом: аргументы доходят до тулза."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[
            ModelSpec(
                base_url=fake_provider_url,
                model_id="fake-office-handoff-developer-rework",
                supports_tools=True,
            )
        ],
        content="Передай задачу разработчику",
        api_key=DEFAULT_API_KEY,
    )
    handoff = _StubHandoffTool()
    registry = TurnToolRegistry(
        {"handoff": ToolBinding(spec=HANDOFF_SPEC, builtin=handoff)},
        {"handoff": TOOL_MODE_ALLOWED},
    )

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        registry=registry,
        executor_factory=lambda scope: TurnToolExecutor(scope=scope),
    )

    assert result == TURN_SUCCEEDED
    assert handoff.arguments["outcome"] == "rework"
    assert handoff.arguments["to_role"] == "developer"
    assert handoff.arguments["payload"]["defects"]


async def test_fake_provider_serves_plan_tool_call(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    fake_provider_url: str,
) -> None:
    """Модель планирования отдаёт вызов workflow_plan: план проходит схему тулза."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[
            ModelSpec(
                base_url=fake_provider_url,
                model_id="fake-office-workflow-plan",
                supports_tools=True,
            )
        ],
        content="Составь план задачи",
        api_key=DEFAULT_API_KEY,
    )
    plan = _StubPlanTool()
    registry = TurnToolRegistry(
        {"workflow_plan": ToolBinding(spec=WORKFLOW_PLAN_SPEC, builtin=plan)},
        {"workflow_plan": TOOL_MODE_ALLOWED},
    )

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        registry=registry,
        executor_factory=lambda scope: TurnToolExecutor(scope=scope),
    )

    assert result == TURN_SUCCEEDED
    assert plan.arguments["plan"]["start"] == "dev"
    assert plan.arguments["plan"]["nodes"][-1]["type"] == "human_approval"
