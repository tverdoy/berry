"""Стартовый комплект и БД-реестр DAG-плейбуков (`PlaybookTemplate`) (v2, D1, D3).

Готовые плейбуки проекта:
- `quick_fix`: инженер -> ревью -> приёмка (без ручного планирования);
- `feature_delivery`: планировщик -> инженер -> ревью -> QA -> приёмка;
- `parallel_fullstack`: planner -> fanout(backend, frontend) -> join -> merge -> review -> accept;
- `code_review`: read-only ревью без обязательной приёмки человеком.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, ValidationError
from app.workflow.models import PlaybookTemplate
from app.workflow.plans import InvalidPlanError
from app.workflow.validation import validate_plan

PLAYBOOK_SLUG_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")

PLAYBOOK_QUICK_FIX = "quick_fix"
PLAYBOOK_FEATURE_DELIVERY = "feature_delivery"
PLAYBOOK_PARALLEL_FULLSTACK = "parallel_fullstack"
PLAYBOOK_CODE_REVIEW = "code_review"


@dataclass(frozen=True, slots=True)
class ResolvedPlaybook:
    """Эффективный плейбук проекта (встроенный или сохранённый в БД)."""

    id: uuid.UUID | None
    slug: str
    name: str
    description: str
    definition: dict[str, Any]
    is_builtin: bool
    enabled: bool
    scope: str  # "builtin" | "workspace" | "project"


BUILTIN_PLAYBOOKS: dict[str, ResolvedPlaybook] = {
    PLAYBOOK_QUICK_FIX: ResolvedPlaybook(
        id=None,
        slug=PLAYBOOK_QUICK_FIX,
        name="Quick Fix",
        description="Быстрое исправление: реализация инженером, ревью и приёмка без планировщика.",
        definition={
            "start": "implement",
            "nodes": [
                {"key": "implement", "type": "agent", "role": "engineer", "title": "Реализация"},
                {"key": "review", "type": "agent", "role": "reviewer", "title": "Ревью изменений"},
                {"key": "accept", "type": "human_approval", "title": "Приёмка результата"},
            ],
            "edges": [
                {"from_key": "implement", "to_key": "review", "condition": "success"},
                {"from_key": "review", "to_key": "accept", "condition": "success"},
                {"from_key": "review", "to_key": "implement", "condition": "rework"},
                {"from_key": "accept", "to_key": "implement", "condition": "human_reject"},
            ],
            "limits": {},
        },
        is_builtin=True,
        enabled=True,
        scope="builtin",
    ),
    PLAYBOOK_FEATURE_DELIVERY: ResolvedPlaybook(
        id=None,
        slug=PLAYBOOK_FEATURE_DELIVERY,
        name="Feature Delivery",
        description="Полный цикл фичи: спецификация, реализация, ревью, QA и приёмка.",
        definition={
            "start": "plan",
            "nodes": [
                {"key": "plan", "type": "agent", "role": "planner", "title": "Спецификация и план"},
                {"key": "implement", "type": "agent", "role": "engineer", "title": "Реализация"},
                {"key": "review", "type": "agent", "role": "reviewer", "title": "Код-ревью"},
                {"key": "qa", "type": "agent", "role": "qa_e2e", "title": "Проверка QA"},
                {"key": "accept", "type": "human_approval", "title": "Приёмка результата"},
            ],
            "edges": [
                {"from_key": "plan", "to_key": "implement", "condition": "success"},
                {"from_key": "implement", "to_key": "review", "condition": "success"},
                {"from_key": "review", "to_key": "qa", "condition": "success"},
                {"from_key": "review", "to_key": "implement", "condition": "rework"},
                {"from_key": "qa", "to_key": "accept", "condition": "success"},
                {"from_key": "qa", "to_key": "implement", "condition": "rework"},
                {"from_key": "accept", "to_key": "implement", "condition": "human_reject"},
            ],
            "limits": {},
        },
        is_builtin=True,
        enabled=True,
        scope="builtin",
    ),
    PLAYBOOK_PARALLEL_FULLSTACK: ResolvedPlaybook(
        id=None,
        slug=PLAYBOOK_PARALLEL_FULLSTACK,
        name="Parallel Fullstack",
        description="Параллельная разработка backend и frontend веток с join, merge и ревью.",
        definition={
            "start": "plan",
            "nodes": [
                {"key": "plan", "type": "agent", "role": "planner", "title": "Декомпозиция"},
                {
                    "key": "fanout",
                    "type": "parallel_fanout",
                    "title": "Параллельный старт веток",
                    "branches": ["backend_work", "frontend_work"],
                },
                {
                    "key": "backend_work",
                    "type": "agent",
                    "role": "engineer",
                    "title": "Реализация backend",
                },
                {
                    "key": "frontend_work",
                    "type": "agent",
                    "role": "engineer",
                    "title": "Реализация frontend",
                },
                {
                    "key": "join_branches",
                    "type": "join",
                    "title": "Синхронизация веток",
                    "mode": "all_succeeded",
                    "fanout_key": "fanout",
                },
                {"key": "merge_branches", "type": "merge", "title": "Слияние веток"},
                {
                    "key": "resolve_conflicts",
                    "type": "agent",
                    "role": "engineer",
                    "title": "Разрешение конфликтов",
                },
                {"key": "review", "type": "agent", "role": "reviewer", "title": "Итоговое ревью"},
                {"key": "accept", "type": "human_approval", "title": "Приёмка результата"},
            ],
            "edges": [
                {"from_key": "plan", "to_key": "fanout", "condition": "success"},
                {"from_key": "backend_work", "to_key": "join_branches", "condition": "success"},
                {"from_key": "frontend_work", "to_key": "join_branches", "condition": "success"},
                {"from_key": "join_branches", "to_key": "merge_branches", "condition": "success"},
                {"from_key": "join_branches", "to_key": "plan", "condition": "rework"},
                {"from_key": "merge_branches", "to_key": "review", "condition": "success"},
                {
                    "from_key": "merge_branches",
                    "to_key": "resolve_conflicts",
                    "condition": "conflict",
                },
                {"from_key": "resolve_conflicts", "to_key": "review", "condition": "success"},
                {"from_key": "review", "to_key": "accept", "condition": "success"},
                {"from_key": "review", "to_key": "fanout", "condition": "rework"},
                {"from_key": "accept", "to_key": "fanout", "condition": "human_reject"},
            ],
            "limits": {},
        },
        is_builtin=True,
        enabled=True,
        scope="builtin",
    ),
    PLAYBOOK_CODE_REVIEW: ResolvedPlaybook(
        id=None,
        slug=PLAYBOOK_CODE_REVIEW,
        name="Code Review",
        description="Независимое read-only ревью кода без обязательной приёмки человеком.",
        definition={
            "start": "review",
            "nodes": [
                {"key": "review", "type": "agent", "role": "reviewer", "title": "Ревью кода"},
            ],
            "edges": [],
            "limits": {},
        },
        is_builtin=True,
        enabled=True,
        scope="builtin",
    ),
}


def single_role_plan_definition(*, role_key: str, title: str | None = None) -> dict[str, Any]:
    """Оборачивает одиночный запуск профиля агента в валидный 1-узловой DAG-план."""

    node_key = role_key if re.match(r"^[a-z][a-z0-9_]*$", role_key) else "step"
    return {
        "start": node_key,
        "nodes": [
            {
                "key": node_key,
                "type": "agent",
                "role": role_key,
                "title": title or f"Выполнение ({role_key})",
            }
        ],
        "edges": [],
        "limits": {},
    }


def _from_row(row: PlaybookTemplate) -> ResolvedPlaybook:
    return ResolvedPlaybook(
        id=row.id,
        slug=row.slug,
        name=row.name,
        description=row.description,
        definition=dict(row.definition),
        is_builtin=bool(row.is_builtin),
        enabled=bool(row.enabled),
        scope="project" if row.project_id is not None else "workspace",
    )


async def list_project_playbooks(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    include_disabled: bool = False,
) -> list[ResolvedPlaybook]:
    """Каталог плейбуков проекта: встроенные + переопределения workspace/project."""

    rows = list(
        (
            await session.execute(
                select(PlaybookTemplate).where(
                    PlaybookTemplate.workspace_id == workspace_id,
                    (PlaybookTemplate.project_id.is_(None))
                    | (PlaybookTemplate.project_id == project_id),
                )
            )
        )
        .scalars()
        .all()
    )
    merged: dict[str, ResolvedPlaybook] = dict(BUILTIN_PLAYBOOKS)
    for row in sorted(rows, key=lambda item: (item.project_id is not None, item.slug)):
        merged[row.slug] = _from_row(row)

    ordered: list[ResolvedPlaybook] = []
    for slug in (
        PLAYBOOK_QUICK_FIX,
        PLAYBOOK_FEATURE_DELIVERY,
        PLAYBOOK_PARALLEL_FULLSTACK,
        PLAYBOOK_CODE_REVIEW,
    ):
        pb = merged.pop(slug, None)
        if pb is not None and (include_disabled or pb.enabled):
            ordered.append(pb)
    for slug in sorted(merged):
        pb = merged[slug]
        if include_disabled or pb.enabled:
            ordered.append(pb)
    return ordered


async def resolve_playbook(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    slug: str,
) -> ResolvedPlaybook | None:
    """Ищет эффективный плейбук проекта по `slug`."""

    rows = list(
        (
            await session.execute(
                select(PlaybookTemplate).where(
                    PlaybookTemplate.workspace_id == workspace_id,
                    (PlaybookTemplate.project_id.is_(None))
                    | (PlaybookTemplate.project_id == project_id),
                    PlaybookTemplate.slug == slug,
                )
            )
        )
        .scalars()
        .all()
    )
    for is_project in (True, False):
        for row in rows:
            if (row.project_id is not None) == is_project:
                return _from_row(row) if row.enabled else None
    return BUILTIN_PLAYBOOKS.get(slug)


def _validate_slug(slug: str) -> str:
    cleaned = slug.strip()
    if not PLAYBOOK_SLUG_PATTERN.match(cleaned):
        raise ValidationError(
            "Slug плейбука должен начинаться с латинской буквы и содержать до 64 символов"
        )
    return cleaned


async def create_playbook(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID | None,
    slug: str,
    name: str,
    definition: Mapping[str, Any],
    known_roles: Collection[str],
    description: str = "",
    enabled: bool = True,
) -> PlaybookTemplate:
    """Создаёт пользовательский шаблон плейбука с предварительной валидацией DAG."""

    clean_slug = _validate_slug(slug)
    clean_name = name.strip()
    if not clean_name:
        raise ValidationError("Название плейбука не может быть пустым")
    validation = validate_plan(definition, known_roles=frozenset(known_roles))
    if validation.plan is None or validation.problems:
        raise InvalidPlanError(validation.problems)
    row = PlaybookTemplate(
        workspace_id=workspace_id,
        project_id=project_id,
        slug=clean_slug,
        name=clean_name,
        description=description.strip(),
        definition=validation.plan.model_dump(mode="json"),
        is_builtin=clean_slug in BUILTIN_PLAYBOOKS,
        enabled=enabled,
    )
    session.add(row)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise ConflictError(f"Плейбук со slug {clean_slug} уже существует") from exc
    return row


async def upsert_project_playbook(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    slug: str,
    known_roles: Collection[str],
    name: str | None = None,
    description: str | None = None,
    definition: Mapping[str, Any] | None = None,
    enabled: bool | None = None,
) -> PlaybookTemplate:
    """Обновляет или создаёт проектное переопределение плейбука (FOR UPDATE)."""

    clean_slug = _validate_slug(slug)
    row = (
        await session.execute(
            select(PlaybookTemplate)
            .where(
                PlaybookTemplate.workspace_id == workspace_id,
                PlaybookTemplate.project_id == project_id,
                PlaybookTemplate.slug == clean_slug,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        base = await resolve_playbook(
            session, workspace_id=workspace_id, project_id=project_id, slug=clean_slug
        )
        if base is None:
            raise NotFoundError(f"Плейбук {clean_slug} не найден")
        return await create_playbook(
            session,
            workspace_id=workspace_id,
            project_id=project_id,
            slug=clean_slug,
            name=name if name is not None else base.name,
            description=description if description is not None else base.description,
            definition=definition if definition is not None else base.definition,
            known_roles=known_roles,
            enabled=enabled if enabled is not None else base.enabled,
        )

    if name is not None:
        clean_name = name.strip()
        if not clean_name:
            raise ValidationError("Название плейбука не может быть пустым")
        row.name = clean_name
    if description is not None:
        row.description = description.strip()
    if definition is not None:
        validation = validate_plan(definition, known_roles=frozenset(known_roles))
        if validation.plan is None or validation.problems:
            raise InvalidPlanError(validation.problems)
        row.definition = validation.plan.model_dump(mode="json")
    if enabled is not None:
        row.enabled = enabled
    await session.flush()
    return row


async def delete_project_playbook(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    slug: str,
) -> None:
    """Удаляет проектный плейбук или проектное переопределение встроенного."""

    clean_slug = _validate_slug(slug)
    row = (
        await session.execute(
            select(PlaybookTemplate)
            .where(
                PlaybookTemplate.workspace_id == workspace_id,
                PlaybookTemplate.project_id == project_id,
                PlaybookTemplate.slug == clean_slug,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(f"Проектный плейбук {clean_slug} не найден")
    await session.delete(row)
    await session.flush()
