"""Модели event log, проекций и их снапшотов."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Identity,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base

GLOBAL_WORKSPACE_KEY = "global"


class Event(Base):
    """Запись append-only журнала.

    `seq` назначается при вставке под advisory-блокировкой, поэтому порядок `seq`
    совпадает с порядком коммитов. `workspace_id` пуст только у глобальных типов доступа.
    """

    __tablename__ = "events"
    __table_args__ = (
        CheckConstraint("actor_type IN ('user', 'agent', 'system')", name="events_actor_type"),
        CheckConstraint(
            "retention_class IN ('default', 'audit', 'metrics')", name="events_retention_class"
        ),
        UniqueConstraint("seq", name="uq_events_seq"),
        Index(
            "uq_events_idempotency",
            "workspace_id",
            "idempotency_key",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
        Index("ix_events_workspace_seq", "workspace_id", "seq"),
        Index("ix_events_workspace_type_seq", "workspace_id", "type", "seq"),
        Index("ix_events_occurred_at", "occurred_at"),
        Index("ix_events_correlation_id", "correlation_id"),
        Index("ix_events_retention", "retention_class", "occurred_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    seq: Mapped[int] = mapped_column(
        BigInteger, Identity(start=1, increment=1, always=True), nullable=False
    )
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    actor_type: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    type: Mapped[str] = mapped_column(String(128), nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    correlation_id: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    retention_class: Mapped[str] = mapped_column(String(16), nullable=False, default="default")
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


# Индекс по сущности из payload: обслуживает read_entity_history (миграция 0002_event_log).
# Выражение объявлено в нормализованной Postgres форме (VARIADIC ARRAY): при двухаргументном
# вызове alembic check видит расхождение и следующий autogenerate удалил бы индекс.
Index(
    "ix_events_entity",
    text("jsonb_extract_path_text(payload, VARIADIC ARRAY['entity_type'::text])"),
    text("jsonb_extract_path_text(payload, VARIADIC ARRAY['entity_id'::text])"),
    Event.seq,
)


class ProjectionCheckpoint(Base):
    """Позиция проекции в журнале: последний применённый `seq`."""

    __tablename__ = "projection_checkpoints"

    name: Mapped[str] = mapped_column(String(128), primary_key=True)
    last_seq: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ProjectionSnapshot(Base):
    """Снапшот состояния проекции: база, от которой её можно пересобрать после удержания."""

    __tablename__ = "projection_snapshots"

    name: Mapped[str] = mapped_column(String(128), primary_key=True)
    base_seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    state: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class WorkspaceActivity(Base):
    """Read-модель активности: счётчики событий по workspace и типу."""

    __tablename__ = "workspace_activity"

    workspace_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    event_type: Mapped[str] = mapped_column(String(128), primary_key=True)
    event_count: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    last_seq: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    last_occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
