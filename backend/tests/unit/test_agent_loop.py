"""Вызов модели: fallback-цепочка, попытки, capability-флаги и шов тулзов."""

from __future__ import annotations

from decimal import Decimal

import pytest
from app.agent.adapters import (
    Done,
    Message,
    ModelEvent,
    ServedModel,
    TextDelta,
    ToolCall,
    ToolDefinition,
    Usage,
)
from app.agent.assignments import ResolvedModel
from app.agent.errors import ModelNotConfiguredError, ProviderError, ProviderErrorCode
from app.agent.loop import Attempt, call_model
from app.agent.tools import EMPTY_TOOL_REGISTRY, Tool
from app.core.config import get_settings

from tests.agent_helpers import (
    TEST_API_KEY,
    Fail,
    RecordingFactory,
    ScriptedAdapter,
    resolved_model,
)

MESSAGES = (Message.text("system", "Ты помощник"), Message.text("user", "Привет"))


class _Registry:
    """Реестр с одним тулзом: проверяет, что описания уходят только поддерживающей модели."""

    def definitions(self) -> tuple[ToolDefinition, ...]:
        return (ToolDefinition(name="search", description="Поиск", parameters={"type": "object"}),)

    def get(self, name: str) -> Tool | None:
        return None


async def _collect(
    chain: list[ResolvedModel],
    factory: RecordingFactory,
    *,
    attempts: list[Attempt] | None = None,
    registry: object = EMPTY_TOOL_REGISTRY,
    events: list[ModelEvent] | None = None,
) -> list[ModelEvent]:
    collected = events if events is not None else []
    async for event in call_model(
        chain=chain,
        messages=MESSAGES,
        registry=registry,  # type: ignore[arg-type]
        on_attempt=attempts.append if attempts is not None else None,
        factory=factory,
    ):
        collected.append(event)
    return collected


async def test_failure_before_first_fragment_switches_to_next_model() -> None:
    first = resolved_model(base_url="https://first.example.com/v1", model_id="first")
    second = resolved_model(base_url="https://second.example.com/v1", model_id="second")
    factory = RecordingFactory(
        {
            first.provider.base_url: ScriptedAdapter(
                [Fail(ProviderError(ProviderErrorCode.UNAVAILABLE))]
            ),
            second.provider.base_url: ScriptedAdapter(
                [TextDelta("ок"), Usage(3, 1, 0), Done("stop")]
            ),
        }
    )
    attempts: list[Attempt] = []

    events = await _collect([first, second], factory, attempts=attempts)

    assert [event.text for event in events if isinstance(event, TextDelta)] == ["ок"]
    assert [(attempt.resolved.model.model_id, attempt.result) for attempt in attempts] == [
        ("first", "error"),
        ("second", "success"),
    ]
    assert attempts[0].error_code == "provider_unavailable"
    assert attempts[1].usage == Usage(input_tokens=3, output_tokens=1, cached_tokens=0)


async def test_attempt_records_model_that_answered() -> None:
    model = resolved_model(base_url="https://first.example.com/v1", model_id="configured")
    factory = RecordingFactory(
        {
            model.provider.base_url: ScriptedAdapter(
                [ServedModel("served-by-gateway"), TextDelta("ок"), Done("stop")]
            )
        }
    )
    attempts: list[Attempt] = []

    await _collect([model], factory, attempts=attempts)

    assert attempts[0].served_model == "served-by-gateway"
    assert attempts[0].as_dict()["served_model"] == "served-by-gateway"


async def test_failure_after_first_fragment_does_not_switch_model() -> None:
    first = resolved_model(base_url="https://first.example.com/v1", model_id="first")
    second = resolved_model(base_url="https://second.example.com/v1", model_id="second")
    factory = RecordingFactory(
        {
            first.provider.base_url: ScriptedAdapter(
                [TextDelta("часть"), Fail(ProviderError(ProviderErrorCode.PROTOCOL))]
            ),
            second.provider.base_url: ScriptedAdapter([TextDelta("не должно")]),
        }
    )
    events: list[ModelEvent] = []
    with pytest.raises(ProviderError) as exc_info:
        await _collect([first, second], factory, events=events)

    assert exc_info.value.code == ProviderErrorCode.PROTOCOL
    assert [event.text for event in events if isinstance(event, TextDelta)] == ["часть"]
    assert factory.adapters[second.provider.base_url].requests == []


async def test_exhausted_chain_raises_last_error_with_attempts() -> None:
    first = resolved_model(base_url="https://first.example.com/v1", model_id="first")
    second = resolved_model(base_url="https://second.example.com/v1", model_id="second")
    factory = RecordingFactory(
        {
            first.provider.base_url: ScriptedAdapter(
                [Fail(ProviderError(ProviderErrorCode.RATE_LIMITED))]
            ),
            second.provider.base_url: ScriptedAdapter(
                [Fail(ProviderError(ProviderErrorCode.AUTH))]
            ),
        }
    )
    attempts: list[Attempt] = []

    with pytest.raises(ProviderError) as exc_info:
        await _collect([first, second], factory, attempts=attempts)

    assert exc_info.value.code == ProviderErrorCode.AUTH
    assert [attempt.error_code for attempt in attempts] == [
        "provider_rate_limited",
        "provider_auth",
    ]


async def test_empty_chain_raises_model_not_configured() -> None:
    with pytest.raises(ModelNotConfiguredError):
        await _collect([], RecordingFactory({}))


async def test_empty_registry_sends_no_tools_and_decrypts_key() -> None:
    resolved = resolved_model()
    adapter = ScriptedAdapter([Done("stop")])
    factory = RecordingFactory({resolved.provider.base_url: adapter})

    await _collect([resolved], factory)

    assert adapter.requests[0].tools == ()
    assert factory.calls[0]["api_key"] == TEST_API_KEY
    assert factory.calls[0]["timeout_seconds"] == get_settings().agent_provider_timeout_seconds


async def test_tools_are_sent_only_when_model_supports_them() -> None:
    with_tools = resolved_model(base_url="https://tools.example.com/v1", supports_tools=True)
    without_tools = resolved_model(base_url="https://plain.example.com/v1", supports_tools=False)
    factory = RecordingFactory(
        {
            with_tools.provider.base_url: ScriptedAdapter([Done("stop")]),
            without_tools.provider.base_url: ScriptedAdapter([Done("stop")]),
        }
    )

    await _collect([with_tools], factory, registry=_Registry())
    await _collect([without_tools], factory, registry=_Registry())

    assert [
        tool.name for tool in factory.adapters[with_tools.provider.base_url].requests[0].tools
    ] == ["search"]
    assert factory.adapters[without_tools.provider.base_url].requests[0].tools == ()


async def test_capability_flags_drive_request() -> None:
    resolved = resolved_model(
        supports_streaming=False,
        supports_prompt_caching=True,
        max_output_tokens=256,
    )
    adapter = ScriptedAdapter([TextDelta("ответ"), Done("stop")])

    await _collect([resolved], RecordingFactory({resolved.provider.base_url: adapter}))

    request = adapter.requests[0]
    assert request.model == "gpt-4o-mini"
    assert request.stream is False
    assert request.prompt_caching is True
    assert request.max_output_tokens == 256


async def test_tool_call_counts_as_fragment() -> None:
    first = resolved_model(base_url="https://first.example.com/v1", model_id="first")
    second = resolved_model(base_url="https://second.example.com/v1", model_id="second")
    factory = RecordingFactory(
        {
            first.provider.base_url: ScriptedAdapter(
                [
                    ToolCall(id="call_1", name="search", arguments={"q": "berry"}),
                    Fail(ProviderError(ProviderErrorCode.PROTOCOL)),
                ]
            ),
            second.provider.base_url: ScriptedAdapter([TextDelta("не должно")]),
        }
    )

    with pytest.raises(ProviderError):
        await _collect([first, second], factory)

    assert factory.adapters[second.provider.base_url].requests == []


async def test_cost_is_recorded_for_priced_model() -> None:
    resolved = resolved_model(
        input_price=Decimal("3"),
        output_price=Decimal("15"),
        cached_price=Decimal("0.3"),
    )
    adapter = ScriptedAdapter([TextDelta("ответ"), Usage(1000, 200, 100), Done("stop")])
    attempts: list[Attempt] = []

    await _collect(
        [resolved], RecordingFactory({resolved.provider.base_url: adapter}), attempts=attempts
    )

    assert attempts[0].usage == Usage(input_tokens=1000, output_tokens=200, cached_tokens=100)


async def test_session_id_reaches_model_request() -> None:
    resolved = resolved_model()
    adapter = ScriptedAdapter([TextDelta("ответ"), Done("stop")])

    async for _ in call_model(
        chain=[resolved],
        messages=MESSAGES,
        factory=RecordingFactory({resolved.provider.base_url: adapter}),
        session_id="session-1",
    ):
        pass

    assert adapter.requests[0].session_id == "session-1"
