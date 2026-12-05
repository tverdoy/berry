"""Модели реестра провайдеров моделей и agent runtime."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base

PROVIDER_TYPES = ("openai_compatible", "anthropic")
CURRENCY_USD = "USD"
MAX_CHAIN_LENGTH = 5
SCOPE_WORKSPACE = "workspace"
SCOPE_PROJECT = "project"


class ModelProvider(Base):
    """Провайдер моделей workspace: тип, base URL и зашифрованный ключ.

    Ключ хранится только в зашифрованном виде (`encrypted_key`); `key_mask` — последние
    четыре символа для ответа API. Открытое значение не хранится, не логируется и не
    публикуется в событиях (D8).
    """

    __tablename__ = "model_providers"
    __table_args__ = (
        CheckConstraint("type IN ('openai_compatible', 'anthropic')", name="model_providers_type"),
        UniqueConstraint("workspace_id", "name", name="uq_model_providers_workspace_id"),
        Index("ix_model_providers_workspace_id", "workspace_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    type: Mapped[str] = mapped_column(String(32), nullable=False)
    base_url: Mapped[str] = mapped_column(String(512), nullable=False)
    encrypted_key: Mapped[str] = mapped_column(Text, nullable=False)
    key_mask: Mapped[str] = mapped_column(String(32), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ProviderModel(Base):
    """Модель провайдера: идентификатор для API, capability-флаги, окно и цены.

    Цены задаются за миллион токенов и необязательны: без цен ход сохраняет токены,
    но не стоимость. Валюта фиксирована — USD.
    """

    __tablename__ = "provider_models"
    __table_args__ = (
        CheckConstraint("currency = 'USD'", name="provider_models_currency"),
        CheckConstraint("context_window > 0", name="provider_models_context_window"),
        CheckConstraint("max_output_tokens > 0", name="provider_models_max_output_tokens"),
        UniqueConstraint("provider_id", "model_id", name="uq_provider_models_provider_id"),
        Index("ix_provider_models_provider_id", "provider_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    provider_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("model_providers.id", ondelete="CASCADE"), nullable=False
    )
    model_id: Mapped[str] = mapped_column(String(128), nullable=False)
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)
    supports_streaming: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    supports_tools: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    supports_images: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    supports_prompt_caching: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    context_window: Mapped[int] = mapped_column(Integer, nullable=False)
    max_output_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    input_price_per_million: Mapped[Decimal | None] = mapped_column(Numeric(14, 6), nullable=True)
    output_price_per_million: Mapped[Decimal | None] = mapped_column(Numeric(14, 6), nullable=True)
    cached_price_per_million: Mapped[Decimal | None] = mapped_column(Numeric(14, 6), nullable=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default=CURRENCY_USD)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ModelAssignment(Base):
    """Назначение цепочки моделей: на workspace или на отдельный project.

    Назначение проекта переопределяет назначение workspace; при его отсутствии ходы
    проекта используют цепочку workspace (D6).
    """

    __tablename__ = "model_assignments"
    __table_args__ = (
        CheckConstraint(
            "(project_id IS NULL) = (scope = 'workspace')", name="model_assignments_scope"
        ),
        Index(
            "uq_model_assignments_workspace",
            "workspace_id",
            unique=True,
            postgresql_where=text("project_id IS NULL"),
        ),
        Index(
            "uq_model_assignments_project",
            "project_id",
            unique=True,
            postgresql_where=text("project_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=True
    )
    scope: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ModelAssignmentTarget(Base):
    """Позиция модели в fallback-цепочке назначения: от 1 до 5 моделей."""

    __tablename__ = "model_assignment_targets"
    __table_args__ = (
        CheckConstraint(
            "position >= 1 AND position <= 5", name="model_assignment_targets_position"
        ),
        UniqueConstraint(
            "assignment_id", "model_id", name="uq_model_assignment_targets_assignment_id"
        ),
        Index("ix_model_assignment_targets_model_id", "model_id"),
    )

    assignment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("model_assignments.id", ondelete="CASCADE"),
        primary_key=True,
    )
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    model_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("provider_models.id"), nullable=False
    )
