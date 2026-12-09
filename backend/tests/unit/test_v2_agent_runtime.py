"""Unit-тесты Agent Runtime v2: транскрипт, компактизация, адаптеры, SSE (Tasks 6.1–6.4)."""

from __future__ import annotations

import json
import uuid
from decimal import Decimal

import httpx
import pytest
from app.agent.adapters import (
    Done,
    Message,
    ModelRequest,
    TextBlock,
    TextDelta,
    ThinkingBlock,
    ThinkingDelta,
    ToolCall,
    ToolCallBlock,
    ToolDefinition,
    ToolResultBlock,
    Usage,
    anthropic_endpoint,
    create_adapter,
)
from app.agent.context import (
    build_summary_input,
    collapse_old_tool_results,
    compaction_plan,
    estimate_text_tokens,
    estimate_tools_tokens,
    needs_compaction,
    rebuild_conversation,
    summarize_history,
    summarize_with_fallback,
)
from app.agent.errors import ProviderError, ProviderErrorCode
from app.agent.loop import Attempt, call_model
from app.agent.models import (
    MESSAGE_ROLE_ASSISTANT,
    MESSAGE_ROLE_SUMMARY,
    MESSAGE_ROLE_TOOL,
    MESSAGE_ROLE_USER,
    AgentMessage,
)
from app.agent.sse import MAX_SSE_LINE_BYTES, iter_sse_frames
from app.agent.transcript import deserialize_blocks, sanitize_transcript, serialize_blocks
from app.agent.usage import calculate_cost
from app.tools.contracts import TOOL_CALL_SUCCEEDED, TOOL_KIND_BUILTIN
from app.tools.models import AgentToolCall

from tests.adapter_helpers import API_KEY, BASE_URL, collect, request, stream_handler
from tests.agent_helpers import Fail, RecordingFactory, ScriptedAdapter, resolved_model


def _msg(
    role: str, content: str, seq: int, *, covers_through_seq: int | None = None
) -> AgentMessage:
    return AgentMessage(
        session_id=uuid.uuid4(),
        role=role,
        content=content,
        seq=seq,
        covers_through_seq=covers_through_seq,
    )


def _call(seq: int, name: str = "read_file", result: str = "ok") -> AgentToolCall:
    return AgentToolCall(
        session_id=uuid.uuid4(),
        turn_id=uuid.uuid4(),
        seq=seq,
        iteration=1,
        position=1,
        provider_call_id=f"call_{seq}",
        name=name,
        kind=TOOL_KIND_BUILTIN,
        arguments={"path": "a.py"},
        status=TOOL_CALL_SUCCEEDED,
        result=result,
        is_error=False,
    )


# --- Task 6.1: Transcript & Sanitizer ---


def test_blocks_serialize_and_deserialize_roundtrip() -> None:
    blocks = (
        ThinkingBlock(thinking="Шаг 1", signature="sig_abc"),
        TextBlock(text="Читаю файл"),
        ToolCallBlock(id="call_1", name="read_file", arguments={"path": "x.py"}, execution_id="e1"),
        ToolResultBlock(
            tool_call_id="call_1",
            content="line 1",
            is_error=True,
            error_code="tool_failed",
            execution_id="e1",
            truncated=True,
        ),
    )

    raw = serialize_blocks(blocks)
    restored = deserialize_blocks(raw)

    assert len(restored) == 4
    assert isinstance(restored[0], ThinkingBlock)
    assert restored[0].signature == "sig_abc"
    assert isinstance(restored[1], TextBlock)
    assert restored[1].text == "Читаю файл"
    assert isinstance(restored[2], ToolCallBlock)
    assert restored[2].id == "call_1"
    assert isinstance(restored[3], ToolResultBlock)
    assert restored[3].is_error is True
    assert restored[3].error_code == "tool_failed"
    assert restored[3].truncated is True


def test_sanitize_transcript_openai_synthesizes_interrupted_tool_results() -> None:
    """Прерванный ход OpenAI: для незакрытых `tool_use` синтезируется `tool_interrupted`."""

    messages = (
        Message.text("system", "sys"),
        Message.text("user", "Почини баг"),
        Message(
            role="assistant",
            content=(
                TextBlock("Запускаю два тулза"),
                ToolCallBlock(id="call_a", name="read_file", arguments={"path": "a.py"}),
                ToolCallBlock(id="call_b", name="read_file", arguments={"path": "b.py"}),
            ),
        ),
        # Только call_a успел завершиться до падения воркера; call_b остался без результата.
        Message(
            role="tool",
            content=(ToolResultBlock(tool_call_id="call_a", content="a content"),),
        ),
        Message.text("user", "Продолжай"),
    )

    sanitized = sanitize_transcript(messages, provider_type="openai_compatible")

    assert [m.role for m in sanitized] == ["system", "user", "assistant", "tool", "user"]
    tool_blocks = [b for b in sanitized[3].content if isinstance(b, ToolResultBlock)]
    assert [b.tool_call_id for b in tool_blocks] == ["call_a", "call_b"]
    assert tool_blocks[1].is_error is True
    assert tool_blocks[1].error_code == "tool_interrupted"


def test_sanitize_transcript_anthropic_merges_roles_drops_orphans_and_preserves_thinking() -> None:
    """Прерванный ход Anthropic: ведущий user, парность tool_use/tool_result, склейка user."""

    messages = (
        Message.text("system", "sys"),
        # Начинается с assistant (например после усечения) + прерванный tool_use без результата.
        Message(
            role="assistant",
            content=(
                ThinkingBlock(thinking="Думаю", signature="sig1"),
                ToolCallBlock(id="toolu_1", name="grep_search", arguments={"pattern": "foo"}),
            ),
        ),
        # Сиротский tool_result, не привязанный ни к одному tool_use.
        Message(
            role="tool",
            content=(ToolResultBlock(tool_call_id="toolu_orphan", content="stale"),),
        ),
        Message.text("user", "Как дела?"),
    )

    sanitized = sanitize_transcript(messages, provider_type="anthropic")

    # system, синтезированный ведущий user, assistant (с thinking + tool_use),
    # объединённый user (синтетический tool_result + "Как дела?").
    assert [m.role for m in sanitized] == ["system", "user", "assistant", "user"]
    assert isinstance(sanitized[2].content[0], ThinkingBlock)
    assert sanitized[2].content[0].signature == "sig1"
    # В объединённом user-сообщении есть синтезированный tool_result для toolu_1, но нет orphan.
    result_blocks = [b for b in sanitized[3].content if isinstance(b, ToolResultBlock)]
    assert [b.tool_call_id for b in result_blocks] == ["toolu_1"]
    assert result_blocks[0].error_code == "tool_interrupted"


# --- Task 6.2: Multi-tier Mid-turn Compaction ---


def test_cyrillic_token_estimate_is_higher_than_ascii_and_accounts_for_tools() -> None:
    ascii_tokens = estimate_text_tokens("a" * 100)
    cyrillic_tokens = estimate_text_tokens("а" * 100)
    assert cyrillic_tokens > ascii_tokens * 2

    tools = (
        ToolDefinition(
            name="read_file",
            description="Читает файл построчно с нумерацией строк",
            parameters={
                "type": "object",
                "properties": {"path": {"type": "string"}, "offset_line": {"type": "integer"}},
                "required": ["path"],
            },
        ),
    )
    assert estimate_tools_tokens(tools) > 20

    conv = rebuild_conversation(
        system_prompt="sys",
        summary=_msg(MESSAGE_ROLE_SUMMARY, "s", 1, covers_through_seq=1),
        history=[_msg(MESSAGE_ROLE_USER, "ok", 2)],
    )
    assert (
        needs_compaction(
            conv, context_window=400, threshold=0.8, tools=tools, max_output_tokens=100
        )
        is False
    )
    # Калибровка по реальному usage от провайдера заставляет сжать контекст даже при малой оценке.
    assert (
        needs_compaction(
            conv,
            context_window=400,
            threshold=0.8,
            max_output_tokens=100,
            last_input_tokens=260,
        )
        is True
    )


def test_layer1_collapse_old_tool_results_keeps_recent_intact() -> None:
    messages = (
        Message.text("system", "sys"),
        Message.text("user", "step 1"),
        Message(
            role="assistant", content=(ToolCallBlock(id="c1", name="read_file", arguments={}),)
        ),
        Message(
            role="tool",
            content=(ToolResultBlock(tool_call_id="c1", name="read_file", content="X" * 2000),),
        ),
        Message.text("user", "step 2"),
        Message(
            role="assistant", content=(ToolCallBlock(id="c2", name="read_file", arguments={}),)
        ),
        Message(
            role="tool",
            content=(ToolResultBlock(tool_call_id="c2", name="read_file", content="Y" * 2000),),
        ),
    )
    conv = rebuild_conversation(
        system_prompt="sys",
        summary=_msg(MESSAGE_ROLE_SUMMARY, "s", 0, covers_through_seq=0),
        history=[],
    )
    from app.agent.context import Conversation

    full_conv = Conversation(messages=messages, history=conv.history, summary=None)
    collapsed, changed = collapse_old_tool_results(full_conv, keep_recent_groups=2)

    assert changed is True
    old_res = collapsed.messages[3].content[0]
    recent_res = collapsed.messages[6].content[0]
    assert isinstance(old_res, ToolResultBlock)
    assert isinstance(recent_res, ToolResultBlock)
    assert "[tool_result collapsed: read_file, 2000 chars" in old_res.content
    assert recent_res.content == "Y" * 2000


def test_atomic_compaction_plan_never_splits_tool_pair_and_rolling_summary_includes_previous() -> (
    None
):
    prev_summary = _msg(
        MESSAGE_ROLE_SUMMARY, "Предыдущий факт: БД Postgres 16", 1, covers_through_seq=1
    )
    history = [
        _msg(MESSAGE_ROLE_USER, "Первая задача", 2),
        _msg(MESSAGE_ROLE_ASSISTANT, "Читаю", 3),
        _msg(MESSAGE_ROLE_TOOL, "[]", 5),
        _msg(MESSAGE_ROLE_USER, "Последний вопрос", 6),
    ]
    calls = (_call(seq=4),)
    conv = rebuild_conversation(
        system_prompt="sys", summary=prev_summary, history=history, tool_calls=calls
    )

    plan = compaction_plan(conv, keep=2)
    # Атомарная группа (assistant 3 + tool 5) остаётся целиком в kept, в old уходит только user 2.
    assert [m.seq for m in plan.messages] == [2]
    assert plan.kept_messages == 3

    summary_input = build_summary_input(
        plan.messages, plan.tool_calls, previous_summary=prev_summary
    )
    assert "Предыдущий факт: БД Postgres 16" in summary_input[0].content[0].text  # type: ignore[union-attr]


async def test_summarize_history_chunks_large_input_and_falls_back_across_chain() -> None:
    first = resolved_model(
        base_url="https://first.example.com/v1", model_id="m1", context_window=200
    )
    second = resolved_model(
        base_url="https://second.example.com/v1", model_id="m2", context_window=200
    )
    failing_adapter = ScriptedAdapter([Fail(ProviderError(ProviderErrorCode.UNAVAILABLE))])
    chunked_adapter = ScriptedAdapter(
        [TextDelta("Часть 1"), Usage(40, 10, 0), Done("stop")],
        [TextDelta("Итоговая сводка 1+2"), Usage(50, 15, 0), Done("stop")],
    )
    adapters = {first.provider.base_url: failing_adapter, second.provider.base_url: chunked_adapter}
    big_messages = [Message.text("user", "word " * 120), Message.text("user", "more " * 120)]

    used, text, usage, _served = await summarize_with_fallback(
        chain=[first, second],
        messages=big_messages,
        build_adapter_fn=lambda res: adapters[res.provider.base_url],
    )

    assert used.model.model_id == "m2"
    assert text == "Итоговая сводка 1+2"
    assert len(chunked_adapter.requests) == 2
    assert usage == Usage(input_tokens=90, output_tokens=25, cached_tokens=0)

    # Прямая проверка chunking в summarize_history.
    single = ScriptedAdapter(
        [TextDelta("p1"), Done("stop")],
        [TextDelta("p2"), Done("stop")],
    )
    out, _, _ = await summarize_history(adapter=single, model=second.model, messages=big_messages)
    assert out == "p2"


# --- Task 6.3: Adapters v2 ---


def test_anthropic_endpoint_normalizes_v1_suffix() -> None:
    assert (
        anthropic_endpoint("https://api.anthropic.com", "messages")
        == "https://api.anthropic.com/v1/messages"
    )
    assert (
        anthropic_endpoint("https://api.anthropic.com/v1", "messages")
        == "https://api.anthropic.com/v1/messages"
    )
    assert (
        anthropic_endpoint("https://api.anthropic.com/v1/", "messages")
        == "https://api.anthropic.com/v1/messages"
    )
    assert (
        anthropic_endpoint("https://gw.example.com/proxy/v1", "models")
        == "https://gw.example.com/proxy/v1/models"
    )


async def test_openai_dialect_reasoning_id_fallback_and_malformed_json_recovery() -> None:
    sse_body = (
        b'data: {"model":"o3-mini","choices":[{"delta":{"reasoning_content":"think 1"}}]}\n\n'
        b'data: {"choices":[{"delta":{"tool_calls":[{"id":"call_b",'
        b'"function":{"name":"edit_file","arguments":"{\\"path\\": "}}]}}]}\n\n'
        b'data: {"choices":[{"delta":{"tool_calls":[{"id":"call_b",'
        b'"function":{"arguments":"UNCLOSED_JSON"}}]}}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"done"},"finish_reason":"tool_calls"}]}\n\n'
        b'data: {"choices":[],"usage":{"prompt_tokens":100,"completion_tokens":50,'
        b'"completion_tokens_details":{"reasoning_tokens":30}}}\n\n'
        b"data: [DONE]\n\n"
    )
    captured: list[httpx.Request] = []
    adapter_instance = create_adapter(
        "openai_compatible",
        base_url=BASE_URL,
        api_key=API_KEY,
        timeout_seconds=10.0,
        transport=httpx.MockTransport(stream_handler(sse_body, captured=captured)),
        extra_headers={"x-tenant": "berry"},
    )
    req = ModelRequest(
        model="o3-mini",
        messages=(Message.text("user", "hi"),),
        max_output_tokens=2048,
        temperature=0.7,
        max_tokens_param="max_completion_tokens",
        supports_temperature=False,
        supports_stream_options=False,
    )

    events = await collect(adapter_instance, req)

    sent_body = json.loads(captured[0].read())
    assert sent_body["max_completion_tokens"] == 2048
    assert "max_tokens" not in sent_body
    assert "temperature" not in sent_body
    assert "stream_options" not in sent_body
    assert captured[0].headers["x-tenant"] == "berry"

    thinking = [e for e in events if isinstance(e, ThinkingDelta)]
    assert [t.thinking for t in thinking] == ["think 1"]
    call = next(e for e in events if isinstance(e, ToolCall))
    assert call.id == "call_b"
    assert call.arguments_error is not None
    assert call.raw_arguments == '{"path": UNCLOSED_JSON'
    usage = next(e for e in events if isinstance(e, Usage))
    assert usage.reasoning_tokens == 30


async def test_anthropic_thinking_and_incomplete_stream_detection() -> None:
    # Преждевременный EOF без message_stop -> INCOMPLETE_STREAM.
    truncated = (
        b"event: message_start\n"
        b'data: {"type":"message_start","message":{"usage":{"input_tokens":5}}}\n\n'
        b"event: content_block_delta\n"
        b'data: {"type":"content_block_delta","index":0,'
        b'"delta":{"type":"text_delta","text":"hi"}}\n\n'
    )
    inst = create_adapter(
        "anthropic",
        base_url="https://api.anthropic.com/v1",
        api_key=API_KEY,
        timeout_seconds=10.0,
        transport=httpx.MockTransport(stream_handler(truncated)),
    )
    with pytest.raises(ProviderError) as exc_info:
        await collect(inst, request())
    assert exc_info.value.code == ProviderErrorCode.INCOMPLETE_STREAM

    # Полноценный поток с thinking_delta + signature_delta + message_stop.
    full = (
        b"event: message_start\n"
        b'data: {"type":"message_start","message":'
        b'{"usage":{"input_tokens":10,"cache_creation_input_tokens":40}}}\n\n'
        b"event: content_block_start\n"
        b'data: {"type":"content_block_start","index":0,'
        b'"content_block":{"type":"thinking","thinking":""}}\n\n'
        b"event: content_block_delta\n"
        b'data: {"type":"content_block_delta","index":0,'
        b'"delta":{"type":"thinking_delta","thinking":"step"}}\n\n'
        b"event: content_block_delta\n"
        b'data: {"type":"content_block_delta","index":0,'
        b'"delta":{"type":"signature_delta","signature":"sig42"}}\n\n'
        b"event: message_delta\n"
        b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
        b'"usage":{"output_tokens":12}}\n\n'
        b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
    )
    inst_ok = create_adapter(
        "anthropic",
        base_url="https://api.anthropic.com/v1",
        api_key=API_KEY,
        timeout_seconds=10.0,
        transport=httpx.MockTransport(stream_handler(full)),
    )
    events = await collect(inst_ok, request())
    thinking = [e for e in events if isinstance(e, ThinkingDelta)]
    assert any(t.thinking == "step" for t in thinking)
    assert any(t.signature == "sig42" for t in thinking)
    usage = next(e for e in events if isinstance(e, Usage))
    assert usage.cache_creation_tokens == 40
    assert usage.input_tokens == 50


async def test_openai_premature_eof_and_content_filter_and_retries_with_retry_after() -> None:
    # 1. Premature EOF без [DONE] -> INCOMPLETE_STREAM.
    no_done = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
    inst_eof = create_adapter(
        "openai_compatible",
        base_url=BASE_URL,
        api_key=API_KEY,
        timeout_seconds=10.0,
        transport=httpx.MockTransport(stream_handler(no_done)),
    )
    with pytest.raises(ProviderError) as eof_exc:
        await collect(inst_eof, request())
    assert eof_exc.value.code == ProviderErrorCode.INCOMPLETE_STREAM

    # 2. content_filter -> PROTOCOL error.
    filtered = (
        b'data: {"choices":[{"delta":{},"finish_reason":"content_filter"}]}\n\ndata: [DONE]\n\n'
    )
    inst_filter = create_adapter(
        "openai_compatible",
        base_url=BASE_URL,
        api_key=API_KEY,
        timeout_seconds=10.0,
        transport=httpx.MockTransport(stream_handler(filtered)),
    )
    with pytest.raises(ProviderError) as filter_exc:
        await collect(inst_filter, request())
    assert filter_exc.value.code == ProviderErrorCode.PROTOCOL

    # 3. 429 + Retry-After: 0 -> ретраится и успешно завершается!
    calls = 0

    def retry_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": "0", "content-type": "application/json"},
                content=b'{"error":{"message":"rate limit"}}',
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=(
                b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
                b"data: [DONE]\n\n"
            ),
        )

    inst_retry = create_adapter(
        "openai_compatible",
        base_url=BASE_URL,
        api_key=API_KEY,
        timeout_seconds=10.0,
        transport=httpx.MockTransport(retry_handler),
        max_retries=2,
    )
    events = await collect(inst_retry, request())
    assert calls == 2
    assert [e.text for e in events if isinstance(e, TextDelta)] == ["ok"]


async def test_sse_bounded_buffer_rejects_oversized_line() -> None:
    async def oversized() -> object:
        yield b"data: " + (b"x" * (MAX_SSE_LINE_BYTES + 1024)) + b"\n\n"

    with pytest.raises(ProviderError) as exc_info:
        async for _ in iter_sse_frames(oversized()):  # type: ignore[arg-type]
            pass
    assert exc_info.value.code == ProviderErrorCode.PROTOCOL


async def test_loop_does_not_fallback_on_400_bad_request() -> None:
    first = resolved_model(base_url="https://first.example.com/v1", model_id="first")
    second = resolved_model(base_url="https://second.example.com/v1", model_id="second")
    factory = RecordingFactory(
        {
            first.provider.base_url: ScriptedAdapter(
                [Fail(ProviderError(ProviderErrorCode.BAD_REQUEST))]
            ),
            second.provider.base_url: ScriptedAdapter([TextDelta("не должно"), Done("stop")]),
        }
    )
    attempts: list[Attempt] = []
    with pytest.raises(ProviderError) as exc_info:
        async for _ in call_model(
            chain=[first, second],
            messages=(Message.text("user", "hi"),),
            on_attempt=attempts.append,
            factory=factory,
        ):
            pass
    assert exc_info.value.code == ProviderErrorCode.BAD_REQUEST
    assert len(attempts) == 1
    assert factory.adapters[second.provider.base_url].requests == []


# --- Task 6.4: Exact Decimal billing with cache_creation & reasoning ---


def test_calculate_cost_bills_cache_creation_and_reasoning_accurately() -> None:
    resolved = resolved_model(
        input_price=Decimal("3"),
        output_price=Decimal("15"),
        cached_price=Decimal("0.3"),
    )
    model = resolved.model
    model.cache_creation_price_per_million = Decimal("3.75")
    model.reasoning_price_per_million = Decimal("20")

    # input=1000: 200 cache_read + 300 cache_create + 500 fresh
    # output=500: 200 reasoning + 300 regular
    usage = Usage(
        input_tokens=1000,
        output_tokens=500,
        cached_tokens=200,
        cache_creation_tokens=300,
        reasoning_tokens=200,
    )
    cost = calculate_cost(model, usage)
    assert cost is not None
    # fresh: 500 * 3 = 1500
    # cache_read: 200 * 0.3 = 60
    # cache_create: 300 * 3.75 = 1125
    # regular_output: 300 * 15 = 4500
    # reasoning: 200 * 20 = 4000
    # sum = 11185 / 1_000_000 = 0.011185 USD
    assert cost.amount == Decimal("0.011185")
    assert cost.currency == "USD"
