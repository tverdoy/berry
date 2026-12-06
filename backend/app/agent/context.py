"""Сборка контекста хода: системный промпт, summary, история, оценка и компактизация (D7).

Оценка размера контекста — эвристика: символы, делённые на четыре, плюс накладные
расходы сообщения. Числа usage от провайдера остаются источником истины для стоимости;
оценка нужна только для решения о сжатии. Системный промпт собирается в коде из
встроенной инструкции и названия проекта: в Phase 4 его заменят ролевые промпты.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from contextlib import aclosing
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.adapters import (
    BaseAdapter,
    Message,
    ModelRequest,
    ServedModel,
    TextBlock,
    TextDelta,
    ToolCallBlock,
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
from app.agent.usage import record_usage
from app.core.config import get_settings
from app.events.publisher import publish
from app.tools.models import AgentToolCall

CHARS_PER_TOKEN = 4
MESSAGE_OVERHEAD_TOKENS = 4
DEFAULT_SYSTEM_PROMPT = (
    "Ты помощник команды в проекте «{project}». Отвечай по существу и на языке "
    "собеседника. Если данных не хватает, скажи об этом, а не выдумывай."
)
SUMMARY_PREFIX = "Сводка предыдущих сообщений диалога:\n"
COMPACTION_SYSTEM_PROMPT = (
    "Сожми историю диалога в краткую сводку. Сохрани факты, решения, договорённости, "
    "имена и числа, без которых дальнейший разговор потеряет смысл. Ничего не добавляй "
    "от себя и не обращайся к собеседнику: сводка — память ассистента, а не сообщение."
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


def estimate_tokens(messages: Sequence[Message]) -> int:
    """Оценка размера контекста в токенах: символы / 4 плюс накладные расходы сообщения.

    Вызовы тулзов и их результаты тоже занимают место в окне: без их учёта ход с
    инструментами переоценил бы свой контекст (D2).
    """

    total = 0
    for message in messages:
        total += MESSAGE_OVERHEAD_TOKENS
        for block in message.content:
            if isinstance(block, TextBlock):
                total += len(block.text) // CHARS_PER_TOKEN
            elif isinstance(block, ToolCallBlock):
                arguments = json.dumps(block.arguments, ensure_ascii=False)
                total += (len(block.name) + len(arguments)) // CHARS_PER_TOKEN
            elif isinstance(block, ToolResultBlock):
                total += len(block.content) // CHARS_PER_TOKEN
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
        parts.append(f"[{name}] {label}: {text}")
    return "\n".join(parts) if parts else content


def build_request_messages(
    *,
    system_prompt: str,
    summary: AgentMessage | None,
    history: Sequence[AgentMessage],
    tool_calls: Sequence[AgentToolCall] = (),
) -> tuple[Message, ...]:
    """Системный промпт, summary сжатой истории и сообщения после границы сжатия.

    Сообщения и вызовы тулзов сливаются по общему номеру `seq`: сообщение ассистента
    с текстом, затем его вызовы, затем сообщение роли `tool` с результатами группы (D2).
    """

    messages = [Message.text("system", system_prompt)]
    if summary is not None:
        messages.append(Message.text("system", SUMMARY_PREFIX + summary.content))
    messages.extend(merge_context(history, tool_calls))
    return tuple(messages)


def merge_context(
    history: Sequence[AgentMessage], tool_calls: Sequence[AgentToolCall]
) -> list[Message]:
    """Сообщения и вызовы тулзов в общем порядке сессии.

    Вызовы попадают в сообщение ассистента, результаты — в сообщение роли `tool`
    группы: так протокол вызова тулзов остаётся связным (D2).
    """

    items: list[tuple[int, int, AgentMessage | AgentToolCall]] = [
        (item.seq, 0, item) for item in history
    ]
    items.extend((item.seq, 1, item) for item in tool_calls)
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
            call = item
            if not isinstance(call, AgentToolCall):  # pragma: no cover - защита типов
                continue
            pending.append(call)
            block = ToolCallBlock(id=str(call.id), name=call.name, arguments=call.arguments)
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
            result_blocks = _result_blocks(pending)
            if not result_blocks:
                # Записи вызова нет: результат берётся из сохранённого сообщения.
                result_blocks = _result_blocks_from_message(message.content)
            result.append(Message(role="tool", content=tuple(result_blocks)))
            pending = []
            continue
        flush()
        role = message.role
        blocks = [TextBlock(message.content)]
    flush()
    if pending:
        # Вызовы без сообщения роли `tool`: результат всё равно должен попасть в модель.
        result.append(Message(role="tool", content=tuple(_result_blocks(pending))))
    return result


def _result_blocks(calls: Sequence[AgentToolCall]) -> list[ToolResultBlock]:
    """Результаты вызовов группы: идентификатор вызова и текст результата."""

    return [
        ToolResultBlock(
            tool_call_id=str(call.id),
            content=call.result or "",
            is_error=call.is_error,
        )
        for call in calls
    ]


def _result_blocks_from_message(content: str) -> list[ToolResultBlock]:
    """Результаты из сохранённого сообщения роли tool.

    Сообщение — источник истины для результата: записи вызова может не быть
    (вызов не дошёл до исполнителя), а модель всё равно должна увидеть результат.
    """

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
                tool_call_id=str(item.get("tool_call_id") or ""),
                content=str(item.get("content") or ""),
                is_error=bool(item.get("is_error")),
            )
        )
    return blocks


async def load_conversation(
    session: AsyncSession, *, agent_session: AgentSession, system_prompt: str
) -> Conversation:
    """Контекст сессии: последний summary, сообщения и вызовы после его границы."""

    rows = list(
        (
            await session.execute(
                select(AgentMessage)
                .where(AgentMessage.session_id == agent_session.id)
                .order_by(AgentMessage.seq)
            )
        )
        .scalars()
        .all()
    )
    calls = list(
        (
            await session.execute(
                select(AgentToolCall)
                .where(AgentToolCall.session_id == agent_session.id)
                .order_by(AgentToolCall.seq)
            )
        )
        .scalars()
        .all()
    )
    summary = next((item for item in reversed(rows) if item.role == MESSAGE_ROLE_SUMMARY), None)
    boundary = 0
    if summary is not None and summary.covers_through_seq is not None:
        boundary = summary.covers_through_seq
    history = tuple(
        item
        for item in rows
        if item.seq > boundary
        and item.role in (MESSAGE_ROLE_USER, MESSAGE_ROLE_ASSISTANT, MESSAGE_ROLE_TOOL)
    )
    tool_calls = tuple(item for item in calls if item.seq > boundary)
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
    conversation: Conversation, *, context_window: int, threshold: float | None = None
) -> bool:
    """Превышает ли оценка контекста порог от окна модели."""

    limit = context_window * (
        threshold if threshold is not None else get_settings().agent_compaction_threshold
    )
    return estimate_tokens(conversation.messages) > limit


def messages_to_compact(
    conversation: Conversation, *, keep: int | None = None
) -> tuple[AgentMessage, ...]:
    """Старые сообщения, которые пойдут в summary: всё, кроме последних `keep`."""

    return compaction_plan(conversation, keep=keep).messages


def compaction_plan(conversation: Conversation, *, keep: int | None = None) -> CompactionPlan:
    """Сообщения и вызовы тулзов, которые уходят в summary, и граница сжатия.

    Граница покрывает и вызовы, и их результаты: после неё в модель попадает только
    то, что не сжато, поэтому порядок сохраняется (D2).
    """

    keep_count = keep if keep is not None else get_settings().agent_compaction_keep_messages
    history = conversation.history
    if len(history) <= keep_count:
        return CompactionPlan((), (), 0, len(history))
    old = history[: len(history) - keep_count]
    boundary = old[-1].seq
    calls = tuple(item for item in conversation.tool_calls if item.seq <= boundary)
    covers = max([boundary, *(item.seq for item in calls)])
    return CompactionPlan(
        messages=old,
        tool_calls=calls,
        covers_through_seq=covers,
        kept_messages=len(history) - len(old),
    )


async def summarize_history(
    *,
    adapter: BaseAdapter,
    model: ProviderModel,
    messages: Sequence[Message],
    session_id: str | None = None,
) -> tuple[str, Usage | None, str | None]:
    """Сжимает сообщения в summary одним вызовом модели.

    Отказ провайдера и пустой ответ — `CompactionError`: ход завершится отказом, а не
    молчаливым усечением истории. Третьим значением возвращается идентификатор модели,
    которую провайдер обслужил на самом деле (D15).
    """

    request = ModelRequest(
        model=model.model_id,
        messages=(Message.text("system", COMPACTION_SYSTEM_PROMPT), *messages),
        max_output_tokens=model.max_output_tokens,
        stream=model.supports_streaming,
        session_id=session_id,
    )
    parts: list[str] = []
    usage: Usage | None = None
    served_model: str | None = None
    try:
        async with aclosing(adapter.stream(request)) as events:
            async for event in events:
                if isinstance(event, TextDelta):
                    parts.append(event.text)
                elif isinstance(event, Usage):
                    usage = event
                elif isinstance(event, ServedModel):
                    served_model = event.model
    except ProviderError as exc:
        raise CompactionError from exc
    text = "".join(parts).strip()
    if not text:
        raise CompactionError
    return text, usage, served_model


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
