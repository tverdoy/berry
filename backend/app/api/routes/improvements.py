"""Маршруты предложений улучшения: чтение, решение человека и превращение в задачу (D15).

Обработчики тонкие: workspace предложения находится по самому предложению, право проверяет
policy-слой (`authorize`) до операции, изменяющие запросы требуют CSRF. Тексты предложения
и комментарий решения в ответе есть (их читает человек), в журнал, метрики и спаны они не
попадают (D16).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor, require_csrf
from app.api.transactions import TransactionalRoute
from app.coo.contracts import IMP_STATUSES
from app.coo.models import CooFinding, Improvement
from app.coo.triage import (
    DEFAULT_IMPROVEMENTS_LIMIT,
    MAX_IMPROVEMENTS_LIMIT,
    convert_improvement,
    decide_improvement,
    get_improvement,
    list_improvements,
    list_task_improvements,
    load_improvement_findings,
)
from app.core.db import get_db_session
from app.core.errors import NotFoundError, ValidationError
from app.identity.models import Membership, Project
from app.identity.policy import Action, ActorContext, authorize
from app.identity.roles import Role
from app.identity.workspaces import list_projects
from app.office.models import Task

router = APIRouter(route_class=TransactionalRoute, tags=["improvements"])


class FindingBrief(BaseModel):
    """Находка в карточке предложения: вид, серьёзность, объект и числа (D6, D7)."""

    id: uuid.UUID
    analysis_id: uuid.UUID
    kind: str
    severity: str
    status: str
    subject_type: str
    subject_id: str
    task_id: uuid.UUID | None
    run_id: uuid.UUID | None
    metric_key: str | None
    observed_value: float | None
    baseline_value: float | None
    threshold: float | None
    tentative: bool
    detected_at: datetime


class ImprovementSummary(BaseModel):
    """Строка списка предложений: с категорией и статусом замкнутого эффекта (v2, D12)."""

    id: uuid.UUID
    workspace_id: uuid.UUID
    project_id: uuid.UUID
    title: str
    summary: str
    category: str | None = None
    status: str
    severity: str
    impact_status: str | None = None
    findings_count: int
    task_id: uuid.UUID | None
    result_task_id: uuid.UUID | None
    created_at: datetime
    decided_at: datetime | None


class ImprovementCard(BaseModel):
    """Карточка предложения: тексты, `proposed_change`, доказательства и эффект (v2, D12)."""

    id: uuid.UUID
    workspace_id: uuid.UUID
    project_id: uuid.UUID
    title: str
    summary: str
    problem: str
    category: str | None = None
    proposed_change: str | None = None
    dedup_key: str | None = None
    cooldown_until: datetime | None = None
    metric_snapshot_before: dict[str, Any] | None = None
    metric_snapshot_after: dict[str, Any] | None = None
    impact_status: str | None = None
    impact_checked_at: datetime | None = None
    status: str
    severity: str
    finding_ids: list[str]
    evidence: dict[str, Any]
    task_id: uuid.UUID | None
    result_task_id: uuid.UUID | None
    created_by_user_id: uuid.UUID | None
    decided_by: uuid.UUID | None
    decided_at: datetime | None
    decision_comment: str | None
    created_at: datetime
    updated_at: datetime
    findings: list[FindingBrief]


class ImprovementDecisionRequest(BaseModel):
    """Решение человека: `accepted` или `rejected` с необязательным комментарием (D8)."""

    decision: str = Field(min_length=1, max_length=16)
    comment: str | None = Field(default=None, max_length=2000)


def _summary(improvement: Improvement) -> ImprovementSummary:
    return ImprovementSummary(
        id=improvement.id,
        workspace_id=improvement.workspace_id,
        project_id=improvement.project_id,
        title=improvement.title,
        summary=improvement.summary,
        category=improvement.category,
        status=improvement.status,
        severity=improvement.severity,
        impact_status=improvement.impact_status,
        findings_count=len(improvement.finding_ids or ()),
        task_id=improvement.task_id,
        result_task_id=improvement.result_task_id,
        created_at=improvement.created_at,
        decided_at=improvement.decided_at,
    )


def _finding(finding: CooFinding) -> FindingBrief:
    return FindingBrief(
        id=finding.id,
        analysis_id=finding.analysis_id,
        kind=finding.kind,
        severity=finding.severity,
        status=finding.status,
        subject_type=finding.subject_type,
        subject_id=finding.subject_id,
        task_id=finding.task_id,
        run_id=finding.run_id,
        metric_key=finding.metric_key,
        observed_value=finding.observed_value,
        baseline_value=finding.baseline_value,
        threshold=finding.threshold,
        tentative=finding.tentative,
        detected_at=finding.detected_at,
    )


def _card(improvement: Improvement, findings: list[CooFinding]) -> ImprovementCard:
    return ImprovementCard(
        id=improvement.id,
        workspace_id=improvement.workspace_id,
        project_id=improvement.project_id,
        title=improvement.title,
        summary=improvement.summary,
        problem=improvement.problem,
        category=improvement.category,
        proposed_change=improvement.proposed_change,
        dedup_key=improvement.dedup_key,
        cooldown_until=improvement.cooldown_until,
        metric_snapshot_before=dict(improvement.metric_snapshot_before)
        if improvement.metric_snapshot_before is not None
        else None,
        metric_snapshot_after=dict(improvement.metric_snapshot_after)
        if improvement.metric_snapshot_after is not None
        else None,
        impact_status=improvement.impact_status,
        impact_checked_at=improvement.impact_checked_at,
        status=improvement.status,
        severity=improvement.severity,
        finding_ids=list(improvement.finding_ids or ()),
        evidence=dict(improvement.evidence or {}),
        task_id=improvement.task_id,
        result_task_id=improvement.result_task_id,
        created_by_user_id=improvement.created_by_user_id,
        decided_by=improvement.decided_by,
        decided_at=improvement.decided_at,
        decision_comment=improvement.decision_comment,
        created_at=improvement.created_at,
        updated_at=improvement.updated_at,
        findings=[_finding(item) for item in findings],
    )


async def _workspace_of_project(session: AsyncSession, *, project_id: uuid.UUID) -> uuid.UUID:
    """Workspace проекта: идентификатор нужен policy-слою для проверки прав."""

    project = await session.get(Project, project_id)
    if project is None:
        raise NotFoundError("Проект не найден")
    return project.workspace_id


async def _authorized_workspaces(
    session: AsyncSession, actor: ActorContext, action: Action
) -> list[tuple[uuid.UUID, Role]]:
    """Workspace участника, в которых действие разрешено, вместе с ролью.

    Право проверяется до операции: участник без членства не видит чужие workspace (404),
    а недостаточная роль или область токена дают 403 с событием отказа.
    """

    result = await session.execute(
        select(Membership.workspace_id)
        .where(Membership.user_id == actor.user_id)
        .order_by(Membership.workspace_id)
    )
    workspace_ids = list(result.scalars().all())
    if not workspace_ids:
        raise NotFoundError("Workspace не найден")
    workspaces: list[tuple[uuid.UUID, Role]] = []
    for workspace_id in workspace_ids:
        authorization = await authorize(session, actor, action, workspace_id=workspace_id)
        workspaces.append((workspace_id, authorization.role))
    return workspaces


async def _visible_project_ids(
    session: AsyncSession,
    workspaces: Sequence[tuple[uuid.UUID, Role]],
    *,
    user_id: uuid.UUID,
) -> list[uuid.UUID]:
    """Проекты, видимые участнику: закрытый проект без явного доступа скрыт.

    Набор тот же, что и у policy-слоя: владелец и администратор видят все проекты
    workspace, остальные роли — проекты уровня workspace и те, к которым у участника
    есть явный доступ.
    """

    project_ids: list[uuid.UUID] = []
    for workspace_id, role in workspaces:
        projects = await list_projects(
            session, workspace_id=workspace_id, user_id=user_id, role=role
        )
        project_ids.extend(project.id for project in projects)
    return project_ids


async def _find_task(session: AsyncSession, *, task_id: uuid.UUID) -> Task:
    task = (await session.execute(select(Task).where(Task.id == task_id))).scalar_one_or_none()
    if task is None:
        raise NotFoundError("Задача не найдена")
    return task


@router.get("/improvements", response_model=list[ImprovementSummary])
async def list_improvements_endpoint(
    project_id: uuid.UUID | None = Query(default=None),
    status: str | None = Query(default=None, max_length=16),
    limit: int = Query(default=DEFAULT_IMPROVEMENTS_LIMIT, ge=1, le=MAX_IMPROVEMENTS_LIMIT),
    offset: int = Query(default=0, ge=0),
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> list[ImprovementSummary]:
    """Предложения улучшения от новых к старым: фильтры по проекту и статусу (D15)."""

    if status is not None and status not in IMP_STATUSES:
        raise ValidationError(f"status должен быть одним из: {', '.join(IMP_STATUSES)}")
    visible_project_ids: list[uuid.UUID] | None = None
    if project_id is not None:
        workspace_id = await _workspace_of_project(session, project_id=project_id)
        await authorize(
            session, actor, Action.IMP_READ, workspace_id=workspace_id, project_id=project_id
        )
        workspace_ids = [workspace_id]
    else:
        workspaces = await _authorized_workspaces(session, actor, Action.IMP_READ)
        workspace_ids = [workspace_id for workspace_id, _ in workspaces]
        # Список без фильтра по проекту ограничен видимыми проектами: предложения
        # закрытого проекта в него не попадают.
        visible_project_ids = await _visible_project_ids(session, workspaces, user_id=actor.user_id)
    items = await list_improvements(
        session,
        workspace_ids=workspace_ids,
        project_id=project_id,
        project_ids=visible_project_ids,
        status=status,
        limit=limit,
        offset=offset,
    )
    return [_summary(item) for item in items]


@router.get("/improvements/{imp_id}", response_model=ImprovementCard)
async def get_improvement_endpoint(
    imp_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> ImprovementCard:
    """Карточка предложения с доказательствами и находками; чужой workspace — 404 (D15)."""

    improvement = await get_improvement(session, imp_id=imp_id)
    await authorize(
        session,
        actor,
        Action.IMP_READ,
        workspace_id=improvement.workspace_id,
        project_id=improvement.project_id,
    )
    findings = await load_improvement_findings(session, improvement=improvement)
    return _card(improvement, findings)


@router.post("/improvements/{imp_id}/decision", response_model=ImprovementCard)
async def decide_improvement_endpoint(
    imp_id: uuid.UUID,
    payload: ImprovementDecisionRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> ImprovementCard:
    """Решение человека по предложению: `accepted` или `rejected`; повторное — 409 (D8)."""

    improvement = await get_improvement(session, imp_id=imp_id)
    await authorize(
        session,
        actor,
        Action.IMP_TRIAGE,
        workspace_id=improvement.workspace_id,
        project_id=improvement.project_id,
    )
    decided = await decide_improvement(
        session,
        improvement=improvement,
        decision=payload.decision,
        comment=payload.comment,
        actor_id=actor.user_id,
    )
    findings = await load_improvement_findings(session, improvement=decided)
    return _card(decided, findings)


@router.post("/improvements/{imp_id}/convert", status_code=201, response_model=ImprovementCard)
async def convert_improvement_endpoint(
    imp_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> ImprovementCard:
    """Превращает принятое предложение в задачу доски; права `imp.triage` и `task.create` (D9)."""

    improvement = await get_improvement(session, imp_id=imp_id)
    await authorize(
        session,
        actor,
        Action.IMP_TRIAGE,
        workspace_id=improvement.workspace_id,
        project_id=improvement.project_id,
    )
    await authorize(
        session,
        actor,
        Action.TASK_CREATE,
        workspace_id=improvement.workspace_id,
        project_id=improvement.project_id,
    )
    await convert_improvement(session, improvement=improvement, actor_id=actor.user_id)
    findings = await load_improvement_findings(session, improvement=improvement)
    return _card(improvement, findings)


@router.get("/tasks/{task_id}/improvements", response_model=list[ImprovementSummary])
async def list_task_improvements_endpoint(
    task_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> list[ImprovementSummary]:
    """Предложения задачи: исходное и созданное из него; чужой workspace — 404 (D15)."""

    task = await _find_task(session, task_id=task_id)
    await authorize(
        session,
        actor,
        Action.IMP_READ,
        workspace_id=task.workspace_id,
        project_id=task.project_id,
    )
    items = await list_task_improvements(session, workspace_id=task.workspace_id, task_id=task.id)
    return [_summary(item) for item in items]
