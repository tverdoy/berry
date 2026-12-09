"""Сессии агентов: список, создание, чтение, архивирование, сообщения и отмена хода.

Обработчики тонкие: право проверяется через policy-слой, доменную операцию и публикацию
событий делает сервис, ответ собирается из доменных объектов. Текст сообщений в ответах
есть — он и есть содержимое сессии, но в события event log он не попадает (D10).
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.errors import StreamCursorExpiredError
from app.agent.messages import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE, list_messages
from app.agent.models import (
    AgentMessage,
    AgentSession,
    AgentStreamEvent,
    AgentTurn,
    AgentUsage,
)
from app.agent.sessions import (
    DEFAULT_TOOL_CALL_PAGE_SIZE,
    MAX_SESSION_PAGE_SIZE,
    MAX_TOOL_CALL_PAGE_SIZE,
    archive_session,
    create_session,
    get_session,
    latest_sandbox_run,
    list_sessions,
    list_tool_calls,
    session_totals,
    update_session,
)
from app.agent.stream import cursor_expired, read_events
from app.agent.turns import (
    ACTIVE_STATUSES,
    find_active_turn,
    get_turn,
    request_cancel,
    send_message,
)
from app.agent.usage import list_usage
from app.api.deps import get_actor, get_actor_short_lived, require_csrf
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session, get_session_factory, session_scope
from app.core.errors import NotFoundError
from app.core.logging import get_logger
from app.core.redaction import redact
from app.events.cursor import parse_ascii_int
from app.identity.models import PersonalAccessToken, Session, User
from app.identity.policy import Action, ActorContext, authorize
from app.office.approvals import list_session_approvals
from app.office.models import Approval
from app.tools.models import AgentToolCall, SandboxRun

log = get_logger(__name__)

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/workspaces/{workspace_id}/projects/{project_id}/agent-sessions",
    tags=["agent-sessions"],
)

STREAM_BATCH_SIZE = 200
STREAM_ACTIVE_POLL_SECONDS = 0.2
STREAM_IDLE_POLL_SECONDS = 1.0
STREAM_KEEPALIVE_SECONDS = 15


class CreateSessionRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    assistant_mode: str = Field(default="coordinator", max_length=16)


class UpdateSessionRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    assistant_mode: str | None = Field(default=None, max_length=16)


class SessionResponse(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    project_id: uuid.UUID
    title: str
    status: str
    assistant_mode: str = "coordinator"
    created_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class TurnResponse(BaseModel):
    id: uuid.UUID
    session_id: uuid.UUID
    status: str
    model_id: uuid.UUID | None
    # Модель, которую провайдер обслужил на самом деле (D15).
    served_model: str | None
    attempts: list[dict[str, object]]
    error_code: str | None
    cancel_requested: bool
    current_iteration: int = 0
    active_elapsed_ms: int = 0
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
    blocks: list[dict[str, object]] | None = None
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
    cache_creation_tokens: int = 0
    reasoning_tokens: int = 0
    costs: dict[str, str]


class UsageResponse(BaseModel):
    id: uuid.UUID
    turn_id: uuid.UUID | None
    model_id: uuid.UUID | None
    provider_type: str
    model_identifier: str
    # Модель, которую провайдер обслужил на самом деле (D15).
    served_model_identifier: str | None
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    cache_creation_tokens: int = 0
    reasoning_tokens: int = 0
    # Стоимость — точная десятичная строка: float потерял бы разряды цены.
    cost: str | None
    currency: str | None
    purpose: str
    created_at: datetime


class ToolApprovalSummaryResponse(BaseModel):
    """Запрос подтверждения вызова тулза: решение человека (D14)."""

    id: uuid.UUID
    status: str
    decided_by: uuid.UUID | None
    decided_at: datetime | None
    comment: str | None


class ToolCallResponse(BaseModel):
    """Вызов тулза сессии: аргументы, статус, результат и связанные записи (D14)."""

    id: uuid.UUID
    turn_id: uuid.UUID
    seq: int
    iteration: int
    provider_call_id: str | None = None
    name: str
    kind: str
    arguments: dict[str, object]
    status: str
    result: str | None
    result_length: int
    is_error: bool
    error_code: str | None
    approval: ToolApprovalSummaryResponse | None
    sandbox_run_id: uuid.UUID | None
    subagent_session_id: uuid.UUID | None
    mcp_server_id: uuid.UUID | None
    started_at: datetime | None
    finished_at: datetime | None
    created_at: datetime


class ToolCallListResponse(BaseModel):
    tool_calls: list[ToolCallResponse]


class SandboxRunResponse(BaseModel):
    """Песочница сессии без раскрытия внутренних путей ФС хоста воркера (v2, D4)."""

    id: uuid.UUID
    turn_id: uuid.UUID
    status: str
    docker_mode: str
    network_mode: str
    mount_mode: str
    image: str
    container_name: str | None
    branch: str | None
    base_commit: str | None
    started_at: datetime | None
    finished_at: datetime | None
    created_at: datetime


class StreamEventResponse(BaseModel):
    seq: int
    turn_id: uuid.UUID
    type: str
    data: dict[str, object]
    created_at: datetime


def _session_response(agent_session: AgentSession) -> SessionResponse:
    return SessionResponse(
        id=agent_session.id,
        workspace_id=agent_session.workspace_id,
        project_id=agent_session.project_id,
        title=agent_session.title,
        status=agent_session.status,
        assistant_mode=agent_session.assistant_mode,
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
        served_model=turn.served_model,
        attempts=list(turn.attempts),
        error_code=turn.error_code,
        cancel_requested=turn.cancel_requested,
        current_iteration=turn.current_iteration,
        active_elapsed_ms=turn.active_elapsed_ms,
        started_at=turn.started_at,
        finished_at=turn.finished_at,
        created_at=turn.created_at,
    )


def _stream_event_response(event: AgentStreamEvent) -> StreamEventResponse:
    return StreamEventResponse(
        seq=event.seq,
        turn_id=event.turn_id,
        type=event.type,
        data=dict(event.data),
        created_at=event.created_at,
    )


def _message_response(message: AgentMessage) -> MessageResponse:
    return MessageResponse(
        id=message.id,
        session_id=message.session_id,
        role=message.role,
        content=message.content,
        blocks=list(message.blocks) if message.blocks is not None else None,
        seq=message.seq,
        client_message_id=message.client_message_id,
        covers_through_seq=message.covers_through_seq,
        turn_id=message.turn_id,
        created_at=message.created_at,
    )


def _usage_response(row: AgentUsage) -> UsageResponse:
    return UsageResponse(
        id=row.id,
        turn_id=row.turn_id,
        model_id=row.model_id,
        provider_type=row.provider_type,
        model_identifier=row.model_identifier,
        served_model_identifier=row.served_model_identifier,
        input_tokens=row.input_tokens,
        output_tokens=row.output_tokens,
        cached_tokens=row.cached_tokens,
        cache_creation_tokens=row.cache_creation_tokens,
        reasoning_tokens=row.reasoning_tokens,
        cost=None if row.cost is None else str(row.cost),
        currency=row.currency,
        purpose=row.purpose,
        created_at=row.created_at,
    )


def _tool_call_response(call: AgentToolCall, approval: Approval | None) -> ToolCallResponse:
    """Вызов тулза в ответе API: длина результата и запрос подтверждения (D14)."""

    result = call.result or ""
    safe_args = (
        dict(call.arguments_redacted)
        if call.arguments_redacted is not None
        else redact(dict(call.arguments))
    )
    return ToolCallResponse(
        id=call.id,
        turn_id=call.turn_id,
        seq=call.seq,
        iteration=call.iteration,
        provider_call_id=call.provider_call_id,
        name=call.name,
        kind=call.kind,
        arguments=safe_args if isinstance(safe_args, dict) else {},
        status=call.status,
        result=call.result,
        result_length=len(result),
        is_error=call.is_error,
        error_code=call.error_code,
        approval=(
            ToolApprovalSummaryResponse(
                id=approval.id,
                status=approval.status,
                decided_by=approval.decided_by,
                decided_at=approval.decided_at,
                comment=approval.comment,
            )
            if approval is not None
            else None
        ),
        sandbox_run_id=call.sandbox_run_id,
        subagent_session_id=call.subagent_session_id,
        mcp_server_id=call.mcp_server_id,
        started_at=call.started_at,
        finished_at=call.finished_at,
        created_at=call.created_at,
    )


def _sandbox_response(run: SandboxRun) -> SandboxRunResponse:
    """Песочница сессии в ответе API без внутренних путей хоста (v2, D4)."""

    return SandboxRunResponse(
        id=run.id,
        turn_id=run.turn_id,
        status=run.status,
        docker_mode=run.docker_mode,
        network_mode=run.network_mode,
        mount_mode=run.mount_mode,
        image=run.image,
        container_name=run.container_name,
        branch=run.branch,
        base_commit=run.base_commit,
        started_at=run.started_at,
        finished_at=run.finished_at,
        created_at=run.created_at,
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
        assistant_mode=payload.assistant_mode,
    )
    return _session_response(agent_session)


@router.patch("/{session_id}", response_model=SessionResponse)
async def update_session_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    session_id: uuid.UUID,
    payload: UpdateSessionRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> SessionResponse:
    """Переключает режим ассистента (`coordinator`/`pair`) или название сессии."""

    await authorize(
        session, actor, Action.AGENT_SESSION_WRITE, workspace_id=workspace_id, project_id=project_id
    )
    agent_session = await get_session(
        session, workspace_id=workspace_id, session_id=session_id, project_id=project_id
    )
    updated = await update_session(
        session,
        agent_session=agent_session,
        title=payload.title,
        assistant_mode=payload.assistant_mode,
    )
    return _session_response(updated)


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
        cache_creation_tokens=totals.cache_creation_tokens,
        reasoning_tokens=totals.reasoning_tokens,
        costs={currency: str(amount) for currency, amount in totals.costs.items()},
    )


@router.get("/{session_id}/usage", response_model=list[UsageResponse])
async def list_usage_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    session_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> list[UsageResponse]:
    """Токены и стоимость по вызовам моделей сессии: клиент показывает их у ответа."""

    await authorize(
        session, actor, Action.AGENT_SESSION_READ, workspace_id=workspace_id, project_id=project_id
    )
    agent_session = await get_session(
        session, workspace_id=workspace_id, session_id=session_id, project_id=project_id
    )
    rows = await list_usage(session, agent_session=agent_session)
    return [_usage_response(row) for row in rows]


@router.get("/{session_id}/tool-calls", response_model=ToolCallListResponse)
async def list_tool_calls_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    session_id: uuid.UUID,
    limit: int = Query(default=DEFAULT_TOOL_CALL_PAGE_SIZE, ge=1, le=MAX_TOOL_CALL_PAGE_SIZE),
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> ToolCallListResponse:
    """Вызовы тулзов сессии: аргументы, статусы, результаты и подтверждения (D14).

    Право проверяется до доменной операции, чужая сессия не раскрывается.
    """

    await authorize(
        session, actor, Action.AGENT_SESSION_READ, workspace_id=workspace_id, project_id=project_id
    )
    agent_session = await get_session(
        session, workspace_id=workspace_id, session_id=session_id, project_id=project_id
    )
    calls = await list_tool_calls(session, agent_session=agent_session, limit=limit)
    approvals = await list_session_approvals(session, session_id=agent_session.id)
    by_call = {item.tool_call_id: item for item in approvals}
    return ToolCallListResponse(
        tool_calls=[_tool_call_response(call, by_call.get(call.id)) for call in calls]
    )


@router.get("/{session_id}/sandbox", response_model=SandboxRunResponse | None)
async def get_sandbox_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    session_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> SandboxRunResponse | None:
    """Последняя песочница сессии или null, если песочницы ещё не было (D14)."""

    await authorize(
        session, actor, Action.AGENT_SESSION_READ, workspace_id=workspace_id, project_id=project_id
    )
    agent_session = await get_session(
        session, workspace_id=workspace_id, session_id=session_id, project_id=project_id
    )
    run = await latest_sandbox_run(session, agent_session=agent_session)
    return _sandbox_response(run) if run is not None else None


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


def _stream_cursor(request: Request, after_seq: int | None) -> int:
    """Курсор потока сессии: `Last-Event-ID` принимает строго ASCII-цифры `[0-9]+`."""

    header = request.headers.get("last-event-id")
    if header:
        parsed = parse_ascii_int(header)
        if parsed is not None:
            return parsed
    return after_seq or 0


async def _session_stream_auth_valid(session: AsyncSession, actor: ActorContext) -> bool:
    """Проверяет, что субъект и его сессия/токен не отозваны во время открытого SSE."""

    now = datetime.now(UTC)
    user = await session.get(User, actor.user_id)
    if user is None or not user.is_active:
        return False
    if actor.session_id is not None:
        sess = await session.get(Session, actor.session_id)
        if sess is None or sess.revoked_at is not None or sess.expires_at <= now:
            return False
    if actor.token_id is not None:
        token = await session.get(PersonalAccessToken, actor.token_id)
        if (
            token is None
            or token.revoked_at is not None
            or (token.expires_at is not None and token.expires_at <= now)
        ):
            return False
    return True


@router.get("/{session_id}/stream")
async def stream_session_events(
    request: Request,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    session_id: uuid.UUID,
    after_seq: int | None = Query(default=None, ge=0),
    actor: ActorContext = Depends(get_actor_short_lived),
) -> StreamingResponse:
    """События потока сессии с продолжением от последнего полученного `seq` (D2).

    Право проверяется один раз, дальше поток читает события короткими сессиями: открытая
    подписка не удерживает соединение пула. Истёкший курсор отвечает 409 до начала потока,
    чтобы клиент перечитал историю сессии.
    """

    factory = get_session_factory()
    cursor = _stream_cursor(request, after_seq)
    async with session_scope() as scope_session:
        await authorize(
            scope_session,
            actor,
            Action.AGENT_SESSION_READ,
            workspace_id=workspace_id,
            project_id=project_id,
        )
        agent_session = await get_session(
            scope_session,
            workspace_id=workspace_id,
            session_id=session_id,
            project_id=project_id,
        )
        if await cursor_expired(scope_session, agent_session=agent_session, cursor=cursor):
            raise StreamCursorExpiredError(
                "События потока до курсора уже удалены: перечитайте историю сессии"
            )

    async def generator() -> AsyncIterator[str]:
        position = cursor
        last_sent = time.monotonic()
        last_auth_check = time.monotonic()
        while not await request.is_disconnected():
            check_auth = time.monotonic() - last_auth_check >= 30.0
            async with factory() as stream_session:
                if check_auth:
                    last_auth_check = time.monotonic()
                    if not await _session_stream_auth_valid(stream_session, actor):
                        return
                current = await stream_session.get(AgentSession, session_id)
                if current is None:
                    return
                events = await read_events(
                    stream_session,
                    session_id=session_id,
                    after_seq=position,
                    limit=STREAM_BATCH_SIZE,
                )
                expired = await cursor_expired(
                    stream_session, agent_session=current, cursor=position
                )
                active = await find_active_turn(stream_session, session_id=session_id) is not None
            if expired:
                # События после курсора удалены по сроку хранения: клиент переподключится
                # с тем же курсором и получит 409, после чего перечитает историю.
                log.info(
                    "agent.stream_cursor_expired",
                    session_id=str(session_id),
                    cursor=position,
                )
                return
            for event in events:
                position = event.seq
                data = json.dumps(
                    _stream_event_response(event).model_dump(mode="json"),
                    ensure_ascii=False,
                )
                yield f"id: {event.seq}\nevent: {event.type}\ndata: {data}\n\n"
            if events:
                last_sent = time.monotonic()
                continue
            if time.monotonic() - last_sent >= STREAM_KEEPALIVE_SECONDS:
                last_sent = time.monotonic()
                yield ": keep-alive\n\n"
            await asyncio.sleep(STREAM_ACTIVE_POLL_SECONDS if active else STREAM_IDLE_POLL_SECONDS)

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
