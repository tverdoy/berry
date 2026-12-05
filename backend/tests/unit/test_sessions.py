"""Домен сессий и сообщений: идемпотентность, порядок, границы страницы и итоги."""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from app.agent import messages, sessions
from app.agent.errors import SessionArchivedError
from app.agent.models import (
    MESSAGE_ROLE_ASSISTANT,
    MESSAGE_ROLE_USER,
    SESSION_ARCHIVED,
    AgentMessage,
    AgentSession,
    AgentUsage,
)
from app.core.errors import NotFoundError, ValidationError
from app.events.models import Event
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession


async def _session(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    title: str | None = None,
) -> AgentSession:
    return await sessions.create_session(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        created_by=None,
        title=title,
    )


async def _events(db_session: AsyncSession, event_type: str) -> list[Event]:
    result = await db_session.execute(select(Event).where(Event.type == event_type))
    return list(result.scalars().all())


async def _message_count(db_session: AsyncSession, session_id: uuid.UUID) -> int:
    result = await db_session.execute(
        select(func.count())
        .select_from(AgentMessage)
        .where(AgentMessage.session_id == session_id)
    )
    return int(result.scalar_one())


async def test_create_session_publishes_event_without_title(
    db_session: AsyncSession, request_context: None, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    agent_session = await _session(db_session, workspace_id, project_id, title="Обсуждение релиза")

    assert agent_session.title == "Обсуждение релиза"
    assert agent_session.status == "active"
    created = await _events(db_session, "agent.session_created")
    assert len(created) == 1
    assert created[0].payload["title_length"] == len("Обсуждение релиза")
    assert "title" not in created[0].payload
    assert "Обсуждение релиза" not in str(created[0].payload)


async def test_default_title_and_title_validation(
    db_session: AsyncSession, request_context: None, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    agent_session = await _session(db_session, workspace_id, project_id)
    assert agent_session.title == sessions.DEFAULT_TITLE

    with pytest.raises(ValidationError, match="пустым"):
        await _session(db_session, workspace_id, project_id, title="   ")
    with pytest.raises(ValidationError, match="длиннее"):
        await _session(db_session, workspace_id, project_id, title="x" * 201)


async def test_session_of_another_workspace_or_project_is_not_found(
    db_session: AsyncSession, request_context: None, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    agent_session = await _session(db_session, workspace_id, project_id)

    with pytest.raises(NotFoundError):
        await sessions.get_session(
            db_session, workspace_id=uuid.uuid4(), session_id=agent_session.id
        )
    with pytest.raises(NotFoundError):
        await sessions.get_session(
            db_session,
            workspace_id=workspace_id,
            session_id=agent_session.id,
            project_id=uuid.uuid4(),
        )


async def test_list_sessions_hides_archived_by_default(
    db_session: AsyncSession, request_context: None, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    active = await _session(db_session, workspace_id, project_id, title="Активная")
    archived = await _session(db_session, workspace_id, project_id, title="Архивная")
    await sessions.archive_session(db_session, agent_session=archived)

    visible = await sessions.list_sessions(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    everything = await sessions.list_sessions(
        db_session, workspace_id=workspace_id, project_id=project_id, include_archived=True
    )

    assert [item.id for item in visible] == [active.id]
    assert {item.id for item in everything} == {active.id, archived.id}


async def test_add_message_is_idempotent_by_client_id(
    db_session: AsyncSession, request_context: None, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    agent_session = await _session(db_session, workspace_id, project_id)

    first = await messages.add_message(
        db_session,
        agent_session=agent_session,
        role=MESSAGE_ROLE_USER,
        content="Привет",
        client_message_id="client-1",
    )
    second = await messages.add_message(
        db_session,
        agent_session=agent_session,
        role=MESSAGE_ROLE_USER,
        content="Привет",
        client_message_id="client-1",
    )

    assert first.created is True
    assert second.created is False
    assert second.message.id == first.message.id
    assert second.message.seq == 1
    assert await _message_count(db_session, agent_session.id) == 1
    assert len(await _events(db_session, "agent.message_added")) == 1


async def test_new_client_id_creates_new_message(
    db_session: AsyncSession, request_context: None, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    agent_session = await _session(db_session, workspace_id, project_id)

    first = await messages.add_message(
        db_session,
        agent_session=agent_session,
        role=MESSAGE_ROLE_USER,
        content="Первое",
        client_message_id="client-1",
    )
    second = await messages.add_message(
        db_session,
        agent_session=agent_session,
        role=MESSAGE_ROLE_USER,
        content="Второе",
        client_message_id="client-2",
    )

    assert second.created is True
    assert second.message.id != first.message.id
    assert [first.message.seq, second.message.seq] == [1, 2]


async def test_history_is_returned_in_order_of_addition(
    db_session: AsyncSession, request_context: None, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    agent_session = await _session(db_session, workspace_id, project_id)
    for index in range(5):
        await messages.add_message(
            db_session,
            agent_session=agent_session,
            role=MESSAGE_ROLE_USER,
            content=f"Сообщение {index}",
        )

    page = await messages.list_messages(db_session, agent_session=agent_session)

    assert [message.seq for message in page.messages] == [1, 2, 3, 4, 5]
    assert [message.content for message in page.messages] == [
        "Сообщение 0",
        "Сообщение 1",
        "Сообщение 2",
        "Сообщение 3",
        "Сообщение 4",
    ]
    assert page.has_more is False
    assert page.next_before_seq is None


async def test_page_boundaries_and_cursor(
    db_session: AsyncSession, request_context: None, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    agent_session = await _session(db_session, workspace_id, project_id)
    for index in range(5):
        await messages.add_message(
            db_session,
            agent_session=agent_session,
            role=MESSAGE_ROLE_USER,
            content=f"Сообщение {index}",
        )

    newest = await messages.list_messages(db_session, agent_session=agent_session, limit=2)
    assert [message.seq for message in newest.messages] == [4, 5]
    assert newest.has_more is True
    assert newest.next_before_seq == 4

    middle = await messages.list_messages(
        db_session, agent_session=agent_session, limit=2, before_seq=newest.next_before_seq
    )
    assert [message.seq for message in middle.messages] == [2, 3]
    assert middle.has_more is True

    oldest = await messages.list_messages(
        db_session, agent_session=agent_session, limit=2, before_seq=middle.next_before_seq
    )
    assert [message.seq for message in oldest.messages] == [1]
    assert oldest.has_more is False
    assert oldest.next_before_seq is None

    with pytest.raises(ValidationError, match="от 1 до"):
        await messages.list_messages(db_session, agent_session=agent_session, limit=0)
    with pytest.raises(ValidationError, match="от 1 до"):
        await messages.list_messages(
            db_session, agent_session=agent_session, limit=messages.MAX_PAGE_SIZE + 1
        )
    with pytest.raises(ValidationError, match="before_seq"):
        await messages.list_messages(db_session, agent_session=agent_session, before_seq=0)


async def test_message_event_keeps_metadata_without_text(
    db_session: AsyncSession, request_context: None, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    agent_session = await _session(db_session, workspace_id, project_id)
    text = "секретный текст сообщения"
    added = await messages.add_message(
        db_session,
        agent_session=agent_session,
        role=MESSAGE_ROLE_ASSISTANT,
        content=text,
    )

    events = await _events(db_session, "agent.message_added")
    assert len(events) == 1
    payload = events[0].payload
    assert payload["entity_id"] == str(added.message.id)
    assert payload["session_id"] == str(agent_session.id)
    assert payload["role"] == MESSAGE_ROLE_ASSISTANT
    assert payload["seq"] == 1
    assert payload["content_length"] == len(text)
    assert "content" not in payload
    assert text not in str(payload)


async def test_archived_session_rejects_new_messages(
    db_session: AsyncSession, request_context: None, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    agent_session = await _session(db_session, workspace_id, project_id)

    assert await sessions.archive_session(db_session, agent_session=agent_session) is True
    assert agent_session.status == SESSION_ARCHIVED
    assert len(await _events(db_session, "agent.session_archived")) == 1

    with pytest.raises(SessionArchivedError):
        await messages.add_message(
            db_session,
            agent_session=agent_session,
            role=MESSAGE_ROLE_USER,
            content="Поздно",
        )
    # Повторное архивирование ничего не меняет и событие не дублирует.
    assert await sessions.archive_session(db_session, agent_session=agent_session) is False
    assert len(await _events(db_session, "agent.session_archived")) == 1


async def test_message_validation(
    db_session: AsyncSession, request_context: None, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    agent_session = await _session(db_session, workspace_id, project_id)

    with pytest.raises(ValidationError, match="пустым"):
        await messages.add_message(
            db_session, agent_session=agent_session, role=MESSAGE_ROLE_USER, content="   "
        )
    with pytest.raises(ValidationError, match="роль"):
        await messages.add_message(
            db_session, agent_session=agent_session, role="system", content="Текст"
        )
    with pytest.raises(ValidationError, match="длиннее"):
        await messages.add_message(
            db_session,
            agent_session=agent_session,
            role=MESSAGE_ROLE_USER,
            content="Текст",
            client_message_id="x" * (messages.MAX_CLIENT_MESSAGE_ID_LENGTH + 1),
        )
    assert await _message_count(db_session, agent_session.id) == 0


async def test_totals_sum_tokens_and_costs_by_currency(
    db_session: AsyncSession, request_context: None, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    agent_session = await _session(db_session, workspace_id, project_id)
    db_session.add_all(
        [
            AgentUsage(
                session_id=agent_session.id,
                provider_type="openai_compatible",
                model_identifier="gpt-4o-mini",
                input_tokens=1000,
                output_tokens=200,
                cached_tokens=50,
                cost=Decimal("0.001500"),
                currency="USD",
                purpose="turn",
            ),
            AgentUsage(
                session_id=agent_session.id,
                provider_type="openai_compatible",
                model_identifier="gpt-4o-mini",
                input_tokens=500,
                output_tokens=100,
                cached_tokens=0,
                cost=Decimal("0.000750"),
                currency="USD",
                purpose="compaction",
            ),
            # Без цен стоимость не считается, но токены входят в итог.
            AgentUsage(
                session_id=agent_session.id,
                provider_type="anthropic",
                model_identifier="claude-sonnet-4",
                input_tokens=10,
                output_tokens=5,
                cached_tokens=0,
                purpose="turn",
            ),
        ]
    )
    await db_session.flush()

    totals = await sessions.session_totals(db_session, agent_session=agent_session)

    assert totals.input_tokens == 1510
    assert totals.output_tokens == 305
    assert totals.cached_tokens == 50
    assert totals.costs == {"USD": Decimal("0.002250")}


async def test_totals_of_empty_session_are_zero(
    db_session: AsyncSession, request_context: None, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    agent_session = await _session(db_session, workspace_id, project_id)

    totals = await sessions.session_totals(db_session, agent_session=agent_session)

    assert (totals.input_tokens, totals.output_tokens, totals.cached_tokens) == (0, 0, 0)
    assert totals.costs == {}
