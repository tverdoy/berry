"""Назначение моделей: fallback-цепочка на workspace и project.

Назначение проекта переопределяет назначение workspace. В цепочке от одной до пяти моделей;
в ходе используются только те, у которых включены и модель, и её провайдер — остальные
пропускаются, а порядок сохраняется (D6).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import (
    MAX_CHAIN_LENGTH,
    SCOPE_PROJECT,
    SCOPE_WORKSPACE,
    ModelAssignment,
    ModelAssignmentTarget,
    ModelProvider,
    ProviderModel,
)
from app.core.errors import ValidationError


@dataclass(frozen=True, slots=True)
class ResolvedModel:
    """Модель, готовая к вызову: вместе с провайдером, которому она принадлежит."""

    model: ProviderModel
    provider: ModelProvider


@dataclass(frozen=True, slots=True)
class AssignmentChange:
    """Результат изменения цепочки: назначение, прежняя и новая цепочки."""

    assignment: ModelAssignment
    previous_model_ids: list[uuid.UUID]
    new_model_ids: list[uuid.UUID]


async def find_assignment(
    session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID | None
) -> ModelAssignment | None:
    """Назначение ровно этой области: проекта или workspace, без подстановки."""

    stmt = select(ModelAssignment).where(ModelAssignment.workspace_id == workspace_id)
    stmt = (
        stmt.where(ModelAssignment.project_id == project_id)
        if project_id is not None
        else stmt.where(ModelAssignment.project_id.is_(None))
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def get_assignment(
    session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID | None
) -> ModelAssignment | None:
    """Эффективное назначение: проект, а при его отсутствии — workspace."""

    if project_id is not None:
        project_assignment = await find_assignment(
            session, workspace_id=workspace_id, project_id=project_id
        )
        if project_assignment is not None:
            return project_assignment
    return await find_assignment(session, workspace_id=workspace_id, project_id=None)


async def list_chain(session: AsyncSession, *, assignment: ModelAssignment) -> list[ProviderModel]:
    """Модели назначения в заданном порядке, включая отключённые."""

    result = await session.execute(
        select(ProviderModel)
        .join(ModelAssignmentTarget, ModelAssignmentTarget.model_id == ProviderModel.id)
        .where(ModelAssignmentTarget.assignment_id == assignment.id)
        .order_by(ModelAssignmentTarget.position)
    )
    return list(result.scalars().all())


async def replace_chain(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID | None,
    model_ids: Sequence[uuid.UUID],
) -> AssignmentChange:
    """Задаёт цепочку моделей назначения и возвращает прежнюю и новую цепочки."""

    _validate_chain(model_ids)
    models = await _workspace_models(session, workspace_id=workspace_id, model_ids=model_ids)
    if len(models) != len(set(model_ids)):
        raise ValidationError("Не все модели цепочки принадлежат workspace")

    # Строго своя область: назначение проекта не должно перезаписывать цепочку workspace.
    assignment = await find_assignment(session, workspace_id=workspace_id, project_id=project_id)
    if assignment is None:
        assignment = ModelAssignment(
            workspace_id=workspace_id,
            project_id=project_id,
            scope=SCOPE_PROJECT if project_id is not None else SCOPE_WORKSPACE,
        )
        session.add(assignment)
        await session.flush()
    previous = [model.id for model in await list_chain(session, assignment=assignment)]

    for target in (
        await session.execute(
            select(ModelAssignmentTarget).where(
                ModelAssignmentTarget.assignment_id == assignment.id
            )
        )
    ).scalars():
        await session.delete(target)
    await session.flush()

    for position, model_id in enumerate(model_ids, start=1):
        session.add(
            ModelAssignmentTarget(assignment_id=assignment.id, position=position, model_id=model_id)
        )
    await session.flush()
    return AssignmentChange(
        assignment=assignment,
        previous_model_ids=previous,
        new_model_ids=list(model_ids),
    )


async def resolve_chain(
    session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID | None
) -> list[ResolvedModel]:
    """Цепочка моделей для хода: назначение project, иначе workspace; только включённые."""

    assignment = await get_assignment(session, workspace_id=workspace_id, project_id=project_id)
    if assignment is None:
        return []
    result = await session.execute(
        select(ProviderModel, ModelProvider)
        .join(ModelAssignmentTarget, ModelAssignmentTarget.model_id == ProviderModel.id)
        .join(ModelProvider, ModelProvider.id == ProviderModel.provider_id)
        .where(
            ModelAssignmentTarget.assignment_id == assignment.id,
            ProviderModel.enabled.is_(True),
            ModelProvider.enabled.is_(True),
        )
        .order_by(ModelAssignmentTarget.position)
    )
    return [ResolvedModel(model=model, provider=provider) for model, provider in result.all()]


def _validate_chain(model_ids: Sequence[uuid.UUID]) -> None:
    if not model_ids:
        raise ValidationError("Цепочка моделей должна содержать хотя бы одну модель")
    if len(model_ids) > MAX_CHAIN_LENGTH:
        raise ValidationError(f"Цепочка моделей не может быть длиннее {MAX_CHAIN_LENGTH}")
    if len(set(model_ids)) != len(model_ids):
        raise ValidationError("Модель не может повторяться в цепочке")


async def _workspace_models(
    session: AsyncSession, *, workspace_id: uuid.UUID, model_ids: Sequence[uuid.UUID]
) -> list[ProviderModel]:
    result = await session.execute(
        select(ProviderModel)
        .join(ModelProvider, ModelProvider.id == ProviderModel.provider_id)
        .where(
            ModelProvider.workspace_id == workspace_id,
            ProviderModel.id.in_(list(model_ids)),
        )
    )
    return list(result.scalars().all())
