"""Вызов модели с fallback-цепочкой, попытками и наблюдаемостью (D6, D12).

Fallback срабатывает только до первого фрагмента: после него смена модели дала бы клиенту
смешанный вывод двух моделей. Попытки и причины отказа возвращаются через `on_attempt`,
метрики и span `model.call` пишутся на каждый вызов модели.
"""

from __future__ import annotations

import time
from collections.abc import AsyncGenerator, Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from opentelemetry.trace import Span

from app.agent.adapters import (
    BaseAdapter,
    Message,
    ModelEvent,
    ModelRequest,
    ServedModel,
    TextDelta,
    ToolCall,
    ToolDefinition,
    Usage,
    create_adapter,
)
from app.agent.assignments import ResolvedModel
from app.agent.errors import ModelNotConfiguredError, ProviderError
from app.agent.models import ProviderModel
from app.agent.providers import provider_api_key
from app.agent.tools import EMPTY_TOOL_REGISTRY, ToolRegistry
from app.agent.usage import calculate_cost
from app.core.config import get_settings
from app.observability.metrics import (
    record_fallback,
    record_model_call,
    record_model_cost,
    record_model_tokens,
)
from app.observability.tracing import start_span

RESULT_SUCCESS = "success"
RESULT_ERROR = "error"


class AdapterFactory(Protocol):
    """Фабрика адаптеров: в рантайме — `create_adapter`, в тестах — сценарные адаптеры."""

    def __call__(
        self, provider_type: str, *, base_url: str, api_key: str, timeout_seconds: float
    ) -> BaseAdapter: ...


@dataclass(frozen=True, slots=True)
class Attempt:
    """Попытка вызова модели: модель, результат, причина отказа и usage."""

    resolved: ResolvedModel
    result: str
    error_code: str | None = None
    usage: Usage | None = None
    served_model: str | None = None

    def as_dict(self) -> dict[str, str | None]:
        return {
            "model_id": str(self.resolved.model.id),
            "provider_type": self.resolved.provider.type,
            "model_identifier": self.resolved.model.model_id,
            "served_model": self.served_model,
            "result": self.result,
            "error_code": self.error_code,
        }


def build_adapter(
    resolved: ResolvedModel,
    *,
    factory: AdapterFactory | None = None,
    timeout_seconds: float | None = None,
) -> BaseAdapter:
    """Адаптер модели: ключ расшифровывается на время вызова и в объектах не остаётся (D8)."""

    timeout = (
        timeout_seconds
        if timeout_seconds is not None
        else get_settings().agent_provider_timeout_seconds
    )
    if factory is not None:
        return factory(
            resolved.provider.type,
            base_url=resolved.provider.base_url,
            api_key=provider_api_key(resolved.provider),
            timeout_seconds=timeout,
        )
    return create_adapter(
        resolved.provider.type,
        base_url=resolved.provider.base_url,
        api_key=provider_api_key(resolved.provider),
        timeout_seconds=timeout,
    )


def build_request(
    model: ProviderModel,
    messages: tuple[Message, ...],
    tools: tuple[ToolDefinition, ...],
    *,
    session_id: str | None = None,
) -> ModelRequest:
    """Запрос к модели с учётом её capability-флагов и идентификатора диалога."""

    return ModelRequest(
        model=model.model_id,
        messages=messages,
        max_output_tokens=model.max_output_tokens,
        stream=model.supports_streaming,
        tools=tools if model.supports_tools else (),
        prompt_caching=model.supports_prompt_caching,
        session_id=session_id,
    )


async def call_model(
    *,
    chain: Sequence[ResolvedModel],
    messages: tuple[Message, ...],
    registry: ToolRegistry = EMPTY_TOOL_REGISTRY,
    on_attempt: Callable[[Attempt], None] | None = None,
    factory: AdapterFactory | None = None,
    session_id: str | None = None,
) -> AsyncGenerator[ModelEvent, None]:
    """События первого успешного вызова модели.

    Отказ до первого фрагмента переводит ход на следующую модель цепочки, после первого
    фрагмента отказ поднимается наружу. Исчерпание цепочки поднимает отказ последней модели.
    """

    if not chain:
        raise ModelNotConfiguredError("Для проекта не назначена ни одна включённая модель")

    tools = registry.definitions()
    for index, resolved in enumerate(chain):
        request = build_request(resolved.model, messages, tools, session_id=session_id)
        adapter = build_adapter(resolved, factory=factory)
        started = time.monotonic()
        emitted = False
        usage: Usage | None = None
        served_model: str | None = None
        result = RESULT_SUCCESS
        error_code: str | None = None
        attempt_error: ProviderError | None = None
        with start_span(
            "model.call",
            attributes={
                "provider_type": resolved.provider.type,
                "model": resolved.model.model_id,
            },
        ) as span:
            try:
                async for event in adapter.stream(request):
                    if isinstance(event, Usage):
                        usage = event
                    if isinstance(event, ServedModel):
                        served_model = event.model
                    if isinstance(event, TextDelta | ToolCall):
                        emitted = True
                    yield event
            except ProviderError as exc:
                result = RESULT_ERROR
                error_code = exc.code.value
                attempt_error = exc
            finally:
                _record_attempt(
                    resolved=resolved,
                    result=result,
                    error_code=error_code,
                    usage=usage,
                    duration=time.monotonic() - started,
                    span=span,
                )
                if on_attempt is not None:
                    on_attempt(
                        Attempt(
                            resolved=resolved,
                            result=result,
                            error_code=error_code,
                            usage=usage,
                            served_model=served_model,
                        )
                    )
        if result == RESULT_SUCCESS:
            return
        if attempt_error is None:
            return
        if emitted:
            raise attempt_error
        if index + 1 < len(chain):
            record_fallback(
                provider_type=resolved.provider.type,
                model=resolved.model.model_id,
            )
            continue
        raise attempt_error


def _record_attempt(
    *,
    resolved: ResolvedModel,
    result: str,
    error_code: str | None,
    usage: Usage | None,
    duration: float,
    span: Span,
) -> None:
    """Метрики и атрибуты span одного вызова модели: без текста, ключей и пользователей."""

    provider_type = resolved.provider.type
    model_id = resolved.model.model_id
    record_model_call(provider_type=provider_type, model=model_id, result=result, duration=duration)
    span.set_attribute("result", result)
    if error_code is not None:
        span.set_attribute("error.type", error_code)
    if usage is None or result != RESULT_SUCCESS:
        return
    record_model_tokens(
        provider_type=provider_type,
        model=model_id,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cached_tokens=usage.cached_tokens,
    )
    span.set_attribute("input_tokens", usage.input_tokens)
    span.set_attribute("output_tokens", usage.output_tokens)
    span.set_attribute("cached_tokens", usage.cached_tokens)
    cost = calculate_cost(resolved.model, usage)
    if cost is not None:
        record_model_cost(
            provider_type=provider_type,
            model=model_id,
            currency=cost.currency,
            cost=cost.amount,
        )
        span.set_attribute("cost", float(cost.amount))
        span.set_attribute("currency", cost.currency)
