"""Сессии агентов: список, создание, чтение, архивирование, сообщения и отмена хода.

Обработчики тонкие: право проверяется через policy-слой, доменную операцию и публикацию
событий делает сервис, ответ собирается из доменных объектов. Текст сообщений в ответах
есть — он и есть содержимое сессии, но в события event log он не попадает (D10).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.messages import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE, list_messages
from app.agent.models import AgentMessage, AgentSession, AgentTurn
from app.agent.sessions import (
    MAX_SESSION_PAGE_SIZE,
    archive_session,
    create_session,
    get_session,
    list_sessions,
    session_totals,
)
from app.agent.turns import ACTIVE_STATUSES, get_turn, request_cancel, send_message
from app.api.deps import get_actor, require_csrf
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.core.errors import NotFoundError
from app.identity.policy import Action, ActorContext, authorize

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/workspaces/{workspace_id}/projects/{project_id}/agent-sessions",
    tags=["agent-sessions"],
)


class CreateSessionRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)


class SessionResponse(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    project_id: uuid.UUID
    title: str
    status: str
    created_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class TurnResponse(BaseModel):
    id: uuid.UUID
    session_id: uuid.UUID
    status: str
    model_id: uuid.UUID | None
    attempts: list[dict[str, object]]
    error_code: str | None
    cancel_requested: bool
    started_at: datetime | None
    finished_at: datetime | None
    created_at: datetime


class SessionDetailResponse(SessionResponse):
    active_turn: TurnResponse | None = None


class MessageResponse(BaseModel):
    id: uuid.UUID
    session_id: uuid.UUID
    role: str
    content: str
    seq: int
    client_message_id: str | None
    covers_through_seq: int | None
    turn_id: uuid.UUID | None
    created_at: datetime


class MessagePageResponse(BaseModel):
    messages: list[MessageResponse]
    has_more: bool
    next_before_seq: int | None


class SendMessageRequest(BaseModel):
    content: str = Field(min_length=1, max_length=100_000)
    client_message_id: str | None = Field(default=None, min_length=1, max_length=128)


class SendMessageResponse(BaseModel):
    message: MessageResponse
    turn: TurnResponse
    created: bool


class SessionTotalsResponse(BaseModel):
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    costs: dict[str, float]


def _session_response(agent_session: AgentSession) -> SessionResponse:
    return SessionResponse(
        id=agent_session.id,
        workspace_id=agent_session.workspace_id,
        project_id=agent_session.project_id,
        title=agent_session.title,
        status=agent_session.status,
        created_by=agent_session.created_by,
        created_at=agent_session.created_at,
        updated_at=agent_session.updated_at,
    )


def _turn_response(turn: AgentTurn) -> TurnResponse:
    return TurnResponse(
        id=turn.id,
        session_id=turn.session_id,
        status=turn.status,
        model_id=turn.model_id,
        attempts=list(turn.attempts),
        error_code=turn.error_code,
        cancel_requested=turn.cancel_requested,
        started_at=turn.started_at,
        finished_at=turn.finished_at,
        created_at=turn.created_at,
    )


def _message_response(message: AgentMessage) -> MessageResponse:
    return MessageResponse(
        id=message.id,
        session_id=message.session_id,
        role=message.role,
        content=message.content,
        seq=message.seq,
        client_message_id=message.client_message_id,
        covers_through_seq=message.covers_through_seq,
        turn_id=message.turn_id,
        created_at=message.created_at,
    )


async def _active_turn(session: AsyncSession, *, session_id: uuid.UUID) -> AgentTurn | None:
    result = await session.execute(
        select(AgentTurn).where(
            AgentTurn.session_id == session_id,
            AgentTurn.status.in_(ACTIVE_STATUSES),
        )
    )
    return result.scalar_one_or_none()


@router.get("", response_model=list[SessionResponse])
async def list_sessions_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    include_archived: bool = False,
    limit: int = Query(default=50, ge=1, le=MAX_SESSION_PAGE_SIZE),
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> list[SessionResponse]:
    await authorize(
        session, actor, Action.AGENT_SESSION_READ, workspace_id=workspace_id, project_id=project_id
    )
    items = await list_sessions(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        include_archived=include_archived,
        limit=limit,
    )
    return [_session_response(item) for item in items]


@router.post("", status_code=201, response_model=SessionResponse)
async def create_session_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    payload: CreateSessionRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> SessionResponse:
    await authorize(
        session, actor, Action.AGENT_SESSION_WRITE, workspace_id=workspace_id, project_id=project_id
    )
    agent_session = await create_session(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        created_by=actor.user_id,
        title=payload.title,
    )
    return _session_response(agent_session)


@router.get("/{session_id}", response_model=SessionDetailResponse)
async def get_session_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    session_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> SessionDetailResponse:
    await authorize(
        session, actor, Action.AGENT_SESSION_READ, workspace_id=workspace_id, project_id=project_id
    )
    agent_session = await get_session(
        session, workspace_id=workspace_id, session_id=session_id, project_id=project_id
    )
    turn = await _active_turn(session, session_id=agent_session.id)
    detail = SessionDetailResponse(**_session_response(agent_session).model_dump())
    detail.active_turn = _turn_response(turn) if turn is not None else None
    return detail


@router.post("/{session_id}/archive", response_model=SessionResponse)
async def archive_session_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    session_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> SessionResponse:
    await authorize(
        session, actor, Action.AGENT_SESSION_WRITE, workspace_id=workspace_id, project_id=project_id
    )
    agent_session = await get_session(
        session, workspace_id=workspace_id, session_id=session_id, project_id=project_id
    )
    await archive_session(session, agent_session=agent_session)
    return _session_response(agent_session)


@router.get("/{session_id}/messages", response_model=MessagePageResponse)
async def list_messages_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    session_id: uuid.UUID,
    limit: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    before_seq: int | None = Query(default=None, ge=1),
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> MessagePageResponse:
    await authorize(
        session, actor, Action.AGENT_SESSION_READ, workspace_id=workspace_id, project_id=project_id
    )
    agent_session = await get_session(
        session, workspace_id=workspace_id, session_id=session_id, project_id=project_id
    )
    page = await list_messages(
        session, agent_session=agent_session, limit=limit, before_seq=before_seq
    )
    return MessagePageResponse(
        messages=[_message_response(message) for message in page.messages],
        has_more=page.has_more,
        next_before_seq=page.next_before_seq,
    )


@router.post("/{session_id}/messages", status_code=201, response_model=SendMessageResponse)
async def send_message_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    session_id: uuid.UUID,
    payload: SendMessageRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> SendMessageResponse:
    """Сохраняет сообщение и ставит ход в очередь: ответ не ждёт вызова модели (D1)."""

    await authorize(
        session, actor, Action.AGENT_SESSION_WRITE, workspace_id=workspace_id, project_id=project_id
    )
    agent_session = await get_session(
        session, workspace_id=workspace_id, session_id=session_id, project_id=project_id
    )
    result = await send_message(
        session,
        agent_session=agent_session,
        content=payload.content,
        client_message_id=payload.client_message_id,
    )
    return SendMessageResponse(
        message=_message_response(result.message),
        turn=_turn_response(result.turn),
        created=result.created,
    )


@router.get("/{session_id}/totals", response_model=SessionTotalsResponse)
async def session_totals_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    session_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> SessionTotalsResponse:
    await authorize(
        session, actor, Action.AGENT_SESSION_READ, workspace_id=workspace_id, project_id=project_id
    )
    agent_session = await get_session(
        session, workspace_id=workspace_id, session_id=session_id, project_id=project_id
    )
    totals = await session_totals(session, agent_session=agent_session)
    return SessionTotalsResponse(
        input_tokens=totals.input_tokens,
        output_tokens=totals.output_tokens,
        cached_tokens=totals.cached_tokens,
        costs={currency: float(amount) for currency, amount in totals.costs.items()},
    )


@router.post("/{session_id}/turns/{turn_id}/cancel", response_model=TurnResponse)
async def cancel_turn_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    session_id: uuid.UUID,
    turn_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> TurnResponse:
    await authorize(
        session, actor, Action.AGENT_SESSION_WRITE, workspace_id=workspace_id, project_id=project_id
    )
    agent_session = await get_session(
        session, workspace_id=workspace_id, session_id=session_id, project_id=project_id
    )
    turn = await get_turn(session, turn_id=turn_id)
    if turn.session_id != agent_session.id:
        raise NotFoundError("Ход не найден")
    await request_cancel(session, turn=turn)
    return _turn_response(turn)
