"""Адаптер `anthropic`: `POST {base_url}/v1/messages` (D5)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx

from app.agent.adapters.base import (
    ANTHROPIC_VERSION,
    BaseAdapter,
    ContentBlock,
    Done,
    Message,
    ModelEvent,
    ModelRequest,
    ServedModel,
    TextBlock,
    TextDelta,
    ToolCall,
    ToolCallBlock,
    ToolResultBlock,
    Usage,
    code_for_error_payload,
    decode_frame,
    decode_json_object,
    mentions_context_limit,
    parse_tool_arguments,
)
from app.agent.errors import ProviderError, ProviderErrorCode
from app.agent.sse import iter_sse_frames

# Типы ошибок Anthropic в кодах причин отказа: тело ответа в ошибку не попадает.
_ERROR_CODES: dict[str, ProviderErrorCode] = {
    "authentication_error": ProviderErrorCode.AUTH,
    "permission_error": ProviderErrorCode.AUTH,
    "rate_limit_error": ProviderErrorCode.RATE_LIMITED,
    "overloaded_error": ProviderErrorCode.UNAVAILABLE,
    "api_error": ProviderErrorCode.UNAVAILABLE,
    "timeout_error": ProviderErrorCode.TIMEOUT,
    "invalid_request_error": ProviderErrorCode.BAD_REQUEST,
    "not_found_error": ProviderErrorCode.BAD_REQUEST,
}


class AnthropicAdapter(BaseAdapter):
    """Поток `messages` с `system`, `max_tokens`, `cache_control` и usage."""

    def _endpoint(self, base_url: str) -> str:
        return f"{base_url}/v1/messages"

    def _headers(self) -> dict[str, str]:
        return {
            "x-api-key": self._config.api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
            "accept": "text/event-stream",
        }

    def _build_body(self, request: ModelRequest) -> dict[str, Any]:
        system = "\n\n".join(
            block.text
            for message in request.messages
            if message.role == "system"
            for block in message.content
            if isinstance(block, TextBlock)
        )
        body: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_output_tokens,
            "messages": _messages(request.messages, prompt_caching=request.prompt_caching),
            "stream": request.stream,
        }
        if system:
            body["system"] = _system(system, prompt_caching=request.prompt_caching)
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.tools:
            body["tools"] = [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": tool.parameters,
                }
                for tool in request.tools
            ]
        return body

    async def _parse_stream(self, response: httpx.Response) -> AsyncIterator[ModelEvent]:
        input_tokens = cache_creation = cache_read = output_tokens = 0
        stop_reason: str | None = None
        blocks: dict[int, dict[str, str]] = {}
        async for frame in iter_sse_frames(response.aiter_bytes()):
            payload = decode_frame(frame.data)
            event = str(payload.get("type") or frame.event or "")
            if event == "error":
                raise ProviderError(_error_code(payload.get("error")))
            if event == "message_start":
                message = payload.get("message") or {}
                model = message.get("model")
                if isinstance(model, str) and model.strip():
                    yield ServedModel(model=model.strip())
                usage = message.get("usage") or {}
                input_tokens = int(usage.get("input_tokens") or 0)
                cache_creation = int(usage.get("cache_creation_input_tokens") or 0)
                cache_read = int(usage.get("cache_read_input_tokens") or 0)
            elif event == "content_block_start":
                block = payload.get("content_block") or {}
                index = int(payload.get("index") or 0)
                if block.get("type") == "tool_use":
                    blocks[index] = {
                        "id": str(block.get("id") or ""),
                        "name": str(block.get("name") or ""),
                        "arguments": "",
                    }
                elif block.get("text"):
                    yield TextDelta(text=str(block["text"]))
            elif event == "content_block_delta":
                delta = payload.get("delta") or {}
                index = int(payload.get("index") or 0)
                if delta.get("type") == "text_delta" and delta.get("text"):
                    yield TextDelta(text=str(delta["text"]))
                elif delta.get("type") == "input_json_delta" and index in blocks:
                    blocks[index]["arguments"] += str(delta.get("partial_json") or "")
            elif event == "content_block_stop":
                state = blocks.pop(int(payload.get("index") or 0), None)
                if state is not None:
                    yield _tool_call(state)
            elif event == "message_delta":
                delta = payload.get("delta") or {}
                stop_reason = delta.get("stop_reason") or stop_reason
                usage = payload.get("usage") or {}
                output_tokens = int(usage.get("output_tokens") or output_tokens)
            elif event == "message_stop":
                break
        for state in blocks.values():
            yield _tool_call(state)
        yield Usage(
            # Входные токены — суммарно: запись в кэш и чтение из кэша тоже вход.
            input_tokens=input_tokens + cache_creation + cache_read,
            output_tokens=output_tokens,
            cached_tokens=cache_read,
        )
        yield Done(finish_reason=stop_reason)

    def _parse_response(self, response: httpx.Response) -> Iterator[ModelEvent]:
        payload = decode_json_object(response.text)
        if payload.get("type") == "error" or payload.get("error"):
            raise ProviderError(_error_code(payload.get("error")))
        model = payload.get("model")
        if isinstance(model, str) and model.strip():
            yield ServedModel(model=model.strip())
        for block in payload.get("content") or []:
            if block.get("type") == "text" and block.get("text"):
                yield TextDelta(text=str(block["text"]))
            elif block.get("type") == "tool_use":
                arguments = block.get("input")
                if not isinstance(arguments, dict):
                    raise ProviderError(
                        ProviderErrorCode.PROTOCOL,
                        message="Аргументы тулза не являются объектом JSON",
                    )
                yield ToolCall(
                    id=str(block.get("id") or ""),
                    name=str(block.get("name") or ""),
                    arguments=arguments,
                )
        usage = payload.get("usage") or {}
        yield Usage(
            input_tokens=int(usage.get("input_tokens") or 0)
            + int(usage.get("cache_creation_input_tokens") or 0)
            + int(usage.get("cache_read_input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            cached_tokens=int(usage.get("cache_read_input_tokens") or 0),
        )
        yield Done(finish_reason=payload.get("stop_reason"))


def _system(text: str, *, prompt_caching: bool) -> list[dict[str, Any]]:
    block: dict[str, Any] = {"type": "text", "text": text}
    if prompt_caching:
        block["cache_control"] = {"type": "ephemeral"}
    return [block]


def _messages(messages: tuple[Message, ...], *, prompt_caching: bool) -> list[dict[str, Any]]:
    """Сообщения в формате Anthropic: system отдельно, результаты тулзов — в роли user."""

    result: list[dict[str, Any]] = []
    for message in messages:
        if message.role == "system":
            continue
        role = "user" if message.role == "tool" else message.role
        result.append({"role": role, "content": [_block(block) for block in message.content]})
    if prompt_caching and result:
        # Кэшируется префикс диалога: последний блок последнего сообщения.
        content = result[-1]["content"]
        if content:
            content[-1]["cache_control"] = {"type": "ephemeral"}
    return result


def _block(block: ContentBlock) -> dict[str, Any]:
    if isinstance(block, TextBlock):
        return {"type": "text", "text": block.text}
    if isinstance(block, ToolCallBlock):
        return {"type": "tool_use", "id": block.id, "name": block.name, "input": block.arguments}
    if isinstance(block, ToolResultBlock):
        entry: dict[str, Any] = {
            "type": "tool_result",
            "tool_use_id": block.tool_call_id,
            "content": block.content,
        }
        if block.is_error:
            entry["is_error"] = True
        return entry
    raise ProviderError(ProviderErrorCode.PROTOCOL, message="Неподдерживаемый блок сообщения")


def _tool_call(state: dict[str, str]) -> ToolCall:
    return ToolCall(
        id=state["id"],
        name=state["name"],
        arguments=parse_tool_arguments(state["arguments"]),
    )


def _error_code(error: Any) -> ProviderErrorCode:
    if isinstance(error, dict):
        if mentions_context_limit(str(error.get("message") or "")):
            return ProviderErrorCode.CONTEXT_TOO_LARGE
        mapped = _ERROR_CODES.get(str(error.get("type") or ""))
        if mapped is not None:
            return mapped
    return code_for_error_payload(error)
