"""Сессии агента: создание, архивирование, чтение и итоги по сессии.

Сессия принадлежит workspace и project и общая для участников проекта. Название задаёт
пользователь, поэтому в событие попадает только его длина (D10).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.errors import TurnActiveError
from app.agent.events import AGENT_SESSION_ARCHIVED, AGENT_SESSION_CREATED
from app.agent.models import (
    ASSISTANT_MODE_COORDINATOR,
    ASSISTANT_MODES,
    SESSION_ACTIVE,
    SESSION_ARCHIVED,
    SESSION_KIND_MAIN,
    SESSION_KIND_ROLE,
    SESSION_KIND_SUBAGENT,
    AgentSession,
    AgentUsage,
)
from app.agent.turns import find_active_turn
from app.core.errors import NotFoundError, ValidationError
from app.events.publisher import publish
from app.tools.models import AgentToolCall, SandboxRun

DEFAULT_TITLE = "Новая сессия"
# Название сессии роли по умолчанию: шаг задачи, а не диалог участника (D4).
DEFAULT_ROLE_TITLE = "Шаг задачи"
MAX_TITLE_LENGTH = 200
DEFAULT_SESSION_PAGE_SIZE = 50
MAX_SESSION_PAGE_SIZE = 200
DEFAULT_TOOL_CALL_PAGE_SIZE = 200
MAX_TOOL_CALL_PAGE_SIZE = 200


@dataclass(frozen=True, slots=True)
class SessionTotals:
    """Итоги по сессии: сумма токенов и стоимость по каждой валюте."""

    input_tokens: int
    output_tokens: int
    cached_tokens: int
    costs: dict[str, Decimal]
    cache_creation_tokens: int = 0
    reasoning_tokens: int = 0


async def create_session(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    created_by: uuid.UUID | None,
    title: str | None = None,
    assistant_mode: str = ASSISTANT_MODE_COORDINATOR,
) -> AgentSession:
    """Создаёт активную сессию агента в проекте и публикует событие создания."""

    mode = _validate_assistant_mode(assistant_mode)
    agent_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title=_validate_title(title),
        status=SESSION_ACTIVE,
        assistant_mode=mode,
        created_by=created_by,
    )
    session.add(agent_session)
    await session.flush()
    await publish(
        session,
        event_type=AGENT_SESSION_CREATED,
        payload={
            "entity_id": str(agent_session.id),
            "project_id": str(project_id),
            "title_length": len(agent_session.title),
        },
        idempotency_key=f"agent_session:{agent_session.id}:created",
        workspace_id=workspace_id,
    )
    return agent_session


async def update_session(
    session: AsyncSession,
    *,
    agent_session: AgentSession,
    title: str | None = None,
    assistant_mode: str | None = None,
) -> AgentSession:
    """Обновляет название или режим основной сессии (`coordinator` / `pair`)."""

    if title is not None:
        agent_session.title = _validate_title(title)
    if assistant_mode is not None:
        agent_session.assistant_mode = _validate_assistant_mode(assistant_mode)
    await session.flush()
    await session.refresh(agent_session)
    return agent_session


async def create_role_session(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    role_key: str,
    task_id: uuid.UUID,
    step_id: uuid.UUID | None = None,
    node_execution_id: uuid.UUID | None = None,
    title: str | None = None,
) -> AgentSession:
    """Сессия роли офиса: вид `role`, профиль, задача и узел `node_execution_id` (D4, v2)."""

    agent_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title=_validate_title(title) if title is not None else DEFAULT_ROLE_TITLE,
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_ROLE,
        role_key=role_key,
        task_id=task_id,
        step_id=step_id,
        node_execution_id=node_execution_id,
    )
    session.add(agent_session)
    await session.flush()
    await publish(
        session,
        event_type=AGENT_SESSION_CREATED,
        payload={
            "entity_id": str(agent_session.id),
            "project_id": str(project_id),
            "title_length": len(agent_session.title),
        },
        idempotency_key=f"agent_session:{agent_session.id}:created",
        workspace_id=workspace_id,
    )
    return agent_session


async def get_session(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    session_id: uuid.UUID,
    project_id: uuid.UUID | None = None,
) -> AgentSession:
    """Сессия workspace; чужая сессия не раскрывается."""

    agent_session = await session.get(AgentSession, session_id)
    if agent_session is None or agent_session.workspace_id != workspace_id:
        raise NotFoundError("Сессия агента не найдена")
    if project_id is not None and agent_session.project_id != project_id:
        raise NotFoundError("Сессия агента не найдена")
    return agent_session


async def list_sessions(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    include_archived: bool = False,
    limit: int = DEFAULT_SESSION_PAGE_SIZE,
) -> list[AgentSession]:
    """Сессии проекта: сначала недавно изменённые.

    В список попадают только сессии вида `main`: дочерние сессии саб-агентов и
    сессии ролей офиса пользователю не показываются — он видит только свои диалоги
    (D9, D4).
    """

    if limit < 1 or limit > MAX_SESSION_PAGE_SIZE:
        raise ValidationError(f"Размер страницы должен быть от 1 до {MAX_SESSION_PAGE_SIZE}")
    stmt = select(AgentSession).where(
        AgentSession.workspace_id == workspace_id,
        AgentSession.project_id == project_id,
        AgentSession.kind == SESSION_KIND_MAIN,
    )
    if not include_archived:
        stmt = stmt.where(AgentSession.status == SESSION_ACTIVE)
    result = await session.execute(
        stmt.order_by(AgentSession.updated_at.desc(), AgentSession.created_at.desc()).limit(limit)
    )
    return list(result.scalars().all())


async def create_subagent_session(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    parent_session_id: uuid.UUID,
    parent_turn_id: uuid.UUID,
    title: str | None = None,
) -> AgentSession:
    """Дочерняя сессия саб-агента: вид, родитель и своя нумерация (D9).

    Сессия саб-агента не показывается в списке сессий проекта, но её сообщения и
    вызовы тулзов хранятся так же, как у основной сессии.
    """

    agent_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title=_validate_title(title),
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_SUBAGENT,
        parent_session_id=parent_session_id,
        parent_turn_id=parent_turn_id,
    )
    session.add(agent_session)
    await session.flush()
    return agent_session


async def list_tool_calls(
    session: AsyncSession,
    *,
    agent_session: AgentSession,
    limit: int = DEFAULT_TOOL_CALL_PAGE_SIZE,
) -> list[AgentToolCall]:
    """Вызовы тулзов сессии в порядке исполнения: последние сверху (D14)."""

    if limit < 1 or limit > MAX_TOOL_CALL_PAGE_SIZE:
        raise ValidationError(f"Размер страницы должен быть от 1 до {MAX_TOOL_CALL_PAGE_SIZE}")
    result = await session.execute(
        select(AgentToolCall)
        .where(AgentToolCall.session_id == agent_session.id)
        .order_by(AgentToolCall.seq.desc())
        .limit(limit)
    )
    return list(result.scalars().all())


async def latest_sandbox_run(
    session: AsyncSession, *, agent_session: AgentSession
) -> SandboxRun | None:
    """Последняя песочница сессии: None — песочницы ещё не было (D14)."""

    result = await session.execute(
        select(SandboxRun)
        .where(SandboxRun.session_id == agent_session.id)
        .order_by(SandboxRun.created_at.desc(), SandboxRun.id.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def archive_session(session: AsyncSession, *, agent_session: AgentSession) -> bool:
    """Архивирует сессию и публикует событие; повторный вызов ничего не меняет.

    Ход в состоянии queued или running блокирует архивирование: иначе воркер писал бы
    ответ в сессию, которая уже не принимает сообщения.
    """

    if agent_session.status == SESSION_ARCHIVED:
        return False
    if await find_active_turn(session, session_id=agent_session.id) is not None:
        raise TurnActiveError("Сессию нельзя архивировать, пока в ней выполняется ход")
    agent_session.status = SESSION_ARCHIVED
    await session.flush()
    # updated_at считается на стороне БД: без refresh чтение атрибута делает ленивый запрос.
    await session.refresh(agent_session)
    await publish(
        session,
        event_type=AGENT_SESSION_ARCHIVED,
        payload={
            "entity_id": str(agent_session.id),
            "project_id": str(agent_session.project_id),
        },
        idempotency_key=f"agent_session:{agent_session.id}:archived",
        workspace_id=agent_session.workspace_id,
    )
    return True


async def session_totals(session: AsyncSession, *, agent_session: AgentSession) -> SessionTotals:
    """Сумма токенов и стоимости по всем вызовам моделей сессии."""

    tokens = (
        await session.execute(
            select(
                func.coalesce(func.sum(AgentUsage.input_tokens), 0),
                func.coalesce(func.sum(AgentUsage.output_tokens), 0),
                func.coalesce(func.sum(AgentUsage.cached_tokens), 0),
                func.coalesce(func.sum(AgentUsage.cache_creation_tokens), 0),
                func.coalesce(func.sum(AgentUsage.reasoning_tokens), 0),
            ).where(AgentUsage.session_id == agent_session.id)
        )
    ).one()
    costs = await session.execute(
        select(AgentUsage.currency, func.sum(AgentUsage.cost))
        .where(
            AgentUsage.session_id == agent_session.id,
            AgentUsage.cost.is_not(None),
            AgentUsage.currency.is_not(None),
        )
        .group_by(AgentUsage.currency)
    )
    totals: dict[str, Decimal] = {}
    for currency, total in costs.all():
        if currency is not None and total is not None:
            totals[str(currency)] = Decimal(total)
    return SessionTotals(
        input_tokens=int(tokens[0]),
        output_tokens=int(tokens[1]),
        cached_tokens=int(tokens[2]),
        costs=totals,
        cache_creation_tokens=int(tokens[3]),
        reasoning_tokens=int(tokens[4]),
    )


def _validate_assistant_mode(mode: str) -> str:
    cleaned = mode.strip()
    if cleaned not in ASSISTANT_MODES:
        raise ValidationError(f"Недопустимый режим ассистента: {mode}")
    return cleaned


def _validate_title(title: str | None) -> str:
    if title is None:
        return DEFAULT_TITLE
    cleaned = title.strip()
    if not cleaned:
        raise ValidationError("Название сессии не может быть пустым")
    if len(cleaned) > MAX_TITLE_LENGTH:
        raise ValidationError(f"Название сессии длиннее {MAX_TITLE_LENGTH} символов")
    return cleaned
