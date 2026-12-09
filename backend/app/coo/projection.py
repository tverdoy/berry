"""Проекция телеметрии Engineering Ops (`coo_observations`) из журнала событий (v2, D12).

Источник фактов — события классов `metrics` и `audit`:
- `workflow.node_finished` (каноническое v2) и `workflow.attempt_finished` (совместимость);
- `workflow.run_finished` и `workflow.run_cancelled` (отмены учитываются отдельно от ошибок);
- `question.answered`, `question.expired`, `approval.approved`, `approval.denied`,
  `approval.expired` (включая истёкшие ожидания человека);
- `agent.usage_recorded` (стоимость и токены по модели без деления по полуночи).

Проекция идемпотентна (`ON CONFLICT (event_seq, kind) DO NOTHING`), не хранит текстов задач
и секретов, а снапшот содержит только водяной знак `(txid, seq)` без OOM-сериализации строк.
"""

from __future__ import annotations

import uuid
from bisect import bisect_left
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, func, select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import AgentSession
from app.coo.contracts import (
    OBS_KIND_HUMAN_WAIT,
    OBS_KIND_NODE,
    OBS_KIND_RUN,
    OBS_KIND_RUN_CANCELLED,
    OBS_KIND_USAGE,
    WAIT_KIND_PLAN_CHANGE,
    WAIT_KIND_QUESTION,
    WAIT_KIND_TASK_ACCEPTANCE,
)
from app.coo.models import CooMetricBucket, CooObservation
from app.core.logging import get_logger
from app.events.models import Event
from app.events.projections import Freshness, Projection, get_checkpoint_cursor
from app.events.reader import get_head_cursor
from app.office.models import Task

log = get_logger(__name__)

# Типы событий-источников (классы `metrics` и `audit`).
EVENT_WORKFLOW_NODE_FINISHED = "workflow.node_finished"
EVENT_WORKFLOW_ATTEMPT_FINISHED = "workflow.attempt_finished"
EVENT_WORKFLOW_RUN_FINISHED = "workflow.run_finished"
EVENT_WORKFLOW_RUN_CANCELLED = "workflow.run_cancelled"
EVENT_TASK_STEP_FINISHED = "task.step_finished"
EVENT_QUESTION_ASKED = "question.asked"
EVENT_QUESTION_ANSWERED = "question.answered"
EVENT_QUESTION_EXPIRED = "question.expired"
EVENT_APPROVAL_REQUESTED = "approval.requested"
EVENT_APPROVAL_APPROVED = "approval.approved"
EVENT_APPROVAL_DENIED = "approval.denied"
EVENT_APPROVAL_EXPIRED = "approval.expired"
EVENT_AGENT_USAGE_RECORDED = "agent.usage_recorded"

SOURCE_EVENT_TYPES = frozenset(
    {
        EVENT_WORKFLOW_NODE_FINISHED,
        EVENT_WORKFLOW_ATTEMPT_FINISHED,
        EVENT_WORKFLOW_RUN_FINISHED,
        EVENT_WORKFLOW_RUN_CANCELLED,
        EVENT_TASK_STEP_FINISHED,
        EVENT_QUESTION_ANSWERED,
        EVENT_QUESTION_EXPIRED,
        EVENT_APPROVAL_APPROVED,
        EVENT_APPROVAL_DENIED,
        EVENT_APPROVAL_EXPIRED,
        EVENT_AGENT_USAGE_RECORDED,
    }
)

# Исходы узла, считающиеся возвратом на доработку (rework).
REWORK_OUTCOMES = frozenset({"rework", "human_reject"})
# Ожидание подтверждения вызова тулза в метрике ожидания человека не учитывается (A8).
WAIT_KINDS = frozenset({WAIT_KIND_QUESTION, WAIT_KIND_TASK_ACCEPTANCE, WAIT_KIND_PLAN_CHANGE})

# Границы гистограмм сохранены для обратной совместимости вспомогательных функций и тестов.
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
    """Пустая гистограмма: `counts` на один элемент длиннее `bounds`."""

    return {"bounds": list(bounds), "counts": [0] * (len(bounds) + 1)}


def observe(histogram: dict[str, Any], value: float) -> dict[str, Any]:
    """Добавляет наблюдение в гистограмму с фиксированными границами."""

    bounds = [float(bound) for bound in histogram.get("bounds", [])]
    counts = [int(count) for count in histogram.get("counts", [])]
    if len(counts) != len(bounds) + 1:
        counts = [0] * (len(bounds) + 1)
    counts[bisect_left(bounds, value)] += 1
    return {"bounds": bounds, "counts": counts}


def bucket_start(moment: datetime) -> datetime:
    """Начало суток UTC для момента события."""

    utc = moment.astimezone(UTC)
    return datetime(utc.year, utc.month, utc.day, tzinfo=UTC)


def _uuid_or_none(raw: Any) -> uuid.UUID | None:
    if isinstance(raw, uuid.UUID):
        return raw
    if not isinstance(raw, str):
        return None
    try:
        return uuid.UUID(raw)
    except ValueError:
        return None


def _float_or_none(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _int_or_none(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _str_or_none(raw: Any, *, max_length: int = 128) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    return cleaned[:max_length]


async def _resolve_project_and_task(
    session: AsyncSession, event: Event
) -> tuple[uuid.UUID | None, uuid.UUID | None, str | None]:
    """Определяет `(project_id, task_id, role_key)` без чтения текстов задач."""

    payload = event.payload
    project_id = event.project_id or _uuid_or_none(payload.get("project_id"))
    task_id = event.task_id or _uuid_or_none(payload.get("task_id"))
    role_key = _str_or_none(payload.get("profile_key") or payload.get("role_key"), max_length=64)

    if project_id is None and task_id is not None:
        project_id = (
            await session.execute(select(Task.project_id).where(Task.id == task_id))
        ).scalar_one_or_none()

    if project_id is None or (event.type == EVENT_AGENT_USAGE_RECORDED and task_id is None):
        session_id = _uuid_or_none(payload.get("session_id"))
        if session_id is not None:
            row = (
                await session.execute(
                    select(
                        AgentSession.project_id,
                        AgentSession.task_id,
                        AgentSession.role_key,
                    ).where(AgentSession.id == session_id)
                )
            ).first()
            if row is not None:
                if project_id is None:
                    project_id = row[0]
                if task_id is None:
                    task_id = row[1]
                if role_key is None and isinstance(row[2], str):
                    role_key = row[2][:64]
    return project_id, task_id, role_key


async def _asked_at(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    event_type: str,
    entity_id: str,
    before_seq: int,
) -> datetime | None:
    """Момент создания вопроса или подтверждения до его закрытия."""

    stmt = (
        select(Event.occurred_at)
        .where(
            Event.workspace_id == workspace_id,
            Event.type == event_type,
            Event.payload["entity_id"].astext == entity_id,
            Event.seq < before_seq,
        )
        .order_by(Event.txid.desc(), Event.seq.desc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


def build_node_observation_values(
    *,
    event: Event,
    project_id: uuid.UUID,
    task_id: uuid.UUID | None,
    role_key: str | None,
) -> dict[str, Any]:
    """Чистая сборка записи наблюдения для завершения узла/шага (без двойного счёта отказов)."""

    payload = event.payload
    status = _str_or_none(payload.get("status"), max_length=32)
    outcome = _str_or_none(payload.get("outcome"), max_length=32)
    # Отмены не считаются ошибками: error_code обнуляется при status == 'cancelled'.
    error_code = (
        None if status == "cancelled" else _str_or_none(payload.get("error_code"), max_length=64)
    )
    if outcome is None and status in ("failed", "cancelled", "succeeded"):
        outcome = status
    duration_ms = _int_or_none(payload.get("duration_ms"))
    if duration_ms is not None and duration_ms < 0:
        duration_ms = 0
    return {
        "id": uuid.uuid4(),
        "workspace_id": event.workspace_id,
        "project_id": project_id,
        "event_seq": event.seq,
        "event_txid": int(event.txid or 0),
        "occurred_at": event.occurred_at,
        "kind": OBS_KIND_NODE,
        "task_id": task_id,
        "run_id": _uuid_or_none(payload.get("run_id")),
        "role_key": role_key,
        "node_key": _str_or_none(payload.get("node_key"), max_length=128),
        "node_type": _str_or_none(payload.get("node_type"), max_length=32),
        "model_id": _str_or_none(payload.get("model_id"), max_length=128),
        "outcome": outcome,
        "error_code": error_code,
        "wait_kind": None,
        "active_duration_ms": duration_ms,
        "wall_duration_ms": duration_ms,
        "cost_usd": None,
        "tokens": None,
    }


def build_run_observation_values(
    *,
    event: Event,
    project_id: uuid.UUID,
    task_id: uuid.UUID | None,
) -> dict[str, Any]:
    """Чистая сборка наблюдения завершения/отмены прогона."""

    payload = event.payload
    is_cancelled = (
        event.type == EVENT_WORKFLOW_RUN_CANCELLED or payload.get("status") == "cancelled"
    )
    cost = _float_or_none(payload.get("spent_cost_usd"))
    tokens = _int_or_none(payload.get("spent_tokens"))
    status = _str_or_none(payload.get("status"), max_length=32) or (
        "cancelled" if is_cancelled else "succeeded"
    )
    # Отмена — отдельный kind `run_cancelled`, а не ошибка; error_code прогона не дублирует
    # отказ узла, если не задан явно для самого прогона (например budget_exhausted).
    error_code = None if is_cancelled else _str_or_none(payload.get("error_code"), max_length=64)
    return {
        "id": uuid.uuid4(),
        "workspace_id": event.workspace_id,
        "project_id": project_id,
        "event_seq": event.seq,
        "event_txid": int(event.txid or 0),
        "occurred_at": event.occurred_at,
        "kind": OBS_KIND_RUN_CANCELLED if is_cancelled else OBS_KIND_RUN,
        "task_id": task_id,
        "run_id": _uuid_or_none(payload.get("run_id") or payload.get("entity_id")),
        "role_key": None,
        "node_key": None,
        "node_type": None,
        "model_id": None,
        "outcome": status,
        "error_code": error_code,
        "wait_kind": None,
        "active_duration_ms": None,
        "wall_duration_ms": None,
        "cost_usd": cost if (cost is not None and cost >= 0) else None,
        "tokens": tokens if (tokens is not None and tokens >= 0) else None,
    }


def build_usage_observation_values(
    *,
    event: Event,
    project_id: uuid.UUID,
    task_id: uuid.UUID | None,
    role_key: str | None,
) -> dict[str, Any]:
    """Чистая сборка наблюдения расхода `agent.usage_recorded` по модели."""

    payload = event.payload
    cost = _float_or_none(payload.get("cost"))
    input_tokens = _int_or_none(payload.get("input_tokens")) or 0
    output_tokens = _int_or_none(payload.get("output_tokens")) or 0
    reasoning_tokens = _int_or_none(payload.get("reasoning_tokens")) or 0
    total_tokens = max(input_tokens + output_tokens + reasoning_tokens, 0)
    model_id = _str_or_none(
        payload.get("served_model_identifier")
        or payload.get("model_identifier")
        or payload.get("model_id"),
        max_length=128,
    )
    return {
        "id": uuid.uuid4(),
        "workspace_id": event.workspace_id,
        "project_id": project_id,
        "event_seq": event.seq,
        "event_txid": int(event.txid or 0),
        "occurred_at": event.occurred_at,
        "kind": OBS_KIND_USAGE,
        "task_id": task_id,
        "run_id": _uuid_or_none(payload.get("run_id")),
        "role_key": role_key,
        "node_key": None,
        "node_type": None,
        "model_id": model_id,
        "outcome": _str_or_none(payload.get("purpose"), max_length=32),
        "error_code": None,
        "wait_kind": None,
        "active_duration_ms": None,
        "wall_duration_ms": None,
        "cost_usd": cost if (cost is not None and cost >= 0) else 0.0,
        "tokens": total_tokens,
    }


class CooMetricsProjection(Projection):
    """Идемпотентная проекция событий классов `metrics` и `audit` в `coo_observations`."""

    name = "coo_metrics"

    async def apply(self, session: AsyncSession, event: Event) -> None:
        if event.type not in SOURCE_EVENT_TYPES or event.workspace_id is None:
            return
        project_id, task_id, role_key = await _resolve_project_and_task(session, event)
        if project_id is None:
            log.info("coo.projection_event_skipped", event_type=event.type, reason="no_project")
            return

        values = await self._build_observation(
            session, event=event, project_id=project_id, task_id=task_id, role_key=role_key
        )
        if values is None:
            return
        stmt = (
            pg_insert(CooObservation)
            .values(**values)
            .on_conflict_do_nothing(constraint="uq_coo_observations_event_kind")
        )
        await session.execute(stmt)

    async def _build_observation(
        self,
        session: AsyncSession,
        *,
        event: Event,
        project_id: uuid.UUID,
        task_id: uuid.UUID | None,
        role_key: str | None,
    ) -> dict[str, Any] | None:
        if event.type in (
            EVENT_WORKFLOW_NODE_FINISHED,
            EVENT_WORKFLOW_ATTEMPT_FINISHED,
            EVENT_TASK_STEP_FINISHED,
        ):
            return build_node_observation_values(
                event=event,
                project_id=project_id,
                task_id=task_id,
                role_key=role_key,
            )
        if event.type in (EVENT_WORKFLOW_RUN_FINISHED, EVENT_WORKFLOW_RUN_CANCELLED):
            return build_run_observation_values(
                event=event,
                project_id=project_id,
                task_id=task_id,
            )
        if event.type == EVENT_AGENT_USAGE_RECORDED:
            return build_usage_observation_values(
                event=event,
                project_id=project_id,
                task_id=task_id,
                role_key=role_key,
            )
        return await self._build_wait_observation(
            session, event=event, project_id=project_id, task_id=task_id
        )

    async def _build_wait_observation(
        self,
        session: AsyncSession,
        *,
        event: Event,
        project_id: uuid.UUID,
        task_id: uuid.UUID | None,
    ) -> dict[str, Any] | None:
        payload = event.payload
        entity_id = payload.get("entity_id")
        if not isinstance(entity_id, str) or not entity_id or event.workspace_id is None:
            return None
        if event.type in (EVENT_QUESTION_ANSWERED, EVENT_QUESTION_EXPIRED):
            asked_type = EVENT_QUESTION_ASKED
            wait_kind = WAIT_KIND_QUESTION
            outcome = "expired" if event.type == EVENT_QUESTION_EXPIRED else "answered"
        else:
            kind = payload.get("kind")
            if not isinstance(kind, str) or kind not in WAIT_KINDS:
                return None
            asked_type = EVENT_APPROVAL_REQUESTED
            wait_kind = kind
            if event.type == EVENT_APPROVAL_EXPIRED:
                outcome = "expired"
            elif event.type == EVENT_APPROVAL_DENIED:
                outcome = "denied"
            else:
                outcome = "approved"
        asked_at = await _asked_at(
            session,
            workspace_id=event.workspace_id,
            event_type=asked_type,
            entity_id=entity_id,
            before_seq=event.seq,
        )
        if asked_at is None:
            return None
        wait_ms = int((event.occurred_at - asked_at).total_seconds() * 1000)
        if wait_ms < 0:
            return None
        return {
            "id": uuid.uuid4(),
            "workspace_id": event.workspace_id,
            "project_id": project_id,
            "event_seq": event.seq,
            "event_txid": int(event.txid or 0),
            "occurred_at": event.occurred_at,
            "kind": OBS_KIND_HUMAN_WAIT,
            "task_id": task_id,
            "run_id": _uuid_or_none(payload.get("run_id")),
            "role_key": None,
            "node_key": None,
            "node_type": None,
            "model_id": None,
            "outcome": outcome,
            "error_code": "human_wait_expired" if outcome == "expired" else None,
            "wait_kind": wait_kind,
            "active_duration_ms": wait_ms,
            "wall_duration_ms": wait_ms,
            "cost_usd": None,
            "tokens": None,
        }

    async def reset(self, session: AsyncSession) -> None:
        await session.execute(delete(CooObservation))
        await session.execute(delete(CooMetricBucket))

    async def snapshot(self, session: AsyncSession) -> dict[str, Any]:
        """Watermark-only снимок: не сериализует строки `coo_observations` в JSONB (без OOM)."""

        cursor = await get_checkpoint_cursor(session, self.name)
        return {
            "watermark_only": True,
            "version": 2,
            "last_txid": cursor.txid,
            "last_seq": cursor.seq,
        }

    async def restore(self, session: AsyncSession, state: dict[str, Any]) -> None:
        """Восстановление watermark-only снимка: строки пересобираются из журнала без OOM."""

        if state.get("watermark_only"):
            return
        rows = state.get("rows")
        if rows is None:
            return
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


async def project_freshness(
    session: AsyncSession,
    *,
    project_id: uuid.UUID | None = None,
    workspace_id: uuid.UUID | None = None,
) -> Freshness:
    """Точная свежесть проекции: `lag_events` считается только по релевантным событиям проекта."""

    cursor = await get_checkpoint_cursor(session, coo_metrics_projection.name)
    head = await get_head_cursor(session)
    stmt = (
        select(func.count())
        .select_from(Event)
        .where(
            tuple_(Event.txid, Event.seq) > (cursor.txid, cursor.seq),
            Event.type.in_(SOURCE_EVENT_TYPES),
        )
    )
    if workspace_id is not None:
        stmt = stmt.where(Event.workspace_id == workspace_id)
    if project_id is not None:
        stmt = stmt.where(Event.project_id == project_id)
    lag = int((await session.execute(stmt)).scalar_one())
    return Freshness(
        projection=coo_metrics_projection.name,
        last_txid=cursor.txid,
        last_seq=cursor.seq,
        head_txid=head.txid,
        head_seq=head.seq,
        lag_events=lag,
        eventual=lag > 0,
    )


coo_metrics_projection = CooMetricsProjection()
