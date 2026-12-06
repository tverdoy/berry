"""Integration-тесты публикации событий agent runtime: текст не попадает в журнал."""

from __future__ import annotations

import uuid

from app.events.models import Event
from app.events.publisher import publish
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


async def test_message_event_is_published_without_text(
    db_session: AsyncSession, request_context: None, workspace_id: uuid.UUID
) -> None:
    text = "секретный текст сообщения пользователя"
    message_id = uuid.uuid4()

    result = await publish(
        db_session,
        event_type="agent.message_added",
        payload={
            "entity_id": str(message_id),
            "session_id": str(uuid.uuid4()),
            "role": "user",
            "seq": 1,
            "content_length": len(text),
            "content": text,
        },
        idempotency_key=f"agent_message:{message_id}",
        workspace_id=workspace_id,
    )
    await db_session.commit()

    stored = (
        await db_session.execute(select(Event).where(Event.id == result.event.id))
    ).scalar_one()
    assert stored.type == "agent.message_added"
    assert stored.retention_class == "default"
    assert stored.payload["content_length"] == len(text)
    assert stored.payload["entity_id"] == str(message_id)
    assert "content" not in stored.payload
    assert text not in str(stored.payload)


async def test_usage_event_is_published_with_tokens_and_cost(
    db_session: AsyncSession, request_context: None, workspace_id: uuid.UUID
) -> None:
    usage_id = uuid.uuid4()

    result = await publish(
        db_session,
        event_type="agent.usage_recorded",
        payload={
            "entity_id": str(usage_id),
            "session_id": str(uuid.uuid4()),
            "provider_type": "openai_compatible",
            "model_identifier": "gpt-4o-mini",
            "input_tokens": 1200,
            "output_tokens": 300,
            "cached_tokens": 0,
            "cost": "0.004125",
            "currency": "USD",
            "purpose": "turn",
        },
        idempotency_key=f"agent_usage:{usage_id}",
        workspace_id=workspace_id,
    )
    await db_session.commit()

    stored = (
        await db_session.execute(select(Event).where(Event.id == result.event.id))
    ).scalar_one()
    assert stored.payload["cost"] == "0.004125"
    assert stored.payload["input_tokens"] == 1200
    assert stored.payload["output_tokens"] == 300
