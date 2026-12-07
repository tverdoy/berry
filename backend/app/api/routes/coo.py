"""Маршруты COO: метрики проекта за окно закрытых суток (D15).

Обработчики тонкие: workspace проекта находится по самому проекту, право проверяет
policy-слой (`authorize`) до чтения метрик, ответ собирается из чисел проекции.
Текстов задач, вопросов и ответов в ответе нет: метрики состоят из чисел, кодов и видов.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor
from app.api.transactions import TransactionalRoute
from app.coo.contracts import METRIC_KEYS
from app.coo.metrics import closed_window, metrics_freshness, read_series
from app.core.config import get_settings
from app.core.db import get_db_session
from app.core.errors import NotFoundError, ValidationError
from app.identity.models import Project
from app.identity.policy import Action, ActorContext, authorize

router = APIRouter(route_class=TransactionalRoute, tags=["coo"])

# Верхняя граница окна чтения: годовой горизонт метрик не нужен в одном ответе.
MAX_WINDOW_DAYS = 90


class MetricSeriesResponse(BaseModel):
    """Агрегат метрики по разрезу: число наблюдений, сумма, среднее и перцентили."""

    metric_key: str
    dimension: str
    count: int
    sum_value: float
    mean: float | None
    p50: float | None
    p90: float | None
    histogram: dict[str, Any] | None


class CooMetricsResponse(BaseModel):
    """Метрики проекта за окно: ряды и пометка свежести проекции (D4)."""

    project_id: uuid.UUID
    window_start: datetime
    window_end: datetime
    consistency: Literal["current", "eventual"]
    lag_events: int
    base_seq: int
    series: list[MetricSeriesResponse]


async def _workspace_of_project(session: AsyncSession, *, project_id: uuid.UUID) -> uuid.UUID:
    """Workspace проекта: идентификатор нужен policy-слою для проверки прав.

    Проверку прав делает policy-слой: обработчик только находит workspace проекта.
    """

    project = await session.get(Project, project_id)
    if project is None:
        raise NotFoundError("Проект не найден")
    return project.workspace_id


@router.get("/projects/{project_id}/coo/metrics", response_model=CooMetricsResponse)
async def project_coo_metrics(
    project_id: uuid.UUID,
    days: int | None = Query(default=None, ge=1, le=MAX_WINDOW_DAYS),
    metric_key: str | None = Query(default=None, max_length=64),
    dimension: str | None = Query(default=None, max_length=128),
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> CooMetricsResponse:
    """Метрики проекта за окно закрытых суток.

    Окно по умолчанию — `BERRY_COO_BASELINE_DAYS` суток; текущие сутки в ответ не входят.
    Проекция может отставать от журнала: ответ помечается `consistency: eventual` и
    содержит `lag_events` и `base_seq`.
    """

    workspace_id = await _workspace_of_project(session, project_id=project_id)
    await authorize(session, actor, Action.COO_READ, workspace_id=workspace_id)
    if metric_key is not None and metric_key not in METRIC_KEYS:
        raise ValidationError(f"metric_key должна быть одной из: {', '.join(METRIC_KEYS)}")
    window_days = days if days is not None else get_settings().coo_baseline_days
    window_start, window_end = closed_window(days=window_days)
    series = await read_series(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        window_start=window_start,
        window_end=window_end,
        metric_key=metric_key,
        dimension=dimension,
    )
    freshness = await metrics_freshness(session)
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
