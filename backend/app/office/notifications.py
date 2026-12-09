"""Уведомления участникам офиса: создание, список, счётчик и отметка прочитанным (D10).

Кто получает уведомление, решает резолвер, зарегистрированный в модульной регистрации:
офисный слой не знает, как устроены роли и права, и не импортирует `app.identity` (D1).
Реализация резолвера живёт в `app/identity/recipients.py`, регистрация — в точках
композиции (`app/main.py` и точка входа воркера). Без зарегистрированного резолвера
создание уведомления падает: молча пропущенное уведомление выглядит как «никто не ждёт».

Получатели — участники проекта с правом на действие: вопрос — `question.answer`, приёмка —
`approval.decide`, блокировка и завершение задачи — `task.write` (D10). У участника без
права уведомление не создаётся.

Событие `notification.created` публикуется в той же транзакции, что и запись уведомления,
и содержит только вид и идентификаторы: текст вопроса, ответа и описание результата в
журнал не попадают (D11). Отметка прочитанным — личное состояние участника, событий она
не публикует (D10).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.context import Actor
from app.core.errors import NotFoundError, ValidationError
from app.events.publisher import publish
from app.office.contracts import (
    NOTIFICATION_ACCEPTANCE_REQUESTED,
    NOTIFICATION_APPROVAL_REQUESTED,
    NOTIFICATION_IMP_PROPOSED,
    NOTIFICATION_KINDS,
    NOTIFICATION_QUESTION_ASKED,
    NOTIFICATION_TASK_BLOCKED,
    NOTIFICATION_TASK_DONE,
)
from app.office.events import NOTIFICATION_CREATED
from app.office.models import Notification

# Имена действий policy-слоя: право, которым должен обладать получатель.
# Строки совпадают со значениями `Action` в `app/identity/policy.py`: офисный слой
# не импортирует `app.identity`, поэтому действие передаётся резолверу именем.
ACTION_QUESTION_ANSWER = "question.answer"
ACTION_APPROVAL_DECIDE = "approval.decide"
ACTION_TASK_WRITE = "task.write"
ACTION_IMP_TRIAGE = "imp.triage"

# Вид уведомления -> право, которым должен обладать получатель (D10).
KIND_ACTIONS: dict[str, str] = {
    NOTIFICATION_QUESTION_ASKED: ACTION_QUESTION_ANSWER,
    NOTIFICATION_ACCEPTANCE_REQUESTED: ACTION_APPROVAL_DECIDE,
    NOTIFICATION_APPROVAL_REQUESTED: ACTION_APPROVAL_DECIDE,
    NOTIFICATION_TASK_BLOCKED: ACTION_TASK_WRITE,
    NOTIFICATION_TASK_DONE: ACTION_TASK_WRITE,
    NOTIFICATION_IMP_PROPOSED: ACTION_IMP_TRIAGE,
}

# Верхняя граница выборки уведомлений за один запрос.
MAX_NOTIFICATIONS_LIMIT = 200


class RecipientResolver(Protocol):
    """Выбор получателей уведомлений: участники проекта с правом на действие.

    Реализация лежит в слое идентичности (`app/identity/recipients.py`): офис знает
    только имя действия и получает готовые идентификаторы получателей.
    """

    async def resolve(
        self,
        session: AsyncSession,
        *,
        workspace_id: uuid.UUID,
        project_id: uuid.UUID,
        action: str,
    ) -> Sequence[uuid.UUID]:
        """Возвращает идентификаторы участников проекта с правом на действие."""


_resolver: RecipientResolver | None = None


def set_recipient_resolver(resolver: RecipientResolver | None) -> None:
    """Регистрирует резолвер получателей уведомлений.

    Вызывается в точках композиции (`app/main.py`, точка входа воркера) и в тестах.
    `None` снимает регистрацию: создание уведомлений после этого падает.
    """

    global _resolver
    _resolver = resolver


def get_recipient_resolver() -> RecipientResolver | None:
    """Возвращает зарегистрированный резолвер получателей или `None`."""

    return _resolver


async def create_notifications(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    kind: str,
    task_id: uuid.UUID | None = None,
    question_id: uuid.UUID | None = None,
    approval_id: uuid.UUID | None = None,
    imp_id: uuid.UUID | None = None,
    actor: Actor | None = None,
) -> list[Notification]:
    """Создаёт уведомление каждому участнику проекта с правом на действие.

    Получатели выбирает резолвер по праву, которое требует вид уведомления: вопрос —
    `question.answer`, приёмка — `approval.decide`, блокировка и завершение задачи —
    `task.write`. У участника без права уведомление не создаётся.

    Событие `notification.created` публикуется в той же транзакции, что и запись
    уведомления: откат отменяет и состояние, и журнал (D10, D11).
    """

    if kind not in NOTIFICATION_KINDS:
        raise ValidationError(f"Недопустимый вид уведомления: {kind}")
    if kind == NOTIFICATION_QUESTION_ASKED and question_id is None:
        raise ValidationError("Уведомление о вопросе требует вопрос")
    if kind == NOTIFICATION_ACCEPTANCE_REQUESTED and approval_id is None:
        raise ValidationError("Уведомление о приёмке требует подтверждение")
    if kind == NOTIFICATION_IMP_PROPOSED and imp_id is None:
        raise ValidationError("Уведомление о предложении улучшения требует предложение")

    resolver = get_recipient_resolver()
    if resolver is None:
        raise RuntimeError(
            "Резолвер получателей уведомлений не зарегистрирован: "
            "вызовите set_recipient_resolver() в точке композиции"
        )

    recipients = await resolver.resolve(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        action=KIND_ACTIONS[kind],
    )

    created: list[Notification] = []
    for user_id in recipients:
        notification = Notification(
            workspace_id=workspace_id,
            user_id=user_id,
            kind=kind,
            task_id=task_id,
            question_id=question_id,
            approval_id=approval_id,
            imp_id=imp_id,
        )
        session.add(notification)
        await session.flush()
        await publish(
            session,
            event_type=NOTIFICATION_CREATED,
            payload={
                "entity_id": str(notification.id),
                "workspace_id": str(workspace_id),
                "project_id": str(project_id),
                "user_id": str(user_id),
                "kind": kind,
                "task_id": str(task_id) if task_id is not None else None,
                "question_id": str(question_id) if question_id is not None else None,
                "approval_id": str(approval_id) if approval_id is not None else None,
                "imp_id": str(imp_id) if imp_id is not None else None,
            },
            idempotency_key=f"notification:{notification.id}:created",
            workspace_id=workspace_id,
            project_id=project_id,
            task_id=task_id,
            actor=actor,
        )
        created.append(notification)
    return created


async def list_notifications(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    workspace_id: uuid.UUID | None = None,
    limit: int = MAX_NOTIFICATIONS_LIMIT,
    offset: int = 0,
) -> list[Notification]:
    """Отдаёт уведомления участника: только свои, от новых к старым.

    Участник видит только свои уведомления: выборка идёт по `user_id`, а не по
    workspace, поэтому чужие уведомления не попадают в ответ (D10).
    """

    stmt = select(Notification).where(Notification.user_id == user_id)
    if workspace_id is not None:
        stmt = stmt.where(Notification.workspace_id == workspace_id)
    stmt = (
        stmt.order_by(Notification.created_at.desc(), Notification.id.desc())
        .limit(max(1, min(limit, MAX_NOTIFICATIONS_LIMIT)))
        .offset(max(0, offset))
    )
    return list((await session.execute(stmt)).scalars().all())


async def count_unread_notifications(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    workspace_id: uuid.UUID | None = None,
) -> int:
    """Считает непрочитанные уведомления участника: их число в шапке (D10)."""

    stmt = (
        select(func.count())
        .select_from(Notification)
        .where(
            Notification.user_id == user_id,
            Notification.read_at.is_(None),
        )
    )
    if workspace_id is not None:
        stmt = stmt.where(Notification.workspace_id == workspace_id)
    return int((await session.execute(stmt)).scalar_one())


async def mark_notification_read(
    session: AsyncSession,
    *,
    notification_id: uuid.UUID,
    user_id: uuid.UUID,
    workspace_id: uuid.UUID | None = None,
    now: datetime | None = None,
) -> Notification:
    """Отмечает своё уведомление прочитанным и возвращает его.

    Отметка прочитанным — личное состояние участника: события не публикуются (D10).
    Уведомление другого участника не раскрывается: поиск идёт по получателю, и
    отсутствие записи даёт 404 (D10).
    """

    stmt = select(Notification).where(
        Notification.id == notification_id,
        Notification.user_id == user_id,
    )
    if workspace_id is not None:
        stmt = stmt.where(Notification.workspace_id == workspace_id)
    notification = (await session.execute(stmt)).scalar_one_or_none()
    if notification is None:
        raise NotFoundError("Уведомление не найдено")
    if notification.read_at is None:
        notification.read_at = now or datetime.now(UTC)
        await session.flush()
    return notification


async def mark_all_notifications_read(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    workspace_ids: Sequence[uuid.UUID] | None = None,
    now: datetime | None = None,
) -> int:
    """Отмечает все непрочитанные уведомления участника прочитанными.

    Массовая отметка — то же личное состояние, что и одиночная: время прочтения
    ставится, события не публикуются (D10). Возвращает число отмеченных уведомлений.
    `workspace_ids` ограничивает отметку списком workspace участника: уведомление —
    личная запись участника, а чужие workspace участнику не принадлежат.
    """

    stmt = select(Notification).where(
        Notification.user_id == user_id,
        Notification.read_at.is_(None),
    )
    if workspace_ids is not None:
        stmt = stmt.where(Notification.workspace_id.in_(list(workspace_ids)))
    notifications = list((await session.execute(stmt)).scalars().all())
    if not notifications:
        return 0

    moment = now or datetime.now(UTC)
    for notification in notifications:
        notification.read_at = moment
    await session.flush()
    return len(notifications)
