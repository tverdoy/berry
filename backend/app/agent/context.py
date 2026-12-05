"""Сборка контекста хода: системный промпт, summary, история, оценка и компактизация (D7).

Оценка размера контекста — эвристика: символы, делённые на четыре, плюс накладные
расходы сообщения. Числа usage от провайдера остаются источником истины для стоимости;
оценка нужна только для решения о сжатии. Системный промпт собирается в коде из
встроенной инструкции и названия проекта: в Phase 4 его заменят ролевые промпты.
"""

from __future__ import annotations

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
    Usage,
)
from app.agent.errors import ProviderError
from app.agent.events import AGENT_CONTEXT_COMPACTED
from app.agent.messages import add_message
from app.agent.models import (
    MESSAGE_ROLE_ASSISTANT,
    MESSAGE_ROLE_SUMMARY,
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
    """Контекст хода: сообщения для модели, история после границы сжатия и summary."""

    messages: tuple[Message, ...]
    history: tuple[AgentMessage, ...]
    summary: AgentMessage | None


def build_system_prompt(project_name: str) -> str:
    """Системный промпт хода: встроенная инструкция и название проекта."""

    return DEFAULT_SYSTEM_PROMPT.format(project=project_name)


def estimate_tokens(messages: Sequence[Message]) -> int:
    """Оценка размера контекста в токенах: символы / 4 плюс накладные расходы сообщения."""

    total = 0
    for message in messages:
        total += MESSAGE_OVERHEAD_TOKENS
        for block in message.content:
            if isinstance(block, TextBlock):
                total += len(block.text) // CHARS_PER_TOKEN
    return total


def to_request_message(message: AgentMessage) -> Message:
    """Сообщение истории в нейтральном формате адаптера."""

    if message.role == MESSAGE_ROLE_USER:
        return Message.text("user", message.content)
    return Message.text("assistant", message.content)


def build_request_messages(
    *,
    system_prompt: str,
    summary: AgentMessage | None,
    history: Sequence[AgentMessage],
) -> tuple[Message, ...]:
    """Системный промпт, summary сжатой истории и сообщения после границы сжатия."""

    messages = [Message.text("system", system_prompt)]
    if summary is not None:
        messages.append(Message.text("system", SUMMARY_PREFIX + summary.content))
    messages.extend(to_request_message(item) for item in history)
    return tuple(messages)


async def load_conversation(
    session: AsyncSession, *, agent_session: AgentSession, system_prompt: str
) -> Conversation:
    """Контекст сессии: последний summary и сообщения после его границы."""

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
    summary = next((item for item in reversed(rows) if item.role == MESSAGE_ROLE_SUMMARY), None)
    boundary = 0
    if summary is not None and summary.covers_through_seq is not None:
        boundary = summary.covers_through_seq
    history = tuple(
        item
        for item in rows
        if item.seq > boundary and item.role in (MESSAGE_ROLE_USER, MESSAGE_ROLE_ASSISTANT)
    )
    return Conversation(
        messages=build_request_messages(
            system_prompt=system_prompt, summary=summary, history=history
        ),
        history=history,
        summary=summary,
    )


def rebuild_conversation(
    *, system_prompt: str, summary: AgentMessage, history: Sequence[AgentMessage]
) -> Conversation:
    """Контекст после сжатия: новый summary и оставленные сообщения."""

    return Conversation(
        messages=build_request_messages(
            system_prompt=system_prompt, summary=summary, history=history
        ),
        history=tuple(history),
        summary=summary,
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

    keep_count = keep if keep is not None else get_settings().agent_compaction_keep_messages
    if len(conversation.history) <= keep_count:
        return ()
    return conversation.history[: len(conversation.history) - keep_count]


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
