"""Таблицы слоя COO / Engineering Ops: наблюдения, корзины, анализы, находки и IMP (v2, D12).

`coo_observations` — компактная таблица фактов проекции журнала (без текстов задач и секретов)
для точных перцентилей `p50`/`p90` с 1-го дня. `coo_metric_buckets` сохраняется в схеме
по контракту expand/contract. Анализы, находки и IMP — состояние.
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
    IMP_CATEGORIES,
    IMP_OPEN_STATUSES,
    IMP_PROPOSED,
    IMP_STATUSES,
    IMPACT_STATUSES,
    OBSERVATION_KINDS,
    SEVERITIES,
    SUBJECT_TYPES,
    TRIGGERS,
)
from app.core.db import Base


def _in_clause(column: str, values: tuple[str, ...]) -> str:
    """Условие column IN (...) из набора допустимых значений контрактов COO."""

    literals = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({literals})"


class CooObservation(Base):
    """Компактный факт телеметрии из журнала событий (`metrics` + `audit`) для точных p50/p90."""

    __tablename__ = "coo_observations"
    __table_args__ = (
        CheckConstraint(_in_clause("kind", OBSERVATION_KINDS), name="coo_observations_kind"),
        UniqueConstraint("event_seq", "kind", name="uq_coo_observations_event_kind"),
        Index("ix_coo_observations_project_time", "project_id", "occurred_at"),
        Index("ix_coo_observations_project_kind_time", "project_id", "kind", "occurred_at"),
        Index("ix_coo_observations_task", "task_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    event_seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    event_txid: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    task_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    role_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    node_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    node_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    model_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    outcome: Mapped[str | None] = mapped_column(String(32), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    wait_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    active_duration_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    wall_duration_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)


class CooMetricBucket(Base):
    """Устаревающая суточная корзина метрики (сохраняется по expand/contract)."""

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
    bucket_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    metric_key: Mapped[str] = mapped_column(String(64), nullable=False)
    dimension: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sum_value: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    histogram: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class CooAnalysis(Base):
    """Анализ проекта за окно: асинхронный цикл с привязкой к сессии/ходу (v2, D12)."""

    __tablename__ = "coo_analyses"
    __table_args__ = (
        CheckConstraint(_in_clause("status", ANALYSIS_STATUSES), name="coo_analyses_status"),
        CheckConstraint(_in_clause("trigger", TRIGGERS), name="coo_analyses_trigger"),
        CheckConstraint(
            f"consistency IS NULL OR {_in_clause('consistency', CONSISTENCIES)}",
            name="coo_analyses_consistency",
        ),
        UniqueConstraint(
            "project_id", "window_start", "window_end", name="uq_coo_analyses_project_window"
        ),
        Index("ix_coo_analyses_project_started", "project_id", "started_at"),
        Index("ix_coo_analyses_turn_id", "turn_id"),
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
    session_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    turn_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class CooFinding(Base):
    """Находка правила: частичная уникальность только среди `open` с измерением (v2, D12)."""

    __tablename__ = "coo_findings"
    __table_args__ = (
        CheckConstraint(_in_clause("kind", FINDING_KINDS), name="coo_findings_kind"),
        CheckConstraint(_in_clause("severity", SEVERITIES), name="coo_findings_severity"),
        CheckConstraint(_in_clause("status", FINDING_STATUSES), name="coo_findings_status"),
        CheckConstraint(
            _in_clause("subject_type", SUBJECT_TYPES), name="coo_findings_subject_type"
        ),
        # Уникальность ограничивается только открытыми находками (`WHERE status = 'open'`)
        # и включает `dimension` (`error_code`/`role_key`), поэтому после закрытия находки
        # повторное возникновение аномалии создаст новую запись вместо вечного подавления.
        Index(
            "uq_coo_findings_open",
            "project_id",
            "kind",
            "subject_type",
            "subject_id",
            "metric_key",
            "dimension",
            unique=True,
            postgresql_nulls_not_distinct=True,
            postgresql_where=text("status = 'open'"),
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
    dimension: Mapped[str | None] = mapped_column(String(128), nullable=True)
    observed_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    baseline_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    threshold: Mapped[float | None] = mapped_column(Float, nullable=True)
    evidence: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    tentative: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    detected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Improvement(Base):
    """Предложение улучшения (IMP): доказательства, cooldown и проверка эффекта (v2, D12)."""

    __tablename__ = "improvements"
    __table_args__ = (
        CheckConstraint(_in_clause("status", IMP_STATUSES), name="improvements_status"),
        CheckConstraint(_in_clause("severity", SEVERITIES), name="improvements_severity"),
        CheckConstraint(
            f"category IS NULL OR {_in_clause('category', IMP_CATEGORIES)}",
            name="improvements_category",
        ),
        CheckConstraint(
            f"impact_status IS NULL OR {_in_clause('impact_status', IMPACT_STATUSES)}",
            name="improvements_impact_status",
        ),
        Index(
            "uq_improvements_open_topic",
            "project_id",
            "title",
            unique=True,
            postgresql_where=text(_in_clause("status", IMP_OPEN_STATUSES)),
        ),
        Index("ix_improvements_project_status", "project_id", "status"),
        Index("ix_improvements_project_dedup", "project_id", "dedup_key"),
        Index("ix_improvements_task_id", "task_id"),
        Index("ix_improvements_result_task_id", "result_task_id"),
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
    category: Mapped[str | None] = mapped_column(String(32), nullable=True)
    proposed_change: Mapped[str | None] = mapped_column(Text, nullable=True)
    dedup_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    cooldown_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    metric_snapshot_before: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    metric_snapshot_after: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    impact_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    impact_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=IMP_PROPOSED)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    finding_ids: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    evidence: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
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
