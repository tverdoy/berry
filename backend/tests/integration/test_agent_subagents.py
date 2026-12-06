"""Саб-агенты: дочерняя сессия, урезанный реестр, расход в родителе и отмена (D9)."""

from __future__ import annotations

import asyncio
import uuid

from app.agent.adapters import Done, TextDelta, ToolCall, Usage
from app.agent.errors import ProviderError, ProviderErrorCode
from app.agent.models import (
    MESSAGE_ROLE_ASSISTANT,
    MESSAGE_ROLE_TOOL,
    STREAM_SUBAGENT_COMPLETED,
    STREAM_SUBAGENT_STARTED,
    TURN_CANCELLED,
    TURN_FAILED,
    TURN_SUCCEEDED,
    AgentSession,
    AgentTurn,
    AgentUsage,
)
from app.agent.runtime import execute_turn
from app.agent.turns import request_cancel
from app.core.db import session_scope
from app.tools.builtin.subagent import SUBAGENT_SPEC, SubagentSpawnTool
from app.tools.contracts import TOOL_CALL_CANCELLED, TOOL_CALL_FAILED, TOOL_CALL_SUCCEEDED
from app.tools.models import AgentToolCall
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.agent_helpers import (
    Fail,
    ModelSpec,
    Pause,
    RecordingFactory,
    ScriptedAdapter,
    prepare_turn,
    read_journal,
    read_messages,
    read_stream_events,
)
from tests.agent_tool_helpers import FakeExecutorFactory, FakeSandbox, FakeTool

FIRST_URL = "https://first.example.com/v1"


def _spawn_tool() -> FakeTool:
    """Тулз порождения саб-агента: настоящая реализация протокола (D9)."""

    return FakeTool(
        name="subagent_spawn",
        description="Породить саб-агента",
        spec=SUBAGENT_SPEC,
        builtin=SubagentSpawnTool(),
    )


def _factory(*, sandbox: FakeSandbox | None = None) -> FakeExecutorFactory:
    """Фабрика исполнителя: порождение саб-агента и обычный файловый тулз."""

    return FakeExecutorFactory(
        [_spawn_tool(), FakeTool(name="fs_read", result="содержимое файла")],
        sandbox=sandbox,
    )


async def _child_sessions(
    db_session: AsyncSession, parent_session_id: uuid.UUID
) -> list[tuple[uuid.UUID, str]]:
    """Дочерние сессии саб-агента: идентификатор и вид (D9)."""

    db_session.expire_all()
    result = await db_session.execute(
        select(AgentSession).where(AgentSession.parent_session_id == parent_session_id)
    )
    return [(item.id, item.kind) for item in result.scalars().all()]


async def _read_tool_calls(db_session: AsyncSession, session_id: uuid.UUID) -> list[AgentToolCall]:
    db_session.expire_all()
    result = await db_session.execute(
        select(AgentToolCall)
        .where(AgentToolCall.session_id == session_id)
        .order_by(AgentToolCall.seq)
    )
    return list(result.scalars().all())


async def _read_usage(db_session: AsyncSession, session_id: uuid.UUID) -> list[AgentUsage]:
    db_session.expire_all()
    result = await db_session.execute(
        select(AgentUsage)
        .where(AgentUsage.session_id == session_id)
        .order_by(AgentUsage.created_at, AgentUsage.id)
    )
    return list(result.scalars().all())


async def test_successful_subagent_creates_child_session_and_returns_answer(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Успешный саб-агент: дочерняя сессия, свой ход и ответ родителю (D9)."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    adapter = ScriptedAdapter(
        [ToolCall(id="call_1", name="subagent_spawn", arguments={"task": "Проверь файл"})],
        [TextDelta("Ответ саб-агента"), Usage(7, 3, 0), Done("stop")],
        [TextDelta("Готово"), Done("stop")],
    )
    factory = _factory()

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        factory=RecordingFactory({FIRST_URL: adapter}),
        registry=factory.registry(),
        executor_factory=factory,
    )

    assert result == TURN_SUCCEEDED
    children = await _child_sessions(db_session, setup.session_id)
    assert len(children) == 1
    child_id, child_kind = children[0]
    assert child_kind == "subagent"

    # Ответ саб-агента возвращается родителю результатом тулза.
    messages = await read_messages(db_session, setup.session_id)
    tool_messages = [item for item in messages if item.role == MESSAGE_ROLE_TOOL]
    assert len(tool_messages) == 1
    assert "Ответ саб-агента" in tool_messages[0].content
    assert messages[-1].role == MESSAGE_ROLE_ASSISTANT
    assert messages[-1].content == "Готово"

    calls = await _read_tool_calls(db_session, setup.session_id)
    assert [call.name for call in calls] == ["subagent_spawn"]
    assert calls[0].status == TOOL_CALL_SUCCEEDED
    assert calls[0].subagent_session_id == child_id

    # События потока родителя: начало и завершение саб-агента (D11).
    events = await read_stream_events(db_session, setup.session_id)
    types = [event.type for event in events]
    assert STREAM_SUBAGENT_STARTED in types
    assert STREAM_SUBAGENT_COMPLETED in types
    started = next(event for event in events if event.type == STREAM_SUBAGENT_STARTED)
    assert started.data["subagent_session_id"] == str(child_id)
    assert started.data["name"] == "Саб-агент"
    completed = next(event for event in events if event.type == STREAM_SUBAGENT_COMPLETED)
    assert completed.data["status"] == TURN_SUCCEEDED

    # Текст задания и ответа в события не попадает (D10).
    journal = await read_journal(db_session)
    subagent_events = [
        event for event in journal if event.type in ("subagent.started", "subagent.completed")
    ]
    assert len(subagent_events) == 2
    assert "Проверь файл" not in str([event.payload for event in subagent_events])
    assert "Ответ саб-агента" not in str([event.payload for event in subagent_events])


async def test_failed_subagent_returns_error_to_parent_and_turn_continues(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отказ саб-агента возвращается родителю ошибкой, а ход родителя продолжается (D9)."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    adapter = ScriptedAdapter(
        [ToolCall(id="call_1", name="subagent_spawn", arguments={"task": "Проверь файл"})],
        [Fail(ProviderError(ProviderErrorCode.UNAVAILABLE))],
        [TextDelta("Понял"), Done("stop")],
    )
    factory = _factory()

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        factory=RecordingFactory({FIRST_URL: adapter}),
        registry=factory.registry(),
        executor_factory=factory,
    )

    assert result == TURN_SUCCEEDED
    children = await _child_sessions(db_session, setup.session_id)
    assert len(children) == 1
    child_turns = list(
        (await db_session.execute(select(AgentTurn).where(AgentTurn.session_id == children[0][0])))
        .scalars()
        .all()
    )
    assert child_turns[0].status == TURN_FAILED
    assert child_turns[0].error_code == "provider_unavailable"

    calls = await _read_tool_calls(db_session, setup.session_id)
    assert calls[0].status == TOOL_CALL_FAILED
    assert calls[0].is_error is True
    messages = await read_messages(db_session, setup.session_id)
    tool_messages = [item for item in messages if item.role == MESSAGE_ROLE_TOOL]
    assert "provider_unavailable" in tool_messages[0].content
    assert messages[-1].content == "Понял"


async def test_nested_subagent_spawn_is_forbidden(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Вложенное порождение запрещено: саб-агент получает ошибку, а не вторую сессию (D9)."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    adapter = ScriptedAdapter(
        [ToolCall(id="call_1", name="subagent_spawn", arguments={"task": "Проверь файл"})],
        [ToolCall(id="call_2", name="subagent_spawn", arguments={"task": "Вложенный"})],
        [TextDelta("Вложить нельзя"), Done("stop")],
        [TextDelta("Понял"), Done("stop")],
    )
    factory = _factory()

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        factory=RecordingFactory({FIRST_URL: adapter}),
        registry=factory.registry(),
        executor_factory=factory,
    )

    assert result == TURN_SUCCEEDED
    children = await _child_sessions(db_session, setup.session_id)
    # Дочерняя сессия одна: вложенный саб-агент не создан.
    assert len(children) == 1
    child_calls = await _read_tool_calls(db_session, children[0][0])
    assert [call.name for call in child_calls] == ["subagent_spawn"]
    assert child_calls[0].error_code == "tool_not_found"
    assert child_calls[0].is_error is True
    # Реестр саб-агента не содержит порождения: модель не может его вызвать.
    assert "subagent_spawn" not in [tool.name for tool in adapter.requests[1].tools]


async def test_allowed_tools_narrow_subagent_registry(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Список allowed_tools сужает реестр саб-агента (D9)."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    adapter = ScriptedAdapter(
        [
            ToolCall(
                id="call_1",
                name="subagent_spawn",
                arguments={"task": "Проверь файл", "allowed_tools": ["fs_read"]},
            )
        ],
        [TextDelta("Ответ саб-агента"), Done("stop")],
        [TextDelta("Готово"), Done("stop")],
    )
    factory = _factory()

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        factory=RecordingFactory({FIRST_URL: adapter}),
        registry=factory.registry(),
        executor_factory=factory,
    )

    assert result == TURN_SUCCEEDED
    # У родителя оба тулза, у саб-агента — только разрешённый.
    assert [tool.name for tool in adapter.requests[0].tools] == ["subagent_spawn", "fs_read"]
    assert [tool.name for tool in adapter.requests[1].tools] == ["fs_read"]


async def test_parent_cancellation_stops_subagent(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отмена родительского хода останавливает саб-агента (D9)."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    adapter = ScriptedAdapter(
        [ToolCall(id="call_1", name="subagent_spawn", arguments={"task": "Проверь файл"})],
        [Pause(1.0), TextDelta("часть ответа"), Done("stop")],
        [TextDelta("не должно"), Done("stop")],
    )
    sandbox = FakeSandbox()
    factory = _factory(sandbox=sandbox)

    task = asyncio.create_task(
        execute_turn(
            turn_id=setup.turn_id,
            job_id=setup.job_id,
            factory=RecordingFactory({FIRST_URL: adapter}),
            registry=factory.registry(),
            executor_factory=factory,
        )
    )
    await asyncio.sleep(0.3)
    async with session_scope() as session:
        turn = await session.get(AgentTurn, setup.turn_id)
        assert turn is not None
        await request_cancel(session, turn=turn)
    result = await task

    assert result == TURN_CANCELLED
    children = await _child_sessions(db_session, setup.session_id)
    child_turns = list(
        (await db_session.execute(select(AgentTurn).where(AgentTurn.session_id == children[0][0])))
        .scalars()
        .all()
    )
    assert child_turns[0].status == TURN_CANCELLED
    calls = await _read_tool_calls(db_session, setup.session_id)
    assert [call.status for call in calls] == [TOOL_CALL_CANCELLED]
    assert sandbox.stopped is True


async def test_subagent_usage_is_recorded_in_parent_session(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Расход саб-агента пишется в родительскую сессию с назначением subagent (D9)."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    adapter = ScriptedAdapter(
        [ToolCall(id="call_1", name="subagent_spawn", arguments={"task": "Проверь файл"})],
        [TextDelta("Ответ саб-агента"), Usage(11, 4, 0), Done("stop")],
        [TextDelta("Готово"), Usage(2, 1, 0), Done("stop")],
    )
    factory = _factory()

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        factory=RecordingFactory({FIRST_URL: adapter}),
        registry=factory.registry(),
        executor_factory=factory,
    )

    assert result == TURN_SUCCEEDED
    children = await _child_sessions(db_session, setup.session_id)
    usage = await _read_usage(db_session, setup.session_id)
    purposes = [row.purpose for row in usage]
    assert purposes == ["subagent", "turn"]
    subagent_usage = usage[0]
    assert subagent_usage.subagent_session_id == children[0][0]
    assert subagent_usage.input_tokens == 11
    assert subagent_usage.output_tokens == 4
    # Итог сессии учитывает саб-агента: токены обоих вызовов модели.
    assert sum(row.input_tokens for row in usage) == 13
    assert sum(row.output_tokens for row in usage) == 5
