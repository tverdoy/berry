"""Адаптер `anthropic` v2: нормализация `/v1`, `thinking`, `message_stop` и битый JSON (D8)."""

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
    ThinkingBlock,
    ThinkingDelta,
    ToolCall,
    ToolCallBlock,
    ToolResultBlock,
    Usage,
    code_for_error_payload,
    decode_frame,
    decode_json_object,
    mentions_context_limit,
    parse_tool_arguments_safe,
)
from app.agent.errors import ProviderError, ProviderErrorCode
from app.agent.sse import iter_sse_frames
from app.agent.transcript import sanitize_transcript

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


def anthropic_endpoint(base_url: str, path: str) -> str:
    """Нормализует `/v1` в адресе Anthropic, предотвращая `/v1/v1/...` (v2, D8)."""

    trimmed = base_url.rstrip("/")
    suffix = path.lstrip("/")
    if trimmed.endswith("/v1"):
        return f"{trimmed}/{suffix}"
    return f"{trimmed}/v1/{suffix}"


class AnthropicAdapter(BaseAdapter):
    """Поток `messages` с `thinking`, `cache_control`, проверкой `message_stop` и usage."""

    def _endpoint(self, base_url: str) -> str:
        return anthropic_endpoint(base_url, "messages")

    def _headers(self) -> dict[str, str]:
        return {
            "x-api-key": self._config.api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
            "accept": "text/event-stream",
        }

    def _build_body(self, request: ModelRequest) -> dict[str, Any]:
        sanitized = sanitize_transcript(request.messages, provider_type="anthropic")
        system = "\n\n".join(
            block.text
            for message in sanitized
            if message.role == "system"
            for block in message.content
            if isinstance(block, TextBlock)
        )
        body: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_output_tokens,
            "messages": _messages(sanitized, prompt_caching=request.prompt_caching),
            "stream": request.stream,
        }
        if system:
            body["system"] = _system(system, prompt_caching=request.prompt_caching)
        if request.extended_thinking:
            budget = max(1024, min(request.max_output_tokens // 2, 16384))
            if request.max_output_tokens > budget:
                body["thinking"] = {"type": "enabled", "budget_tokens": budget}
        elif request.temperature is not None and request.supports_temperature:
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
        saw_message_stop = False
        tool_blocks: dict[int, dict[str, str]] = {}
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
                block_type = block.get("type")
                if block_type == "tool_use":
                    tool_blocks[index] = {
                        "id": str(block.get("id") or ""),
                        "name": str(block.get("name") or ""),
                        "arguments": "",
                    }
                elif block_type == "thinking":
                    initial = str(block.get("thinking") or "")
                    sig = block.get("signature")
                    if initial or sig:
                        yield ThinkingDelta(
                            thinking=initial,
                            signature=str(sig) if sig is not None else None,
                        )
                elif block.get("text"):
                    yield TextDelta(text=str(block["text"]))
            elif event == "content_block_delta":
                delta = payload.get("delta") or {}
                index = int(payload.get("index") or 0)
                delta_type = delta.get("type")
                if delta_type == "text_delta" and delta.get("text"):
                    yield TextDelta(text=str(delta["text"]))
                elif delta_type == "thinking_delta" and delta.get("thinking"):
                    yield ThinkingDelta(thinking=str(delta["thinking"]))
                elif delta_type == "signature_delta" and delta.get("signature"):
                    yield ThinkingDelta(thinking="", signature=str(delta["signature"]))
                elif delta_type == "input_json_delta" and index in tool_blocks:
                    tool_blocks[index]["arguments"] += str(delta.get("partial_json") or "")
            elif event == "content_block_stop":
                idx = int(payload.get("index") or 0)
                state = tool_blocks.pop(idx, None)
                if state is not None:
                    yield _tool_call(state, index=idx)
            elif event == "message_delta":
                delta = payload.get("delta") or {}
                stop_reason = delta.get("stop_reason") or stop_reason
                usage = payload.get("usage") or {}
                output_tokens = int(usage.get("output_tokens") or output_tokens)
            elif event == "message_stop":
                saw_message_stop = True
                break

        if not saw_message_stop:
            raise ProviderError(
                ProviderErrorCode.INCOMPLETE_STREAM,
                message="Поток Anthropic оборвался до события message_stop",
            )
        if stop_reason == "refusal":
            raise ProviderError(
                ProviderErrorCode.PROTOCOL,
                message="Ответ модели отклонён провайдером (refusal)",
            )
        for idx in sorted(tool_blocks):
            yield _tool_call(tool_blocks[idx], index=idx)
        yield Usage(
            input_tokens=input_tokens + cache_creation + cache_read,
            output_tokens=output_tokens,
            cached_tokens=cache_read,
            cache_creation_tokens=cache_creation,
        )
        yield Done(finish_reason=stop_reason)

    def _parse_response(self, response: httpx.Response) -> Iterator[ModelEvent]:
        payload = decode_json_object(response.text)
        if payload.get("type") == "error" or payload.get("error"):
            raise ProviderError(_error_code(payload.get("error")))
        model = payload.get("model")
        if isinstance(model, str) and model.strip():
            yield ServedModel(model=model.strip())
        for idx, block in enumerate(payload.get("content") or []):
            block_type = block.get("type")
            if block_type == "thinking":
                sig = block.get("signature")
                yield ThinkingDelta(
                    thinking=str(block.get("thinking") or ""),
                    signature=str(sig) if sig is not None else None,
                )
            elif block_type == "text" and block.get("text"):
                yield TextDelta(text=str(block["text"]))
            elif block_type == "tool_use":
                arguments = block.get("input")
                if not isinstance(arguments, dict):
                    yield ToolCall(
                        id=str(block.get("id") or f"toolu_{idx}"),
                        name=str(block.get("name") or ""),
                        arguments={},
                        raw_arguments=str(arguments),
                        arguments_error="Аргументы тулза должны быть JSON-объектом",
                    )
                else:
                    yield ToolCall(
                        id=str(block.get("id") or f"toolu_{idx}"),
                        name=str(block.get("name") or ""),
                        arguments=arguments,
                    )
        stop_reason = payload.get("stop_reason")
        if stop_reason == "refusal":
            raise ProviderError(
                ProviderErrorCode.PROTOCOL,
                message="Ответ модели отклонён провайдером (refusal)",
            )
        usage = payload.get("usage") or {}
        cache_creation = int(usage.get("cache_creation_input_tokens") or 0)
        cache_read = int(usage.get("cache_read_input_tokens") or 0)
        yield Usage(
            input_tokens=int(usage.get("input_tokens") or 0) + cache_creation + cache_read,
            output_tokens=int(usage.get("output_tokens") or 0),
            cached_tokens=cache_read,
            cache_creation_tokens=cache_creation,
        )
        yield Done(finish_reason=stop_reason)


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
        content = result[-1]["content"]
        if content:
            content[-1]["cache_control"] = {"type": "ephemeral"}
    return result


def _block(block: ContentBlock) -> dict[str, Any]:
    if isinstance(block, TextBlock):
        return {"type": "text", "text": block.text}
    if isinstance(block, ThinkingBlock):
        entry: dict[str, Any] = {"type": "thinking", "thinking": block.thinking}
        if block.signature is not None:
            entry["signature"] = block.signature
        return entry
    if isinstance(block, ToolCallBlock):
        return {"type": "tool_use", "id": block.id, "name": block.name, "input": block.arguments}
    if isinstance(block, ToolResultBlock):
        content = block.content
        if block.is_error and block.error_code and block.error_code not in content:
            content = f"[error:{block.error_code}] {content}"
        entry = {
            "type": "tool_result",
            "tool_use_id": block.tool_call_id,
            "content": content,
        }
        if block.is_error:
            entry["is_error"] = True
        return entry
    raise ProviderError(ProviderErrorCode.PROTOCOL, message="Неподдерживаемый блок сообщения")


def _tool_call(state: dict[str, str], *, index: int) -> ToolCall:
    raw_args = state["arguments"]
    parsed, err = parse_tool_arguments_safe(raw_args)
    return ToolCall(
        id=state["id"] or f"toolu_{index}",
        name=state["name"],
        arguments=parsed,
        raw_arguments=raw_args if err else None,
        arguments_error=err,
    )


def _error_code(error: Any) -> ProviderErrorCode:
    if isinstance(error, dict):
        if mentions_context_limit(str(error.get("message") or "")):
            return ProviderErrorCode.CONTEXT_TOO_LARGE
        mapped = _ERROR_CODES.get(str(error.get("type") or ""))
        if mapped is not None:
            return mapped
    return code_for_error_payload(error)
