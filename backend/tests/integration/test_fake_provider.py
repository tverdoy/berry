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
from datetime import UTC, datetime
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
from app.agent.sessions import create_role_session
from app.agent.turns import send_message
from app.coo.models import CooAnalysis, CooFinding, Improvement
from app.coo.tools.imp_create import ImpCreateTool
from app.coo.tools.provider import IMP_CREATE_SPEC
from app.core.config import get_settings
from app.office.artifacts import create_artifact
from app.office.contracts import ERROR_INVALID_SURFACE
from app.office.roles import ROLE_COO
from app.office.tasks import create_task
from app.office.tools.open_surface import OpenSurfaceTool
from app.office.tools.specs import (
    HANDOFF_SPEC,
    OPEN_SURFACE_SPEC,
    TASK_CREATE_SPEC,
)
from app.tools.contracts import (
    TOOL_CALL_FAILED,
    TOOL_CALL_SUCCEEDED,
    TOOL_MODE_ALLOWED,
    ToolBinding,
    ToolResult,
    ToolRunContext,
)
from app.tools.executor import TurnToolExecutor
from app.tools.models import AgentToolCall
from app.tools.registry import TurnToolRegistry
from app.workflow.tools.plan import WORKFLOW_PLAN_SPEC
from scripts.fake_provider import ANSWER_PREFIX, DEFAULT_API_KEY, create_app
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.agent_helpers import (
    ModelSpec,
    prepare_turn,
    read_messages,
    read_stream_events,
    read_turn,
    seed_model_chain,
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
        create_app(chunk_delay=0.03, chunk_size=10),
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
    monkeypatch.setattr(get_settings(), "agent_stream_batch_ms", 10)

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


# Контекст хода COO: агрегаты окна и сводка находок.
COO_FINDING_LINE = (
    "- kind=rework_spike | severity=warning | subject_type=project "
    "| subject_id={project_id} | metric_key=rework_rate "
    "| observed=0.5 | baseline=0.1 | threshold=0.25 | tentative=False"
)
COO_CONTEXT = (
    "Анализ COO по проекту {project_id}.\n"
    "Окно: 2026-11-23T00:00:00+00:00 — 2026-12-07T00:00:00+00:00.\n"
    "Проекция метрик: consistency=current, base_seq=42, lag_events=0.\n"
    "\n"
    "Агрегаты метрик окна (metric_key, dimension, count, sum, mean, p50, p90):\n"
    "- rework_rate |  | count=20 | sum=10 | mean=0.5 | p50=- | p90=-\n"
    "\n"
    "Находки (1):\n"
    f"{COO_FINDING_LINE}\n"
    "\n"
    "Оформи предложение улучшения через тулз imp_create: перечисли находки этого анализа.\n"
)


async def test_fake_provider_coo_scenario_creates_improvement(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    fake_provider_url: str,
) -> None:
    """Сценарий COO вызывает `imp_create`: предложение создаётся с доказательствами (D13).

    Контекст хода несёт агрегаты и находки, а идентификатор находки приходит
    переопределением в метке: провайдер не знает базу.
    """

    await seed_model_chain(
        db_session,
        workspace_id=workspace_id,
        models=[ModelSpec(base_url=fake_provider_url, supports_tools=True)],
        api_key=DEFAULT_API_KEY,
    )
    analysis = CooAnalysis(
        workspace_id=workspace_id,
        project_id=project_id,
        window_start=datetime(2026, 11, 23, tzinfo=UTC),
        window_end=datetime(2026, 12, 7, tzinfo=UTC),
        status="succeeded",
        findings_count=1,
        trigger="manual",
    )
    db_session.add(analysis)
    await db_session.flush()
    finding = CooFinding(
        workspace_id=workspace_id,
        project_id=project_id,
        analysis_id=analysis.id,
        kind="rework_spike",
        severity="warning",
        subject_type="project",
        subject_id=str(project_id),
        metric_key="rework_rate",
        observed_value=0.5,
        baseline_value=0.1,
        threshold=0.25,
    )
    db_session.add(finding)
    await db_session.flush()
    finding_id = str(finding.id)
    task = await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title="Задача офиса"
    )
    agent_session = await create_role_session(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        role_key=ROLE_COO,
        task_id=task.id,
    )
    await db_session.flush()
    content = (
        COO_CONTEXT.format(project_id=project_id)
        + '\n[office:coo_imp_create {"finding_ids": ["'
        + finding_id
        + '"]}]'
    )
    sent = await send_message(db_session, agent_session=agent_session, content=content)
    turn = sent.turn
    await db_session.commit()

    registry = TurnToolRegistry(
        {"imp_create": ToolBinding(spec=IMP_CREATE_SPEC, builtin=ImpCreateTool())},
        {"imp_create": TOOL_MODE_ALLOWED},
    )
    result = await execute_turn(
        turn_id=turn.id,
        job_id=turn.job_id,
        registry=registry,
        executor_factory=lambda scope: TurnToolExecutor(scope=scope),
    )

    assert result == TURN_SUCCEEDED
    calls = await _tool_calls(db_session, agent_session.id)
    assert [(call.name, call.status) for call in calls] == [("imp_create", TOOL_CALL_SUCCEEDED)]

    db_session.expire_all()
    improvements = list(
        (await db_session.execute(select(Improvement).where(Improvement.project_id == project_id)))
        .scalars()
        .all()
    )
    assert len(improvements) == 1
    improvement = improvements[0]
    assert improvement.status == "proposed"
    assert improvement.severity == "warning"
    assert improvement.finding_ids == [finding_id]
    evidence = improvement.evidence
    assert evidence["findings_count"] == 1
    assert evidence["findings"][0]["observed_value"] == 0.5
    assert evidence["findings"][0]["threshold"] == 0.25
