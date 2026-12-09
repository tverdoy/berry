"""Выбор получателей уведомлений: участники проекта с правом на действие (D10).

Резолвер живёт в слое идентичности: офисный слой не знает, как устроены роли и права,
и получает готовые идентификаторы получателей через протокол `RecipientResolver`
(`app/office/notifications.py`). Модуль не импортирует `app.office` — направление
зависимостей остаётся прежним: офис обращается к идентичности через контракт.

Участники проекта — те, кому проект доступен: при открытой видимости это все участники
workspace, при ограниченной — только управляющие (owner, admin) и явно добавленные
участники проекта, как в policy-слое (`get_project_for_actor`). Дальше отбор идёт по
праву на действие: право есть у роли — участник получает уведомление, права нет — нет.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.models import Membership, Project, ProjectMember
from app.identity.policy import Action, role_allows
from app.identity.roles import Role

# Роли, которым доступны все проекты workspace, включая ограниченные.
_MANAGER_ROLES = frozenset({Role.OWNER, Role.ADMIN})

# Видимость проекта, участниками которого считаются только менеджеры и явные участники.
_VISIBILITY_RESTRICTED = "restricted"


class ProjectRecipientResolver:
    """Резолвер получателей уведомлений по правам участников проекта."""

    async def resolve(
        self,
        session: AsyncSession,
        *,
        workspace_id: uuid.UUID,
        project_id: uuid.UUID,
        action: str,
    ) -> Sequence[uuid.UUID]:
        """Возвращает участников проекта, у которых есть право на действие.

        `action` — имя действия policy-слоя (`question.answer`, `approval.decide`,
        `task.write`). Неизвестное имя — ошибка значения: опечатка в виде уведомления
        не должна молча оставить участников без уведомления.
        """

        required = Action(action)
        project = (
            await session.execute(
                select(Project).where(
                    Project.id == project_id,
                    Project.workspace_id == workspace_id,
                )
            )
        ).scalar_one_or_none()
        if project is None:
            return ()

        memberships = (
            await session.execute(
                select(Membership.user_id, Membership.role).where(
                    Membership.workspace_id == workspace_id
                )
            )
        ).all()

        granted: set[uuid.UUID] = set()
        if project.visibility == _VISIBILITY_RESTRICTED:
            granted = set(
                (
                    await session.execute(
                        select(ProjectMember.user_id).where(ProjectMember.project_id == project_id)
                    )
                )
                .scalars()
                .all()
            )

        recipients: list[uuid.UUID] = []
        for user_id, role_value in memberships:
            role = Role(role_value)
            if (
                project.visibility == _VISIBILITY_RESTRICTED
                and role not in _MANAGER_ROLES
                and user_id not in granted
            ):
                continue
            allowed = role_allows(role, required)
            if (
                not allowed
                and required == Action.APPROVAL_DECIDE_ACCEPTANCE
                and role == Role.MEMBER
                and project.allow_member_acceptance
            ):
                allowed = True
            if not allowed:
                continue
            recipients.append(user_id)
        # Порядок получателей не зависит от порядка строк выборки.
        return tuple(sorted(recipients, key=str))
