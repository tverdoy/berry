"""Таблицы движка workflow Phase 5: планы, версии, прогоны и попытки нод.

Это таблицы состояния: план проверяется до записи, версия неизменяема, попытка хранит
lease, heartbeat и срок. Содержимое плана, значения payload попыток и описания изменений
плана хранятся здесь и не попадают в события, метрики и спаны (D2, D14).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.workflow.contracts import (
    ATTEMPT_ACTIVE_STATUSES,
    ATTEMPT_QUEUED,
    ATTEMPT_STATUSES,
    NODE_TYPES,
    OUTCOMES,
    RUN_ACTIVE_STATUSES,
    RUN_RUNNING,
    RUN_STATUSES,
    VERSION_ACTIVE,
    VERSION_PENDING_APPROVAL,
    VERSION_STATUSES,
)


def _in_clause(column: str, values: tuple[str, ...]) -> str:
    """Условие column IN (...) из набора допустимых значений контрактов движка."""

    literals = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({literals})"


class WorkflowPlan(Base):
    """План задачи: у задачи не больше одного плана, версии хранятся отдельно (D2, D7)."""

    __tablename__ = "workflow_plans"
    __table_args__ = (
        UniqueConstraint("task_id", name="uq_workflow_plans_task_id"),
        Index("ix_workflow_plans_workspace_id", "workspace_id"),
        Index("ix_workflow_plans_project_id", "project_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    task_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class WorkflowVersion(Base):
    """Версия плана: ноды, рёбра и лимиты в JSONB, неизменяема после создания (D2, D7).

    Частичный уникальный индекс не даёт создать вторую активную версию плана.
    Ссылка на подтверждение soft: вместе с `approvals.plan_version_id` она образовала бы
    цикл внешних ключей, который Alembic перестаёт сверять.
    """

    __tablename__ = "workflow_versions"
    __table_args__ = (
        CheckConstraint(_in_clause("status", VERSION_STATUSES), name="workflow_versions_status"),
        CheckConstraint("version >= 1", name="workflow_versions_version"),
        UniqueConstraint("plan_id", "version", name="uq_workflow_versions_plan_id"),
        Index(
            "uq_workflow_versions_active",
            "plan_id",
            unique=True,
            postgresql_where=text(_in_clause("status", (VERSION_ACTIVE,))),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    plan_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workflow_plans.id", ondelete="CASCADE"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=VERSION_PENDING_APPROVAL,
        server_default=VERSION_PENDING_APPROVAL,
    )
    # Ноды, рёбра и лимиты плана: содержимое в события, метрики и спаны не попадает.
    definition: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_by_step_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("task_steps.id", ondelete="SET NULL"), nullable=True
    )
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    approval_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    decided_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WorkflowRun(Base):
    """Прогон плана на задаче: версия, статус, текущая нода, счётчики и расход (D10, D12).

    Частичный уникальный индекс не даёт создать второй активный прогон задачи. Ссылка на
    текущую попытку soft: вместе с `node_attempts.run_id` она образовала бы цикл.
    """

    __tablename__ = "workflow_runs"
    __table_args__ = (
        CheckConstraint(_in_clause("status", RUN_STATUSES), name="workflow_runs_status"),
        CheckConstraint("iterations >= 0", name="workflow_runs_iterations"),
        CheckConstraint("rework_count >= 0", name="workflow_runs_rework_count"),
        CheckConstraint("spent_cost_usd >= 0", name="workflow_runs_spent_cost_usd"),
        CheckConstraint("spent_tokens >= 0", name="workflow_runs_spent_tokens"),
        Index(
            "uq_workflow_runs_active",
            "task_id",
            unique=True,
            postgresql_where=text(_in_clause("status", RUN_ACTIVE_STATUSES)),
        ),
        Index("ix_workflow_runs_workspace_id", "workspace_id"),
        Index("ix_workflow_runs_project_id", "project_id"),
        Index("ix_workflow_runs_plan_id", "plan_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    task_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    plan_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workflow_plans.id", ondelete="CASCADE"), nullable=False
    )
    version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workflow_versions.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=RUN_RUNNING, server_default=RUN_RUNNING
    )
    current_node_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    current_attempt_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    iterations: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    rework_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    spent_cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(14, 6), nullable=False, default=Decimal("0"), server_default="0"
    )
    spent_tokens: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    # Бюджет и лимиты прогона: план может только снизить лимиты настроек (D12).
    limits: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class NodeAttempt(Base):
    """Попытка ноды плана: номер, статус, исход, lease, heartbeat и срок (D8, D13).

    Частичный уникальный индекс не даёт создать вторую активную попытку прогона, а
    уникальность `(run_id, node_key, attempt)` обеспечивает идемпотентность создания.
    Ссылка на шаг задачи soft: вместе с `task_steps.attempt_id` она образовала бы цикл.
    """

    __tablename__ = "node_attempts"
    __table_args__ = (
        CheckConstraint(_in_clause("status", ATTEMPT_STATUSES), name="node_attempts_status"),
        CheckConstraint(_in_clause("node_type", NODE_TYPES), name="node_attempts_node_type"),
        CheckConstraint("attempt >= 1", name="node_attempts_attempt"),
        CheckConstraint(
            f"outcome IS NULL OR {_in_clause('outcome', OUTCOMES)}",
            name="node_attempts_outcome",
        ),
        UniqueConstraint("run_id", "node_key", "attempt", name="uq_node_attempts_run_id"),
        Index(
            "uq_node_attempts_active",
            "run_id",
            unique=True,
            postgresql_where=text(_in_clause("status", ATTEMPT_ACTIVE_STATUSES)),
        ),
        Index("ix_node_attempts_task_id", "task_id"),
        Index("ix_node_attempts_turn_id", "turn_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workflow_runs.id", ondelete="CASCADE"), nullable=False
    )
    task_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    step_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    node_key: Mapped[str] = mapped_column(String(64), nullable=False)
    node_type: Mapped[str] = mapped_column(String(32), nullable=False)
    # Роль ноды: заполняется только у ноды типа `agent`.
    role_key: Mapped[str | None] = mapped_column(String(32), nullable=True)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=ATTEMPT_QUEUED, server_default=ATTEMPT_QUEUED
    )
    outcome: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Значения payload в события не попадают: публикуется только размер (D14).
    input_payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    output_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_sessions.id", ondelete="SET NULL"), nullable=True
    )
    turn_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_turns.id", ondelete="SET NULL"), nullable=True
    )
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
