"""Маршруты уведомлений участника офиса (D10, D13).

Уведомление — личная запись участника, поэтому в путях маршрутов нет workspace:
список и счётчик отдают уведомления по всем workspace участника, а отметка
прочитанным работает со своим уведомлением — чужое недоступно (404).

Обработчики тонкие: право проверяет policy-слой до операции, изменяющие запросы
требуют CSRF, ответ собирается из доменного объекта. Отметка прочитанным — личное
состояние участника, событий она не публикует (D10).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor, require_csrf
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.core.errors import NotFoundError
from app.events.reader import get_head_cursor
from app.identity.models import Membership
from app.identity.policy import Action, ActorContext, authorize
from app.office.models import Notification
from app.office.notifications import (
    MAX_NOTIFICATIONS_LIMIT,
    count_unread_notifications,
    list_notifications,
    mark_all_notifications_read,
    mark_notification_read,
)

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/notifications",
    tags=["office"],
)

# Размер страницы уведомлений по умолчанию: шапке и списку хватает полусотни.
DEFAULT_LIMIT = 50


class NotificationItem(BaseModel):
    """Уведомление участника: вид, задача и времена (D10)."""

    id: uuid.UUID
    kind: str
    task_id: uuid.UUID | None
    imp_id: uuid.UUID | None
    created_at: datetime
    read_at: datetime | None


class NotificationListResponse(BaseModel):
    """Список своих уведомлений от новых к старым."""

    notifications: list[NotificationItem]
    head_cursor: str


class UnreadCountResponse(BaseModel):
    """Счётчик непрочитанных уведомлений для шапки (D10)."""

    unread_count: int
    head_cursor: str


class ReadAllResponse(BaseModel):
    """Результат массовой отметки прочитанными."""

    marked: int


def _item(notification: Notification) -> NotificationItem:
    """Ответ по уведомлению: вид, задача и времена, без текстов вопросов и ответов."""

    return NotificationItem(
        id=notification.id,
        kind=notification.kind,
        task_id=notification.task_id,
        imp_id=notification.imp_id,
        created_at=notification.created_at,
        read_at=notification.read_at,
    )


async def _member_workspace_ids(session: AsyncSession, *, user_id: uuid.UUID) -> list[uuid.UUID]:
    """Workspace участника: уведомление личное, workspace в пути маршрута нет (D13)."""

    result = await session.execute(
        select(Membership.workspace_id)
        .where(Membership.user_id == user_id)
        .order_by(Membership.workspace_id)
    )
    return list(result.scalars().all())


async def _authorized_workspace_ids(
    session: AsyncSession, actor: ActorContext, action: Action
) -> list[uuid.UUID]:
    """Workspace участника, в которых действие разрешено.

    Право проверяется до операции: участник без членства не видит чужих workspace
    (404), а недостаточная роль или область токена дают 403 с событием отказа.
    Участник без workspace не имеет доступа ни к одному из них.
    """

    workspace_ids = await _member_workspace_ids(session, user_id=actor.user_id)
    if not workspace_ids:
        raise NotFoundError("Workspace не найден")
    for workspace_id in workspace_ids:
        await authorize(session, actor, action, workspace_id=workspace_id)
    return workspace_ids


async def _find_notification(session: AsyncSession, *, notification_id: uuid.UUID) -> Notification:
    """Уведомление по идентификатору: его workspace нужен policy-слою."""

    notification = (
        await session.execute(select(Notification).where(Notification.id == notification_id))
    ).scalar_one_or_none()
    if notification is None:
        raise NotFoundError("Уведомление не найдено")
    return notification


@router.get("", response_model=NotificationListResponse)
async def list_notifications_endpoint(
    limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_NOTIFICATIONS_LIMIT),
    offset: int = Query(default=0, ge=0),
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> NotificationListResponse:
    """Свои уведомления от новых к старым: вид, задача и времена."""

    workspace_ids = await _authorized_workspace_ids(session, actor, Action.NOTIFICATION_READ)
    notifications: list[Notification] = []
    for workspace_id in workspace_ids:
        notifications.extend(
            await list_notifications(
                session,
                user_id=actor.user_id,
                workspace_id=workspace_id,
                limit=limit + offset,
            )
        )
    notifications.sort(
        key=lambda notification: (notification.created_at, notification.id), reverse=True
    )
    page = notifications[offset : offset + limit]
    head = await get_head_cursor(session)
    return NotificationListResponse(
        notifications=[_item(notification) for notification in page],
        head_cursor=head.format(),
    )


@router.get("/unread-count", response_model=UnreadCountResponse)
async def unread_count_endpoint(
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> UnreadCountResponse:
    """Число непрочитанных уведомлений участника: счётчик в шапке."""

    workspace_ids = await _authorized_workspace_ids(session, actor, Action.NOTIFICATION_READ)
    unread_count = 0
    for workspace_id in workspace_ids:
        unread_count += await count_unread_notifications(
            session, user_id=actor.user_id, workspace_id=workspace_id
        )
    head = await get_head_cursor(session)
    return UnreadCountResponse(unread_count=unread_count, head_cursor=head.format())


@router.post("/{notification_id}/read", response_model=NotificationItem)
async def mark_notification_read_endpoint(
    notification_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> NotificationItem:
    """Отмечает своё уведомление прочитанным; чужое недоступно (404)."""

    notification = await _find_notification(session, notification_id=notification_id)
    await authorize(
        session, actor, Action.NOTIFICATION_WRITE, workspace_id=notification.workspace_id
    )
    marked = await mark_notification_read(
        session,
        notification_id=notification.id,
        user_id=actor.user_id,
        workspace_id=notification.workspace_id,
    )
    return _item(marked)


@router.post("/read-all", response_model=ReadAllResponse)
async def mark_all_notifications_read_endpoint(
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> ReadAllResponse:
    """Отмечает все свои непрочитанные уведомления прочитанными."""

    workspace_ids = await _authorized_workspace_ids(session, actor, Action.NOTIFICATION_WRITE)
    marked = await mark_all_notifications_read(
        session, user_id=actor.user_id, workspace_ids=workspace_ids
    )
    return ReadAllResponse(marked=marked)
