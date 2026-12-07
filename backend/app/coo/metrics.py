"""Чтение метрик COO: агрегаты по окну и разрезу, перцентили, свежесть и стоимость задачи.

Метрики читаются из проекции журнала (`coo_metric_buckets`), а не из таблиц состояния: только
журнал хранит историю перезапусков, смен версий плана и отменённых задач (D2, D3).

Правила чтения:

- агрегаты публикуются только по закрытым окнам — полностью завершённые сутки UTC;
- перцентили p50 и p90 считаются по гистограмме корзины, а не по сырым значениям;
- ответ помечается `consistency`, `lag_events` и `base_seq`: отставшая проекция не выдаётся
  за актуальную (D4);
- стоимость задачи берётся из завершённых прогонов журнала, а у задачи без прогона — из
  таблицы состояния `agent_usage` по сессиям её ролей (D2).

Тексты задач, вопросов, ответов, значения payload handoff и содержимое планов здесь не
читаются: наружу отдаются только числа, коды, виды и идентификаторы.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import SESSION_KIND_ROLE, AgentSession, AgentUsage
from app.coo.models import CooMetricBucket
from app.coo.projection import EVENT_WORKFLOW_RUN_FINISHED, bucket_start, coo_metrics_projection
from app.events.models import Event
from app.events.projections import Freshness, projection_freshness

DAY = timedelta(days=1)

# Источник стоимости задачи: завершённые прогоны журнала или расход сессий ролей (D2).
COST_SOURCE_RUN = "run"
COST_SOURCE_AGENT_USAGE = "agent_usage"

# Квантили, которые отдаёт чтение метрик.
P50 = 0.5
P90 = 0.9


def closed_window(*, days: int, now: datetime | None = None) -> tuple[datetime, datetime]:
    """Окно из `days` закрытых суток: конец — начало текущих суток UTC (D3)."""

    end = bucket_start(now or datetime.now(UTC))
    return end - timedelta(days=days), end


def merge_histograms(histograms: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Складывает гистограммы с одинаковыми границами: `counts` суммируются по корзинам."""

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
            # Разные границы складывать нельзя: перцентиль по ним был бы несравним.
            continue
        counts = [total + extra for total, extra in zip(counts, current_counts, strict=True)]
    return {"bounds": bounds, "counts": counts}


def percentile(histogram: dict[str, Any], quantile: float) -> float | None:
    """Квантиль по гистограмме с фиксированными границами.

    Квантиль линейно интерполируется внутри корзины между её границами. Крайние корзины
    интерполируются от нуля (длительности и стоимость неотрицательны) и до последней
    границы: хвост за пределами границ не экстраполируется.
    """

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
    """Агрегат метрики по разрезу за окно: число наблюдений, сумма, среднее и перцентили."""

    metric_key: str
    dimension: str
    count: int
    sum_value: float
    mean: float | None
    p50: float | None
    p90: float | None
    histogram: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class TaskCost:
    """Стоимость задачи и источник числа: прогоны журнала или расход сессий ролей (D2)."""

    task_id: uuid.UUID
    cost_usd: float
    source: str
    runs: int


def _series(metric_key: str, dimension: str, rows: Sequence[CooMetricBucket]) -> MetricSeries:
    count = sum(row.count for row in rows)
    sum_value = sum(row.sum_value for row in rows)
    histograms = [
        dict(row.histogram)
        for row in rows
        if isinstance(row.histogram, dict) and row.histogram.get("bounds")
    ]
    histogram = merge_histograms(histograms) if histograms else None
    return MetricSeries(
        metric_key=metric_key,
        dimension=dimension,
        count=count,
        sum_value=sum_value,
        mean=(sum_value / count) if count else None,
        p50=percentile(histogram, P50) if histogram is not None else None,
        p90=percentile(histogram, P90) if histogram is not None else None,
        histogram=histogram,
    )


async def read_series(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    window_start: datetime,
    window_end: datetime,
    metric_key: str | None = None,
    dimension: str | None = None,
    now: datetime | None = None,
) -> list[MetricSeries]:
    """Агрегаты метрик проекта за окно закрытых суток.

    Текущие сутки в ответ не входят: корзина, которая ещё дополняется событиями, дала бы
    плавающие числа. Окно задаётся в терминах суток: `window_start` — начало первых суток,
    `window_end` — начало суток, следующих за последними.
    """

    moment = now or datetime.now(UTC)
    last_closed = min(window_end, bucket_start(moment)) - DAY
    if last_closed < window_start:
        return []
    stmt = select(CooMetricBucket).where(
        CooMetricBucket.workspace_id == workspace_id,
        CooMetricBucket.project_id == project_id,
        CooMetricBucket.bucket_start >= window_start,
        CooMetricBucket.bucket_start <= last_closed,
    )
    if metric_key is not None:
        stmt = stmt.where(CooMetricBucket.metric_key == metric_key)
    if dimension is not None:
        stmt = stmt.where(CooMetricBucket.dimension == dimension)
    stmt = stmt.order_by(CooMetricBucket.metric_key, CooMetricBucket.dimension)
    rows = list((await session.execute(stmt)).scalars().all())
    grouped: dict[tuple[str, str], list[CooMetricBucket]] = {}
    for row in rows:
        grouped.setdefault((row.metric_key, row.dimension), []).append(row)
    return [_series(key, dim, grouped[(key, dim)]) for key, dim in sorted(grouped)]


async def metrics_freshness(session: AsyncSession) -> Freshness:
    """Свежесть проекции метрик относительно головы журнала (D4)."""

    return await projection_freshness(session, coo_metrics_projection)


async def task_cost(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task_id: uuid.UUID,
) -> TaskCost:
    """Стоимость задачи: сумма завершённых прогонов или расход сессий её ролей (D2).

    У задачи с прогонами стоимость считается по событиям `workflow.run_finished`: сумма
    `spent_cost_usd` всех завершённых прогонов задачи. У задачи без завершённого прогона —
    сумма `agent_usage.cost` по сессиям ролей этой задачи; прогон, который ещё не завершён,
    стоимости в журнале не имеет, поэтому источником остаётся расход сессий.
    """

    stmt = select(Event.payload).where(
        Event.workspace_id == workspace_id,
        Event.type == EVENT_WORKFLOW_RUN_FINISHED,
        Event.payload["task_id"].astext == str(task_id),
    )
    payloads = list((await session.execute(stmt)).scalars().all())
    if payloads:
        total = 0.0
        for payload in payloads:
            cost = payload.get("spent_cost_usd") if isinstance(payload, dict) else None
            if isinstance(cost, int | float):
                total += float(cost)
        return TaskCost(task_id=task_id, cost_usd=total, source=COST_SOURCE_RUN, runs=len(payloads))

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
