"""Адаптер openai_compatible: поток, usage, вызов тулзов и обычный вызов."""

from __future__ import annotations

import json

import httpx
import pytest
from app.agent.adapters import (
    Done,
    Message,
    ServedModel,
    TextBlock,
    TextDelta,
    ToolCall,
    ToolCallBlock,
    ToolDefinition,
    ToolResultBlock,
    Usage,
    create_adapter,
)
from app.agent.errors import ProviderError, ProviderErrorCode

from tests.adapter_helpers import (
    API_KEY,
    BASE_URL,
    adapter,
    collect,
    fixture,
    json_handler,
    request,
    stream_handler,
)


async def test_stream_yields_text_usage_and_done() -> None:
    events = await collect(
        adapter("openai_compatible", stream_handler(fixture("openai_stream.sse"))), request()
    )

    assert [event.text for event in events if isinstance(event, TextDelta)] == ["Привет", ", мир"]
    usage = next(event for event in events if isinstance(event, Usage))
    assert (usage.input_tokens, usage.output_tokens, usage.cached_tokens) == (1200, 300, 100)
    assert next(event for event in events if isinstance(event, Done)).finish_reason == "tool_calls"


async def test_stream_reports_model_that_answered() -> None:
    events = await collect(
        adapter("openai_compatible", stream_handler(fixture("openai_stream.sse"))), request()
    )

    # Шлюз мог обслужить другую модель: в ответе он сообщает, кто ответил (D15).
    assert [event.model for event in events if isinstance(event, ServedModel)] == ["gpt-4o-mini"]


async def test_non_stream_reports_model_that_answered() -> None:
    events = await collect(
        adapter("openai_compatible", json_handler(fixture("openai_response.json"))),
        request(stream=False),
    )

    assert [event.model for event in events if isinstance(event, ServedModel)] == ["gpt-4o-mini"]


async def test_response_without_model_does_not_report_served_model() -> None:
    body = json.dumps(
        {"id": "chatcmpl-1", "choices": [{"message": {"role": "assistant", "content": "Привет"}}]}
    ).encode()
    events = await collect(adapter("openai_compatible", json_handler(body)), request(stream=False))

    assert not [event for event in events if isinstance(event, ServedModel)]


async def test_tool_call_is_assembled_from_fragments() -> None:
    events = await collect(
        adapter("openai_compatible", stream_handler(fixture("openai_stream.sse"))), request()
    )

    calls = [event for event in events if isinstance(event, ToolCall)]
    assert len(calls) == 1
    assert (calls[0].id, calls[0].name, calls[0].arguments) == ("call_1", "search", {"q": "berry"})


async def test_frames_split_across_network_chunks() -> None:
    events = await collect(
        adapter("openai_compatible", stream_handler(fixture("openai_stream.sse"), chunk_size=7)),
        request(),
    )

    assert [event.text for event in events if isinstance(event, TextDelta)] == ["Привет", ", мир"]
    assert any(isinstance(event, Usage) for event in events)


_EMPTY_DONE = b"data: [DONE]\n\n"


async def test_request_is_built_for_openai() -> None:
    captured: list[httpx.Request] = []
    instance = adapter("openai_compatible", stream_handler(_EMPTY_DONE, captured=captured))
    await collect(
        instance,
        request(
            temperature=0.2,
            tools=(
                ToolDefinition(name="search", description="Поиск", parameters={"type": "object"}),
            ),
        ),
    )

    sent = captured[0]
    assert sent.method == "POST"
    assert str(sent.url) == f"{BASE_URL}/chat/completions"
    assert sent.headers["authorization"] == f"Bearer {API_KEY}"
    body = json.loads(sent.read())
    assert body["model"] == "gpt-4o-mini"
    assert body["max_tokens"] == 4096
    assert body["stream"] is True
    assert body["stream_options"] == {"include_usage": True}
    assert body["temperature"] == 0.2
    assert body["messages"] == [
        {"role": "system", "content": "Ты помощник"},
        {"role": "user", "content": "Привет"},
    ]
    assert body["tools"] == [
        {
            "type": "function",
            "function": {
                "name": "search",
                "description": "Поиск",
                "parameters": {"type": "object"},
            },
        }
    ]


async def test_non_stream_call_returns_single_delta() -> None:
    events = await collect(
        adapter("openai_compatible", json_handler(fixture("openai_response.json"))),
        request(stream=False),
    )

    assert [event.text for event in events if isinstance(event, TextDelta)] == ["Привет, мир"]
    call = next(event for event in events if isinstance(event, ToolCall))
    assert call.arguments == {"q": "berry"}
    assert next(event for event in events if isinstance(event, Usage)).cached_tokens == 100
    assert events[-1] == Done(finish_reason="tool_calls")


async def test_tool_call_and_result_are_sent_in_openai_format() -> None:
    captured: list[httpx.Request] = []
    instance = adapter("openai_compatible", stream_handler(_EMPTY_DONE, captured=captured))
    await collect(
        instance,
        request(
            messages=(
                Message.text("user", "Найди"),
                Message(
                    role="assistant",
                    content=(
                        TextBlock("Готово"),
                        ToolCallBlock(id="call_1", name="search", arguments={"q": "berry"}),
                    ),
                ),
                Message(
                    role="tool", content=(ToolResultBlock(tool_call_id="call_1", content="Ответ"),)
                ),
            )
        ),
    )

    body = json.loads(captured[0].read())
    assistant = body["messages"][1]
    assert assistant["content"] == "Готово"
    assert assistant["tool_calls"] == [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "search", "arguments": '{"q": "berry"}'},
        }
    ]
    assert body["messages"][2] == {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": "Ответ",
    }


async def test_invalid_json_frame_is_protocol_error() -> None:
    instance = adapter("openai_compatible", stream_handler(b"data: not-json\n\n"))

    with pytest.raises(ProviderError) as exc_info:
        await collect(instance, request())

    assert exc_info.value.code == ProviderErrorCode.PROTOCOL


async def test_error_frame_raises_provider_error() -> None:
    body = b'data: {"error": {"message": "maximum context length is 8192 tokens"}}\n\n'
    instance = adapter("openai_compatible", stream_handler(body))

    with pytest.raises(ProviderError) as exc_info:
        await collect(instance, request())

    assert exc_info.value.code == ProviderErrorCode.CONTEXT_TOO_LARGE


async def test_reading_stops_after_done_frame() -> None:
    extra = 'data: {"choices": [{"delta": {"content": "лишнее"}}]}\n\n'.encode()
    instance = adapter("openai_compatible", stream_handler(fixture("openai_stream.sse") + extra))

    events = await collect(instance, request())

    assert [event.text for event in events if isinstance(event, TextDelta)] == ["Привет", ", мир"]


async def test_session_header_is_sent_with_session_id() -> None:
    """Глобальный `x-opencode-session` удалён в v2; заголовки задаются через `extra_headers`."""

    captured: list[httpx.Request] = []
    instance = create_adapter(
        "openai_compatible",
        base_url=BASE_URL,
        api_key=API_KEY,
        timeout_seconds=10.0,
        transport=httpx.MockTransport(stream_handler(_EMPTY_DONE, captured=captured)),
        extra_headers={"x-custom-gateway": "berry-v2"},
    )

    await collect(instance, request(session_id="session-1"))

    assert captured[0].headers["x-custom-gateway"] == "berry-v2"
    assert "x-opencode-session" not in captured[0].headers


async def test_session_header_is_absent_without_session_id() -> None:
    captured: list[httpx.Request] = []
    instance = adapter("openai_compatible", stream_handler(_EMPTY_DONE, captured=captured))

    await collect(instance, request())

    assert "x-opencode-session" not in captured[0].headers
