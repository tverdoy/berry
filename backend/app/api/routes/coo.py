"""Маршруты Engineering Ops (COO): метрики с 1-го дня, здоровье доски, находки и анализ (D12)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor, require_csrf
from app.api.transactions import TransactionalRoute
from app.coo.analysis import run_analysis
from app.coo.contracts import (
    FINDING_KINDS,
    FINDING_STATUSES,
    METRIC_KEYS,
    SEVERITIES,
    TRIGGER_MANUAL,
)
from app.coo.findings import list_findings
from app.coo.health import HealthAlert, check_board_health
from app.coo.metrics import metrics_freshness, read_series, rolling_window
from app.core.config import get_settings
from app.core.db import get_db_session
from app.core.errors import NotFoundError, ValidationError
from app.identity.models import Project
from app.identity.policy import Action, ActorContext, authorize

router = APIRouter(route_class=TransactionalRoute, tags=["coo"])

MAX_WINDOW_DAYS = 90


class MetricSeriesResponse(BaseModel):
    """Агрегат метрики по разрезу: точные count, sum, mean, p50 и p90."""

    metric_key: str
    dimension: str
    count: int
    sum_value: float
    mean: float | None
    p50: float | None
    p90: float | None
    histogram: dict[str, Any] | None


class CooMetricsResponse(BaseModel):
    """Метрики проекта за окно: ряды и точная свежесть проекции по проекту."""

    project_id: uuid.UUID
    window_start: datetime
    window_end: datetime
    consistency: Literal["current", "eventual"]
    lag_events: int
    base_seq: int
    series: list[MetricSeriesResponse]


class HealthAlertResponse(BaseModel):
    """Живой сигнал детерминированного монитора здоровья доски без LLM."""

    kind: str
    severity: str
    subject_type: str
    subject_id: str
    task_id: uuid.UUID | None
    run_id: uuid.UUID | None
    idle_seconds: float
    threshold_seconds: float
    status: str
    last_event_at: datetime | None


class BoardHealthResponse(BaseModel):
    """Состояние здоровья доски проекта на текущий момент без запуска LLM."""

    project_id: uuid.UUID
    checked_at: datetime
    total_alerts: int
    stalled_tasks: list[HealthAlertResponse]
    stalled_runs: list[HealthAlertResponse]
    stalled_imp_triage: list[HealthAlertResponse]
    expired_human_waits: list[HealthAlertResponse]
    expired_leases: list[HealthAlertResponse]


async def _workspace_of_project(session: AsyncSession, *, project_id: uuid.UUID) -> uuid.UUID:
    project = await session.get(Project, project_id)
    if project is None:
        raise NotFoundError("Проект не найден")
    return project.workspace_id


def _alert_response(alert: HealthAlert) -> HealthAlertResponse:
    return HealthAlertResponse(
        kind=alert.kind,
        severity=alert.severity,
        subject_type=alert.subject_type,
        subject_id=alert.subject_id,
        task_id=alert.task_id,
        run_id=alert.run_id,
        idle_seconds=alert.idle_seconds,
        threshold_seconds=alert.threshold_seconds,
        status=alert.status,
        last_event_at=alert.last_event_at,
    )


class CooFindingResponse(BaseModel):
    """Находка правила детекции: объект, метрика, измерение, числа и предварительность."""

    id: uuid.UUID
    kind: str
    severity: str
    status: str
    subject_type: str
    subject_id: str
    task_id: uuid.UUID | None
    run_id: uuid.UUID | None
    metric_key: str | None
    dimension: str | None = None
    observed_value: float | None
    baseline_value: float | None
    threshold: float | None
    evidence: dict[str, Any]
    tentative: bool
    detected_at: datetime


class CooFindingsResponse(BaseModel):
    """Находки проекта с фильтрами по виду, серьёзности и статусу."""

    project_id: uuid.UUID
    findings: list[CooFindingResponse]


@router.get("/projects/{project_id}/coo/metrics", response_model=CooMetricsResponse)
async def project_coo_metrics(
    project_id: uuid.UUID,
    days: int | None = Query(default=None, ge=1, le=MAX_WINDOW_DAYS),
    metric_key: str | None = Query(default=None, max_length=64),
    dimension: str | None = Query(default=None, max_length=128),
    role_key: str | None = Query(default=None, max_length=64),
    node_key: str | None = Query(default=None, max_length=128),
    model_id: str | None = Query(default=None, max_length=128),
    error_code: str | None = Query(default=None, max_length=64),
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> CooMetricsResponse:
    """Точные метрики проекта с 1-го дня (`p50`/`p90` по `coo_observations`, D12)."""

    workspace_id = await _workspace_of_project(session, project_id=project_id)
    await authorize(
        session, actor, Action.COO_READ, workspace_id=workspace_id, project_id=project_id
    )
    if metric_key is not None and metric_key not in METRIC_KEYS:
        raise ValidationError(f"metric_key должна быть одной из: {', '.join(METRIC_KEYS)}")
    window_days = days if days is not None else get_settings().coo_window_days
    window_start, window_end = rolling_window(days=window_days)
    series = await read_series(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        window_start=window_start,
        window_end=window_end,
        metric_key=metric_key,
        dimension=dimension,
        role_key=role_key,
        node_key=node_key,
        model_id=model_id,
        error_code=error_code,
    )
    freshness = await metrics_freshness(session, project_id=project_id, workspace_id=workspace_id)
    return CooMetricsResponse(
        project_id=project_id,
        window_start=window_start,
        window_end=window_end,
        consistency="eventual" if freshness.eventual else "current",
        lag_events=freshness.lag_events,
        base_seq=freshness.last_seq,
        series=[
            MetricSeriesResponse(
                metric_key=item.metric_key,
                dimension=item.dimension,
                count=item.count,
                sum_value=item.sum_value,
                mean=item.mean,
                p50=item.p50,
                p90=item.p90,
                histogram=item.histogram,
            )
            for item in series
        ],
    )


@router.get("/projects/{project_id}/coo/health", response_model=BoardHealthResponse)
async def project_coo_health(
    project_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> BoardHealthResponse:
    """Детерминированный монитор здоровья доски без LLM и без мутации БД (v2, D12)."""

    workspace_id = await _workspace_of_project(session, project_id=project_id)
    await authorize(
        session, actor, Action.COO_READ, workspace_id=workspace_id, project_id=project_id
    )
    report = await check_board_health(session, workspace_id=workspace_id, project_id=project_id)
    return BoardHealthResponse(
        project_id=report.project_id,
        checked_at=report.checked_at,
        total_alerts=report.total_alerts,
        stalled_tasks=[_alert_response(item) for item in report.stalled_tasks],
        stalled_runs=[_alert_response(item) for item in report.stalled_runs],
        stalled_imp_triage=[_alert_response(item) for item in report.stalled_imp_triage],
        expired_human_waits=[_alert_response(item) for item in report.expired_human_waits],
        expired_leases=[_alert_response(item) for item in report.expired_leases],
    )


@router.get("/projects/{project_id}/coo/findings", response_model=CooFindingsResponse)
async def project_coo_findings(
    project_id: uuid.UUID,
    kind: str | None = Query(default=None, max_length=64),
    severity: str | None = Query(default=None, max_length=16),
    status: str | None = Query(default=None, max_length=16),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> CooFindingsResponse:
    workspace_id = await _workspace_of_project(session, project_id=project_id)
    await authorize(
        session, actor, Action.COO_READ, workspace_id=workspace_id, project_id=project_id
    )
    if kind is not None and kind not in FINDING_KINDS:
        raise ValidationError(f"kind должен быть одной из: {', '.join(FINDING_KINDS)}")
    if severity is not None and severity not in SEVERITIES:
        raise ValidationError(f"severity должен быть одной из: {', '.join(SEVERITIES)}")
    if status is not None and status not in FINDING_STATUSES:
        raise ValidationError(f"status должен быть одной из: {', '.join(FINDING_STATUSES)}")
    findings = await list_findings(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        kind=kind,
        severity=severity,
        status=status,
        limit=limit,
        offset=offset,
    )
    return CooFindingsResponse(
        project_id=project_id,
        findings=[
            CooFindingResponse(
                id=item.id,
                kind=item.kind,
                severity=item.severity,
                status=item.status,
                subject_type=item.subject_type,
                subject_id=item.subject_id,
                task_id=item.task_id,
                run_id=item.run_id,
                metric_key=item.metric_key,
                dimension=item.dimension,
                observed_value=item.observed_value,
                baseline_value=item.baseline_value,
                threshold=item.threshold,
                evidence=item.evidence,
                tentative=item.tentative,
                detected_at=item.detected_at,
            )
            for item in findings
        ],
    )


class CooAnalysisResponse(BaseModel):
    """Итог запуска анализа Engineering Ops."""

    project_id: uuid.UUID
    analysis_id: uuid.UUID
    status: str
    window_start: datetime
    window_end: datetime
    findings_count: int
    consistency: str | None
    base_seq: int | None
    created: bool
    session_id: uuid.UUID | None
    turn_id: uuid.UUID | None
    blocked_by_lag: bool = False


@router.post("/projects/{project_id}/coo/analysis", response_model=CooAnalysisResponse)
async def run_project_coo_analysis(
    project_id: uuid.UUID,
    _: None = Depends(require_csrf),
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> CooAnalysisResponse:
    """Ручной запуск анализа проекта: строго `coo.run` (`owner`/`admin`, D12)."""

    workspace_id = await _workspace_of_project(session, project_id=project_id)
    await authorize(
        session, actor, Action.COO_RUN, workspace_id=workspace_id, project_id=project_id
    )
    outcome = await run_analysis(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        trigger=TRIGGER_MANUAL,
        actor=actor.as_actor(),
    )
    return CooAnalysisResponse(
        project_id=project_id,
        analysis_id=outcome.analysis.id,
        status=outcome.analysis.status,
        window_start=outcome.analysis.window_start,
        window_end=outcome.analysis.window_end,
        findings_count=outcome.analysis.findings_count,
        consistency=outcome.analysis.consistency,
        base_seq=outcome.analysis.base_seq,
        created=outcome.created,
        session_id=outcome.session_id,
        turn_id=outcome.turn_id,
        blocked_by_lag=outcome.blocked_by_lag,
    )
