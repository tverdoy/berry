"""Таблицы слоя COO: корзины метрик, анализы, находки и предложения улучшения.

Корзины метрик — read-модель журнала (D3); анализы, находки и IMP — состояние.
Тексты названия, сводки, описания проблемы и комментария решения хранятся здесь и не попадают
в события, метрики и спаны (D7). Ссылки на задачи, прогоны и сессии намеренно soft: слой офиса
не импортирует слой COO, а внешние ключи между слоями не сверяются Alembic.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.coo.contracts import (
    ANALYSIS_STATUSES,
    CONSISTENCIES,
    FINDING_KINDS,
    FINDING_OPEN,
    FINDING_STATUSES,
    IMP_OPEN_STATUSES,
    IMP_PROPOSED,
    IMP_STATUSES,
    SEVERITIES,
    SUBJECT_TYPES,
    TRIGGERS,
)
from app.core.db import Base


def _in_clause(column: str, values: tuple[str, ...]) -> str:
    """Условие column IN (...) из набора допустимых значений контрактов COO."""

    literals = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({literals})"


class CooMetricBucket(Base):
    """Суточная корзина метрики по разрезу: число наблюдений, сумма и гистограмма (D3)."""

    __tablename__ = "coo_metric_buckets"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "project_id",
            "bucket_start",
            "metric_key",
            "dimension",
            name="uq_coo_metric_buckets_key",
        ),
        Index("ix_coo_metric_buckets_project_bucket", "project_id", "bucket_start"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    # Начало суток UTC: окно метрики — полностью завершённые сутки.
    bucket_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    metric_key: Mapped[str] = mapped_column(String(64), nullable=False)
    # Разрез метрики: тип ноды, роль, вид ожидания, код отказа или пустая строка.
    dimension: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sum_value: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    # Гистограмма длительностей с фиксированными границами: {"bounds": [...], "counts": [...]}.
    histogram: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class CooAnalysis(Base):
    """Анализ проекта за окно: один на пару «проект и окно» (D11)."""

    __tablename__ = "coo_analyses"
    __table_args__ = (
        CheckConstraint(_in_clause("status", ANALYSIS_STATUSES), name="coo_analyses_status"),
        CheckConstraint(_in_clause("trigger", TRIGGERS), name="coo_analyses_trigger"),
        # Значение появляется после завершения анализа, поэтому столбец пустой до тех пор.
        CheckConstraint(
            f"consistency IS NULL OR {_in_clause('consistency', CONSISTENCIES)}",
            name="coo_analyses_consistency",
        ),
        UniqueConstraint(
            "project_id", "window_start", "window_end", name="uq_coo_analyses_project_window"
        ),
        Index("ix_coo_analyses_project_started", "project_id", "started_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    window_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    findings_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    consistency: Mapped[str | None] = mapped_column(String(16), nullable=True)
    base_seq: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    trigger: Mapped[str] = mapped_column(String(16), nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class CooFinding(Base):
    """Находка правила: объект, метрика, наблюдаемое и базовое значение, порог (D6)."""

    __tablename__ = "coo_findings"
    __table_args__ = (
        CheckConstraint(_in_clause("kind", FINDING_KINDS), name="coo_findings_kind"),
        CheckConstraint(_in_clause("severity", SEVERITIES), name="coo_findings_severity"),
        CheckConstraint(_in_clause("status", FINDING_STATUSES), name="coo_findings_status"),
        CheckConstraint(
            _in_clause("subject_type", SUBJECT_TYPES), name="coo_findings_subject_type"
        ),
        # Повторное срабатывание того же правила на том же объекте не создаёт вторую находку;
        # NULLS NOT DISTINCT нужен, чтобы находка без метрики тоже не дублировалась.
        Index(
            "uq_coo_findings_rule_subject",
            "project_id",
            "kind",
            "subject_type",
            "subject_id",
            "metric_key",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
        Index("ix_coo_findings_project_status", "project_id", "status"),
        Index("ix_coo_findings_analysis_id", "analysis_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    analysis_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("coo_analyses.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=FINDING_OPEN)
    subject_type: Mapped[str] = mapped_column(String(32), nullable=False)
    subject_id: Mapped[str] = mapped_column(String(128), nullable=False)
    task_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    metric_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    observed_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    baseline_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    threshold: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Только идентификаторы, числа, пороги, окно, base_seq и consistency (D7).
    evidence: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    tentative: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    detected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Improvement(Base):
    """Предложение улучшения: тексты в состоянии, доказательства из чисел системы (D7, D13)."""

    __tablename__ = "improvements"
    __table_args__ = (
        CheckConstraint(_in_clause("status", IMP_STATUSES), name="improvements_status"),
        CheckConstraint(_in_clause("severity", SEVERITIES), name="improvements_severity"),
        # Пока предложение открыто, второе на ту же тему проекта не создаётся.
        Index(
            "uq_improvements_open_topic",
            "project_id",
            "title",
            unique=True,
            postgresql_where=text(_in_clause("status", IMP_OPEN_STATUSES)),
        ),
        Index("ix_improvements_project_status", "project_id", "status"),
        Index("ix_improvements_task_id", "task_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    problem: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=IMP_PROPOSED)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    finding_ids: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    # Только идентификаторы, числа, пороги, окно, base_seq и consistency (D7).
    evidence: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    # Soft-ссылки на задачи: слой офиса не импортирует слой COO.
    task_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    result_task_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    created_by_session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    decided_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
