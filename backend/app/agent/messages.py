"""Сообщения сессии агента: добавление с идемпотентностью и история по страницам.

Текст сообщения хранится только в `agent_messages`: в событие event log попадают
идентификаторы, роль, порядковый номер и длина текста (D10). Порядок задаётся `seq` —
строка сессии блокируется на время вставки, поэтому `seq` монотонен и совпадает с
порядком записи (D4).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.errors import SessionArchivedError
from app.agent.events import AGENT_MESSAGE_ADDED
from app.agent.models import (
    MESSAGE_ROLE_ASSISTANT,
    MESSAGE_ROLE_SUMMARY,
    MESSAGE_ROLE_TOOL,
    MESSAGE_ROLE_USER,
    SESSION_ACTIVE,
    AgentMessage,
    AgentSession,
)
from app.core.errors import ValidationError
from app.events.publisher import publish
from app.tools.models import AgentToolCall

MESSAGE_ROLES = (
    MESSAGE_ROLE_USER,
    MESSAGE_ROLE_ASSISTANT,
    MESSAGE_ROLE_SUMMARY,
    MESSAGE_ROLE_TOOL,
)
MAX_CLIENT_MESSAGE_ID_LENGTH = 128
DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200


@dataclass(frozen=True, slots=True)
class AddedMessage:
    """Результат добавления сообщения: сообщение и признак новой записи."""

    message: AgentMessage
    created: bool


@dataclass(frozen=True, slots=True)
class MessagePage:
    """Страница истории: сообщения в порядке добавления и курсор более старых."""

    messages: list[AgentMessage]
    has_more: bool
    next_before_seq: int | None


@dataclass(frozen=True, slots=True)
class ToolResultRecord:
    """Результат вызова тулза для сообщения роли `tool` (D2, D8)."""

    tool_call_id: uuid.UUID
    name: str
    content: str
    is_error: bool = False
    error_code: str | None = None
    provider_call_id: str | None = None


async def find_message_by_client_id(
    session: AsyncSession, *, session_id: uuid.UUID, client_message_id: str
) -> AgentMessage | None:
    """Сообщение, отправленное клиентом с этим идентификатором, если оно уже есть."""

    result = await session.execute(
        select(AgentMessage).where(
            AgentMessage.session_id == session_id,
            AgentMessage.client_message_id == client_message_id,
        )
    )
    return result.scalar_one_or_none()


async def add_message(
    session: AsyncSession,
    *,
    agent_session: AgentSession,
    role: str,
    content: str,
    blocks: list[dict[str, Any]] | None = None,
    client_message_id: str | None = None,
    turn_id: uuid.UUID | None = None,
    covers_through_seq: int | None = None,
) -> AddedMessage:
    """Добавляет сообщение в сессию и публикует событие без текста сообщения.

    Повторная отправка с тем же клиентским идентификатором возвращает прежнее сообщение
    и не создаёт дубль: событие публикуется только для новой записи.
    """

    _validate_message(
        role=role, content=content, blocks=blocks, client_message_id=client_message_id
    )

    if client_message_id is not None:
        existing = await find_message_by_client_id(
            session, session_id=agent_session.id, client_message_id=client_message_id
        )
        if existing is not None:
            return AddedMessage(message=existing, created=False)

    if agent_session.status != SESSION_ACTIVE:
        raise SessionArchivedError("Сессия архивирована: новые сообщения не принимаются")

    normalized_blocks = blocks
    if normalized_blocks is None and role in (MESSAGE_ROLE_USER, MESSAGE_ROLE_ASSISTANT):
        normalized_blocks = [{"type": "text", "text": content}]

    message = AgentMessage(
        session_id=agent_session.id,
        role=role,
        content=content,
        blocks=normalized_blocks,
        seq=await next_session_seq(session, session_id=agent_session.id),
        client_message_id=client_message_id,
        covers_through_seq=covers_through_seq,
        turn_id=turn_id,
    )
    session.add(message)
    await session.flush()
    await publish(
        session,
        event_type=AGENT_MESSAGE_ADDED,
        payload={
            "entity_id": str(message.id),
            "session_id": str(agent_session.id),
            "turn_id": str(turn_id) if turn_id is not None else None,
            "role": role,
            "seq": message.seq,
            "content_length": len(content),
        },
        idempotency_key=f"agent_message:{message.id}:added",
        workspace_id=agent_session.workspace_id,
    )
    return AddedMessage(message=message, created=True)


async def add_tool_result_message(
    session: AsyncSession,
    *,
    agent_session: AgentSession,
    results: Sequence[ToolResultRecord],
    turn_id: uuid.UUID | None = None,
) -> AddedMessage:
    """Сохраняет результаты группы вызовов тулзов как сообщение роли `tool` (D2).

    Содержимое — список результатов в JSON: структура результата сохраняется, а порядок
    вызовов внутри группы совпадает с порядком исполнения.
    """

    payload = [
        {
            "tool_call_id": str(item.tool_call_id),
            "provider_call_id": item.provider_call_id or str(item.tool_call_id),
            "name": item.name,
            "content": item.content,
            "is_error": item.is_error,
            "error_code": item.error_code,
        }
        for item in results
    ]
    blocks: list[dict[str, Any]] = [
        {
            "type": "tool_result",
            "tool_call_id": item.provider_call_id or str(item.tool_call_id),
            "execution_id": str(item.tool_call_id),
            "name": item.name,
            "content": item.content,
            "is_error": item.is_error,
            "error_code": item.error_code,
        }
        for item in results
    ]
    content = json.dumps(payload, ensure_ascii=False)
    return await add_message(
        session,
        agent_session=agent_session,
        role=MESSAGE_ROLE_TOOL,
        content=content,
        blocks=blocks,
        turn_id=turn_id,
    )


async def list_messages(
    session: AsyncSession,
    *,
    agent_session: AgentSession,
    limit: int = DEFAULT_PAGE_SIZE,
    before_seq: int | None = None,
) -> MessagePage:
    """Последние сообщения сессии в порядке добавления и курсор более старых."""

    if limit < 1 or limit > MAX_PAGE_SIZE:
        raise ValidationError(f"Размер страницы должен быть от 1 до {MAX_PAGE_SIZE}")
    if before_seq is not None and before_seq < 1:
        raise ValidationError("Курсор before_seq должен быть положительным")

    stmt = select(AgentMessage).where(AgentMessage.session_id == agent_session.id)
    if before_seq is not None:
        stmt = stmt.where(AgentMessage.seq < before_seq)
    # Берём на одно сообщение больше: оно и показывает, что более старые ещё есть.
    rows = list(
        (await session.execute(stmt.order_by(AgentMessage.seq.desc()).limit(limit + 1)))
        .scalars()
        .all()
    )
    has_more = len(rows) > limit
    page = rows[:limit]
    page.reverse()
    return MessagePage(
        messages=page,
        has_more=has_more,
        next_before_seq=page[0].seq if has_more and page else None,
    )


def _validate_message(
    *,
    role: str,
    content: str,
    blocks: list[dict[str, Any]] | None,
    client_message_id: str | None,
) -> None:
    if role not in MESSAGE_ROLES:
        raise ValidationError(f"Недопустимая роль сообщения: {role}")
    if not content.strip() and not blocks:
        raise ValidationError("Текст сообщения не может быть пустым")
    if client_message_id is not None and not client_message_id.strip():
        raise ValidationError("Клиентский идентификатор сообщения не может быть пустым")
    if client_message_id is not None and len(client_message_id) > MAX_CLIENT_MESSAGE_ID_LENGTH:
        raise ValidationError(
            f"Клиентский идентификатор сообщения длиннее {MAX_CLIENT_MESSAGE_ID_LENGTH} символов"
        )


async def next_session_seq(session: AsyncSession, *, session_id: uuid.UUID) -> int:
    """Следующий порядковый номер сессии: общая нумерация сообщений и вызовов тулзов.

    Номер берётся максимумом по обеим таблицам под блокировкой строки сессии: сообщения
    и вызовы тулзов делят одну нумерацию, поэтому порядок в контексте один (D2).
    Исполнитель вызовов берёт номер тем же способом.
    """

    # Блокировка строки сессии сериализует писателей: без неё два параллельных запроса
    # получили бы один `seq` и упали бы на уникальном ограничении.
    await session.execute(
        select(AgentSession.id).where(AgentSession.id == session_id).with_for_update()
    )
    messages = await session.execute(
        select(func.coalesce(func.max(AgentMessage.seq), 0)).where(
            AgentMessage.session_id == session_id
        )
    )
    calls = await session.execute(
        select(func.coalesce(func.max(AgentToolCall.seq), 0)).where(
            AgentToolCall.session_id == session_id
        )
    )
    return max(int(messages.scalar_one()), int(calls.scalar_one())) + 1
