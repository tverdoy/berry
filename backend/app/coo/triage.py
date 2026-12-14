"""Триаж IMP (`FOR UPDATE`), сохранение `problem`/`proposed_change` и проверка эффекта (v2, D12).

- `decide_improvement` и `convert_improvement` блокируют строку `Improvement` через
  `SELECT ... FOR UPDATE`, гарантируя отсутствие гонок и точные HTTP 409 коды (`CooConflictError`).
- При `rejected` выставляется `cooldown_until`, а связанные открытые `CooFinding` переводятся
  в `dismissed`.
- При `convert_improvement` задача доски получает `summary`, `problem` и `proposed_change`,
  связанные открытые `CooFinding` переводятся в `converted`, а `impact_status` становится `pending`.
- После перехода результирующей задачи в `done` и прохождения контрольного окна система
  сравнивает `metric_snapshot_before` с новыми наблюдениями и фиксирует `impact_status`
  (`improved`, `no_change`, `regressed`, `insufficient_data`).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.coo.contracts import (
    DECISIONS,
    ERROR_IMP_ALREADY_CONVERTED,
    ERROR_IMP_ALREADY_DECIDED,
    ERROR_IMP_NOT_ACCEPTED,
    FINDING_CONVERTED,
    FINDING_DISMISSED,
    FINDING_OPEN,
    IMP_ACCEPTED,
    IMP_CONVERTED,
    IMP_PROPOSED,
    IMP_REJECTED,
    IMPACT_IMPROVED,
    IMPACT_INSUFFICIENT_DATA,
    IMPACT_NO_CHANGE,
    IMPACT_PENDING,
    IMPACT_REGRESSED,
)
from app.coo.events import IMP_CONVERTED as EVENT_IMP_CONVERTED
from app.coo.events import IMP_DECIDED as EVENT_IMP_DECIDED
from app.coo.improvements import CooConflictError, CooValidationError, build_metric_snapshot
from app.coo.metrics import read_series
from app.coo.models import CooFinding, Improvement
from app.core.config import get_settings
from app.core.errors import NotFoundError
from app.events.publisher import publish
from app.observability.metrics import record_coo_improvement, record_coo_improvement_decision
from app.office.contracts import TASK_DONE
from app.office.models import Task
from app.office.tasks import create_task

MAX_IMPROVEMENTS_LIMIT = 100
DEFAULT_IMPROVEMENTS_LIMIT = 50

# Порог относительного сдвига (10%) для отличия реального улучшения/регрессии от шума.
IMPACT_CHANGE_TOLERANCE = 0.10
IMPACT_MIN_SAMPLES = 3


def classify_impact(
    *,
    before_value: float | None,
    after_value: float | None,
    after_samples: int,
    min_samples: int = IMPACT_MIN_SAMPLES,
    tolerance: float = IMPACT_CHANGE_TOLERANCE,
) -> str:
    """Чистая классификация эффекта улучшения: для всех метрик COO меньше = лучше."""

    if before_value is None or after_value is None or after_samples < min_samples:
        return IMPACT_INSUFFICIENT_DATA
    if before_value <= 0:
        if after_value <= 0:
            return IMPACT_NO_CHANGE
        return IMPACT_REGRESSED
    delta_ratio = (after_value - before_value) / before_value
    if delta_ratio <= -tolerance:
        return IMPACT_IMPROVED
    if delta_ratio >= tolerance:
        return IMPACT_REGRESSED
    return IMPACT_NO_CHANGE


def build_converted_task_description(improvement: Improvement) -> str:
    """Собирает полное описание задачи из IMP: сводка, проблема и предлагаемые изменения."""

    sections = [
        f"Предложение улучшения {improvement.id}",
        f"## Сводка\n{improvement.summary}",
        f"## Проблема\n{improvement.problem}",
    ]
    if improvement.proposed_change:
        sections.append(f"## Предлагаемые изменения\n{improvement.proposed_change}")
    if improvement.category:
        sections.append(f"Категория: `{improvement.category}`")
    return "\n\n".join(sections)


def _parsed_finding_uuids(improvement: Improvement) -> list[uuid.UUID]:
    ids: list[uuid.UUID] = []
    for raw in improvement.finding_ids or ():
        try:
            ids.append(uuid.UUID(str(raw)))
        except (TypeError, ValueError):
            continue
    return ids


async def _lock_improvement(session: AsyncSession, *, imp_id: uuid.UUID) -> Improvement:
    """Блокирует строку предложения `FOR UPDATE` для атомарного триажа/конвертации."""

    locked = (
        await session.execute(select(Improvement).where(Improvement.id == imp_id).with_for_update())
    ).scalar_one_or_none()
    if locked is None:
        raise NotFoundError("Предложение улучшения не найдено")
    return locked


async def _update_linked_findings_status(
    session: AsyncSession,
    *,
    improvement: Improvement,
    new_status: str,
) -> None:
    """Переводит открытые находки, привязанные к предложению, в `converted` или `dismissed`."""

    ids = _parsed_finding_uuids(improvement)
    if not ids:
        return
    await session.execute(
        update(CooFinding)
        .where(
            CooFinding.id.in_(ids),
            CooFinding.project_id == improvement.project_id,
            CooFinding.status == FINDING_OPEN,
        )
        .values(status=new_status)
    )


async def get_improvement(session: AsyncSession, *, imp_id: uuid.UUID) -> Improvement:
    improvement = (
        await session.execute(select(Improvement).where(Improvement.id == imp_id))
    ).scalar_one_or_none()
    if improvement is None:
        raise NotFoundError("Предложение улучшения не найдено")
    return improvement


async def load_improvement_findings(
    session: AsyncSession, *, improvement: Improvement
) -> list[CooFinding]:
    ids = _parsed_finding_uuids(improvement)
    if not ids:
        return []
    rows = list(
        (await session.execute(select(CooFinding).where(CooFinding.id.in_(ids)))).scalars().all()
    )
    return sorted(rows, key=lambda row: str(row.id))


async def decide_improvement(
    session: AsyncSession,
    *,
    improvement: Improvement,
    decision: str,
    comment: str | None,
    actor_id: uuid.UUID | None,
    now: datetime | None = None,
) -> Improvement:
    """Атомарное решение человека по предложению (`FOR UPDATE`): `accepted` или `rejected`."""

    if decision not in DECISIONS:
        raise CooValidationError(f"Решение должно быть одним из: {', '.join(DECISIONS)}")
    locked = await _lock_improvement(session, imp_id=improvement.id)
    if locked.status != IMP_PROPOSED:
        raise CooConflictError(
            "Решение по предложению уже принято",
            coo_code=ERROR_IMP_ALREADY_DECIDED,
        )
    moment = now or datetime.now(UTC)
    clean_comment = (comment or "").strip() or None
    locked.status = decision
    locked.decided_by = actor_id
    locked.decided_at = moment
    locked.decision_comment = clean_comment
    locked.updated_at = moment
    if decision == IMP_REJECTED:
        cooldown_days = get_settings().coo_imp_rejection_cooldown_days
        locked.cooldown_until = moment + timedelta(days=cooldown_days)
        await _update_linked_findings_status(
            session, improvement=locked, new_status=FINDING_DISMISSED
        )
    await publish(
        session,
        event_type=EVENT_IMP_DECIDED,
        payload={
            "entity_id": str(locked.id),
            "workspace_id": str(locked.workspace_id),
            "project_id": str(locked.project_id),
            "status": decision,
            "decision": decision,
            "decided_by": str(actor_id) if actor_id is not None else None,
            "comment_length": len(clean_comment or ""),
        },
        idempotency_key=f"imp:{locked.id}:decided",
        workspace_id=locked.workspace_id,
    )
    record_coo_improvement(status=decision)
    if locked.created_at is not None:
        waited = max((moment - locked.created_at).total_seconds(), 0.0)
        record_coo_improvement_decision(seconds=waited)
    return locked


async def convert_improvement(
    session: AsyncSession,
    *,
    improvement: Improvement,
    actor_id: uuid.UUID | None,
    now: datetime | None = None,
) -> Task:
    """Атомарно (`FOR UPDATE`) превращает IMP в задачу с `problem` и проверкой эффекта."""

    locked = await _lock_improvement(session, imp_id=improvement.id)
    if locked.status == IMP_CONVERTED:
        raise CooConflictError(
            "Предложение уже превращено в задачу",
            coo_code=ERROR_IMP_ALREADY_CONVERTED,
        )
    if locked.status != IMP_ACCEPTED:
        raise CooConflictError(
            "Превратить в задачу можно только принятое предложение",
            coo_code=ERROR_IMP_NOT_ACCEPTED,
        )
    moment = now or datetime.now(UTC)
    task = await create_task(
        session,
        workspace_id=locked.workspace_id,
        project_id=locked.project_id,
        title=locked.title,
        description=build_converted_task_description(locked),
        created_by=actor_id,
    )
    task.imp_id = locked.id
    locked.result_task_id = task.id
    locked.status = IMP_CONVERTED
    locked.impact_status = IMPACT_PENDING
    if locked.metric_snapshot_before is None:
        findings = await load_improvement_findings(session, improvement=locked)
        locked.metric_snapshot_before = build_metric_snapshot(findings, captured_at=moment)
    locked.updated_at = moment
    await _update_linked_findings_status(session, improvement=locked, new_status=FINDING_CONVERTED)
    await publish(
        session,
        event_type=EVENT_IMP_CONVERTED,
        payload={
            "entity_id": str(locked.id),
            "workspace_id": str(locked.workspace_id),
            "project_id": str(locked.project_id),
            "status": IMP_CONVERTED,
            "result_task_id": str(task.id),
        },
        idempotency_key=f"imp:{locked.id}:converted",
        workspace_id=locked.workspace_id,
    )
    record_coo_improvement(status=IMP_CONVERTED)
    return task


async def evaluate_improvement_impact(
    session: AsyncSession,
    *,
    improvement: Improvement,
    now: datetime | None = None,
    force: bool = False,
) -> Improvement:
    """Оценивает эффект внедрённого улучшения после завершения результирующей задачи (`done`)."""

    if improvement.status != IMP_CONVERTED or improvement.result_task_id is None:
        return improvement
    task = await session.get(Task, improvement.result_task_id)
    if task is None or task.status != TASK_DONE:
        return improvement

    moment = now or datetime.now(UTC)
    window_days = get_settings().coo_impact_window_days
    done_at = task.updated_at
    window_end = done_at + timedelta(days=window_days)
    if not force and moment < window_end:
        return improvement

    before: dict[str, Any] = dict(improvement.metric_snapshot_before or {})
    metric_key = before.get("metric_key") if isinstance(before.get("metric_key"), str) else None
    dimension = before.get("dimension") if isinstance(before.get("dimension"), str) else None
    before_raw = before.get("observed_value")
    before_value = float(before_raw) if isinstance(before_raw, int | float) else None

    series = await read_series(
        session,
        workspace_id=improvement.workspace_id,
        project_id=improvement.project_id,
        window_start=done_at,
        window_end=moment,
        metric_key=metric_key,
        now=moment,
    )
    matched = [
        item
        for item in series
        if metric_key is not None
        and item.metric_key == metric_key
        and (dimension is None or item.dimension in (dimension, ""))
    ]
    after_samples = sum(item.count for item in matched)
    after_value: float | None = None
    if matched:
        first = matched[0]
        if first.p90 is not None:
            after_value = first.p90
        elif first.p50 is not None:
            after_value = first.p50
        elif first.mean is not None:
            after_value = first.mean

    impact = classify_impact(
        before_value=before_value,
        after_value=after_value,
        after_samples=after_samples,
    )
    improvement.metric_snapshot_after = {
        "captured_at": moment.isoformat(),
        "metric_key": metric_key,
        "dimension": dimension,
        "observed_value": after_value,
        "p50": matched[0].p50 if matched else None,
        "p90": matched[0].p90 if matched else None,
        "mean": matched[0].mean if matched else None,
        "samples": after_samples,
    }
    improvement.impact_status = impact
    improvement.impact_checked_at = moment
    improvement.updated_at = moment
    await session.flush()
    return improvement


async def check_pending_impacts(
    session: AsyncSession,
    *,
    project_id: uuid.UUID | None = None,
    now: datetime | None = None,
) -> int:
    """Проверяет все сконвертированные предложения в статусе `impact_status='pending'`."""

    stmt = select(Improvement).where(
        Improvement.status == IMP_CONVERTED,
        Improvement.result_task_id.is_not(None),
        or_(Improvement.impact_status == IMPACT_PENDING, Improvement.impact_status.is_(None)),
    )
    if project_id is not None:
        stmt = stmt.where(Improvement.project_id == project_id)
    rows = list((await session.execute(stmt)).scalars().all())
    checked = 0
    for item in rows:
        previous = item.impact_status
        await evaluate_improvement_impact(session, improvement=item, now=now)
        if item.impact_status != previous and item.impact_status != IMPACT_PENDING:
            checked += 1
    return checked


async def list_improvements(
    session: AsyncSession,
    *,
    workspace_ids: Sequence[uuid.UUID],
    project_id: uuid.UUID | None = None,
    project_ids: Sequence[uuid.UUID] | None = None,
    status: str | None = None,
    limit: int = DEFAULT_IMPROVEMENTS_LIMIT,
    offset: int = 0,
) -> list[Improvement]:
    stmt = select(Improvement).where(Improvement.workspace_id.in_(list(workspace_ids)))
    if project_id is not None:
        stmt = stmt.where(Improvement.project_id == project_id)
    elif project_ids is not None:
        stmt = stmt.where(Improvement.project_id.in_(list(project_ids)))
    if status is not None:
        stmt = stmt.where(Improvement.status == status)
    stmt = stmt.order_by(Improvement.created_at.desc(), Improvement.id.desc())
    stmt = stmt.limit(limit).offset(offset)
    return list((await session.execute(stmt)).scalars().all())


async def list_task_improvements(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task_id: uuid.UUID,
) -> list[Improvement]:
    stmt = (
        select(Improvement)
        .where(
            Improvement.workspace_id == workspace_id,
            or_(Improvement.task_id == task_id, Improvement.result_task_id == task_id),
        )
        .order_by(Improvement.created_at.desc(), Improvement.id.desc())
    )
    return list((await session.execute(stmt)).scalars().all())
