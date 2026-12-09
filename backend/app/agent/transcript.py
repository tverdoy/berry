"""Единый структурированный транскрипт `agent_messages.blocks` и `sanitize_transcript()` (v2, D8).

Обеспечивает:
- сериализацию и десериализацию `TextBlock`, `ThinkingBlock`, `ToolCallBlock`, `ToolResultBlock`;
- гарантию инвариантов перед каждым вызовом модели (`sanitize_transcript`):
  1. удаление пустых `TextBlock` и пустых сообщений;
  2. строгое спаривание `ToolCallBlock` ↔ `ToolResultBlock` (синтез `tool_interrupted` для
     прерванных вызовов и удаление «осиротевших» результатов без предшествующего вызова);
  3. первое не-системное сообщение всегда имеет роль `user`;
  4. для Anthropic — строгое чередование `user`/`assistant` со слиянием смежных сообщений
     одной роли.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from app.agent.adapters.base import (
    ContentBlock,
    Message,
    TextBlock,
    ThinkingBlock,
    ToolCallBlock,
    ToolResultBlock,
)

INTERRUPTED_TOOL_ERROR_CODE = "tool_interrupted"
INTERRUPTED_TOOL_MESSAGE = "Вызов тулза был прерван до завершения; при необходимости повторите шаг."
SYNTHETIC_CONTINUE_USER_MESSAGE = "Продолжи выполнение задачи на основе предыдущего контекста."


def serialize_blocks(blocks: Sequence[ContentBlock]) -> list[dict[str, Any]]:
    """Преобразует типизированные блоки в JSON-совместимый список для `agent_messages.blocks`."""

    result: list[dict[str, Any]] = []
    for block in blocks:
        if isinstance(block, TextBlock):
            result.append({"type": "text", "text": block.text})
        elif isinstance(block, ThinkingBlock):
            entry: dict[str, Any] = {"type": "thinking", "thinking": block.thinking}
            if block.signature is not None:
                entry["signature"] = block.signature
            result.append(entry)
        elif isinstance(block, ToolCallBlock):
            entry = {
                "type": "tool_use",
                "provider_call_id": block.id,
                "name": block.name,
                "args": block.arguments,
            }
            if block.execution_id is not None:
                entry["execution_id"] = block.execution_id
            result.append(entry)
        elif isinstance(block, ToolResultBlock):
            entry = {
                "type": "tool_result",
                "provider_call_id": block.tool_call_id,
                "content": block.content,
                "is_error": block.is_error,
            }
            if block.error_code is not None:
                entry["error_code"] = block.error_code
            if block.execution_id is not None:
                entry["execution_id"] = block.execution_id
            if block.truncated:
                entry["truncated"] = True
            if block.artifact_id is not None:
                entry["artifact_id"] = block.artifact_id
            result.append(entry)
    return result


def deserialize_blocks(raw_blocks: Sequence[Any]) -> tuple[ContentBlock, ...]:
    """Восстанавливает кортеж `ContentBlock` из `agent_messages.blocks` JSONB."""

    blocks: list[ContentBlock] = []
    for item in raw_blocks:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "text":
            blocks.append(TextBlock(text=str(item.get("text") or "")))
        elif kind == "thinking":
            sig = item.get("signature")
            blocks.append(
                ThinkingBlock(
                    thinking=str(item.get("thinking") or ""),
                    signature=str(sig) if sig is not None else None,
                )
            )
        elif kind == "tool_use":
            args = item.get("args")
            if not isinstance(args, dict):
                args = {}
            call_id = str(item.get("provider_call_id") or item.get("id") or "")
            exec_id = item.get("execution_id")
            blocks.append(
                ToolCallBlock(
                    id=call_id,
                    name=str(item.get("name") or ""),
                    arguments=args,
                    execution_id=str(exec_id) if exec_id is not None else None,
                )
            )
        elif kind == "tool_result":
            call_id = str(item.get("provider_call_id") or item.get("tool_call_id") or "")
            err_code = item.get("error_code")
            exec_id = item.get("execution_id")
            art_id = item.get("artifact_id")
            blocks.append(
                ToolResultBlock(
                    tool_call_id=call_id,
                    content=str(item.get("content") or ""),
                    is_error=bool(item.get("is_error")),
                    error_code=str(err_code) if err_code is not None else None,
                    execution_id=str(exec_id) if exec_id is not None else None,
                    truncated=bool(item.get("truncated")),
                    artifact_id=str(art_id) if art_id is not None else None,
                )
            )
    return tuple(blocks)


def sanitize_transcript(
    messages: Sequence[Message], *, provider_type: str = "openai_compatible"
) -> tuple[Message, ...]:
    """Гарантирует валидность транскрипта перед каждым вызовом провайдера (v2, D8)."""

    system_msgs: list[Message] = []
    dialog: list[Message] = []
    for msg in messages:
        cleaned_blocks = _clean_blocks(msg.content)
        if not cleaned_blocks:
            continue
        cleaned = Message(role=msg.role, content=cleaned_blocks)
        if cleaned.role == "system":
            system_msgs.append(cleaned)
        else:
            dialog.append(cleaned)

    repaired = _repair_tool_pairs(dialog)

    # Первое не-системное сообщение обязано иметь роль `user`.
    if repaired and repaired[0].role != "user":
        repaired.insert(0, Message.text("user", SYNTHETIC_CONTINUE_USER_MESSAGE))

    if provider_type == "anthropic":
        repaired = _merge_anthropic_roles(repaired)

    return (*system_msgs, *repaired)


def _clean_blocks(blocks: Sequence[ContentBlock]) -> tuple[ContentBlock, ...]:
    """Удаляет пустые `TextBlock` и пустые `ThinkingBlock`, сохраняя значимые блоки."""

    cleaned: list[ContentBlock] = []
    for block in blocks:
        if isinstance(block, TextBlock):
            if block.text == "":
                continue
            cleaned.append(block)
        elif isinstance(block, ThinkingBlock):
            if not block.thinking and not block.signature:
                continue
            cleaned.append(block)
        else:
            cleaned.append(block)
    return tuple(cleaned)


def _repair_tool_pairs(messages: Sequence[Message]) -> list[Message]:
    """Гарантирует парность `ToolCallBlock` ↔ `ToolResultBlock` для прерванных ходов."""

    output: list[Message] = []
    idx = 0
    total = len(messages)
    while idx < total:
        msg = messages[idx]
        if msg.role == "tool":
            # Осиротевший `tool` без предшествующего `assistant(tool_use)` отбрасывается.
            idx += 1
            continue

        if msg.role != "assistant":
            output.append(msg)
            idx += 1
            continue

        tool_calls = [b for b in msg.content if isinstance(b, ToolCallBlock)]
        if not tool_calls:
            output.append(msg)
            idx += 1
            continue

        expected_ids = [call.id for call in tool_calls]
        expected_set = set(expected_ids)
        output.append(msg)
        idx += 1

        # Собираем все непосредственно следующие `tool`-сообщения для этого assistant-шага.
        found_by_id: dict[str, ToolResultBlock] = {}
        while idx < total and messages[idx].role == "tool":
            for block in messages[idx].content:
                if isinstance(block, ToolResultBlock) and block.tool_call_id in expected_set:
                    found_by_id.setdefault(block.tool_call_id, block)
            idx += 1

        # Выстраиваем результаты в точном порядке `tool_calls`, синтезируя пропущенные.
        paired_results: list[ContentBlock] = []
        for call_id in expected_ids:
            existing = found_by_id.get(call_id)
            if existing is not None:
                paired_results.append(existing)
            else:
                paired_results.append(
                    ToolResultBlock(
                        tool_call_id=call_id,
                        content=INTERRUPTED_TOOL_MESSAGE,
                        is_error=True,
                        error_code=INTERRUPTED_TOOL_ERROR_CODE,
                    )
                )
        output.append(Message(role="tool", content=tuple(paired_results)))

    return output


def _merge_anthropic_roles(messages: Sequence[Message]) -> list[Message]:
    """Сливает смежные сообщения одной роли Anthropic (`tool` и `user` оба мапятся на `user`)."""

    merged: list[Message] = []
    for msg in messages:
        effective_role = "user" if msg.role == "tool" else msg.role
        if merged:
            prev = merged[-1]
            prev_effective = "user" if prev.role == "tool" else prev.role
            if prev_effective == effective_role:
                merged[-1] = Message(
                    role=effective_role,
                    content=(*prev.content, *msg.content),
                )
                continue
        merged.append(Message(role=effective_role, content=msg.content))
    return merged
