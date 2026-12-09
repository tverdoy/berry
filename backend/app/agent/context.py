"""Сборка контекста хода v2: транскрипт, оценка и многоуровневая компактизация (D2, D8).

Ключевые свойства v2:
- Скрипто-осознанная оценка токенов (латиница ~4 симв/токен, кириллица/CJK ~1.5 симв/токен),
  учёт JSON-схем тулзов, резервирование `max_output_tokens` и калибровка по фактическому `usage`.
- Загрузка из БД строго после границы последнего summary (`WHERE seq > boundary`).
- Поддержка структурированных `blocks` JSONB (с оригинальными `provider_call_id` и `thinking`)
  с обратной совместимостью для legacy-записей и обязательным `sanitize_transcript()`.
- Многоуровневая компактизация:
  - Слой 1 ($0): сворачивание старых крупных `tool_result` за пределами последних групп.
  - Слой 2 (LLM): rolling summary `[previous_summary] + old_atomic_groups` по атомарным
    группам (без разрыва `assistant(tool_use)` + `tool(tool_result)`), с чанкингом и fallback.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Sequence
from contextlib import aclosing
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.adapters import (
    BaseAdapter,
    Message,
    ModelRequest,
    ServedModel,
    TextBlock,
    TextDelta,
    ThinkingBlock,
    ToolCallBlock,
    ToolDefinition,
    ToolResultBlock,
    Usage,
)
from app.agent.adapters.base import ContentBlock
from app.agent.errors import ProviderError
from app.agent.events import AGENT_CONTEXT_COMPACTED
from app.agent.messages import add_message
from app.agent.models import (
    MESSAGE_ROLE_ASSISTANT,
    MESSAGE_ROLE_SUMMARY,
    MESSAGE_ROLE_TOOL,
    MESSAGE_ROLE_USER,
    USAGE_PURPOSE_COMPACTION,
    AgentMessage,
    AgentSession,
    AgentTurn,
    ProviderModel,
)
from app.agent.transcript import deserialize_blocks, sanitize_transcript
from app.agent.usage import record_usage
from app.core.config import get_settings
from app.events.publisher import publish
from app.observability.metrics import record_fallback
from app.tools.models import AgentToolCall

if TYPE_CHECKING:
    from app.agent.assignments import ResolvedModel

CHARS_PER_TOKEN = 4
MESSAGE_OVERHEAD_TOKENS = 4
COLLAPSE_TOOL_RESULT_MIN_CHARS = 600
COLLAPSE_TOOL_RESULT_PREVIEW_CHARS = 200
COLLAPSE_KEEP_RECENT_GROUPS = 2
CHUNK_CONTEXT_RATIO = 0.65

DEFAULT_SYSTEM_PROMPT = (
    "Ты помощник команды в проекте «{project}». Отвечай по существу и на языке "
    "собеседника. Если данных не хватает, скажи об этом, а не выдумывай."
)
SUMMARY_PREFIX = "Сводка предыдущих сообщений диалога:\n"
COMPACTION_SYSTEM_PROMPT = (
    "Сожми историю диалога в краткую сводку. Сохрани факты, решения, договорённости, "
    "изменённые файлы, ошибки, имена и числа, без которых дальнейший разговор потеряет смысл. "
    "Если передана предыдущая сводка — обнови и объедини её с новыми событиями, не теряя "
    "критических фактов. Ничего не добавляй от себя и не обращайся к собеседнику: "
    "сводка — память ассистента, а не сообщение."
)


class CompactionError(Exception):
    """Сжатие истории не удалось: ход завершается отказом, а не молчаливым усечением."""

    code = "compaction_failed"


@dataclass(frozen=True, slots=True)
class Conversation:
    """Контекст хода: сообщения для модели, история после границы сжатия и summary.

    `tool_calls` — вызовы тулзов после границы сжатия: они делят с сообщениями одну
    нумерацию сессии, поэтому порядок контекста общий (D2).
    """

    messages: tuple[Message, ...]
    history: tuple[AgentMessage, ...]
    summary: AgentMessage | None
    tool_calls: tuple[AgentToolCall, ...] = ()


@dataclass(frozen=True, slots=True)
class CompactionPlan:
    """План сжатия: сообщения и вызовы, которые уходят в summary, и граница сжатия."""

    messages: tuple[AgentMessage, ...]
    tool_calls: tuple[AgentToolCall, ...]
    covers_through_seq: int
    kept_messages: int


def build_system_prompt(project_name: str) -> str:
    """Системный промпт хода: встроенная инструкция и название проекта."""

    return DEFAULT_SYSTEM_PROMPT.format(project=project_name)


def estimate_text_tokens(text: str) -> int:
    """Оценка токенов текста с учётом алфавита: ASCII ~4 симв/токен, кириллица/CJK ~1.5."""

    if not text:
        return 0
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    non_ascii_chars = len(text) - ascii_chars
    ascii_tokens = ascii_chars // CHARS_PER_TOKEN
    non_ascii_tokens = math.ceil(non_ascii_chars / 1.5) if non_ascii_chars else 0
    return ascii_tokens + non_ascii_tokens


def estimate_tools_tokens(tools: Sequence[ToolDefinition]) -> int:
    """Оценка накладных расходов JSON-схем передаваемых модели тулзов."""

    total = 0
    for tool in tools:
        schema = json.dumps(tool.parameters, ensure_ascii=False)
        total += MESSAGE_OVERHEAD_TOKENS + estimate_text_tokens(
            tool.name + " " + tool.description + " " + schema
        )
    return total


def estimate_tokens(messages: Sequence[Message]) -> int:
    """Оценка размера контекста в токенах с учётом кириллицы, thinking и тулзов (D2, D8)."""

    total = 0
    for message in messages:
        total += MESSAGE_OVERHEAD_TOKENS
        for block in message.content:
            if isinstance(block, TextBlock):
                total += estimate_text_tokens(block.text)
            elif isinstance(block, ThinkingBlock):
                total += estimate_text_tokens(block.thinking)
            elif isinstance(block, ToolCallBlock):
                arguments = json.dumps(block.arguments, ensure_ascii=False)
                total += estimate_text_tokens(block.name) + estimate_text_tokens(arguments)
            elif isinstance(block, ToolResultBlock):
                total += estimate_text_tokens(block.content)
    return total


def to_request_message(message: AgentMessage) -> Message:
    """Сообщение истории в нейтральном формате адаптера."""

    if message.role == MESSAGE_ROLE_USER:
        return Message.text("user", message.content)
    if message.role == MESSAGE_ROLE_TOOL:
        return Message.text("user", tool_results_text(message.content))
    return Message.text("assistant", message.content)


def tool_results_text(content: str) -> str:
    """Результаты вызовов тулзов как текст: для сводки и для чтения глазами."""

    try:
        items = json.loads(content)
    except ValueError:
        return content
    if not isinstance(items, list):
        return content
    parts: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "тулз")
        text = str(item.get("content") or "")
        label = "ошибка" if item.get("is_error") else "результат"
        code = item.get("error_code")
        code_suffix = f" ({code})" if code else ""
        parts.append(f"[{name}] {label}{code_suffix}: {text}")
    return "\n".join(parts) if parts else content


def build_request_messages(
    *,
    system_prompt: str,
    summary: AgentMessage | None,
    history: Sequence[AgentMessage],
    tool_calls: Sequence[AgentToolCall] = (),
) -> tuple[Message, ...]:
    """Системный промпт, summary сжатой истории и валидированный транскрипт (D2, D8)."""

    messages = [Message.text("system", system_prompt)]
    if summary is not None:
        messages.append(Message.text("system", SUMMARY_PREFIX + summary.content))
    messages.extend(merge_context(history, tool_calls))
    return sanitize_transcript(messages, provider_type="neutral")


def merge_context(
    history: Sequence[AgentMessage], tool_calls: Sequence[AgentToolCall]
) -> list[Message]:
    """Сообщения и вызовы тулзов в общем порядке сессии с поддержкой `blocks` JSONB (D2, D8)."""

    # Вызовы, уже сохранённые в структурированных `blocks` ассистента, не дублируются.
    embedded_call_ids: set[str] = set()
    for msg in history:
        if msg.role == MESSAGE_ROLE_ASSISTANT and msg.blocks:
            for blk in deserialize_blocks(msg.blocks):
                if isinstance(blk, ToolCallBlock):
                    embedded_call_ids.add(blk.id)
                    if blk.execution_id:
                        embedded_call_ids.add(blk.execution_id)

    items: list[tuple[int, int, AgentMessage | AgentToolCall]] = [
        (item.seq, 0, item) for item in history
    ]
    for call in tool_calls:
        call_keys = {str(call.id)}
        if call.provider_call_id:
            call_keys.add(call.provider_call_id)
        if call_keys.isdisjoint(embedded_call_ids):
            items.append((call.seq, 1, call))
    items.sort(key=lambda entry: (entry[0], entry[1]))

    result: list[Message] = []
    blocks: list[ContentBlock] = []
    role: str | None = None
    pending: list[AgentToolCall] = []

    def flush() -> None:
        nonlocal blocks, role
        if role is not None and blocks:
            result.append(Message(role=role, content=tuple(blocks)))  # type: ignore[arg-type]
        blocks = []
        role = None

    for _seq, kind, item in items:
        if kind == 1:
            if not isinstance(item, AgentToolCall):  # pragma: no cover - защита типов
                continue
            pending.append(item)
            block = ToolCallBlock(
                id=item.provider_call_id or str(item.id),
                name=item.name,
                arguments=item.arguments,
                execution_id=str(item.id),
            )
            if role == "assistant":
                blocks.append(block)
            else:
                flush()
                role = "assistant"
                blocks = [block]
            continue
        message = item
        if not isinstance(message, AgentMessage):  # pragma: no cover - защита типов
            continue
        if message.role == MESSAGE_ROLE_TOOL:
            flush()
            result_blocks: list[ToolResultBlock] = []
            if message.blocks:
                result_blocks = [
                    blk
                    for blk in deserialize_blocks(message.blocks)
                    if isinstance(blk, ToolResultBlock)
                ]
            if not result_blocks:
                result_blocks = _result_blocks(pending)
            if not result_blocks:
                result_blocks = _result_blocks_from_message(message.content)
            if result_blocks:
                result.append(Message(role="tool", content=tuple(result_blocks)))
            pending = []
            continue
        flush()
        role = message.role
        if message.blocks:
            parsed = list(deserialize_blocks(message.blocks))
            blocks = parsed if parsed else ([TextBlock(message.content)] if message.content else [])
        else:
            blocks = [TextBlock(message.content)] if message.content else []
    flush()
    if pending:
        # Вызовы без сообщения роли `tool`: результат всё равно должен попасть в модель.
        result.append(Message(role="tool", content=tuple(_result_blocks(pending))))
    return result


def _result_blocks(calls: Sequence[AgentToolCall]) -> list[ToolResultBlock]:
    """Результаты вызовов группы: оригинальный `provider_call_id` (или UUID) и текст результата."""

    return [
        ToolResultBlock(
            tool_call_id=call.provider_call_id or str(call.id),
            content=call.result or "",
            is_error=call.is_error,
            error_code=call.error_code,
            execution_id=str(call.id),
            name=call.name,
        )
        for call in calls
    ]


def _result_blocks_from_message(content: str) -> list[ToolResultBlock]:
    """Результаты из сохранённого сообщения роли tool."""

    try:
        items = json.loads(content)
    except ValueError:
        return []
    if not isinstance(items, list):
        return []
    blocks: list[ToolResultBlock] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        blocks.append(
            ToolResultBlock(
                tool_call_id=str(item.get("provider_call_id") or item.get("tool_call_id") or ""),
                content=str(item.get("content") or ""),
                is_error=bool(item.get("is_error")),
                error_code=str(item["error_code"]) if item.get("error_code") else None,
                execution_id=str(item["tool_call_id"]) if item.get("tool_call_id") else None,
                name=str(item["name"]) if item.get("name") else None,
            )
        )
    return blocks


async def load_conversation(
    session: AsyncSession, *, agent_session: AgentSession, system_prompt: str
) -> Conversation:
    """Контекст сессии: читает из БД ТОЛЬКО последний summary и строки `WHERE seq > boundary`."""

    summary = (
        await session.execute(
            select(AgentMessage)
            .where(
                AgentMessage.session_id == agent_session.id,
                AgentMessage.role == MESSAGE_ROLE_SUMMARY,
            )
            .order_by(AgentMessage.seq.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    boundary = 0
    if summary is not None and summary.covers_through_seq is not None:
        boundary = summary.covers_through_seq

    history = tuple(
        (
            await session.execute(
                select(AgentMessage)
                .where(
                    AgentMessage.session_id == agent_session.id,
                    AgentMessage.seq > boundary,
                    AgentMessage.role.in_(
                        (MESSAGE_ROLE_USER, MESSAGE_ROLE_ASSISTANT, MESSAGE_ROLE_TOOL)
                    ),
                )
                .order_by(AgentMessage.seq)
            )
        )
        .scalars()
        .all()
    )
    tool_calls = tuple(
        (
            await session.execute(
                select(AgentToolCall)
                .where(
                    AgentToolCall.session_id == agent_session.id,
                    AgentToolCall.seq > boundary,
                )
                .order_by(AgentToolCall.seq)
            )
        )
        .scalars()
        .all()
    )
    return Conversation(
        messages=build_request_messages(
            system_prompt=system_prompt,
            summary=summary,
            history=history,
            tool_calls=tool_calls,
        ),
        history=history,
        summary=summary,
        tool_calls=tool_calls,
    )


def rebuild_conversation(
    *,
    system_prompt: str,
    summary: AgentMessage,
    history: Sequence[AgentMessage],
    tool_calls: Sequence[AgentToolCall] = (),
) -> Conversation:
    """Контекст после сжатия: новый summary, оставленные сообщения и вызовы."""

    return Conversation(
        messages=build_request_messages(
            system_prompt=system_prompt,
            summary=summary,
            history=history,
            tool_calls=tool_calls,
        ),
        history=tuple(history),
        summary=summary,
        tool_calls=tuple(tool_calls),
    )


def needs_compaction(
    conversation: Conversation,
    *,
    context_window: int,
    threshold: float | None = None,
    tools: Sequence[ToolDefinition] = (),
    max_output_tokens: int = 0,
    last_input_tokens: int | None = None,
) -> bool:
    """Превышает ли оценка контекста (+ схемы тулзов + резерв выхода + usage) порог окна."""

    ratio = threshold if threshold is not None else get_settings().agent_compaction_threshold
    reserved_output = min(max(max_output_tokens, 0), max(context_window // 2, 0))
    usable_window = max(context_window - reserved_output, 1)
    limit = usable_window * ratio
    estimated = estimate_tokens(conversation.messages) + estimate_tools_tokens(tools)
    if last_input_tokens is not None and last_input_tokens > estimated:
        estimated = last_input_tokens
    return estimated > limit


def split_atomic_groups(history: Sequence[AgentMessage]) -> list[tuple[AgentMessage, ...]]:
    """Разбивает историю на атомарные группы: пара `assistant + tool` никогда не разрывается."""

    groups: list[list[AgentMessage]] = []
    for item in history:
        if (
            item.role == MESSAGE_ROLE_TOOL
            and groups
            and groups[-1][-1].role == MESSAGE_ROLE_ASSISTANT
        ):
            groups[-1].append(item)
        elif item.role == MESSAGE_ROLE_TOOL and groups:
            groups[-1].append(item)
        else:
            groups.append([item])
    return [tuple(group) for group in groups]


def collapse_old_tool_results(
    conversation: Conversation,
    *,
    keep_recent_groups: int = COLLAPSE_KEEP_RECENT_GROUPS,
    min_chars: int = COLLAPSE_TOOL_RESULT_MIN_CHARS,
    preview_chars: int = COLLAPSE_TOOL_RESULT_PREVIEW_CHARS,
) -> tuple[Conversation, bool]:
    """Слой 1 ($0): сворачивает крупные `tool_result` старше последних `keep_recent_groups` групп.

    БД не изменяется: сворачиваются только сообщения в `conversation.messages`, отправляемые модели.
    """

    non_system_indices = [
        idx for idx, msg in enumerate(conversation.messages) if msg.role != "system"
    ]
    # Группируем не-системные сообщения в атомарные единицы (assistant+tool = одна единица).
    units: list[list[int]] = []
    for idx in non_system_indices:
        msg = conversation.messages[idx]
        if (
            msg.role == "tool"
            and units
            and conversation.messages[units[-1][-1]].role == "assistant"
        ):
            units[-1].append(idx)
        else:
            units.append([idx])

    if len(units) <= keep_recent_groups:
        return conversation, False

    collapsible_indices = {idx for unit in units[: len(units) - keep_recent_groups] for idx in unit}
    changed = False
    new_messages: list[Message] = []
    for idx, msg in enumerate(conversation.messages):
        if idx not in collapsible_indices or msg.role != "tool":
            new_messages.append(msg)
            continue
        updated_blocks: list[ContentBlock] = []
        for blk in msg.content:
            if isinstance(blk, ToolResultBlock) and len(blk.content) >= min_chars:
                changed = True
                tool_label = blk.name or "tool"
                preview = blk.content[:preview_chars].replace("\n", " ")
                summary_stub = (
                    f"[tool_result collapsed: {tool_label}, {len(blk.content)} chars, "
                    f"is_error={str(blk.is_error).lower()}] {preview}..."
                )
                updated_blocks.append(
                    ToolResultBlock(
                        tool_call_id=blk.tool_call_id,
                        content=summary_stub,
                        is_error=blk.is_error,
                        error_code=blk.error_code,
                        execution_id=blk.execution_id,
                        name=blk.name,
                    )
                )
            else:
                updated_blocks.append(blk)
        new_messages.append(Message(role=msg.role, content=tuple(updated_blocks)))

    if not changed:
        return conversation, False
    return (
        Conversation(
            messages=tuple(new_messages),
            history=conversation.history,
            summary=conversation.summary,
            tool_calls=conversation.tool_calls,
        ),
        True,
    )


def messages_to_compact(
    conversation: Conversation, *, keep: int | None = None
) -> tuple[AgentMessage, ...]:
    """Старые сообщения, которые пойдут в summary: всё, кроме последних `keep`."""

    return compaction_plan(conversation, keep=keep).messages


def compaction_plan(conversation: Conversation, *, keep: int | None = None) -> CompactionPlan:
    """Атомарный план сжатия: никогда не разрывает пару `assistant(tool_use)` + `tool(tool_result)`.

    Граница покрывает и вызовы, и их результаты; оставшаяся часть `kept` всегда сохраняет
    целые атомарные группы (D2, D8).
    """

    keep_count = keep if keep is not None else get_settings().agent_compaction_keep_messages
    history = conversation.history
    if len(history) <= keep_count:
        return CompactionPlan((), (), 0, len(history))

    groups = split_atomic_groups(history)
    if len(groups) <= 1:
        return CompactionPlan((), (), 0, len(history))

    kept_groups: list[tuple[AgentMessage, ...]] = []
    kept_total = 0
    for group in reversed(groups):
        if kept_total >= keep_count and len(kept_groups) >= 1:
            break
        kept_groups.append(group)
        kept_total += len(group)
    kept_groups.reverse()

    old_group_count = len(groups) - len(kept_groups)
    if old_group_count <= 0:
        return CompactionPlan((), (), 0, len(history))

    old = tuple(msg for grp in groups[:old_group_count] for msg in grp)
    kept_first_seq = kept_groups[0][0].seq
    # Включаем все вызовы тулзов строго до первого оставленного сообщения (не теряя и не дробя).
    calls = tuple(item for item in conversation.tool_calls if item.seq < kept_first_seq)
    covers = max([old[-1].seq, *(item.seq for item in calls)])
    return CompactionPlan(
        messages=old,
        tool_calls=calls,
        covers_through_seq=covers,
        kept_messages=len(history) - len(old),
    )


def build_summary_input(
    messages: Sequence[AgentMessage],
    tool_calls: Sequence[AgentToolCall],
    *,
    previous_summary: AgentMessage | None = None,
) -> list[Message]:
    """Вход для rolling-сводки: `[previous_summary] + old_atomic_groups` в порядке `seq`."""

    result: list[Message] = []
    if previous_summary is not None and previous_summary.content.strip():
        result.append(
            Message.text(
                "user",
                f"Предыдущая сводка диалога:\n{previous_summary.content.strip()}",
            )
        )
    items: list[tuple[int, Message]] = [(item.seq, to_request_message(item)) for item in messages]
    items.extend((item.seq, _tool_call_summary_message(item)) for item in tool_calls)
    items.sort(key=lambda entry: entry[0])
    result.extend(message for _seq, message in items)
    return result


def _tool_call_summary_message(call: AgentToolCall) -> Message:
    arguments = json.dumps(call.arguments, ensure_ascii=False)
    return Message.text("user", f"Вызов тулза {call.name}: {arguments}")


def _chunk_messages_for_window(
    messages: Sequence[Message], *, max_tokens: int
) -> list[list[Message]]:
    """Делит вход сводки на чанки, каждый из которых помещается в `max_tokens`."""

    if not messages:
        return [[]]
    chunks: list[list[Message]] = []
    current: list[Message] = []
    current_tokens = 0
    budget = max(max_tokens, 64)
    for msg in messages:
        msg_tokens = estimate_tokens((msg,))
        if current and current_tokens + msg_tokens > budget:
            chunks.append(current)
            current = [msg]
            current_tokens = msg_tokens
        else:
            current.append(msg)
            current_tokens += msg_tokens
    if current:
        chunks.append(current)
    return chunks


async def summarize_history(
    *,
    adapter: BaseAdapter,
    model: ProviderModel,
    messages: Sequence[Message],
    session_id: str | None = None,
) -> tuple[str, Usage | None, str | None]:
    """Сжимает сообщения в summary одним или несколькими (чанкинг) вызовами модели.

    Отказ провайдера и пустой ответ — `CompactionError`: ход завершится отказом, а не
    молчаливым усечением истории.
    """

    chunk_budget = max(int(model.context_window * CHUNK_CONTEXT_RATIO), 256)
    chunks = _chunk_messages_for_window(messages, max_tokens=chunk_budget)

    rolling_summary: str | None = None
    total_usage: Usage | None = None
    last_served_model: str | None = None

    for chunk in chunks:
        chunk_input: list[Message] = []
        if rolling_summary is not None:
            chunk_input.append(Message.text("user", f"Промежуточная сводка:\n{rolling_summary}"))
        chunk_input.extend(chunk)
        request = ModelRequest(
            model=model.model_id,
            messages=(Message.text("system", COMPACTION_SYSTEM_PROMPT), *chunk_input),
            max_output_tokens=model.max_output_tokens,
            stream=model.supports_streaming,
            session_id=session_id,
            max_tokens_param=model.max_tokens_param,
            supports_temperature=model.supports_temperature,
            supports_stream_options=model.supports_stream_options,
        )
        parts: list[str] = []
        chunk_usage: Usage | None = None
        served_model: str | None = None
        try:
            async with aclosing(adapter.stream(request)) as events:
                async for event in events:
                    if isinstance(event, TextDelta):
                        parts.append(event.text)
                    elif isinstance(event, Usage):
                        chunk_usage = event
                    elif isinstance(event, ServedModel):
                        served_model = event.model
        except ProviderError as exc:
            raise CompactionError from exc
        text = "".join(parts).strip()
        if not text:
            raise CompactionError
        rolling_summary = text
        if served_model is not None:
            last_served_model = served_model
        if chunk_usage is not None:
            if total_usage is None:
                total_usage = chunk_usage
            else:
                total_usage = Usage(
                    input_tokens=total_usage.input_tokens + chunk_usage.input_tokens,
                    output_tokens=total_usage.output_tokens + chunk_usage.output_tokens,
                    cached_tokens=total_usage.cached_tokens + chunk_usage.cached_tokens,
                    cache_creation_tokens=(
                        total_usage.cache_creation_tokens + chunk_usage.cache_creation_tokens
                    ),
                    reasoning_tokens=total_usage.reasoning_tokens + chunk_usage.reasoning_tokens,
                )

    if not rolling_summary:
        raise CompactionError
    return rolling_summary, total_usage, last_served_model


async def summarize_with_fallback(
    *,
    chain: Sequence[ResolvedModel],
    messages: Sequence[Message],
    build_adapter_fn: Callable[[ResolvedModel], BaseAdapter],
    session_id: str | None = None,
) -> tuple[ResolvedModel, str, Usage | None, str | None]:
    """Пробует сжать историю через всю fallback-цепочку моделей (D2, D8)."""

    if not chain:
        raise CompactionError("Цепочка моделей для компактизации пуста")
    last_error: Exception | None = None
    for idx, resolved in enumerate(chain):
        adapter = build_adapter_fn(resolved)
        try:
            text, usage, served_model = await summarize_history(
                adapter=adapter,
                model=resolved.model,
                messages=messages,
                session_id=session_id,
            )
            return resolved, text, usage, served_model
        except CompactionError as exc:
            last_error = exc
            if idx + 1 < len(chain):
                record_fallback(
                    provider_type=resolved.provider.type,
                    model=resolved.model.model_id,
                )
    raise CompactionError("Все модели цепочки не смогли выполнить компактизацию") from last_error


async def store_summary(
    session: AsyncSession,
    *,
    agent_session: AgentSession,
    turn: AgentTurn,
    model: ProviderModel,
    provider_type: str,
    text: str,
    covers_through_seq: int,
    kept_messages: int,
    usage: Usage | None,
    served_model: str | None = None,
) -> AgentMessage:
    """Сохраняет summary как сообщение сессии и публикует событие сжатия.

    Исходные сообщения остаются в истории: граница сжатия — `covers_through_seq`.
    """

    added = await add_message(
        session,
        agent_session=agent_session,
        role=MESSAGE_ROLE_SUMMARY,
        content=text,
        turn_id=turn.id,
        covers_through_seq=covers_through_seq,
    )
    summary = added.message
    await publish(
        session,
        event_type=AGENT_CONTEXT_COMPACTED,
        payload={
            "entity_id": str(summary.id),
            "session_id": str(agent_session.id),
            "turn_id": str(turn.id),
            "model_id": str(model.id),
            "covers_through_seq": covers_through_seq,
            "kept_messages": kept_messages,
            "summary_length": len(text),
        },
        idempotency_key=f"agent_message:{summary.id}:compacted",
        workspace_id=agent_session.workspace_id,
    )
    if usage is not None:
        await record_usage(
            session,
            agent_session=agent_session,
            turn=turn,
            model=model,
            provider_type=provider_type,
            usage=usage,
            purpose=USAGE_PURPOSE_COMPACTION,
            served_model=served_model,
        )
    return summary
