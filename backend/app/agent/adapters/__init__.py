"""Адаптеры моделей: контракт, адаптеры провайдеров и фабрика по типу."""

from __future__ import annotations

from collections.abc import Mapping

import httpx

from app.agent.adapters.anthropic import AnthropicAdapter, anthropic_endpoint
from app.agent.adapters.base import (
    AdapterConfig,
    BaseAdapter,
    ContentBlock,
    Done,
    Message,
    ModelAdapter,
    ModelEvent,
    ModelRequest,
    ServedModel,
    TextBlock,
    TextDelta,
    ThinkingBlock,
    ThinkingDelta,
    ToolCall,
    ToolCallBlock,
    ToolDefinition,
    ToolResultBlock,
    Usage,
    close_shared_clients,
)
from app.agent.adapters.openai_compatible import OpenAICompatibleAdapter
from app.core.errors import ValidationError

ADAPTERS: dict[str, type[BaseAdapter]] = {
    "openai_compatible": OpenAICompatibleAdapter,
    "anthropic": AnthropicAdapter,
}


def create_adapter(
    provider_type: str,
    *,
    base_url: str,
    api_key: str,
    timeout_seconds: float,
    proxy_url: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    extra_headers: Mapping[str, str] | None = None,
    connect_timeout_seconds: float | None = None,
    write_timeout_seconds: float | None = None,
    max_retries: int | None = None,
) -> BaseAdapter:
    """Адаптер по типу провайдера: ключ и прокси передаются на время одного вызова (D8)."""

    adapter = ADAPTERS.get(provider_type)
    if adapter is None:
        raise ValidationError(f"Неподдерживаемый тип провайдера: {provider_type}")
    return adapter(
        AdapterConfig(
            base_url=base_url,
            api_key=api_key,
            timeout_seconds=timeout_seconds,
            proxy_url=proxy_url,
            transport=transport,
            extra_headers=dict(extra_headers or {}),
            connect_timeout_seconds=connect_timeout_seconds,
            write_timeout_seconds=write_timeout_seconds,
            max_retries=max_retries,
        )
    )


__all__ = [
    "ADAPTERS",
    "AdapterConfig",
    "AnthropicAdapter",
    "BaseAdapter",
    "ContentBlock",
    "Done",
    "Message",
    "ModelAdapter",
    "ModelEvent",
    "ModelRequest",
    "OpenAICompatibleAdapter",
    "ServedModel",
    "TextBlock",
    "TextDelta",
    "ThinkingBlock",
    "ThinkingDelta",
    "ToolCall",
    "ToolCallBlock",
    "ToolDefinition",
    "ToolResultBlock",
    "Usage",
    "anthropic_endpoint",
    "close_shared_clients",
    "create_adapter",
]
