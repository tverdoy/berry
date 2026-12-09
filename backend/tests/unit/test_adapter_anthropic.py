"""Адаптер anthropic: system, max_tokens, поток, cache_control, usage и вызов тулзов."""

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


async def test_stream_yields_text_tool_call_usage_and_done() -> None:
    events = await collect(
        adapter("anthropic", stream_handler(fixture("anthropic_stream.sse"))), request()
    )

    assert [event.text for event in events if isinstance(event, TextDelta)] == ["Привет", ", мир"]
    call = next(event for event in events if isinstance(event, ToolCall))
    assert (call.id, call.name, call.arguments) == ("toolu_1", "search", {"q": "berry"})
    usage = next(event for event in events if isinstance(event, Usage))
    # Кэшированные токены входят в `input_tokens`: 1200 + 100 прочитанных из кэша.
    assert (usage.input_tokens, usage.output_tokens, usage.cached_tokens) == (1300, 300, 100)
    assert events[-1] == Done(finish_reason="tool_use")


async def test_stream_reports_model_that_answered() -> None:
    events = await collect(
        adapter("anthropic", stream_handler(fixture("anthropic_stream.sse"))), request()
    )

    assert [event.model for event in events if isinstance(event, ServedModel)] == [
        "claude-sonnet-4"
    ]


async def test_non_stream_reports_model_that_answered() -> None:
    events = await collect(
        adapter("anthropic", json_handler(fixture("anthropic_response.json"))),
        request(stream=False),
    )

    assert [event.model for event in events if isinstance(event, ServedModel)] == [
        "claude-sonnet-4"
    ]


async def test_response_without_model_does_not_report_served_model() -> None:
    body = json.dumps(
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "Привет"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 2},
        }
    ).encode()
    events = await collect(adapter("anthropic", json_handler(body)), request(stream=False))

    assert not [event for event in events if isinstance(event, ServedModel)]


async def test_frames_split_across_network_chunks() -> None:
    events = await collect(
        adapter("anthropic", stream_handler(fixture("anthropic_stream.sse"), chunk_size=9)),
        request(),
    )

    assert [event.text for event in events if isinstance(event, TextDelta)] == ["Привет", ", мир"]
    assert next(event for event in events if isinstance(event, Usage)).cached_tokens == 100


_EMPTY_STOP = b'event: message_stop\ndata: {"type": "message_stop"}\n\n'


async def test_request_separates_system_and_sets_max_tokens() -> None:
    captured: list[httpx.Request] = []
    instance = adapter("anthropic", stream_handler(_EMPTY_STOP, captured=captured))
    await collect(instance, request())

    sent = captured[0]
    assert sent.method == "POST"
    # BASE_URL уже заканчивается на `/v1`: нормализация исключает `/v1/v1/messages`.
    assert str(sent.url) == "https://api.example.com/v1/messages"
    assert sent.headers["x-api-key"] == API_KEY
    assert sent.headers["anthropic-version"] == "2023-06-01"
    body = json.loads(sent.read())
    assert body["model"] == "gpt-4o-mini"
    assert body["max_tokens"] == 4096
    assert body["stream"] is True
    assert body["system"] == [{"type": "text", "text": "Ты помощник"}]
    # Системный промпт не дублируется в сообщениях.
    assert [message["role"] for message in body["messages"]] == ["user"]
    assert "cache_control" not in json.dumps(body, ensure_ascii=False)


async def test_cache_control_is_added_for_prompt_caching() -> None:
    captured: list[httpx.Request] = []
    instance = adapter("anthropic", stream_handler(_EMPTY_STOP, captured=captured))

    await collect(instance, request(prompt_caching=True))

    body = json.loads(captured[0].read())
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
    # Кэшируется префикс диалога: последний блок последнего сообщения.
    assert body["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    assert json.dumps(body, ensure_ascii=False).count("cache_control") == 2


async def test_tools_and_tool_results_are_sent_in_anthropic_format() -> None:
    captured: list[httpx.Request] = []
    instance = adapter("anthropic", stream_handler(_EMPTY_STOP, captured=captured))
    await collect(
        instance,
        request(
            tools=(
                ToolDefinition(name="search", description="Поиск", parameters={"type": "object"}),
            ),
            messages=(
                Message.text("user", "Найди"),
                Message(
                    role="assistant",
                    content=(
                        TextBlock("Готово"),
                        ToolCallBlock(id="toolu_1", name="search", arguments={"q": "berry"}),
                    ),
                ),
                Message(
                    role="tool",
                    content=(
                        ToolResultBlock(tool_call_id="toolu_1", content="Ответ", is_error=True),
                    ),
                ),
            ),
        ),
    )

    body = json.loads(captured[0].read())
    assert body["tools"] == [
        {"name": "search", "description": "Поиск", "input_schema": {"type": "object"}}
    ]
    assistant = body["messages"][1]
    assert assistant["role"] == "assistant"
    assert assistant["content"][1] == {
        "type": "tool_use",
        "id": "toolu_1",
        "name": "search",
        "input": {"q": "berry"},
    }
    # Результат тулза уходит в сообщении роли user.
    result_message = body["messages"][2]
    assert result_message["role"] == "user"
    assert result_message["content"][0] == {
        "type": "tool_result",
        "tool_use_id": "toolu_1",
        "content": "Ответ",
        "is_error": True,
    }


async def test_non_stream_call_returns_single_delta() -> None:
    events = await collect(
        adapter("anthropic", json_handler(fixture("anthropic_response.json"))),
        request(stream=False),
    )

    assert [event.text for event in events if isinstance(event, TextDelta)] == ["Привет, мир"]
    call = next(event for event in events if isinstance(event, ToolCall))
    assert call.arguments == {"q": "berry"}
    usage = next(event for event in events if isinstance(event, Usage))
    assert (usage.input_tokens, usage.output_tokens, usage.cached_tokens) == (1300, 300, 100)
    assert events[-1] == Done(finish_reason="tool_use")


async def test_cache_tokens_are_included_in_input() -> None:
    body = (
        b'{"type":"message","content":[],"stop_reason":"end_turn",'
        b'"usage":{"input_tokens":10,"cache_creation_input_tokens":500,'
        b'"cache_read_input_tokens":200,"output_tokens":7}}'
    )
    events = await collect(adapter("anthropic", json_handler(body)), request(stream=False))

    usage = next(event for event in events if isinstance(event, Usage))
    # 10 обычных + 500 записанных в кэш + 200 прочитанных из кэша.
    assert (usage.input_tokens, usage.output_tokens, usage.cached_tokens) == (710, 7, 200)


@pytest.mark.parametrize(
    ("error_type", "code"),
    [
        ("authentication_error", ProviderErrorCode.AUTH),
        ("rate_limit_error", ProviderErrorCode.RATE_LIMITED),
        ("overloaded_error", ProviderErrorCode.UNAVAILABLE),
        ("invalid_request_error", ProviderErrorCode.BAD_REQUEST),
        ("timeout_error", ProviderErrorCode.TIMEOUT),
        ("unknown_error", ProviderErrorCode.PROTOCOL),
    ],
)
async def test_error_event_is_mapped_to_code(error_type: str, code: ProviderErrorCode) -> None:
    body = (
        "event: error\n"
        f'data: {{"type": "error", "error": {{"type": "{error_type}", "message": "отказ"}}}}'
        "\n\n"
    ).encode()
    instance = adapter("anthropic", stream_handler(body))

    with pytest.raises(ProviderError) as exc_info:
        await collect(instance, request())

    assert exc_info.value.code == code
    assert "отказ" not in str(exc_info.value)


async def test_session_header_is_sent_with_session_id() -> None:
    """Глобальный `x-opencode-session` удалён в v2; заголовки задаются через `extra_headers`."""

    captured: list[httpx.Request] = []
    instance = create_adapter(
        "anthropic",
        base_url=BASE_URL,
        api_key=API_KEY,
        timeout_seconds=10.0,
        transport=httpx.MockTransport(stream_handler(_EMPTY_STOP, captured=captured)),
        extra_headers={"x-custom-gateway": "berry-v2"},
    )

    await collect(instance, request(session_id="session-1"))

    assert captured[0].headers["x-custom-gateway"] == "berry-v2"
    assert "x-opencode-session" not in captured[0].headers


async def test_session_header_is_absent_without_session_id() -> None:
    captured: list[httpx.Request] = []
    instance = adapter("anthropic", stream_handler(_EMPTY_STOP, captured=captured))

    await collect(instance, request())

    assert "x-opencode-session" not in captured[0].headers
