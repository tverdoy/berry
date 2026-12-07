"""Проекция метрик COO: суточные корзины из журнала событий (D2, D3).

Источник метрик — журнал: завершённые попытки нод, прогоны, шаги задач и ожидание человека.
Таблицы состояния читаются только там, где в журнале нет факта: проект события без
`project_id` определяется по задаче, а стоимость задачи без прогона считает читатель метрик.

Приватные тексты задач, вопросов, ответов, значения payload handoff и содержимое планов не
читаются: из payload берутся только идентификаторы, виды, исходы, коды отказа, длительности
и суммы.
"""

from __future__ import annotations

import uuid
from bisect import bisect_left
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.coo.contracts import (
    METRIC_CYCLE_TIME,
    METRIC_FAILURE_REASON,
    METRIC_HUMAN_WAIT,
    METRIC_REWORK_RATE,
    METRIC_STEP_CYCLE_TIME,
    METRIC_TASK_COST,
    WAIT_KIND_PLAN_CHANGE,
    WAIT_KIND_QUESTION,
    WAIT_KIND_TASK_ACCEPTANCE,
)
from app.coo.models import CooMetricBucket
from app.core.logging import get_logger
from app.events.models import Event
from app.events.projections import Projection
from app.office.models import Task

log = get_logger(__name__)

# Типы событий-источников. Имена совпадают с реестром журнала; совпадение проверяет
# tests/unit/test_coo_projection.py, чтобы переименование типа не прошло незаметно.
EVENT_WORKFLOW_ATTEMPT_FINISHED = "workflow.attempt_finished"
EVENT_WORKFLOW_RUN_FINISHED = "workflow.run_finished"
EVENT_TASK_STEP_FINISHED = "task.step_finished"
EVENT_QUESTION_ASKED = "question.asked"
EVENT_QUESTION_ANSWERED = "question.answered"
EVENT_APPROVAL_REQUESTED = "approval.requested"
EVENT_APPROVAL_APPROVED = "approval.approved"
EVENT_APPROVAL_DENIED = "approval.denied"

SOURCE_EVENT_TYPES = frozenset(
    {
        EVENT_WORKFLOW_ATTEMPT_FINISHED,
        EVENT_WORKFLOW_RUN_FINISHED,
        EVENT_TASK_STEP_FINISHED,
        EVENT_QUESTION_ANSWERED,
        EVENT_APPROVAL_APPROVED,
        EVENT_APPROVAL_DENIED,
    }
)

# Исходы попытки, которые считаются возвратом на доработку (D2).
REWORK_OUTCOMES = frozenset({"rework", "human_reject"})
# Ожидание подтверждения вызова тулза в метрике человека не учитывается (A8).
WAIT_KINDS = frozenset({WAIT_KIND_QUESTION, WAIT_KIND_TASK_ACCEPTANCE, WAIT_KIND_PLAN_CHANGE})

# Фиксированные границы гистограмм: длительности в секундах, стоимость в долларах.
DURATION_BOUNDS: tuple[float, ...] = (
    1.0,
    5.0,
    15.0,
    30.0,
    60.0,
    120.0,
    300.0,
    600.0,
    1800.0,
    3600.0,
    7200.0,
    14400.0,
    28800.0,
    86400.0,
)
COST_BOUNDS: tuple[float, ...] = (
    0.01,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.0,
    5.0,
    10.0,
    25.0,
    50.0,
    100.0,
)


def empty_histogram(bounds: tuple[float, ...]) -> dict[str, Any]:
    """Пустая гистограмма: `counts` на один элемент длиннее `bounds` (последний — хвост)."""

    return {"bounds": list(bounds), "counts": [0] * (len(bounds) + 1)}


def observe(histogram: dict[str, Any], value: float) -> dict[str, Any]:
    """Возвращает гистограмму с добавленным наблюдением.

    `counts[i]` — число значений не выше `bounds[i]`; последний элемент — хвост за границами.
    """

    bounds = [float(bound) for bound in histogram.get("bounds", [])]
    counts = [int(count) for count in histogram.get("counts", [])]
    if len(counts) != len(bounds) + 1:
        counts = [0] * (len(bounds) + 1)
    counts[bisect_left(bounds, value)] += 1
    return {"bounds": bounds, "counts": counts}


def bucket_start(moment: datetime) -> datetime:
    """Начало суток UTC для момента события: окно метрики — полностью завершённые сутки."""

    utc = moment.astimezone(UTC)
    return datetime(utc.year, utc.month, utc.day, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class Contribution:
    """Вклад одного события в корзину метрики."""

    metric_key: str
    dimension: str = ""
    count: int = 1
    sum_value: float = 0.0
    observed: float | None = None
    bounds: tuple[float, ...] | None = None


def _uuid_or_none(raw: Any) -> uuid.UUID | None:
    if not isinstance(raw, str):
        return None
    try:
        return uuid.UUID(raw)
    except ValueError:
        return None


async def _project_id(session: AsyncSession, payload: dict[str, Any]) -> uuid.UUID | None:
    """Проект события: по `project_id`, а при его отсутствии — по задаче (A7)."""

    project_id = _uuid_or_none(payload.get("project_id"))
    if project_id is not None:
        return project_id
    task_id = _uuid_or_none(payload.get("task_id"))
    if task_id is None:
        return None
    stmt = select(Task.project_id).where(Task.id == task_id)
    return (await session.execute(stmt)).scalar_one_or_none()


async def _asked_at(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    event_type: str,
    entity_id: str,
    before_seq: int,
) -> datetime | None:
    """Момент постановки вопроса или подтверждения: последнее событие до ответа (A4)."""

    stmt = (
        select(Event.occurred_at)
        .where(
            Event.workspace_id == workspace_id,
            Event.type == event_type,
            Event.payload["entity_id"].astext == entity_id,
            Event.seq < before_seq,
        )
        .order_by(Event.seq.desc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


class CooMetricsProjection(Projection):
    """Суточные корзины метрик офиса: пересобираются с начала журнала с тем же результатом."""

    name = "coo_metrics"

    async def apply(self, session: AsyncSession, event: Event) -> None:
        if event.type not in SOURCE_EVENT_TYPES or event.workspace_id is None:
            return
        project_id = await _project_id(session, event.payload)
        if project_id is None:
            # Событие непригодно для метрик по проекту: фиксируется пропуск без содержимого (A7).
            log.info("coo.projection_event_skipped", event_type=event.type, reason="no_project")
            return
        start = bucket_start(event.occurred_at)
        for contribution in await self._contributions(session, event):
            await self._add(
                session,
                workspace_id=event.workspace_id,
                project_id=project_id,
                start=start,
                contribution=contribution,
            )

    async def _contributions(self, session: AsyncSession, event: Event) -> list[Contribution]:
        payload = event.payload
        if event.type == EVENT_WORKFLOW_ATTEMPT_FINISHED:
            return self._attempt_contributions(payload)
        if event.type == EVENT_WORKFLOW_RUN_FINISHED:
            return self._run_contributions(payload)
        if event.type == EVENT_TASK_STEP_FINISHED:
            return self._step_contributions(payload)
        return await self._wait_contributions(session, event)

    def _attempt_contributions(self, payload: dict[str, Any]) -> list[Contribution]:
        # Доля rework считается как отношение sum_value к count: sum_value — число попыток
        # с исходом rework или human_reject, count — число всех попыток окна.
        result = [
            Contribution(
                METRIC_REWORK_RATE,
                sum_value=1.0 if payload.get("outcome") in REWORK_OUTCOMES else 0.0,
            )
        ]
        node_type = payload.get("node_type")
        duration_ms = payload.get("duration_ms")
        if isinstance(node_type, str) and node_type and isinstance(duration_ms, int):
            result.append(
                Contribution(
                    METRIC_CYCLE_TIME,
                    node_type,
                    sum_value=duration_ms / 1000,
                    observed=duration_ms / 1000,
                    bounds=DURATION_BOUNDS,
                )
            )
        error_code = payload.get("error_code")
        if isinstance(error_code, str) and error_code:
            result.append(Contribution(METRIC_FAILURE_REASON, error_code))
        return result

    def _run_contributions(self, payload: dict[str, Any]) -> list[Contribution]:
        cost = payload.get("spent_cost_usd")
        if not isinstance(cost, int | float):
            return []
        return [
            Contribution(
                METRIC_TASK_COST,
                sum_value=float(cost),
                observed=float(cost),
                bounds=COST_BOUNDS,
            )
        ]

    def _step_contributions(self, payload: dict[str, Any]) -> list[Contribution]:
        result: list[Contribution] = []
        role_key = payload.get("role_key")
        duration_ms = payload.get("duration_ms")
        if isinstance(role_key, str) and role_key and isinstance(duration_ms, int):
            result.append(
                Contribution(
                    METRIC_STEP_CYCLE_TIME,
                    role_key,
                    sum_value=duration_ms / 1000,
                    observed=duration_ms / 1000,
                    bounds=DURATION_BOUNDS,
                )
            )
        error_code = payload.get("error_code")
        if isinstance(error_code, str) and error_code:
            result.append(Contribution(METRIC_FAILURE_REASON, error_code))
        return result

    async def _wait_contributions(self, session: AsyncSession, event: Event) -> list[Contribution]:
        payload = event.payload
        entity_id = payload.get("entity_id")
        if not isinstance(entity_id, str) or not entity_id or event.workspace_id is None:
            return []
        if event.type == EVENT_QUESTION_ANSWERED:
            asked_type = EVENT_QUESTION_ASKED
            dimension = WAIT_KIND_QUESTION
        else:
            kind = payload.get("kind")
            if not isinstance(kind, str) or kind not in WAIT_KINDS:
                return []
            asked_type = EVENT_APPROVAL_REQUESTED
            dimension = kind
        asked_at = await _asked_at(
            session,
            workspace_id=event.workspace_id,
            event_type=asked_type,
            entity_id=entity_id,
            before_seq=event.seq,
        )
        if asked_at is None:
            return []
        seconds = (event.occurred_at - asked_at).total_seconds()
        if seconds < 0:
            return []
        return [
            Contribution(
                METRIC_HUMAN_WAIT,
                dimension,
                sum_value=seconds,
                observed=seconds,
                bounds=DURATION_BOUNDS,
            )
        ]

    async def _add(
        self,
        session: AsyncSession,
        *,
        workspace_id: uuid.UUID,
        project_id: uuid.UUID,
        start: datetime,
        contribution: Contribution,
    ) -> None:
        stmt = select(CooMetricBucket).where(
            CooMetricBucket.workspace_id == workspace_id,
            CooMetricBucket.project_id == project_id,
            CooMetricBucket.bucket_start == start,
            CooMetricBucket.metric_key == contribution.metric_key,
            CooMetricBucket.dimension == contribution.dimension,
        )
        bucket = (await session.execute(stmt)).scalar_one_or_none()
        if bucket is None:
            bucket = CooMetricBucket(
                workspace_id=workspace_id,
                project_id=project_id,
                bucket_start=start,
                metric_key=contribution.metric_key,
                dimension=contribution.dimension,
                count=0,
                sum_value=0.0,
                histogram=(
                    empty_histogram(contribution.bounds)
                    if contribution.bounds is not None
                    else {"bounds": [], "counts": []}
                ),
            )
            session.add(bucket)
        bucket.count += contribution.count
        bucket.sum_value += contribution.sum_value
        if contribution.observed is not None and contribution.bounds is not None:
            bucket.histogram = observe(bucket.histogram, contribution.observed)
        bucket.updated_at = datetime.now(UTC)
        await session.flush()

    async def reset(self, session: AsyncSession) -> None:
        await session.execute(delete(CooMetricBucket))

    async def snapshot(self, session: AsyncSession) -> dict[str, Any]:
        rows = (
            (
                await session.execute(
                    select(CooMetricBucket).order_by(
                        CooMetricBucket.workspace_id,
                        CooMetricBucket.project_id,
                        CooMetricBucket.bucket_start,
                        CooMetricBucket.metric_key,
                        CooMetricBucket.dimension,
                    )
                )
            )
            .scalars()
            .all()
        )
        return {
            "rows": [
                {
                    "workspace_id": str(row.workspace_id),
                    "project_id": str(row.project_id),
                    "bucket_start": row.bucket_start.isoformat(),
                    "metric_key": row.metric_key,
                    "dimension": row.dimension,
                    "count": row.count,
                    "sum_value": row.sum_value,
                    "histogram": row.histogram,
                }
                for row in rows
            ]
        }

    async def restore(self, session: AsyncSession, state: dict[str, Any]) -> None:
        rows = state.get("rows", [])
        if not isinstance(rows, list):
            raise ValueError("Снапшот проекции метрик повреждён: ожидается список строк")
        for row in rows:
            session.add(
                CooMetricBucket(
                    workspace_id=uuid.UUID(str(row["workspace_id"])),
                    project_id=uuid.UUID(str(row["project_id"])),
                    bucket_start=datetime.fromisoformat(str(row["bucket_start"])),
                    metric_key=str(row["metric_key"]),
                    dimension=str(row["dimension"]),
                    count=int(row["count"]),
                    sum_value=float(row["sum_value"]),
                    histogram=dict(row["histogram"]),
                )
            )
        await session.flush()


coo_metrics_projection = CooMetricsProjection()
