"""Адаптеры моделей: контракт, адаптеры провайдеров и фабрика по типу."""

from __future__ import annotations

import httpx

from app.agent.adapters.anthropic import AnthropicAdapter
from app.agent.adapters.base import (
    AdapterConfig,
    BaseAdapter,
    Done,
    Message,
    ModelAdapter,
    ModelEvent,
    ModelRequest,
    ServedModel,
    TextBlock,
    TextDelta,
    ToolCall,
    ToolCallBlock,
    ToolDefinition,
    ToolResultBlock,
    Usage,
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
    transport: httpx.AsyncBaseTransport | None = None,
) -> BaseAdapter:
    """Адаптер по типу провайдера: ключ передаётся на время одного вызова (D8)."""

    adapter = ADAPTERS.get(provider_type)
    if adapter is None:
        raise ValidationError(f"Неподдерживаемый тип провайдера: {provider_type}")
    return adapter(
        AdapterConfig(
            base_url=base_url,
            api_key=api_key,
            timeout_seconds=timeout_seconds,
            transport=transport,
        )
    )


__all__ = [
    "ADAPTERS",
    "AdapterConfig",
    "AnthropicAdapter",
    "BaseAdapter",
    "Done",
    "Message",
    "ModelAdapter",
    "ModelEvent",
    "ModelRequest",
    "OpenAICompatibleAdapter",
    "ServedModel",
    "TextBlock",
    "TextDelta",
    "ToolCall",
    "ToolCallBlock",
    "ToolDefinition",
    "ToolResultBlock",
    "Usage",
    "create_adapter",
]
