"""Запись находок COO: частичная уникальность открытых находок и измерение в ключе (v2, D12).

Находка хранит вид, серьёзность, объект, метрику, измерение (`dimension`), наблюдаемое и
базовое значение, порог и доказательства из чисел и идентификаторов. Уникальность ограничена
статусом `open` (`uq_coo_findings_open WHERE status = 'open'`), поэтому после перевода прежней
находки в `converted` или `dismissed` повторное возникновение аномалии создаёт новую находку.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.coo.contracts import (
    CONSISTENCY_CURRENT,
    FINDING_OPEN,
    REASON_PROJECTION_LAGGED,
)
from app.coo.detection import DetectedFinding
from app.coo.events import COO_FINDING_DETECTED
from app.coo.models import CooFinding
from app.core.config import get_settings
from app.core.context import Actor
from app.core.errors import ValidationError
from app.events.publisher import publish

ALLOWED_EVIDENCE_KEYS = frozenset(
    {
        "attempt_id",
        "base_seq",
        "baseline_samples",
        "consistency",
        "dimension",
        "error_code",
        "expires_at",
        "failures",
        "idle_seconds",
        "lag_events",
        "last_event_at",
        "lease_expires_at",
        "limit_seconds",
        "median",
        "metric_key",
        "observed_value",
        "overdue_seconds",
        "rule",
        "samples",
        "share",
        "status",
        "subject_id",
        "task_id",
        "threshold",
        "total_failures",
        "window_end",
        "window_start",
    }
)

ALLOWED_CODE_KEYS = frozenset(
    {
        "consistency",
        "dimension",
        "error_code",
        "metric_key",
        "rule",
        "status",
        "subject_id",
        "task_id",
    }
)

ALLOWED_TIME_KEYS = frozenset(
    {"expires_at", "last_event_at", "lease_expires_at", "window_end", "window_start"}
)


@dataclass(frozen=True, slots=True)
class RecordedFinding:
    """Результат записи находки: сама находка и признак, что она создана."""

    finding: CooFinding
    created: bool


def validate_evidence(evidence: Mapping[str, Any]) -> dict[str, Any]:
    """Проверяет доказательства находки: только разрешённые ключи и безопасные типы."""

    validated: dict[str, Any] = {}
    for key, value in evidence.items():
        if key not in ALLOWED_EVIDENCE_KEYS:
            raise ValidationError(f"Недопустимое поле доказательства: {key}")
        if value is None or isinstance(value, bool | int | float):
            validated[key] = value
            continue
        if isinstance(value, str):
            if key in ALLOWED_CODE_KEYS or key in ALLOWED_TIME_KEYS:
                validated[key] = value
                continue
            raise ValidationError(f"Доказательство {key} не должно содержать текст")
        raise ValidationError(f"Недопустимое значение доказательства: {key}")
    return validated


async def record_finding(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    analysis_id: uuid.UUID,
    detection: DetectedFinding,
    evidence: Mapping[str, Any] | None = None,
    consistency: str = CONSISTENCY_CURRENT,
    base_seq: int | None = None,
    lag_events: int | None = None,
    max_lag_events: int | None = None,
    actor: Actor | None = None,
) -> RecordedFinding:
    """Записывает находку и публикует `coo.finding_detected` в той же транзакции.

    Дубликаты отсекаются только среди открытых находок (`status = 'open'`) с учётом
    измерения (`dimension`). После закрытия находки новая аномалия создаёт новую запись.
    """

    payload_evidence = validate_evidence(evidence or detection.evidence)
    limit = max_lag_events
    if limit is None:
        limit = get_settings().coo_max_lag_events
    tentative = lag_events is not None and lag_events > limit
    if tentative:
        payload_evidence["consistency"] = consistency
        payload_evidence["rule"] = REASON_PROJECTION_LAGGED
        if base_seq is not None:
            payload_evidence["base_seq"] = base_seq
        payload_evidence["lag_events"] = lag_events

    finding = CooFinding(
        workspace_id=workspace_id,
        project_id=project_id,
        analysis_id=analysis_id,
        kind=detection.kind,
        severity=detection.severity,
        status=FINDING_OPEN,
        subject_type=detection.subject_type,
        subject_id=detection.subject_id,
        task_id=detection.task_id,
        run_id=detection.run_id,
        metric_key=detection.metric_key,
        dimension=detection.dimension,
        observed_value=detection.observed_value,
        baseline_value=detection.baseline_value,
        threshold=detection.threshold,
        evidence=payload_evidence,
        tentative=tentative,
    )
    try:
        async with session.begin_nested():
            session.add(finding)
            await session.flush()
    except IntegrityError:
        existing = await _find_existing_open(
            session,
            project_id=project_id,
            kind=detection.kind,
            subject_type=detection.subject_type,
            subject_id=detection.subject_id,
            metric_key=detection.metric_key,
            dimension=detection.dimension,
        )
        if existing is None:
            raise
        return RecordedFinding(finding=existing, created=False)

    await publish(
        session,
        event_type=COO_FINDING_DETECTED,
        payload={
            "entity_id": str(finding.id),
            "workspace_id": str(workspace_id),
            "project_id": str(project_id),
            "analysis_id": str(analysis_id),
            "kind": finding.kind,
            "severity": finding.severity,
            "subject_type": finding.subject_type,
            "subject_id": finding.subject_id,
            "task_id": str(finding.task_id) if finding.task_id is not None else None,
            "run_id": str(finding.run_id) if finding.run_id is not None else None,
            "metric_key": finding.metric_key,
            "observed_value": finding.observed_value,
            "baseline_value": finding.baseline_value,
            "threshold": finding.threshold,
            "tentative": finding.tentative,
        },
        idempotency_key=f"coo_finding:{finding.id}:detected",
        workspace_id=workspace_id,
        actor=actor,
    )
    return RecordedFinding(finding=finding, created=True)


async def _find_existing_open(
    session: AsyncSession,
    *,
    project_id: uuid.UUID,
    kind: str,
    subject_type: str,
    subject_id: str,
    metric_key: str | None,
    dimension: str | None,
) -> CooFinding | None:
    """Находит уже открытую находку по правилу, объекту, метрике и измерению."""

    metric_clause = (
        CooFinding.metric_key.is_(None)
        if metric_key is None
        else CooFinding.metric_key == metric_key
    )
    dim_clause = (
        CooFinding.dimension.is_(None) if dimension is None else CooFinding.dimension == dimension
    )
    stmt = select(CooFinding).where(
        CooFinding.project_id == project_id,
        CooFinding.kind == kind,
        CooFinding.subject_type == subject_type,
        CooFinding.subject_id == subject_id,
        CooFinding.status == FINDING_OPEN,
        metric_clause,
        dim_clause,
    )
    return (await session.execute(stmt)).scalars().first()


async def list_findings(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    kind: str | None = None,
    severity: str | None = None,
    status: str | None = None,
    limit: int = 200,
    offset: int = 0,
) -> list[CooFinding]:
    """Находки проекта с фильтрами по виду, серьёзности и статусу."""

    stmt = select(CooFinding).where(
        CooFinding.workspace_id == workspace_id,
        CooFinding.project_id == project_id,
    )
    if kind is not None:
        stmt = stmt.where(CooFinding.kind == kind)
    if severity is not None:
        stmt = stmt.where(CooFinding.severity == severity)
    if status is not None:
        stmt = stmt.where(CooFinding.status == status)
    stmt = stmt.order_by(CooFinding.detected_at.desc(), CooFinding.id).limit(limit).offset(offset)
    return list((await session.execute(stmt)).scalars().all())
