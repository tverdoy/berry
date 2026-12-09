"""Модели event log, таблицы идемпотентности, проекций и их снапшотов (v2, D10)."""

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
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.db_types import XID8

GLOBAL_WORKSPACE_KEY = "global"
GLOBAL_WORKSPACE_SENTINEL = uuid.UUID("00000000-0000-0000-0000-000000000000")


class Event(Base):
    """Запись 2-уровневого партиционированного append-only журнала.

    Упорядочивание чтения, проекций и SSE идёт строго по составному ключу `(txid, seq)`:
    глобальной advisory-блокировки нет, а идемпотентность гарантируется непартиционированной
    таблицей `event_idempotency`. `workspace_id` пуст только у глобальных типов доступа.
    """

    __tablename__ = "events"
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012 - атрибут DeclarativeBase SQLAlchemy
    __table_args__ = (
        CheckConstraint("actor_type IN ('user', 'agent', 'system')", name="events_actor_type"),
        CheckConstraint(
            "retention_class IN ('default', 'audit', 'metrics')", name="events_retention_class"
        ),
        Index("ix_events_id", "id"),
        Index("ix_events_txid_seq", "txid", "seq"),
        Index("ix_events_workspace_txid_seq", "workspace_id", "txid", "seq"),
        Index("ix_events_workspace_type_txid_seq", "workspace_id", "type", "txid", "seq"),
        Index("ix_events_project_txid_seq", "project_id", "txid", "seq"),
        Index("ix_events_task_txid_seq", "task_id", "txid", "seq"),
        Index("ix_events_occurred_at", "occurred_at"),
        Index("ix_events_correlation_id", "correlation_id"),
        Index("ix_events_retention", "retention_class", "occurred_at"),
        {"postgresql_partition_by": "LIST (retention_class)"},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, default=uuid.uuid4)
    seq: Mapped[int] = mapped_column(
        BigInteger,
        Identity(start=1, increment=1, always=False),
        primary_key=True,
        nullable=False,
    )
    txid: Mapped[int] = mapped_column(
        XID8(), nullable=False, server_default=text("pg_current_xact_id()")
    )
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), primary_key=True, nullable=False, server_default=func.now()
    )
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    project_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    task_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    actor_type: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    type: Mapped[str] = mapped_column(String(128), nullable=False)
    schema_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    correlation_id: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    retention_class: Mapped[str] = mapped_column(
        String(16), primary_key=True, nullable=False, default="default", server_default="default"
    )
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


# Индекс по сущности из payload: обслуживает read_entity_history в порядке (txid, seq).
Index(
    "ix_events_entity",
    text("jsonb_extract_path_text(payload, VARIADIC ARRAY['entity_type'::text])"),
    text("jsonb_extract_path_text(payload, VARIADIC ARRAY['entity_id'::text])"),
    Event.txid,
    Event.seq,
)


class EventIdempotency(Base):
    """Непартиционированный реестр ключей идемпотентности (блокировка ровно одного ключа)."""

    __tablename__ = "event_idempotency"
    __table_args__ = (Index("ix_event_idempotency_retention", "retention_class", "occurred_at"),)

    workspace_key: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    event_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    event_seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    retention_class: Mapped[str] = mapped_column(String(16), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ProjectionCheckpoint(Base):
    """Позиция проекции в журнале: последний курсор `(last_txid, last_seq)`."""

    __tablename__ = "projection_checkpoints"

    name: Mapped[str] = mapped_column(String(128), primary_key=True)
    last_txid: Mapped[int] = mapped_column(
        XID8(), nullable=False, default=0, server_default=text("'0'::xid8")
    )
    last_seq: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ProjectionSnapshot(Base):
    """Снапшот состояния проекции: база `(base_txid, base_seq)` для пересборки после удержания."""

    __tablename__ = "projection_snapshots"

    name: Mapped[str] = mapped_column(String(128), primary_key=True)
    base_txid: Mapped[int] = mapped_column(
        XID8(), nullable=False, default=0, server_default=text("'0'::xid8")
    )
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
