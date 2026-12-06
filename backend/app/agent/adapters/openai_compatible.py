"""Адаптер `openai_compatible`: `POST {base_url}/chat/completions` (D5)."""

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
    ToolCall,
    ToolCallBlock,
    ToolDefinition,
    ToolResultBlock,
    Usage,
    code_for_error_payload,
    decode_frame,
    decode_json_object,
    parse_tool_arguments,
)
from app.agent.errors import ProviderError
from app.agent.sse import iter_sse_frames


class OpenAICompatibleAdapter(BaseAdapter):
    """Поток `chat/completions` с usage и вызовами тулзов; без потока — обычный вызов."""

    def _endpoint(self, base_url: str) -> str:
        return f"{base_url}/chat/completions"

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._config.api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }

    def _build_body(self, request: ModelRequest) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": request.model,
            "messages": _messages(request.messages),
            "max_tokens": request.max_output_tokens,
            "stream": request.stream,
        }
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.tools:
            body["tools"] = [_tool(tool) for tool in request.tools]
        if request.stream:
            # Без этого флага поток не содержит usage.
            body["stream_options"] = {"include_usage": True}
        return body

    async def _parse_stream(self, response: httpx.Response) -> AsyncIterator[ModelEvent]:
        calls: dict[int, dict[str, str]] = {}
        finish_reason: str | None = None
        served: str | None = None
        async for frame in iter_sse_frames(response.aiter_bytes()):
            if frame.data.strip() == "[DONE]":
                break
            payload = decode_frame(frame.data)
            if payload.get("error"):
                raise ProviderError(code_for_error_payload(payload["error"]))
            # Шлюз сообщает, какую модель обслужил на самом деле (D15): первый кадр с
            # идентификатором — источник истины, последующие его не меняют.
            model = payload.get("model")
            if served is None and isinstance(model, str) and model.strip():
                served = model.strip()
                yield ServedModel(model=served)
            for choice in payload.get("choices") or []:
                delta = choice.get("delta") or {}
                text = delta.get("content")
                if text:
                    yield TextDelta(text=str(text))
                for call in delta.get("tool_calls") or []:
                    _accumulate_call(calls, call)
                finish_reason = choice.get("finish_reason") or finish_reason
            usage = payload.get("usage")
            if usage:
                yield _usage(usage)
        # Вызов тулза собирается из фрагментов и отдаётся целиком в конце потока.
        for state in calls.values():
            yield _tool_call(state)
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
            text = message.get("content")
            if text:
                yield TextDelta(text=str(text))
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                yield ToolCall(
                    id=str(call.get("id") or ""),
                    name=str(function.get("name") or ""),
                    arguments=parse_tool_arguments(str(function.get("arguments") or "")),
                )
        usage = payload.get("usage")
        if usage:
            yield _usage(usage)
        yield Done(finish_reason=finish_reason)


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
                            "content": block.content,
                        }
                    )
            continue
        texts = [block.text for block in message.content if isinstance(block, TextBlock)]
        entry: dict[str, Any] = {"role": message.role, "content": "".join(texts)}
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


def _accumulate_call(calls: dict[int, dict[str, str]], call: dict[str, Any]) -> None:
    """Склеивает фрагменты вызова тулза: идентификатор, имя и JSON аргументов."""

    index = int(call.get("index") or 0)
    state = calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
    if call.get("id"):
        state["id"] = str(call["id"])
    function = call.get("function") or {}
    if function.get("name"):
        state["name"] = str(function["name"])
    if function.get("arguments"):
        state["arguments"] += str(function["arguments"])


def _tool_call(state: dict[str, str]) -> ToolCall:
    return ToolCall(
        id=state["id"],
        name=state["name"],
        arguments=parse_tool_arguments(state["arguments"]),
    )


def _usage(usage: dict[str, Any]) -> Usage:
    details = usage.get("prompt_tokens_details") or {}
    return Usage(
        input_tokens=int(usage.get("prompt_tokens") or 0),
        output_tokens=int(usage.get("completion_tokens") or 0),
        cached_tokens=int(details.get("cached_tokens") or 0),
    )
