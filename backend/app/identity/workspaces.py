"""Сервисы tenancy: workspaces, projects, участники."""

from __future__ import annotations

import re
import uuid

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, PermissionDeniedError
from app.identity.models import Membership, Project, ProjectMember, User, Workspace
from app.identity.roles import Role

_SLUG_PATTERN = re.compile(r"[^a-z0-9]+")


def make_slug(name: str, fallback: str = "workspace") -> str:
    slug = _SLUG_PATTERN.sub("-", name.strip().lower()).strip("-")
    return slug[:64] if slug else fallback


async def _unique_slug(session: AsyncSession, base: str) -> str:
    slug = base
    counter = 1
    while True:
        existing = (
            await session.execute(select(Workspace.id).where(Workspace.slug == slug))
        ).first()
        if existing is None:
            return slug
        counter += 1
        slug = f"{base[:60]}-{counter}"


async def create_workspace(session: AsyncSession, *, name: str, created_by: uuid.UUID) -> Workspace:
    slug = await _unique_slug(session, make_slug(name))
    workspace = Workspace(name=name, slug=slug, created_by=created_by)
    session.add(workspace)
    await session.flush()
    session.add(Membership(workspace_id=workspace.id, user_id=created_by, role=Role.OWNER.value))
    await session.flush()
    return workspace


async def get_workspace(session: AsyncSession, workspace_id: uuid.UUID) -> Workspace | None:
    return await session.get(Workspace, workspace_id)


async def list_workspaces_for_user(
    session: AsyncSession, *, user_id: uuid.UUID
) -> list[tuple[Workspace, Role]]:
    result = await session.execute(
        select(Workspace, Membership.role)
        .join(Membership, Membership.workspace_id == Workspace.id)
        .where(Membership.user_id == user_id)
        .order_by(Workspace.name)
    )
    return [(row[0], Role(row[1])) for row in result.all()]


async def update_workspace(session: AsyncSession, *, workspace: Workspace, name: str) -> Workspace:
    workspace.name = name
    await session.flush()
    return workspace


async def delete_workspace(session: AsyncSession, *, workspace: Workspace) -> None:
    await session.delete(workspace)
    await session.flush()


async def create_project(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    name: str,
    created_by: uuid.UUID,
    visibility: str = "workspace",
) -> Project:
    project = Project(
        workspace_id=workspace_id,
        name=name,
        visibility=visibility,
        created_by=created_by,
    )
    try:
        # Savepoint: конфликт откатывает только эту вставку, а не всю транзакцию запроса.
        async with session.begin_nested():
            session.add(project)
            await session.flush()
    except IntegrityError as exc:
        raise ConflictError("Проект с таким именем уже существует") from exc
    return project


async def list_projects(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    role: Role,
) -> list[Project]:
    stmt = select(Project).where(Project.workspace_id == workspace_id)
    if role not in (Role.OWNER, Role.ADMIN):
        stmt = stmt.where(
            (Project.visibility == "workspace")
            | (
                Project.id.in_(
                    select(ProjectMember.project_id).where(ProjectMember.user_id == user_id)
                )
            )
        )
    result = await session.execute(stmt.order_by(Project.name))
    return list(result.scalars().all())


async def visible_project_ids(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    role: Role,
) -> list[uuid.UUID]:
    """Идентификаторы проектов, видимых участнику в workspace.

    Закрытый проект виден только его участникам и менеджерам workspace — так же,
    как его проверяет policy-слой в `get_project_for_actor`.
    """

    projects = await list_projects(session, workspace_id=workspace_id, user_id=user_id, role=role)
    return [project.id for project in projects]


async def update_project(
    session: AsyncSession,
    *,
    project: Project,
    name: str,
    visibility: str,
    allow_member_acceptance: bool | None = None,
) -> Project:
    project.name = name
    project.visibility = visibility
    if allow_member_acceptance is not None:
        project.allow_member_acceptance = allow_member_acceptance
    try:
        # Savepoint: конфликт откатывает только это изменение, а не всю транзакцию запроса.
        async with session.begin_nested():
            await session.flush()
    except IntegrityError as exc:
        raise ConflictError("Проект с таким именем уже существует") from exc
    return project


async def list_project_members(
    session: AsyncSession, *, project_id: uuid.UUID
) -> list[tuple[ProjectMember, User]]:
    result = await session.execute(
        select(ProjectMember, User)
        .join(User, User.id == ProjectMember.user_id)
        .where(ProjectMember.project_id == project_id)
        .order_by(User.username)
    )
    return [(row[0], row[1]) for row in result.all()]


async def add_project_member(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    user_id: uuid.UUID,
) -> tuple[ProjectMember, User]:
    """Добавляет участника workspace в список доступа закрытого проекта."""

    membership = await get_member(session, workspace_id=workspace_id, user_id=user_id)
    if membership is None:
        raise NotFoundError("Участник workspace не найден")
    user = await session.get(User, user_id)
    if user is None:
        raise NotFoundError("Пользователь не найден")
    existing = (
        await session.execute(
            select(ProjectMember).where(
                ProjectMember.project_id == project_id, ProjectMember.user_id == user_id
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing, user
    grant = ProjectMember(project_id=project_id, user_id=user_id)
    session.add(grant)
    await session.flush()
    return grant, user


async def remove_project_member(
    session: AsyncSession, *, project_id: uuid.UUID, user_id: uuid.UUID
) -> bool:
    """Удаляет участника из закрытого проекта; возвращает True, если запись существовала."""

    grant = (
        await session.execute(
            select(ProjectMember).where(
                ProjectMember.project_id == project_id, ProjectMember.user_id == user_id
            )
        )
    ).scalar_one_or_none()
    if grant is None:
        raise NotFoundError("Участник проекта не найден")
    await session.delete(grant)
    await session.flush()
    return True


async def delete_project(session: AsyncSession, *, project: Project) -> None:
    await session.delete(project)
    await session.flush()


async def list_members(
    session: AsyncSession, *, workspace_id: uuid.UUID
) -> list[tuple[Membership, User]]:
    result = await session.execute(
        select(Membership, User)
        .join(User, User.id == Membership.user_id)
        .where(Membership.workspace_id == workspace_id)
        .order_by(User.username)
    )
    return [(row[0], row[1]) for row in result.all()]


async def get_member(
    session: AsyncSession, *, workspace_id: uuid.UUID, user_id: uuid.UUID
) -> Membership | None:
    result = await session.execute(
        select(Membership).where(
            Membership.workspace_id == workspace_id, Membership.user_id == user_id
        )
    )
    return result.scalar_one_or_none()


async def count_owners(session: AsyncSession, *, workspace_id: uuid.UUID) -> int:
    return int(
        (
            await session.execute(
                select(func.count())
                .select_from(Membership)
                .where(
                    Membership.workspace_id == workspace_id,
                    Membership.role == Role.OWNER.value,
                )
            )
        ).scalar_one()
    )


async def change_member_role(
    session: AsyncSession,
    *,
    membership: Membership,
    new_role: Role,
    actor_role: Role,
) -> Membership:
    """Меняет роль участника.

    Назначить и снять owner может только owner; последнего owner понизить нельзя.
    """

    previous = Role(membership.role)
    if new_role == Role.OWNER and actor_role != Role.OWNER:
        raise PermissionDeniedError("Назначить владельца может только владелец workspace")
    if previous == Role.OWNER and actor_role != Role.OWNER:
        raise PermissionDeniedError("Изменить роль владельца может только владелец workspace")
    if previous == Role.OWNER and new_role != Role.OWNER:
        owners = await count_owners(session, workspace_id=membership.workspace_id)
        if owners <= 1:
            raise ConflictError("Нельзя понизить последнего владельца workspace")
    membership.role = new_role.value
    await session.flush()
    return membership


async def remove_member(session: AsyncSession, *, membership: Membership, actor_role: Role) -> None:
    """Удаляет участника workspace и очищает его доступы к закрытым проектам workspace."""

    if membership.role == Role.OWNER.value:
        if actor_role != Role.OWNER:
            raise PermissionDeniedError("Удалить владельца может только владелец workspace")
        owners = await count_owners(session, workspace_id=membership.workspace_id)
        if owners <= 1:
            raise ConflictError("Нельзя удалить последнего владельца workspace")
    workspace_project_ids = select(Project.id).where(
        Project.workspace_id == membership.workspace_id
    )
    await session.execute(
        delete(ProjectMember).where(
            ProjectMember.user_id == membership.user_id,
            ProjectMember.project_id.in_(workspace_project_ids),
        )
    )
    await session.delete(membership)
    await session.flush()


async def require_member(
    session: AsyncSession, *, workspace_id: uuid.UUID, user_id: uuid.UUID
) -> Membership:
    membership = await get_member(session, workspace_id=workspace_id, user_id=user_id)
    if membership is None:
        raise NotFoundError("Участник не найден")
    return membership
