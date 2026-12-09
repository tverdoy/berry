"""Адаптер `openai_compatible` v2: диалекты, reasoning, `[DONE]`, id-fallback и битый JSON (D8)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx

from app.agent.adapters.base import (
    BaseAdapter,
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
    ToolDefinition,
    ToolResultBlock,
    Usage,
    code_for_error_payload,
    decode_frame,
    decode_json_object,
    parse_tool_arguments_safe,
)
from app.agent.errors import ProviderError, ProviderErrorCode
from app.agent.sse import iter_sse_frames
from app.agent.transcript import sanitize_transcript


class OpenAICompatibleAdapter(BaseAdapter):
    """Поток `chat/completions` с reasoning, `[DONE]`, id-fallback и самовосстановлением."""

    def _endpoint(self, base_url: str) -> str:
        return f"{base_url}/chat/completions"

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._config.api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }

    def _build_body(self, request: ModelRequest) -> dict[str, Any]:
        sanitized = sanitize_transcript(request.messages, provider_type="openai_compatible")
        max_param = request.max_tokens_param or "max_tokens"
        body: dict[str, Any] = {
            "model": request.model,
            "messages": _messages(sanitized),
            max_param: request.max_output_tokens,
            "stream": request.stream,
        }
        if (
            request.temperature is not None
            and request.supports_temperature
            and max_param != "max_completion_tokens"
        ):
            body["temperature"] = request.temperature
        if request.tools:
            body["tools"] = [_tool(tool) for tool in request.tools]
        if request.stream and request.supports_stream_options:
            body["stream_options"] = {"include_usage": True}
        return body

    async def _parse_stream(self, response: httpx.Response) -> AsyncIterator[ModelEvent]:
        calls: dict[int, dict[str, str]] = {}
        id_to_index: dict[str, int] = {}
        finish_reason: str | None = None
        served: str | None = None
        saw_done = False
        async for frame in iter_sse_frames(response.aiter_bytes()):
            if frame.data.strip() == "[DONE]":
                saw_done = True
                break
            payload = decode_frame(frame.data)
            if payload.get("error"):
                raise ProviderError(code_for_error_payload(payload["error"]))
            model = payload.get("model")
            if served is None and isinstance(model, str) and model.strip():
                served = model.strip()
                yield ServedModel(model=served)
            for choice in payload.get("choices") or []:
                delta = choice.get("delta") or {}
                reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                if reasoning:
                    yield ThinkingDelta(thinking=str(reasoning))
                text = delta.get("content")
                if text:
                    yield TextDelta(text=str(text))
                for call in delta.get("tool_calls") or []:
                    _accumulate_call(calls, id_to_index, call)
                finish_reason = choice.get("finish_reason") or finish_reason
            usage = payload.get("usage")
            if usage:
                yield _usage(usage)

        if not saw_done:
            raise ProviderError(
                ProviderErrorCode.INCOMPLETE_STREAM,
                message="Поток провайдера оборвался до маркера [DONE]",
            )
        if finish_reason in ("content_filter", "refusal"):
            raise ProviderError(
                ProviderErrorCode.PROTOCOL,
                message=f"Ответ модели отклонён провайдером ({finish_reason})",
            )
        for index in sorted(calls):
            yield _tool_call(calls[index], index=index)
        yield Done(finish_reason=finish_reason)

    def _parse_response(self, response: httpx.Response) -> Iterator[ModelEvent]:
        payload = decode_json_object(response.text)
        if payload.get("error"):
            raise ProviderError(code_for_error_payload(payload["error"]))
        model = payload.get("model")
        if isinstance(model, str) and model.strip():
            yield ServedModel(model=model.strip())
        choices = payload.get("choices") or []
        finish_reason: str | None = None
        if choices:
            choice = choices[0]
            finish_reason = choice.get("finish_reason")
            message = choice.get("message") or {}
            reasoning = message.get("reasoning_content") or message.get("reasoning")
            if reasoning:
                yield ThinkingDelta(thinking=str(reasoning))
            text = message.get("content")
            if text:
                yield TextDelta(text=str(text))
            for idx, call in enumerate(message.get("tool_calls") or []):
                function = call.get("function") or {}
                raw_args = str(function.get("arguments") or "")
                parsed, err = parse_tool_arguments_safe(raw_args)
                yield ToolCall(
                    id=str(call.get("id") or f"call_{idx}"),
                    name=str(function.get("name") or ""),
                    arguments=parsed,
                    raw_arguments=raw_args if err else None,
                    arguments_error=err,
                )
        if finish_reason in ("content_filter", "refusal"):
            raise ProviderError(
                ProviderErrorCode.PROTOCOL,
                message=f"Ответ модели отклонён провайдером ({finish_reason})",
            )
        usage = payload.get("usage")
        if usage:
            yield _usage(usage)
        yield Done(finish_reason=finish_reason)


def _format_openai_tool_result(block: ToolResultBlock) -> str:
    """Передаёт модели `is_error` и `error_code` в тексте tool-ответа при ошибке (D8)."""

    if not block.is_error or not block.error_code:
        return block.content
    if block.error_code in block.content:
        return block.content
    return f"[error:{block.error_code}] {block.content}"


def _messages(messages: tuple[Message, ...]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for message in messages:
        if message.role == "tool":
            for block in message.content:
                if isinstance(block, ToolResultBlock):
                    result.append(
                        {
                            "role": "tool",
                            "tool_call_id": block.tool_call_id,
                            "content": _format_openai_tool_result(block),
                        }
                    )
            continue
        texts = [block.text for block in message.content if isinstance(block, TextBlock)]
        entry: dict[str, Any] = {"role": message.role, "content": "".join(texts)}
        thinkings = [
            block.thinking for block in message.content if isinstance(block, ThinkingBlock)
        ]
        if thinkings and message.role == "assistant":
            entry["reasoning_content"] = "\n".join(thinkings)
        calls = [block for block in message.content if isinstance(block, ToolCallBlock)]
        if calls:
            entry["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": json.dumps(call.arguments, ensure_ascii=False),
                    },
                }
                for call in calls
            ]
        result.append(entry)
    return result


def _tool(tool: ToolDefinition) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description,
            "parameters": tool.parameters,
        },
    }


def _accumulate_call(
    calls: dict[int, dict[str, str]],
    id_to_index: dict[str, int],
    call: dict[str, Any],
) -> None:
    """Склеивает фрагменты вызова тулза по `index` с fallback по `id` (v2, D8)."""

    raw_index = call.get("index")
    raw_id = str(call.get("id") or "")
    if raw_index is not None:
        index = int(raw_index)
    elif raw_id and raw_id in id_to_index:
        index = id_to_index[raw_id]
    elif raw_id:
        index = (max(calls) + 1) if calls else 0
    elif calls:
        index = max(calls)
    else:
        index = 0

    if raw_id:
        id_to_index[raw_id] = index

    state = calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
    if raw_id:
        state["id"] = raw_id
    function = call.get("function") or {}
    if function.get("name"):
        state["name"] = str(function["name"])
    if function.get("arguments"):
        state["arguments"] += str(function["arguments"])


def _tool_call(state: dict[str, str], *, index: int) -> ToolCall:
    raw_args = state["arguments"]
    parsed, err = parse_tool_arguments_safe(raw_args)
    return ToolCall(
        id=state["id"] or f"call_{index}",
        name=state["name"],
        arguments=parsed,
        raw_arguments=raw_args if err else None,
        arguments_error=err,
    )


def _usage(usage: dict[str, Any]) -> Usage:
    prompt_details = usage.get("prompt_tokens_details") or {}
    completion_details = usage.get("completion_tokens_details") or {}
    return Usage(
        input_tokens=int(usage.get("prompt_tokens") or 0),
        output_tokens=int(usage.get("completion_tokens") or 0),
        cached_tokens=int(prompt_details.get("cached_tokens") or 0),
        cache_creation_tokens=int(prompt_details.get("cache_creation_tokens") or 0),
        reasoning_tokens=int(completion_details.get("reasoning_tokens") or 0),
    )
