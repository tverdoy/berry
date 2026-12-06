"""Политика тулзов проекта: эффективный режим тулза и его переопределение (D3).

Слой — единственное место, где решается, в каком режиме живёт тулз проекта:
переопределение из `project_tool_policies` имеет приоритет над режимом каталога,
а для тулзов с обязательным подтверждением режим `allowed` недостижим: подтверждение
человека не отключается политикой, но выключить тулз целиком проект может.

Изменение политики — событие аудита `tool.policy_updated`, публикуемое в той же
транзакции, что и запись. Ключ идемпотентности включает случайный идентификатор
изменения: повторная смена режима того же тулза — другое изменение, и обе записи
сохраняются в журнале (D10).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ValidationError
from app.events.publisher import publish
from app.tools.contracts import (
    TOOL_MODE_ALLOWED,
    TOOL_MODE_APPROVAL_REQUIRED,
    TOOL_MODES,
    ToolSpec,
)
from app.tools.events import TOOL_POLICY_UPDATED
from app.tools.models import ProjectToolPolicy


async def effective_mode(session: AsyncSession, *, project_id: uuid.UUID, spec: ToolSpec) -> str:
    """Эффективный режим тулза для проекта (D3).

    Переопределение из `project_tool_policies` имеет приоритет над режимом
    каталога. Для тулза с обязательным подтверждением режим `allowed` недостижим:
    решение человека не отключается политикой (D3). Режим `disabled` при этом
    действует — проект может выключить тулз целиком.
    """

    override = await _load_override(session, project_id=project_id, tool_name=spec.name)
    return _resolve_mode(spec, override)


async def effective_modes(
    session: AsyncSession,
    *,
    project_id: uuid.UUID,
    specs: Sequence[ToolSpec],
) -> dict[str, str]:
    """Эффективные режимы нескольких тулзов проекта (D3).

    Переопределения проекта читаются одним запросом: реестр хода собирает режимы
    для всех тулзов каталога и привязок MCP сразу (D3, D8).
    """

    overrides = await _load_overrides(
        session, project_id=project_id, tool_names=[spec.name for spec in specs]
    )
    return {spec.name: _resolve_mode(spec, overrides.get(spec.name)) for spec in specs}


async def set_tool_mode(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    spec: ToolSpec,
    mode: str,
) -> ProjectToolPolicy:
    """Меняет режим тулза в проекте и публикует событие аудита (D3, D10)."""

    if mode not in TOOL_MODES:
        raise ValidationError(f"Недопустимый режим тулза: {mode}")
    ensure_mode_allowed(spec, mode)
    result = await session.execute(
        select(ProjectToolPolicy).where(
            ProjectToolPolicy.project_id == project_id,
            ProjectToolPolicy.tool_name == spec.name,
        )
    )
    policy = result.scalar_one_or_none()
    previous_mode = policy.mode if policy is not None else spec.default_mode
    if policy is None:
        policy = ProjectToolPolicy(
            project_id=project_id,
            tool_name=spec.name,
            mode=mode,
        )
        session.add(policy)
    else:
        policy.mode = mode
    await session.flush()
    # Каждое изменение — отдельная запись журнала: ключ включает идентификатор
    # изменения, иначе вторая смена режима того же тулза потерялась бы.
    change_id = uuid.uuid4()
    await publish(
        session,
        event_type=TOOL_POLICY_UPDATED,
        payload={
            "entity_id": str(policy.id),
            "project_id": str(project_id),
            "tool_name": spec.name,
            "mode": mode,
            "previous_mode": previous_mode,
        },
        idempotency_key=f"tool_policy:{policy.id}:updated:{change_id}",
        workspace_id=workspace_id,
    )
    return policy


def ensure_mode_allowed(spec: ToolSpec, mode: str) -> None:
    """Проверяет, что режим допустим для тулза (D3).

    Тулз с обязательным подтверждением нельзя перевести в `allowed`: решение
    человека не отключается политикой проекта. Правило живёт здесь, а не в
    обработчиках: маршруты и слой тулзов спрашивают его у этого сервиса.
    """

    if spec.approval_mandatory and mode == TOOL_MODE_ALLOWED:
        raise ValidationError("Тулз с обязательным подтверждением нельзя разрешить без него")


def _resolve_mode(spec: ToolSpec, override: str | None) -> str:
    """Режим тулза: переопределение проекта или режим каталога (D3).

    Для тулза с обязательным подтверждением режим `allowed` недостижим: даже если
    строка политики содержит его, действует `approval_required`. Отключить тулз
    целиком (`disabled`) проект может — это не ослабляет подтверждение.
    """

    mode = override if override is not None else spec.default_mode
    if spec.approval_mandatory and mode == TOOL_MODE_ALLOWED:
        return TOOL_MODE_APPROVAL_REQUIRED
    return mode


async def _load_override(
    session: AsyncSession, *, project_id: uuid.UUID, tool_name: str
) -> str | None:
    """Режим тулза из переопределения проекта; None — переопределения нет."""

    result = await session.execute(
        select(ProjectToolPolicy).where(
            ProjectToolPolicy.project_id == project_id,
            ProjectToolPolicy.tool_name == tool_name,
        )
    )
    policy = result.scalar_one_or_none()
    return policy.mode if policy is not None else None


async def _load_overrides(
    session: AsyncSession, *, project_id: uuid.UUID, tool_names: Sequence[str]
) -> dict[str, str]:
    """Режимы тулзов из переопределений проекта; отсутствующие тулзы не попадают."""

    if not tool_names:
        return {}
    result = await session.execute(
        select(ProjectToolPolicy).where(
            ProjectToolPolicy.project_id == project_id,
            ProjectToolPolicy.tool_name.in_(list(tool_names)),
        )
    )
    return {policy.tool_name: policy.mode for policy in result.scalars().all()}
