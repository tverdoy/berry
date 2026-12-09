"""Исполнение хода в воркере: поток, fallback, отмена, таймауты, сжатие и восстановление."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from app.agent.adapters import (
    Done,
    Message,
    ServedModel,
    TextBlock,
    TextDelta,
    ToolCall,
    ToolCallBlock,
    ToolResultBlock,
    Usage,
)
from app.agent.context import COMPACTION_SYSTEM_PROMPT, SUMMARY_PREFIX
from app.agent.errors import ProviderError, ProviderErrorCode
from app.agent.models import (
    MESSAGE_ROLE_ASSISTANT,
    MESSAGE_ROLE_SUMMARY,
    MESSAGE_ROLE_TOOL,
    MESSAGE_ROLE_USER,
    STREAM_APPROVAL_REQUESTED,
    STREAM_DELTA,
    STREAM_TOOL_CALL_COMPLETED,
    STREAM_TOOL_CALL_STARTED,
    STREAM_TURN_CANCELLED,
    STREAM_TURN_COMPLETED,
    STREAM_TURN_FAILED,
    STREAM_TURN_STARTED,
    TURN_CANCELLED,
    TURN_FAILED,
    TURN_SUCCEEDED,
    AgentTurn,
    AgentUsage,
    ProviderModel,
)
from app.agent.runtime import execute_turn
from app.agent.stream import append_event
from app.agent.turns import mark_running, request_cancel
from app.core.config import get_settings
from app.core.db import session_scope
from app.office.models import Approval
from app.tools.contracts import (
    APPROVAL_CANCELLED,
    APPROVAL_EXPIRED,
    TOOL_CALL_CANCELLED,
    TOOL_CALL_FAILED,
    TOOL_CALL_SUCCEEDED,
)
from app.tools.models import AgentToolCall
from app.worker import handlers as _handlers  # noqa: F401 - регистрация обработчиков
from app.worker.models import STATUS_DONE, Job
from app.worker.queue import process_next
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.agent_helpers import (
    Fail,
    ModelSpec,
    Pause,
    RecordingFactory,
    ScriptedAdapter,
    TurnSetup,
    prepare_turn,
    read_journal,
    read_messages,
    read_stream_events,
    read_turn,
    stream_text,
)
from tests.agent_tool_helpers import FakeExecutorFactory, FakeSandbox, FakeTool

FIRST_URL = "https://first.example.com/v1"
SECOND_URL = "https://second.example.com/v1"


def _text(message: Message) -> str:
    return "".join(block.text for block in message.content if isinstance(block, TextBlock))


async def test_successful_turn_streams_events_and_records_usage(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[
            ModelSpec(
                base_url=FIRST_URL,
                input_price=Decimal("3"),
                output_price=Decimal("15"),
                cached_price=Decimal("0.3"),
            )
        ],
    )
    adapter = ScriptedAdapter(
        [TextDelta("Привет"), TextDelta(", мир"), Usage(1000, 200, 100), Done("stop")]
    )

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        factory=RecordingFactory({FIRST_URL: adapter}),
    )

    assert result == TURN_SUCCEEDED
    turn = await read_turn(db_session, setup.turn_id)
    assert turn.status == TURN_SUCCEEDED
    assert turn.model_id == setup.model_ids[0]
    assert turn.attempts == [
        {
            "model_id": str(setup.model_ids[0]),
            "provider_type": "openai_compatible",
            "model_identifier": "gpt-4o-mini",
            "served_model": None,
            "result": "success",
            "error_code": None,
        }
    ]
    messages = await read_messages(db_session, setup.session_id)
    assert [(item.role, item.content) for item in messages] == [
        (MESSAGE_ROLE_USER, "Привет"),
        (MESSAGE_ROLE_ASSISTANT, "Привет, мир"),
    ]
    events = await read_stream_events(db_session, setup.session_id)
    # Батчинг дельт (50–100 мс) может объединить быстрые фрагменты в один `delta`.
    assert events[0].type == STREAM_TURN_STARTED
    assert events[-1].type == STREAM_TURN_COMPLETED
    delta_events = [event for event in events if event.type == STREAM_DELTA]
    assert len(delta_events) >= 1
    assert "".join(str(event.data.get("text") or "") for event in delta_events) == "Привет, мир"
    assert stream_text(events) == "Привет, мир"
    assert events[-1].data["input_tokens"] == 1000
    assert events[-1].data["cost"] == "0.005730"
    usage_events = await read_journal(db_session, event_type="agent.usage_recorded")
    assert len(usage_events) == 1
    assert usage_events[0].payload["cost"] == "0.005730"
    assert usage_events[0].payload["purpose"] == "turn"
    # Текст сообщений не попадает в журнал событий.
    assert all("Привет" not in str(event.payload) for event in await read_journal(db_session))


async def test_turn_records_model_that_actually_answered(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL)],
    )
    adapter = ScriptedAdapter(
        [ServedModel("served-gpt-1"), TextDelta("Привет"), Usage(10, 2, 0), Done("stop")]
    )

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        factory=RecordingFactory({FIRST_URL: adapter}),
    )

    assert result == TURN_SUCCEEDED
    turn = await read_turn(db_session, setup.turn_id)
    # Настроенная модель и обслужившая различаются: шлюз ответил другой моделью (D15).
    assert turn.served_model == "served-gpt-1"
    assert turn.attempts[0]["served_model"] == "served-gpt-1"
    usage_rows = list(
        (
            await db_session.execute(
                select(AgentUsage).where(AgentUsage.session_id == setup.session_id)
            )
        )
        .scalars()
        .all()
    )
    assert [row.served_model_identifier for row in usage_rows] == ["served-gpt-1"]
    events = await read_stream_events(db_session, setup.session_id)
    assert events[-1].data["served_model"] == "served-gpt-1"
    usage_events = await read_journal(db_session, event_type="agent.usage_recorded")
    assert usage_events[0].payload["served_model_identifier"] == "served-gpt-1"


async def test_fallback_switches_model_before_first_fragment(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[
            ModelSpec(base_url=FIRST_URL, model_id="first"),
            ModelSpec(base_url=SECOND_URL, model_id="second"),
        ],
    )
    factory = RecordingFactory(
        {
            FIRST_URL: ScriptedAdapter([Fail(ProviderError(ProviderErrorCode.UNAVAILABLE))]),
            SECOND_URL: ScriptedAdapter([TextDelta("ответ второй"), Done("stop")]),
        }
    )

    result = await execute_turn(turn_id=setup.turn_id, job_id=setup.job_id, factory=factory)

    assert result == TURN_SUCCEEDED
    turn = await read_turn(db_session, setup.turn_id)
    assert turn.model_id == setup.model_ids[1]
    assert [
        (attempt["model_identifier"], attempt["result"], attempt["error_code"])
        for attempt in turn.attempts
    ] == [("first", "error", "provider_unavailable"), ("second", "success", None)]
    messages = await read_messages(db_session, setup.session_id)
    assert messages[-1].content == "ответ второй"


async def test_failure_after_first_fragment_fails_turn_and_keeps_partial_text(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[
            ModelSpec(base_url=FIRST_URL, model_id="first"),
            ModelSpec(base_url=SECOND_URL, model_id="second"),
        ],
    )
    factory = RecordingFactory(
        {
            FIRST_URL: ScriptedAdapter(
                [
                    TextDelta("часть "),
                    TextDelta("ответа"),
                    Fail(ProviderError(ProviderErrorCode.PROTOCOL)),
                ]
            ),
            SECOND_URL: ScriptedAdapter([TextDelta("не должно")]),
        }
    )

    result = await execute_turn(turn_id=setup.turn_id, job_id=setup.job_id, factory=factory)

    assert result == TURN_FAILED
    turn = await read_turn(db_session, setup.turn_id)
    assert turn.error_code == "provider_protocol"
    assert factory.adapters[SECOND_URL].requests == []
    messages = await read_messages(db_session, setup.session_id)
    assert messages[-1].role == MESSAGE_ROLE_ASSISTANT
    assert messages[-1].content == "часть ответа"
    events = await read_stream_events(db_session, setup.session_id)
    assert events[0].type == STREAM_TURN_STARTED
    assert events[-1].type == STREAM_TURN_FAILED
    delta_events = [event for event in events if event.type == STREAM_DELTA]
    assert len(delta_events) >= 1
    assert "".join(str(event.data.get("text") or "") for event in delta_events) == "часть ответа"


async def test_exhausted_chain_fails_turn_with_all_attempts(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[
            ModelSpec(base_url=FIRST_URL, model_id="first"),
            ModelSpec(base_url=SECOND_URL, model_id="second"),
        ],
    )
    factory = RecordingFactory(
        {
            FIRST_URL: ScriptedAdapter([Fail(ProviderError(ProviderErrorCode.RATE_LIMITED))]),
            SECOND_URL: ScriptedAdapter([Fail(ProviderError(ProviderErrorCode.AUTH))]),
        }
    )

    result = await execute_turn(turn_id=setup.turn_id, job_id=setup.job_id, factory=factory)

    assert result == TURN_FAILED
    turn = await read_turn(db_session, setup.turn_id)
    assert turn.error_code == "provider_auth"
    assert [attempt["error_code"] for attempt in turn.attempts] == [
        "provider_rate_limited",
        "provider_auth",
    ]
    messages = await read_messages(db_session, setup.session_id)
    assert [item.role for item in messages] == [MESSAGE_ROLE_USER]


async def test_cancellation_stops_stream_and_saves_partial_text(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL)],
    )

    async def cancel_before_second_fragment(index: int) -> None:
        if index == 1:
            async with session_scope() as session:
                turn = await session.get(AgentTurn, setup.turn_id)
                assert turn is not None
                await request_cancel(session, turn=turn)

    adapter = ScriptedAdapter(
        [TextDelta("часть"), TextDelta("лишнее"), Done("stop")],
        on_event=cancel_before_second_fragment,
    )

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        factory=RecordingFactory({FIRST_URL: adapter}),
    )

    assert result == TURN_CANCELLED
    turn = await read_turn(db_session, setup.turn_id)
    assert turn.status == TURN_CANCELLED
    messages = await read_messages(db_session, setup.session_id)
    assert messages[-1].content == "часть"
    events = await read_stream_events(db_session, setup.session_id)
    assert [event.type for event in events] == [
        STREAM_TURN_STARTED,
        STREAM_DELTA,
        STREAM_TURN_CANCELLED,
    ]
    assert len(await read_journal(db_session, event_type="agent.turn_cancelled")) == 1


async def test_provider_timeout_fails_turn(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL)],
    )
    adapter = ScriptedAdapter([Fail(ProviderError(ProviderErrorCode.TIMEOUT))])

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        factory=RecordingFactory({FIRST_URL: adapter}),
    )

    assert result == TURN_FAILED
    turn = await read_turn(db_session, setup.turn_id)
    assert turn.error_code == "provider_timeout"
    assert [item.role for item in await read_messages(db_session, setup.session_id)] == [
        MESSAGE_ROLE_USER
    ]
    failed = await read_journal(db_session, event_type="agent.turn_failed")
    assert failed[0].payload["error_code"] == "provider_timeout"


async def test_turn_timeout_fails_turn(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "agent_turn_timeout_seconds", 0.3)
    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL)],
    )
    adapter = ScriptedAdapter([Pause(5), TextDelta("не должно")])

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        factory=RecordingFactory({FIRST_URL: adapter}),
    )

    assert result == TURN_FAILED
    turn = await read_turn(db_session, setup.turn_id)
    assert turn.error_code == "turn_timeout"
    assert [item.role for item in await read_messages(db_session, setup.session_id)] == [
        MESSAGE_ROLE_USER
    ]


async def test_lost_executor_marks_turn_failed_and_keeps_partial_text(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL)],
    )
    # Прежний исполнитель успел отдать два фрагмента и потерял lease.
    turn = await db_session.get(AgentTurn, setup.turn_id)
    assert turn is not None
    await mark_running(db_session, turn=turn)
    await append_event(
        db_session,
        session_id=setup.session_id,
        turn_id=setup.turn_id,
        type=STREAM_TURN_STARTED,
        data={"turn_id": str(setup.turn_id)},
    )
    for text in ("начало ", "ответа"):
        await append_event(
            db_session,
            session_id=setup.session_id,
            turn_id=setup.turn_id,
            type=STREAM_DELTA,
            data={"text": text},
        )
    await db_session.commit()

    result = await execute_turn(turn_id=setup.turn_id, job_id=setup.job_id, attempt=2)

    assert result == TURN_FAILED
    turn = await read_turn(db_session, setup.turn_id)
    assert turn.error_code == "worker_interrupted"
    messages = await read_messages(db_session, setup.session_id)
    assert messages[-1].role == MESSAGE_ROLE_ASSISTANT
    assert messages[-1].content == "начало ответа"


async def test_unexpected_tool_call_fails_turn_and_keeps_text(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    adapter = ScriptedAdapter(
        [
            TextDelta("текст"),
            ToolCall(id="call_1", name="search", arguments={"q": "berry"}),
            Done("tool_calls"),
        ]
    )

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        factory=RecordingFactory({FIRST_URL: adapter}),
    )

    assert result == TURN_FAILED
    turn = await read_turn(db_session, setup.turn_id)
    assert turn.error_code == "unexpected_tool_call"
    # Реестр тулзов пуст: описания модели не передаются.
    assert adapter.requests[0].tools == ()
    messages = await read_messages(db_session, setup.session_id)
    assert messages[-1].content == "текст"


async def test_compaction_creates_summary_before_model_call(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    history = [
        (MESSAGE_ROLE_USER if index % 2 == 0 else MESSAGE_ROLE_ASSISTANT, "x" * 200)
        for index in range(8)
    ]
    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, context_window=400)],
        content="Что дальше?",
        history=history,
    )
    adapter = ScriptedAdapter(
        [TextDelta("Сводка: обсудили запуск"), Usage(50, 20, 0), Done("stop")],
        [TextDelta("Ответ"), Usage(10, 5, 0), Done("stop")],
    )

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        factory=RecordingFactory({FIRST_URL: adapter}),
    )

    assert result == TURN_SUCCEEDED
    messages = await read_messages(db_session, setup.session_id)
    summary = next(item for item in messages if item.role == MESSAGE_ROLE_SUMMARY)
    assert summary.content == "Сводка: обсудили запуск"
    assert summary.covers_through_seq == 3
    # Сжатие не удаляет историю: все сообщения остаются в сессии.
    assert len(messages) == 11
    assert _text(adapter.requests[0].messages[0]) == COMPACTION_SYSTEM_PROMPT
    assert len(adapter.requests[0].messages) == 4
    # Санитайзер гарантирует ведущее `user`-сообщение сразу после summary, не начиная с `assistant`.
    assert len(adapter.requests[1].messages) == 9
    assert adapter.requests[1].messages[2].role == "user"
    # Идентификатор диалога одинаков для сжатия и для ответа: шлюз маршрутизирует по нему.
    assert [item.session_id for item in adapter.requests] == [str(setup.session_id)] * 2
    assert SUMMARY_PREFIX in _text(adapter.requests[1].messages[1])
    compacted = await read_journal(db_session, event_type="agent.context_compacted")
    assert len(compacted) == 1
    assert compacted[0].payload["covers_through_seq"] == 3
    assert compacted[0].payload["kept_messages"] == 6
    usage_events = await read_journal(db_session, event_type="agent.usage_recorded")
    assert [event.payload["purpose"] for event in usage_events] == ["compaction", "turn"]


async def test_turn_sends_stable_session_id_to_the_model(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL)],
    )
    adapter = ScriptedAdapter([TextDelta("Привет"), Usage(10, 5, 0), Done("stop")])

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        factory=RecordingFactory({FIRST_URL: adapter}),
    )

    assert result == TURN_SUCCEEDED
    # Шлюзы вроде OpenCode Go отклоняют запрос без идентификатора диалога.
    assert adapter.requests[0].session_id == str(setup.session_id)


async def test_compaction_failure_fails_turn(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    history = [(MESSAGE_ROLE_USER, "x" * 200) for _ in range(8)]
    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, context_window=400)],
        history=history,
    )
    adapter = ScriptedAdapter([Fail(ProviderError(ProviderErrorCode.UNAVAILABLE))])

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        factory=RecordingFactory({FIRST_URL: adapter}),
    )

    assert result == TURN_FAILED
    turn = await read_turn(db_session, setup.turn_id)
    assert turn.error_code == "compaction_failed"
    assert len(adapter.requests) == 1
    assert all(
        item.role != MESSAGE_ROLE_SUMMARY
        for item in await read_messages(db_session, setup.session_id)
    )


async def test_disabled_model_fails_turn_with_model_not_configured(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL)],
    )
    model = await db_session.get(ProviderModel, setup.model_ids[0])
    assert model is not None
    model.enabled = False
    await db_session.commit()

    result = await execute_turn(turn_id=setup.turn_id, job_id=setup.job_id)

    assert result == TURN_FAILED
    turn = await read_turn(db_session, setup.turn_id)
    assert turn.error_code == "model_not_configured"


async def test_worker_job_executes_turn(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup: TurnSetup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL)],
    )
    adapter = ScriptedAdapter([TextDelta("ответ"), Done("stop")])
    monkeypatch.setattr("app.agent.loop.create_adapter", RecordingFactory({FIRST_URL: adapter}))

    assert await process_next("agent-worker", queues=("agent",)) is True

    turn = await read_turn(db_session, setup.turn_id)
    assert turn.status == TURN_SUCCEEDED
    db_session.expire_all()
    job = await db_session.get(Job, setup.job_id)
    assert job is not None
    assert job.status == STATUS_DONE
    assert (await read_messages(db_session, setup.session_id))[-1].content == "ответ"


async def _read_tool_calls(db_session: AsyncSession, session_id: uuid.UUID) -> list[AgentToolCall]:
    db_session.expire_all()
    result = await db_session.execute(
        select(AgentToolCall)
        .where(AgentToolCall.session_id == session_id)
        .order_by(AgentToolCall.seq)
    )
    return list(result.scalars().all())


async def _read_approvals(db_session: AsyncSession, session_id: uuid.UUID) -> list[Approval]:
    db_session.expire_all()
    result = await db_session.execute(select(Approval).where(Approval.session_id == session_id))
    return list(result.scalars().all())


async def _cancel_turn_now(turn_id: uuid.UUID) -> None:
    """Просит отмену хода из отдельной сессии: как это делает участник через API."""

    async with session_scope() as session:
        turn = await session.get(AgentTurn, turn_id)
        assert turn is not None
        await request_cancel(session, turn=turn)


async def test_turn_with_tool_call_continues_and_aggregates_usage(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Ход с тулзом: вызов, результат в контексте, продолжение и суммарный расход (D1)."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    adapter = ScriptedAdapter(
        [
            TextDelta("Читаю файл"),
            ToolCall(id="call_1", name="fs_read", arguments={"path": "a.txt"}),
            Usage(5, 1, 0),
            Done("tool_calls"),
        ],
        [TextDelta("Файл прочитан"), Usage(10, 5, 0), Done("stop")],
    )
    sandbox = FakeSandbox()
    factory = FakeExecutorFactory(
        [FakeTool(name="fs_read", result="содержимое файла")], sandbox=sandbox
    )

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        factory=RecordingFactory({FIRST_URL: adapter}),
        registry=factory.registry(),
        executor_factory=factory,
    )

    assert result == TURN_SUCCEEDED
    turn = await read_turn(db_session, setup.turn_id)
    assert turn.status == TURN_SUCCEEDED
    # Модель получила описания тулзов реестра хода.
    assert [tool.name for tool in adapter.requests[0].tools] == ["fs_read"]
    # Второй вызов модели видит вызов тулза и его результат.
    request = adapter.requests[1]
    assert [message.role for message in request.messages] == ["system", "user", "assistant", "tool"]
    call_block = request.messages[2].content[1]
    assert isinstance(call_block, ToolCallBlock)
    assert call_block.name == "fs_read"
    result_block = request.messages[3].content[0]
    assert isinstance(result_block, ToolResultBlock)
    assert result_block.content == "содержимое файла"

    messages = await read_messages(db_session, setup.session_id)
    assert [(item.role, item.content) for item in messages[:2]] == [
        (MESSAGE_ROLE_USER, "Привет"),
        (MESSAGE_ROLE_ASSISTANT, "Читаю файл"),
    ]
    assert messages[2].role == MESSAGE_ROLE_TOOL
    assert "содержимое файла" in messages[2].content
    assert messages[3].role == MESSAGE_ROLE_ASSISTANT
    assert messages[3].content == "Файл прочитан"

    calls = await _read_tool_calls(db_session, setup.session_id)
    assert len(calls) == 1
    assert calls[0].name == "fs_read"
    assert calls[0].status == TOOL_CALL_SUCCEEDED
    assert calls[0].result == "содержимое файла"
    assert calls[0].iteration == 1
    # Вызов идёт после сообщения ассистента в общей нумерации сессии.
    assert calls[0].seq == 3

    events = await read_stream_events(db_session, setup.session_id)
    assert [event.type for event in events] == [
        STREAM_TURN_STARTED,
        STREAM_DELTA,
        STREAM_TOOL_CALL_STARTED,
        STREAM_TOOL_CALL_COMPLETED,
        STREAM_DELTA,
        STREAM_TURN_COMPLETED,
    ]
    assert events[-1].data["tool_calls"] == 1
    assert events[-1].data["iterations"] == 2
    # Расход хода — сумма расходов двух вызовов модели.
    assert events[-1].data["input_tokens"] == 15
    assert events[-1].data["output_tokens"] == 6
    usage_events = await read_journal(db_session, event_type="agent.usage_recorded")
    assert len(usage_events) == 2
    # Песочница останавливается вместе с ходом (D5).
    assert sandbox.stopped is True


async def test_turn_without_tool_calls_finishes_after_one_model_call(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Ход без тулзов заканчивается одним вызовом модели (D1)."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    adapter = ScriptedAdapter([TextDelta("Ответ"), Usage(10, 5, 0), Done("stop")])
    factory = FakeExecutorFactory([FakeTool(name="fs_read")])

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        factory=RecordingFactory({FIRST_URL: adapter}),
        registry=factory.registry(),
        executor_factory=factory,
    )

    assert result == TURN_SUCCEEDED
    assert len(adapter.requests) == 1
    assert await _read_tool_calls(db_session, setup.session_id) == []
    events = await read_stream_events(db_session, setup.session_id)
    assert events[-1].data["tool_calls"] == 0
    assert events[-1].data["iterations"] == 1


async def test_tool_iteration_limit_fails_turn_and_keeps_text(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Превышение лимита итераций завершает ход отказом с сохранением текста (D1)."""

    monkeypatch.setattr(get_settings(), "agent_max_tool_iterations", 1)
    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    adapter = ScriptedAdapter(
        [
            TextDelta("Первый"),
            ToolCall(id="call_1", name="fs_read", arguments={}),
            Done("tool_calls"),
        ],
        [
            TextDelta("Второй"),
            ToolCall(id="call_2", name="fs_read", arguments={}),
            Done("tool_calls"),
        ],
    )
    factory = FakeExecutorFactory([FakeTool(name="fs_read", result="содержимое файла")])

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        factory=RecordingFactory({FIRST_URL: adapter}),
        registry=factory.registry(),
        executor_factory=factory,
    )

    assert result == TURN_FAILED
    turn = await read_turn(db_session, setup.turn_id)
    assert turn.error_code == "tool_iteration_limit"
    messages = await read_messages(db_session, setup.session_id)
    assert [(item.role, item.content) for item in messages[:2]] == [
        (MESSAGE_ROLE_USER, "Привет"),
        (MESSAGE_ROLE_ASSISTANT, "Первый"),
    ]
    assert messages[2].role == MESSAGE_ROLE_TOOL
    assert messages[3].role == MESSAGE_ROLE_ASSISTANT
    assert messages[3].content == "Второй"
    calls = await _read_tool_calls(db_session, setup.session_id)
    # Предел итераций: вызов второй итерации не исполняется.
    assert len(calls) == 1


async def test_cancellation_during_tool_call_cancels_turn(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отмена во время исполнения тулза останавливает ход и песочницу (D3)."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    adapter = ScriptedAdapter(
        [
            TextDelta("Запускаю"),
            ToolCall(id="call_1", name="shell_exec", arguments={"command": "ls"}),
            Done("tool_calls"),
        ]
    )
    sandbox = FakeSandbox()
    factory = FakeExecutorFactory(
        [FakeTool(name="shell_exec", result="вывод", delay=5.0)], sandbox=sandbox
    )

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
    await _cancel_turn_now(setup.turn_id)
    result = await task

    assert result == TURN_CANCELLED
    turn = await read_turn(db_session, setup.turn_id)
    assert turn.status == TURN_CANCELLED
    calls = await _read_tool_calls(db_session, setup.session_id)
    assert [call.status for call in calls] == [TOOL_CALL_CANCELLED]
    assert sandbox.stopped is True
    assert len(await read_journal(db_session, event_type="agent.turn_cancelled")) == 1


async def test_cancellation_during_approval_wait_cancels_turn(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Отмена во время ожидания подтверждения переводит запрос в отмену (D3, D4)."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    adapter = ScriptedAdapter(
        [
            TextDelta("Запускаю"),
            ToolCall(id="call_1", name="shell_exec", arguments={"command": "ls"}),
            Done("tool_calls"),
        ]
    )
    sandbox = FakeSandbox()
    factory = FakeExecutorFactory(
        [FakeTool(name="shell_exec", result="вывод", requires_approval=True)], sandbox=sandbox
    )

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
    await _cancel_turn_now(setup.turn_id)
    result = await task

    assert result == TURN_CANCELLED
    approvals = await _read_approvals(db_session, setup.session_id)
    assert [approval.status for approval in approvals] == [APPROVAL_CANCELLED]
    calls = await _read_tool_calls(db_session, setup.session_id)
    assert [call.status for call in calls] == [TOOL_CALL_CANCELLED]
    assert sandbox.stopped is True
    events = await read_stream_events(db_session, setup.session_id)
    assert STREAM_APPROVAL_REQUESTED in [event.type for event in events]


async def test_expired_approval_fails_turn_with_approval_timeout(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Истечение срока подтверждения завершает ход отказом approval_timeout (D4)."""

    monkeypatch.setattr(get_settings(), "agent_approval_timeout_seconds", 1)
    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    adapter = ScriptedAdapter(
        [
            TextDelta("Запускаю"),
            ToolCall(id="call_1", name="shell_exec", arguments={"command": "ls"}),
            Done("tool_calls"),
        ]
    )
    factory = FakeExecutorFactory(
        [FakeTool(name="shell_exec", result="вывод", requires_approval=True)]
    )

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        factory=RecordingFactory({FIRST_URL: adapter}),
        registry=factory.registry(),
        executor_factory=factory,
    )

    assert result == TURN_FAILED
    turn = await read_turn(db_session, setup.turn_id)
    assert turn.error_code == "approval_timeout"
    approvals = await _read_approvals(db_session, setup.session_id)
    assert [approval.status for approval in approvals] == [APPROVAL_EXPIRED]
    calls = await _read_tool_calls(db_session, setup.session_id)
    assert [call.status for call in calls] == [TOOL_CALL_FAILED]
    assert calls[0].error_code == "approval_timeout"
    failed = await read_journal(db_session, event_type="agent.turn_failed")
    assert failed[0].payload["error_code"] == "approval_timeout"
    assert len(await read_journal(db_session, event_type="approval.expired")) == 1


async def test_approval_deadline_does_not_exceed_turn_deadline(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Срок ожидания подтверждения не выходит за дедлайн хода (D4)."""

    monkeypatch.setattr(get_settings(), "agent_approval_timeout_seconds", 1)
    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    adapter = ScriptedAdapter(
        [
            TextDelta("Запускаю"),
            ToolCall(id="call_1", name="shell_exec", arguments={"command": "ls"}),
            Done("tool_calls"),
        ]
    )
    factory = FakeExecutorFactory(
        [FakeTool(name="shell_exec", result="вывод", requires_approval=True)]
    )

    await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        factory=RecordingFactory({FIRST_URL: adapter}),
        registry=factory.registry(),
        executor_factory=factory,
    )

    approvals = await _read_approvals(db_session, setup.session_id)
    expires_at = approvals[0].expires_at
    turn = await read_turn(db_session, setup.turn_id)
    assert turn.started_at is not None
    deadline = turn.started_at + timedelta(seconds=get_settings().agent_turn_timeout_seconds)
    assert expires_at <= deadline


async def test_turn_timeout_stops_sandbox_and_fails_turn(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Таймаут хода останавливает песочницу и завершает ход отказом (D1, D5)."""

    monkeypatch.setattr(get_settings(), "agent_turn_timeout_seconds", 0.5)
    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    adapter = ScriptedAdapter(
        [
            TextDelta("Запускаю"),
            ToolCall(id="call_1", name="shell_exec", arguments={"command": "ls"}),
            Done("tool_calls"),
        ]
    )
    sandbox = FakeSandbox()
    factory = FakeExecutorFactory(
        [FakeTool(name="shell_exec", result="вывод", delay=5.0)], sandbox=sandbox
    )

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        factory=RecordingFactory({FIRST_URL: adapter}),
        registry=factory.registry(),
        executor_factory=factory,
    )

    assert result == TURN_FAILED
    turn = await read_turn(db_session, setup.turn_id)
    assert turn.error_code == "turn_timeout"
    assert sandbox.stopped is True


async def test_unknown_tool_returns_error_to_model_and_turn_continues(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Вызов неизвестного тулза возвращает модели ошибку, а ход продолжается (D3)."""

    setup = await prepare_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        models=[ModelSpec(base_url=FIRST_URL, supports_tools=True)],
    )
    adapter = ScriptedAdapter(
        [
            ToolCall(id="call_1", name="shell_exec", arguments={"command": "ls"}),
            Done("tool_calls"),
        ],
        [TextDelta("Понял"), Done("stop")],
    )
    factory = FakeExecutorFactory([FakeTool(name="fs_read", result="содержимое файла")])

    result = await execute_turn(
        turn_id=setup.turn_id,
        job_id=setup.job_id,
        factory=RecordingFactory({FIRST_URL: adapter}),
        registry=factory.registry(),
        executor_factory=factory,
    )

    assert result == TURN_SUCCEEDED
    request = adapter.requests[1]
    result_block = request.messages[-1].content[0]
    assert isinstance(result_block, ToolResultBlock)
    assert result_block.is_error is True
    calls = await _read_tool_calls(db_session, setup.session_id)
    assert [call.error_code for call in calls] == ["tool_not_found"]
