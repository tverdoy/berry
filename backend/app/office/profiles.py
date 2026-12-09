"""БД-реестр профилей агентов (`AgentProfile`) и навыков (`ProjectSkill`) (v2, D1).

Стартовый комплект из 6 канонических профилей (`coordinator`, `planner`, `engineer`,
`reviewer`, `qa_e2e`, `ops`) доступен из коробки с обратной совместимостью ключей
(`ceo`, `team_lead`, `analyst`, `developer`, `tester`, `coo`). Администраторы могут
создавать пользовательские профили, переопределять встроенные на уровне workspace или
проекта и прикреплять к ним переиспользуемые навыки.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, ValidationError
from app.office.contracts import RoleContext
from app.office.models import AgentProfile, ProjectSkill
from app.office.roles import (
    CANONICAL_ROLE_KEYS,
    ROLE_COORDINATOR,
    ROLE_ENGINEER,
    ROLE_OPS,
    ROLE_PLANNER,
    ROLE_QA_E2E,
    ROLE_REVIEWER,
    ROLES,
    TOOL_GROUP_GIT_WRITE,
    TOOL_GROUP_OFFICE_ACCEPTANCE,
    TOOL_GROUP_OFFICE_CORE,
    TOOL_GROUP_OPS,
    TOOL_GROUP_REPO_READ,
    TOOL_GROUP_REPO_WRITE,
    TOOL_GROUP_SHELL,
    TOOL_GROUP_SUBAGENTS,
    TOOL_GROUP_WORKFLOW_PLAN,
    TOOL_GROUPS,
    canonical_role_key,
    resolve_tool_names,
    role_alias_candidates,
)

ROLE_KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
SKILL_SLUG_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")

_BUILTIN_TOOL_GROUPS: dict[str, tuple[str, ...]] = {
    ROLE_COORDINATOR: (TOOL_GROUP_REPO_READ,),
    ROLE_PLANNER: (TOOL_GROUP_OFFICE_CORE, TOOL_GROUP_WORKFLOW_PLAN, TOOL_GROUP_REPO_READ),
    ROLE_ENGINEER: (
        TOOL_GROUP_OFFICE_CORE,
        TOOL_GROUP_REPO_READ,
        TOOL_GROUP_REPO_WRITE,
        TOOL_GROUP_SHELL,
        TOOL_GROUP_GIT_WRITE,
        TOOL_GROUP_SUBAGENTS,
    ),
    ROLE_REVIEWER: (TOOL_GROUP_OFFICE_CORE, TOOL_GROUP_REPO_READ),
    ROLE_QA_E2E: (
        TOOL_GROUP_OFFICE_CORE,
        TOOL_GROUP_OFFICE_ACCEPTANCE,
        TOOL_GROUP_REPO_READ,
        TOOL_GROUP_REPO_WRITE,
        TOOL_GROUP_SHELL,
    ),
    ROLE_OPS: (TOOL_GROUP_OPS,),
}


@dataclass(frozen=True, slots=True)
class ResolvedProfile:
    """Эффективный профиль агента для проекта с раскрытым набором тулзов."""

    id: uuid.UUID | None
    role_key: str
    name: str
    purpose: str
    instructions: str
    tool_groups: tuple[str, ...]
    tool_names: frozenset[str]
    explicit_tool_names: tuple[str, ...]
    allow_mcp: bool
    can_request_acceptance: bool
    skill_ids: tuple[str, ...]
    environment_profile: str | None
    is_builtin: bool
    enabled: bool
    scope: str  # "builtin" | "workspace" | "project"

    def to_context(self) -> RoleContext:
        """Преобразует профиль в `RoleContext` для сборки реестра хода."""

        return RoleContext(
            role_key=self.role_key,
            name=self.name,
            instructions=self.instructions,
            tool_names=self.tool_names,
            allow_mcp=self.allow_mcp,
            handoff_targets=frozenset(),
            can_request_acceptance=self.can_request_acceptance,
        )


def _builtin_profile(role_key: str) -> ResolvedProfile | None:
    """Синтетический встроенный профиль из стартового комплекта."""

    canonical = canonical_role_key(role_key)
    definition = ROLES.get(canonical) or ROLES.get(role_key)
    if definition is None:
        return None
    groups = _BUILTIN_TOOL_GROUPS.get(canonical, ())
    explicit = tuple(sorted(definition.tool_names - resolve_tool_names(groups)))
    return ResolvedProfile(
        id=None,
        role_key=definition.role_key,
        name=definition.name,
        purpose=definition.purpose,
        instructions=definition.instructions,
        tool_groups=groups,
        tool_names=definition.tool_names,
        explicit_tool_names=explicit,
        allow_mcp=definition.allow_mcp,
        can_request_acceptance=definition.can_request_acceptance,
        skill_ids=(),
        environment_profile=None,
        is_builtin=True,
        enabled=True,
        scope="builtin",
    )


def _from_row(row: AgentProfile) -> ResolvedProfile:
    """Преобразует ORM-запись `AgentProfile` в `ResolvedProfile`."""

    groups = tuple(str(item) for item in (row.tool_groups or ()))
    explicit = tuple(str(item) for item in (row.tool_names or ()))
    tools = resolve_tool_names(groups, explicit)
    return ResolvedProfile(
        id=row.id,
        role_key=row.role_key,
        name=row.name,
        purpose=row.purpose,
        instructions=row.instructions,
        tool_groups=groups,
        tool_names=tools,
        explicit_tool_names=explicit,
        allow_mcp=bool(row.allow_mcp),
        can_request_acceptance=bool(row.can_request_acceptance),
        skill_ids=tuple(str(item) for item in (row.skill_ids or ())),
        environment_profile=row.environment_profile,
        is_builtin=bool(row.is_builtin),
        enabled=bool(row.enabled),
        scope="project" if row.project_id is not None else "workspace",
    )


async def list_project_profiles(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    include_disabled: bool = False,
) -> list[ResolvedProfile]:
    """Каталог эффективных профилей проекта: встроенные + переопределения workspace/project."""

    rows = list(
        (
            await session.execute(
                select(AgentProfile).where(
                    AgentProfile.workspace_id == workspace_id,
                    (AgentProfile.project_id.is_(None)) | (AgentProfile.project_id == project_id),
                )
            )
        )
        .scalars()
        .all()
    )
    merged: dict[str, ResolvedProfile] = {}
    for key in CANONICAL_ROLE_KEYS:
        builtin = _builtin_profile(key)
        if builtin is not None:
            merged[key] = builtin
    # Сначала workspace-записи, затем project-записи перекрывают их.
    for row in sorted(rows, key=lambda item: (item.project_id is not None, item.role_key)):
        merged[row.role_key] = _from_row(row)

    ordered: list[ResolvedProfile] = []
    for key in CANONICAL_ROLE_KEYS:
        profile = merged.pop(key, None)
        if profile is not None and (include_disabled or profile.enabled):
            ordered.append(profile)
    for key in sorted(merged):
        profile = merged[key]
        if include_disabled or profile.enabled:
            ordered.append(profile)
    return ordered


async def resolve_profile(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    role_key: str,
) -> ResolvedProfile | None:
    """Ищет эффективный профиль роли: project -> workspace -> встроенный (с учётом псевдонимов)."""

    candidates = role_alias_candidates(role_key)
    rows = list(
        (
            await session.execute(
                select(AgentProfile).where(
                    AgentProfile.workspace_id == workspace_id,
                    (AgentProfile.project_id.is_(None)) | (AgentProfile.project_id == project_id),
                    AgentProfile.role_key.in_(candidates),
                )
            )
        )
        .scalars()
        .all()
    )
    by_scope_and_key: dict[tuple[bool, str], AgentProfile] = {
        (row.project_id is not None, row.role_key): row for row in rows
    }
    for is_project in (True, False):
        for candidate in candidates:
            row = by_scope_and_key.get((is_project, candidate))
            if row is not None:
                return _from_row(row) if row.enabled else None
    return _builtin_profile(role_key)


async def known_profile_keys(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> frozenset[str]:
    """Множество всех допустимых ключей ролей проекта (встроенные, псевдонимы и кастомные)."""

    profiles = await list_project_profiles(
        session, workspace_id=workspace_id, project_id=project_id, include_disabled=False
    )
    keys = {profile.role_key for profile in profiles}
    # Сохраняем обратную совместимость псевдонимов, если их канонический профиль включён.
    for alias in ROLES:
        if canonical_role_key(alias) in keys:
            keys.add(alias)
    return frozenset(keys)


def _validate_role_key(role_key: str) -> str:
    cleaned = role_key.strip()
    if not ROLE_KEY_PATTERN.match(cleaned):
        raise ValidationError(
            "Ключ профиля должен начинаться с латинской буквы и содержать до 32 символов [a-z0-9_]"
        )
    return cleaned


def _validate_tool_groups(tool_groups: Sequence[str]) -> list[str]:
    cleaned: list[str] = []
    for item in tool_groups:
        name = item.strip()
        if name not in TOOL_GROUPS:
            raise ValidationError(f"Неизвестная группа тулзов: {name}")
        if name not in cleaned:
            cleaned.append(name)
    return cleaned


async def create_profile(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID | None,
    role_key: str,
    name: str,
    purpose: str = "",
    instructions: str = "",
    tool_groups: Sequence[str] = (),
    tool_names: Sequence[str] = (),
    allow_mcp: bool = False,
    can_request_acceptance: bool = False,
    skill_ids: Sequence[str] = (),
    environment_profile: str | None = None,
    enabled: bool = True,
) -> AgentProfile:
    """Создаёт пользовательский или переопределённый профиль агента в БД."""

    key = _validate_role_key(role_key)
    clean_name = name.strip()
    if not clean_name:
        raise ValidationError("Название профиля не может быть пустым")
    groups = _validate_tool_groups(tool_groups)
    row = AgentProfile(
        workspace_id=workspace_id,
        project_id=project_id,
        role_key=key,
        name=clean_name,
        purpose=purpose.strip(),
        instructions=instructions.strip(),
        tool_groups=groups,
        tool_names=sorted({item.strip() for item in tool_names if item.strip()}),
        allow_mcp=allow_mcp,
        can_request_acceptance=can_request_acceptance,
        skill_ids=[str(item) for item in skill_ids],
        environment_profile=(environment_profile or "").strip() or None,
        is_builtin=key in CANONICAL_ROLE_KEYS,
        enabled=enabled,
    )
    session.add(row)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise ConflictError(f"Профиль с ключом {key} уже существует в этой области") from exc
    return row


async def upsert_project_profile(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    role_key: str,
    name: str | None = None,
    purpose: str | None = None,
    instructions: str | None = None,
    tool_groups: Sequence[str] | None = None,
    tool_names: Sequence[str] | None = None,
    allow_mcp: bool | None = None,
    can_request_acceptance: bool | None = None,
    skill_ids: Sequence[str] | None = None,
    environment_profile: str | None = None,
    enabled: bool | None = None,
) -> AgentProfile:
    """Обновляет или создаёт проектное переопределение профиля агента (FOR UPDATE)."""

    key = _validate_role_key(role_key)
    row = (
        await session.execute(
            select(AgentProfile)
            .where(
                AgentProfile.workspace_id == workspace_id,
                AgentProfile.project_id == project_id,
                AgentProfile.role_key == key,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        base = await resolve_profile(
            session, workspace_id=workspace_id, project_id=project_id, role_key=key
        )
        if base is None:
            raise NotFoundError(f"Профиль {key} не найден")
        return await create_profile(
            session,
            workspace_id=workspace_id,
            project_id=project_id,
            role_key=key,
            name=name if name is not None else base.name,
            purpose=purpose if purpose is not None else base.purpose,
            instructions=instructions if instructions is not None else base.instructions,
            tool_groups=tool_groups if tool_groups is not None else base.tool_groups,
            tool_names=tool_names if tool_names is not None else base.explicit_tool_names,
            allow_mcp=allow_mcp if allow_mcp is not None else base.allow_mcp,
            can_request_acceptance=(
                can_request_acceptance
                if can_request_acceptance is not None
                else base.can_request_acceptance
            ),
            skill_ids=skill_ids if skill_ids is not None else base.skill_ids,
            environment_profile=(
                environment_profile if environment_profile is not None else base.environment_profile
            ),
            enabled=enabled if enabled is not None else base.enabled,
        )

    if name is not None:
        clean_name = name.strip()
        if not clean_name:
            raise ValidationError("Название профиля не может быть пустым")
        row.name = clean_name
    if purpose is not None:
        row.purpose = purpose.strip()
    if instructions is not None:
        row.instructions = instructions.strip()
    if tool_groups is not None:
        row.tool_groups = _validate_tool_groups(tool_groups)
    if tool_names is not None:
        row.tool_names = sorted({item.strip() for item in tool_names if item.strip()})
    if allow_mcp is not None:
        row.allow_mcp = allow_mcp
    if can_request_acceptance is not None:
        row.can_request_acceptance = can_request_acceptance
    if skill_ids is not None:
        row.skill_ids = [str(item) for item in skill_ids]
    if environment_profile is not None:
        row.environment_profile = environment_profile.strip() or None
    if enabled is not None:
        row.enabled = enabled
    await session.flush()
    return row


async def delete_project_profile(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    role_key: str,
) -> None:
    """Удаляет пользовательский профиль или проектное переопределение встроенного."""

    key = _validate_role_key(role_key)
    row = (
        await session.execute(
            select(AgentProfile)
            .where(
                AgentProfile.workspace_id == workspace_id,
                AgentProfile.project_id == project_id,
                AgentProfile.role_key == key,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(f"Проектный профиль {key} не найден")
    await session.delete(row)
    await session.flush()


async def list_project_skills(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> list[ProjectSkill]:
    """Навыки workspace и проекта (проектные перекрывают одноимённые workspace)."""

    rows = list(
        (
            await session.execute(
                select(ProjectSkill)
                .where(
                    ProjectSkill.workspace_id == workspace_id,
                    (ProjectSkill.project_id.is_(None)) | (ProjectSkill.project_id == project_id),
                )
                .order_by(ProjectSkill.slug, ProjectSkill.created_at)
            )
        )
        .scalars()
        .all()
    )
    by_slug: dict[str, ProjectSkill] = {}
    for row in sorted(rows, key=lambda item: (item.project_id is not None, item.slug)):
        by_slug[row.slug] = row
    return [by_slug[slug] for slug in sorted(by_slug)]


async def load_skills_by_ids(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    skill_ids: Sequence[str],
) -> list[ProjectSkill]:
    """Загружает включённые навыки профиля по их UUID."""

    parsed: list[uuid.UUID] = []
    for raw in skill_ids:
        try:
            parsed.append(uuid.UUID(str(raw)))
        except ValueError:
            continue
    if not parsed:
        return []
    rows = list(
        (
            await session.execute(
                select(ProjectSkill)
                .where(
                    ProjectSkill.workspace_id == workspace_id,
                    ProjectSkill.id.in_(parsed),
                    ProjectSkill.enabled.is_(True),
                )
                .order_by(ProjectSkill.slug)
            )
        )
        .scalars()
        .all()
    )
    return rows


async def create_skill(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID | None,
    slug: str,
    name: str,
    content: str,
    description: str = "",
    enabled: bool = True,
) -> ProjectSkill:
    """Создаёт навык для профилей агентов."""

    clean_slug = slug.strip()
    if not SKILL_SLUG_PATTERN.match(clean_slug):
        raise ValidationError(
            "Slug навыка должен начинаться с латинской буквы и содержать до 64 символов [a-z0-9_-]"
        )
    clean_name = name.strip()
    clean_content = content.strip()
    if not clean_name or not clean_content:
        raise ValidationError("Название и содержимое навыка обязательны")
    row = ProjectSkill(
        workspace_id=workspace_id,
        project_id=project_id,
        slug=clean_slug,
        name=clean_name,
        description=description.strip(),
        content=clean_content,
        enabled=enabled,
    )
    session.add(row)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise ConflictError(f"Навык со slug {clean_slug} уже существует") from exc
    return row


async def update_skill(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    skill_id: uuid.UUID,
    name: str | None = None,
    description: str | None = None,
    content: str | None = None,
    enabled: bool | None = None,
) -> ProjectSkill:
    """Обновляет навык workspace/проекта."""

    row = (
        await session.execute(
            select(ProjectSkill)
            .where(ProjectSkill.id == skill_id, ProjectSkill.workspace_id == workspace_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError("Навык не найден")
    if name is not None:
        clean_name = name.strip()
        if not clean_name:
            raise ValidationError("Название навыка не может быть пустым")
        row.name = clean_name
    if description is not None:
        row.description = description.strip()
    if content is not None:
        clean_content = content.strip()
        if not clean_content:
            raise ValidationError("Содержимое навыка не может быть пустым")
        row.content = clean_content
    if enabled is not None:
        row.enabled = enabled
    await session.flush()
    return row


async def delete_skill(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    skill_id: uuid.UUID,
) -> None:
    """Удаляет навык workspace/проекта."""

    row = (
        await session.execute(
            select(ProjectSkill)
            .where(ProjectSkill.id == skill_id, ProjectSkill.workspace_id == workspace_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError("Навык не найден")
    await session.delete(row)
    await session.flush()
