"""Чтение метрик Engineering Ops (`coo_observations`): точные p50/p90 с 1-го дня (v2, D12).

Заменяет 14-дневные суточные гистограммы `coo_metric_buckets` на точные SQL-перцентили
`percentile_cont(0.5/0.9)` по `coo_observations`:
- работает с 1-го дня (включая текущие сутки до `now`);
- разрезы по `role_key`, `node_key`, `node_type`, `model_id`, `error_code` и `wait_kind`;
- отмены (`run_cancelled` и `outcome='cancelled'`) отделены от ошибок (`failure_reason`);
- стоимость задач считается целиком без деления по полуночи UTC и без удвоения при рестартах;
- свежесть `lag_events` считается только по релевантным событиям целевого проекта.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import SESSION_KIND_ROLE, AgentSession, AgentUsage
from app.coo.contracts import (
    METRIC_CYCLE_TIME,
    METRIC_FAILURE_REASON,
    METRIC_HUMAN_WAIT,
    METRIC_REWORK_RATE,
    METRIC_STEP_CYCLE_TIME,
    METRIC_TASK_COST,
    OBS_KIND_HUMAN_WAIT,
    OBS_KIND_NODE,
    OBS_KIND_RUN,
    OBS_KIND_USAGE,
)
from app.coo.models import CooObservation
from app.coo.projection import REWORK_OUTCOMES, bucket_start, project_freshness
from app.events.projections import Freshness

DAY = timedelta(days=1)

COST_SOURCE_RUN = "run"
COST_SOURCE_AGENT_USAGE = "agent_usage"

P50 = 0.5
P90 = 0.9


def closed_window(*, days: int, now: datetime | None = None) -> tuple[datetime, datetime]:
    """Окно из `days` закрытых суток: конец — начало текущих суток UTC."""

    end = bucket_start(now or datetime.now(UTC))
    return end - timedelta(days=days), end


def rolling_window(*, days: int, now: datetime | None = None) -> tuple[datetime, datetime]:
    """Скользящее окно от `now - days` до `now`: метрики работают с 1-го дня (D12)."""

    end = now or datetime.now(UTC)
    return end - timedelta(days=days), end


def exact_percentile(values: Sequence[float], quantile: float) -> float | None:
    """Точный линейно-интерполированный квантиль (эквивалент PostgreSQL `percentile_cont`)."""

    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    n = len(ordered)
    if n == 1:
        return ordered[0]
    q = min(max(float(quantile), 0.0), 1.0)
    pos = q * (n - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return ordered[lo]
    weight = pos - lo
    return ordered[lo] + (ordered[hi] - ordered[lo]) * weight


def merge_histograms(histograms: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Складывает гистограммы с одинаковыми границами (обратная совместимость)."""

    bounds: list[float] = []
    counts: list[int] = []
    for histogram in histograms:
        current_bounds = [float(bound) for bound in histogram.get("bounds", [])]
        current_counts = [int(count) for count in histogram.get("counts", [])]
        if not current_bounds or len(current_counts) != len(current_bounds) + 1:
            continue
        if not bounds:
            bounds = current_bounds
            counts = list(current_counts)
            continue
        if current_bounds != bounds:
            continue
        counts = [total + extra for total, extra in zip(counts, current_counts, strict=True)]
    return {"bounds": bounds, "counts": counts}


def percentile(histogram: dict[str, Any], quantile: float) -> float | None:
    """Квантиль по гистограмме с фиксированными границами (обратная совместимость)."""

    bounds = [float(bound) for bound in histogram.get("bounds", [])]
    counts = [int(count) for count in histogram.get("counts", [])]
    if not bounds or len(counts) != len(bounds) + 1:
        return None
    total = sum(counts)
    if total <= 0:
        return None
    target = min(max(quantile, 0.0), 1.0) * total
    cumulative = 0
    for index, count in enumerate(counts):
        if count <= 0:
            continue
        if cumulative + count < target:
            cumulative += count
            continue
        lower = 0.0 if index == 0 else bounds[index - 1]
        upper = bounds[index] if index < len(bounds) else bounds[-1]
        if upper <= lower:
            return upper
        return lower + (target - cumulative) / count * (upper - lower)
    return bounds[-1]


@dataclass(frozen=True, slots=True)
class MetricSeries:
    """Агрегат метрики по разрезу за окно: точные count, sum, mean, p50 и p90."""

    metric_key: str
    dimension: str
    count: int
    sum_value: float
    mean: float | None
    p50: float | None
    p90: float | None
    histogram: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class TaskCost:
    """Стоимость задачи и источник числа: наблюдения прогонов или расход сессий."""

    task_id: uuid.UUID
    cost_usd: float
    source: str
    runs: int


def _p50_expr(expr: Any) -> Any:
    return func.percentile_cont(P50).within_group(expr)


def _p90_expr(expr: Any) -> Any:
    return func.percentile_cont(P90).within_group(expr)


async def read_series(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    window_start: datetime,
    window_end: datetime,
    metric_key: str | None = None,
    dimension: str | None = None,
    role_key: str | None = None,
    node_key: str | None = None,
    model_id: str | None = None,
    error_code: str | None = None,
    now: datetime | None = None,
) -> list[MetricSeries]:
    """Точные агрегаты и `percentile_cont(0.5/0.9)` по `coo_observations` с 1-го дня (D12)."""

    upper = min(window_end, now) if now is not None else window_end
    if upper <= window_start:
        return []

    keys = (
        (metric_key,)
        if metric_key is not None
        else (
            METRIC_CYCLE_TIME,
            METRIC_STEP_CYCLE_TIME,
            METRIC_REWORK_RATE,
            METRIC_HUMAN_WAIT,
            METRIC_TASK_COST,
            METRIC_FAILURE_REASON,
        )
    )
    results: list[MetricSeries] = []
    for key in keys:
        if key == METRIC_CYCLE_TIME:
            results.extend(
                await _read_node_cycle_time(
                    session,
                    workspace_id=workspace_id,
                    project_id=project_id,
                    window_start=window_start,
                    window_end=upper,
                    dimension=dimension,
                    role_key=role_key,
                    node_key=node_key,
                    model_id=model_id,
                )
            )
        elif key == METRIC_STEP_CYCLE_TIME:
            results.extend(
                await _read_role_cycle_time(
                    session,
                    workspace_id=workspace_id,
                    project_id=project_id,
                    window_start=window_start,
                    window_end=upper,
                    dimension=dimension,
                    role_key=role_key,
                    node_key=node_key,
                )
            )
        elif key == METRIC_REWORK_RATE:
            results.extend(
                await _read_rework_rate(
                    session,
                    workspace_id=workspace_id,
                    project_id=project_id,
                    window_start=window_start,
                    window_end=upper,
                    dimension=dimension,
                    role_key=role_key,
                    node_key=node_key,
                )
            )
        elif key == METRIC_HUMAN_WAIT:
            results.extend(
                await _read_human_wait(
                    session,
                    workspace_id=workspace_id,
                    project_id=project_id,
                    window_start=window_start,
                    window_end=upper,
                    dimension=dimension,
                )
            )
        elif key == METRIC_TASK_COST:
            results.extend(
                await _read_task_cost_series(
                    session,
                    workspace_id=workspace_id,
                    project_id=project_id,
                    window_start=window_start,
                    window_end=upper,
                    dimension=dimension,
                    model_id=model_id,
                )
            )
        elif key == METRIC_FAILURE_REASON:
            results.extend(
                await _read_failure_reasons(
                    session,
                    workspace_id=workspace_id,
                    project_id=project_id,
                    window_start=window_start,
                    window_end=upper,
                    dimension=dimension,
                    role_key=role_key,
                    node_key=node_key,
                    error_code=error_code,
                )
            )

    results.sort(key=lambda item: (item.metric_key, item.dimension))
    return results


async def _read_node_cycle_time(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    window_start: datetime,
    window_end: datetime,
    dimension: str | None,
    role_key: str | None,
    node_key: str | None,
    model_id: str | None,
) -> list[MetricSeries]:
    dim_col = func.coalesce(CooObservation.node_type, CooObservation.node_key, "agent")
    seconds = CooObservation.active_duration_ms / 1000.0
    stmt = (
        select(
            dim_col.label("dim"),
            func.count().label("cnt"),
            func.coalesce(func.sum(seconds), 0.0).label("total"),
            _p50_expr(seconds).label("p50"),
            _p90_expr(seconds).label("p90"),
        )
        .where(
            CooObservation.workspace_id == workspace_id,
            CooObservation.project_id == project_id,
            CooObservation.kind == OBS_KIND_NODE,
            CooObservation.occurred_at >= window_start,
            CooObservation.occurred_at < window_end,
            CooObservation.active_duration_ms.is_not(None),
        )
        .group_by(dim_col)
    )
    if dimension is not None:
        stmt = stmt.where(dim_col == dimension)
    if role_key is not None:
        stmt = stmt.where(CooObservation.role_key == role_key)
    if node_key is not None:
        stmt = stmt.where(CooObservation.node_key == node_key)
    if model_id is not None:
        stmt = stmt.where(CooObservation.model_id == model_id)
    rows = (await session.execute(stmt)).all()
    return [
        MetricSeries(
            metric_key=METRIC_CYCLE_TIME,
            dimension=str(row.dim),
            count=int(row.cnt),
            sum_value=float(row.total),
            mean=(float(row.total) / int(row.cnt)) if int(row.cnt) else None,
            p50=float(row.p50) if row.p50 is not None else None,
            p90=float(row.p90) if row.p90 is not None else None,
        )
        for row in rows
        if int(row.cnt) > 0
    ]


async def _read_role_cycle_time(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    window_start: datetime,
    window_end: datetime,
    dimension: str | None,
    role_key: str | None,
    node_key: str | None,
) -> list[MetricSeries]:
    seconds = CooObservation.active_duration_ms / 1000.0
    stmt = (
        select(
            CooObservation.role_key.label("dim"),
            func.count().label("cnt"),
            func.coalesce(func.sum(seconds), 0.0).label("total"),
            _p50_expr(seconds).label("p50"),
            _p90_expr(seconds).label("p90"),
        )
        .where(
            CooObservation.workspace_id == workspace_id,
            CooObservation.project_id == project_id,
            CooObservation.kind == OBS_KIND_NODE,
            CooObservation.occurred_at >= window_start,
            CooObservation.occurred_at < window_end,
            CooObservation.role_key.is_not(None),
            CooObservation.active_duration_ms.is_not(None),
        )
        .group_by(CooObservation.role_key)
    )
    if dimension is not None:
        stmt = stmt.where(CooObservation.role_key == dimension)
    if role_key is not None:
        stmt = stmt.where(CooObservation.role_key == role_key)
    if node_key is not None:
        stmt = stmt.where(CooObservation.node_key == node_key)
    rows = (await session.execute(stmt)).all()
    return [
        MetricSeries(
            metric_key=METRIC_STEP_CYCLE_TIME,
            dimension=str(row.dim),
            count=int(row.cnt),
            sum_value=float(row.total),
            mean=(float(row.total) / int(row.cnt)) if int(row.cnt) else None,
            p50=float(row.p50) if row.p50 is not None else None,
            p90=float(row.p90) if row.p90 is not None else None,
        )
        for row in rows
        if int(row.cnt) > 0
    ]


async def _read_rework_rate(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    window_start: datetime,
    window_end: datetime,
    dimension: str | None,
    role_key: str | None,
    node_key: str | None,
) -> list[MetricSeries]:
    if dimension not in (None, ""):
        return []
    rework_flag = case((CooObservation.outcome.in_(REWORK_OUTCOMES), 1.0), else_=0.0)
    stmt = select(
        func.count().label("cnt"),
        func.coalesce(func.sum(rework_flag), 0.0).label("rework_sum"),
    ).where(
        CooObservation.workspace_id == workspace_id,
        CooObservation.project_id == project_id,
        CooObservation.kind == OBS_KIND_NODE,
        CooObservation.occurred_at >= window_start,
        CooObservation.occurred_at < window_end,
        # Отменённые узлы не участвуют в знаменателе rework.
        func.coalesce(CooObservation.outcome, "") != "cancelled",
    )
    if role_key is not None:
        stmt = stmt.where(CooObservation.role_key == role_key)
    if node_key is not None:
        stmt = stmt.where(CooObservation.node_key == node_key)
    row = (await session.execute(stmt)).one()
    cnt = int(row.cnt)
    if cnt <= 0:
        return []
    total = float(row.rework_sum)
    return [
        MetricSeries(
            metric_key=METRIC_REWORK_RATE,
            dimension="",
            count=cnt,
            sum_value=total,
            mean=total / cnt,
            p50=None,
            p90=None,
        )
    ]


async def _read_human_wait(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    window_start: datetime,
    window_end: datetime,
    dimension: str | None,
) -> list[MetricSeries]:
    dim_col = func.coalesce(CooObservation.wait_kind, "question")
    seconds = CooObservation.active_duration_ms / 1000.0
    stmt = (
        select(
            dim_col.label("dim"),
            func.count().label("cnt"),
            func.coalesce(func.sum(seconds), 0.0).label("total"),
            _p50_expr(seconds).label("p50"),
            _p90_expr(seconds).label("p90"),
        )
        .where(
            CooObservation.workspace_id == workspace_id,
            CooObservation.project_id == project_id,
            CooObservation.kind == OBS_KIND_HUMAN_WAIT,
            CooObservation.occurred_at >= window_start,
            CooObservation.occurred_at < window_end,
            CooObservation.active_duration_ms.is_not(None),
        )
        .group_by(dim_col)
    )
    if dimension is not None:
        stmt = stmt.where(dim_col == dimension)
    rows = (await session.execute(stmt)).all()
    return [
        MetricSeries(
            metric_key=METRIC_HUMAN_WAIT,
            dimension=str(row.dim),
            count=int(row.cnt),
            sum_value=float(row.total),
            mean=(float(row.total) / int(row.cnt)) if int(row.cnt) else None,
            p50=float(row.p50) if row.p50 is not None else None,
            p90=float(row.p90) if row.p90 is not None else None,
        )
        for row in rows
        if int(row.cnt) > 0
    ]


async def _read_task_cost_series(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    window_start: datetime,
    window_end: datetime,
    dimension: str | None,
    model_id: str | None,
) -> list[MetricSeries]:
    # Стоимость задач агрегируется целиком на задачу без деления по полуночи UTC.
    series: list[MetricSeries] = []
    if model_id is None and dimension in (None, ""):
        per_task = (
            select(
                CooObservation.task_id.label("task_id"),
                func.coalesce(func.sum(CooObservation.cost_usd), 0.0).label("task_cost"),
            )
            .where(
                CooObservation.workspace_id == workspace_id,
                CooObservation.project_id == project_id,
                CooObservation.kind == OBS_KIND_RUN,
                CooObservation.occurred_at >= window_start,
                CooObservation.occurred_at < window_end,
                CooObservation.task_id.is_not(None),
                CooObservation.cost_usd.is_not(None),
            )
            .group_by(CooObservation.task_id)
            .subquery()
        )
        agg = (
            await session.execute(
                select(
                    func.count().label("cnt"),
                    func.coalesce(func.sum(per_task.c.task_cost), 0.0).label("total"),
                    _p50_expr(per_task.c.task_cost).label("p50"),
                    _p90_expr(per_task.c.task_cost).label("p90"),
                )
            )
        ).one()
        cnt = int(agg.cnt)
        if cnt > 0:
            total = float(agg.total)
            series.append(
                MetricSeries(
                    metric_key=METRIC_TASK_COST,
                    dimension="",
                    count=cnt,
                    sum_value=total,
                    mean=total / cnt,
                    p50=float(agg.p50) if agg.p50 is not None else None,
                    p90=float(agg.p90) if agg.p90 is not None else None,
                )
            )

    # Разрез стоимости по моделям (`agent.usage_recorded`).
    usage_stmt = (
        select(
            CooObservation.model_id.label("dim"),
            func.count().label("cnt"),
            func.coalesce(func.sum(CooObservation.cost_usd), 0.0).label("total"),
            _p50_expr(CooObservation.cost_usd).label("p50"),
            _p90_expr(CooObservation.cost_usd).label("p90"),
        )
        .where(
            CooObservation.workspace_id == workspace_id,
            CooObservation.project_id == project_id,
            CooObservation.kind == OBS_KIND_USAGE,
            CooObservation.occurred_at >= window_start,
            CooObservation.occurred_at < window_end,
            CooObservation.model_id.is_not(None),
            CooObservation.cost_usd.is_not(None),
        )
        .group_by(CooObservation.model_id)
    )
    if dimension is not None and dimension != "":
        usage_stmt = usage_stmt.where(CooObservation.model_id == dimension)
    if model_id is not None:
        usage_stmt = usage_stmt.where(CooObservation.model_id == model_id)
    if dimension != "":
        for row in (await session.execute(usage_stmt)).all():
            cnt = int(row.cnt)
            if cnt > 0:
                total = float(row.total)
                series.append(
                    MetricSeries(
                        metric_key=METRIC_TASK_COST,
                        dimension=str(row.dim),
                        count=cnt,
                        sum_value=total,
                        mean=total / cnt,
                        p50=float(row.p50) if row.p50 is not None else None,
                        p90=float(row.p90) if row.p90 is not None else None,
                    )
                )
    return series


async def _read_failure_reasons(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    window_start: datetime,
    window_end: datetime,
    dimension: str | None,
    role_key: str | None,
    node_key: str | None,
    error_code: str | None,
) -> list[MetricSeries]:
    # Отказы считаются строго по узлам (`OBS_KIND_NODE`), без двойного счёта на уровне run
    # и без включения отмен (`outcome='cancelled'`).
    stmt = (
        select(
            CooObservation.error_code.label("dim"),
            func.count().label("cnt"),
        )
        .where(
            CooObservation.workspace_id == workspace_id,
            CooObservation.project_id == project_id,
            CooObservation.kind == OBS_KIND_NODE,
            CooObservation.occurred_at >= window_start,
            CooObservation.occurred_at < window_end,
            CooObservation.error_code.is_not(None),
            func.coalesce(CooObservation.outcome, "") != "cancelled",
        )
        .group_by(CooObservation.error_code)
    )
    if dimension is not None:
        stmt = stmt.where(CooObservation.error_code == dimension)
    if role_key is not None:
        stmt = stmt.where(CooObservation.role_key == role_key)
    if node_key is not None:
        stmt = stmt.where(CooObservation.node_key == node_key)
    if error_code is not None:
        stmt = stmt.where(CooObservation.error_code == error_code)
    rows = (await session.execute(stmt)).all()
    return [
        MetricSeries(
            metric_key=METRIC_FAILURE_REASON,
            dimension=str(row.dim),
            count=int(row.cnt),
            sum_value=float(row.cnt),
            mean=1.0,
            p50=None,
            p90=None,
        )
        for row in rows
        if int(row.cnt) > 0
    ]


async def read_task_costs_in_window(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    window_start: datetime,
    window_end: datetime,
) -> dict[str, float]:
    """Полная стоимость каждой задачи окна без деления по полуночи и без двойного счёта."""

    # При перезапуске берём сумму уникальных завершённых прогонов задачи (без удвоения run_id).
    per_run = (
        select(
            CooObservation.task_id.label("task_id"),
            CooObservation.run_id.label("run_id"),
            func.max(CooObservation.cost_usd).label("run_cost"),
        )
        .where(
            CooObservation.workspace_id == workspace_id,
            CooObservation.project_id == project_id,
            CooObservation.kind == OBS_KIND_RUN,
            CooObservation.occurred_at >= window_start,
            CooObservation.occurred_at < window_end,
            CooObservation.task_id.is_not(None),
            CooObservation.cost_usd.is_not(None),
        )
        .group_by(CooObservation.task_id, CooObservation.run_id)
        .subquery()
    )
    rows = (
        await session.execute(
            select(
                per_run.c.task_id,
                func.coalesce(func.sum(per_run.c.run_cost), 0.0),
            ).group_by(per_run.c.task_id)
        )
    ).all()
    costs: dict[str, float] = {
        str(task_id): float(total) for task_id, total in rows if task_id is not None and total > 0
    }
    if costs:
        return costs

    # Фолбэк для задач без завершённого прогона: расход из `agent.usage_recorded`.
    usage_rows = (
        await session.execute(
            select(
                CooObservation.task_id,
                func.coalesce(func.sum(CooObservation.cost_usd), 0.0),
            )
            .where(
                CooObservation.workspace_id == workspace_id,
                CooObservation.project_id == project_id,
                CooObservation.kind == OBS_KIND_USAGE,
                CooObservation.occurred_at >= window_start,
                CooObservation.occurred_at < window_end,
                CooObservation.task_id.is_not(None),
                CooObservation.cost_usd.is_not(None),
            )
            .group_by(CooObservation.task_id)
        )
    ).all()
    return {
        str(task_id): float(total)
        for task_id, total in usage_rows
        if task_id is not None and total is not None and float(total) > 0
    }


async def metrics_freshness(
    session: AsyncSession,
    *,
    project_id: uuid.UUID | None = None,
    workspace_id: uuid.UUID | None = None,
) -> Freshness:
    """Точная свежесть проекции метрик для проекта (без шума чужих workspace)."""

    return await project_freshness(session, project_id=project_id, workspace_id=workspace_id)


async def task_cost(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task_id: uuid.UUID,
) -> TaskCost:
    """Стоимость задачи целиком (без деления по полуночи и без удвоения на одном прогоне)."""

    per_run = (
        select(
            CooObservation.run_id.label("run_id"),
            func.max(CooObservation.cost_usd).label("run_cost"),
        )
        .where(
            CooObservation.workspace_id == workspace_id,
            CooObservation.task_id == task_id,
            CooObservation.kind == OBS_KIND_RUN,
            CooObservation.cost_usd.is_not(None),
        )
        .group_by(CooObservation.run_id)
        .subquery()
    )
    run_agg = (
        await session.execute(
            select(
                func.count().label("runs"),
                func.coalesce(func.sum(per_run.c.run_cost), 0.0).label("total"),
            )
        )
    ).one()
    if int(run_agg.runs) > 0:
        return TaskCost(
            task_id=task_id,
            cost_usd=float(run_agg.total),
            source=COST_SOURCE_RUN,
            runs=int(run_agg.runs),
        )

    usage_stmt = (
        select(func.coalesce(func.sum(AgentUsage.cost), 0))
        .join(AgentSession, AgentSession.id == AgentUsage.session_id)
        .where(
            AgentSession.workspace_id == workspace_id,
            AgentSession.task_id == task_id,
            AgentSession.kind == SESSION_KIND_ROLE,
        )
    )
    usage_total = (await session.execute(usage_stmt)).scalar_one()
    return TaskCost(
        task_id=task_id,
        cost_usd=float(usage_total or 0),
        source=COST_SOURCE_AGENT_USAGE,
        runs=0,
    )
