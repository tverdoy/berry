"""Модели реестра провайдеров моделей и agent runtime."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base

PROVIDER_TYPES = ("openai_compatible", "anthropic")
CURRENCY_USD = "USD"
MAX_CHAIN_LENGTH = 5
SCOPE_WORKSPACE = "workspace"
SCOPE_PROJECT = "project"
# Назначение на роль проекта: уточняет назначение проекта и workspace (D8).
SCOPE_ROLE = "role"

SESSION_ACTIVE = "active"
SESSION_ARCHIVED = "archived"
# Вид сессии: основная или дочерняя сессия саб-агента (D9).
SESSION_KIND_MAIN = "main"
SESSION_KIND_SUBAGENT = "subagent"
# Сессия роли офиса: шаг задачи исполняется в собственной сессии (D4).
SESSION_KIND_ROLE = "role"
SESSION_KINDS = (SESSION_KIND_MAIN, SESSION_KIND_SUBAGENT, SESSION_KIND_ROLE)
# Ограничение вида сессии собирается из списка видов: набор один.
SESSION_KIND_CHECK = "kind IN (" + ", ".join(f"'{value}'" for value in SESSION_KINDS) + ")"
# Режим работы основной сессии проекта: координатор или парная разработка (v2, D1).
ASSISTANT_MODE_COORDINATOR = "coordinator"
ASSISTANT_MODE_PAIR = "pair"
ASSISTANT_MODES = (ASSISTANT_MODE_COORDINATOR, ASSISTANT_MODE_PAIR)
ASSISTANT_MODE_CHECK = (
    "assistant_mode IN (" + ", ".join(f"'{value}'" for value in ASSISTANT_MODES) + ")"
)
MESSAGE_ROLE_USER = "user"
MESSAGE_ROLE_ASSISTANT = "assistant"
MESSAGE_ROLE_SUMMARY = "summary"
# Результаты вызовов тулзов приходят в контекст сообщением роли tool (D2).
MESSAGE_ROLE_TOOL = "tool"
TURN_QUEUED = "queued"
TURN_RUNNING = "running"
TURN_WAITING_HUMAN = "waiting_human"
TURN_SUCCEEDED = "succeeded"
TURN_FAILED = "failed"
TURN_CANCELLED = "cancelled"
STREAM_TURN_STARTED = "turn_started"
STREAM_DELTA = "delta"
STREAM_THINKING_DELTA = "thinking_delta"
STREAM_TURN_WAITING_HUMAN = "turn_waiting_human"
STREAM_TURN_COMPLETED = "turn_completed"
STREAM_TURN_FAILED = "turn_failed"
STREAM_TURN_CANCELLED = "turn_cancelled"
# Типы событий потока Phase 3: вызовы тулзов, подтверждения и саб-агенты (D11).
STREAM_TOOL_CALL_STARTED = "tool_call_started"
STREAM_TOOL_CALL_COMPLETED = "tool_call_completed"
STREAM_APPROVAL_REQUESTED = "approval_requested"
STREAM_APPROVAL_RESOLVED = "approval_resolved"
STREAM_SUBAGENT_STARTED = "subagent_started"
STREAM_SUBAGENT_COMPLETED = "subagent_completed"
# Типы событий потока Phase 4: вопрос человеку, ответ на него и открытие поверхности (D11).
STREAM_QUESTION_ASKED = "question_asked"
STREAM_QUESTION_ANSWERED = "question_answered"
STREAM_SURFACE_OPEN = "surface_open"
# Потоковый вывод команд песочницы v2 (D7).
STREAM_TOOL_OUTPUT_CHUNK = "tool_output_chunk"
STREAM_EVENT_TYPES = (
    STREAM_TURN_STARTED,
    STREAM_DELTA,
    STREAM_TURN_COMPLETED,
    STREAM_TURN_FAILED,
    STREAM_TURN_CANCELLED,
    STREAM_TOOL_CALL_STARTED,
    STREAM_TOOL_CALL_COMPLETED,
    STREAM_APPROVAL_REQUESTED,
    STREAM_APPROVAL_RESOLVED,
    STREAM_SUBAGENT_STARTED,
    STREAM_SUBAGENT_COMPLETED,
    STREAM_QUESTION_ASKED,
    STREAM_QUESTION_ANSWERED,
    STREAM_SURFACE_OPEN,
    STREAM_TOOL_OUTPUT_CHUNK,
    STREAM_THINKING_DELTA,
    STREAM_TURN_WAITING_HUMAN,
)
# Ограничение типа события потока собирается из списка типов: набор один.
STREAM_EVENT_TYPE_CHECK = (
    "type IN (" + ", ".join(f"'{value}'" for value in STREAM_EVENT_TYPES) + ")"
)
USAGE_PURPOSE_TURN = "turn"
USAGE_PURPOSE_COMPACTION = "compaction"
# Расход саб-агента пишется в родительскую сессию (D9).
USAGE_PURPOSE_SUBAGENT = "subagent"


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
    # Опциональный прокси провайдера: полный URL зашифрован (v2.<kid>), наружу идёт только маска.
    encrypted_proxy_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    proxy_url_mask: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # Пользовательские HTTP-заголовки провайдера (v2, D8; без глобального x-opencode-session).
    extra_headers: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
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
    supports_extended_thinking: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    supports_stream_options: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    supports_temperature: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    max_tokens_param: Mapped[str] = mapped_column(
        String(32), nullable=False, default="max_tokens", server_default="max_tokens"
    )
    context_window: Mapped[int] = mapped_column(Integer, nullable=False)
    max_output_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    input_price_per_million: Mapped[Decimal | None] = mapped_column(Numeric(14, 6), nullable=True)
    output_price_per_million: Mapped[Decimal | None] = mapped_column(Numeric(14, 6), nullable=True)
    cached_price_per_million: Mapped[Decimal | None] = mapped_column(Numeric(14, 6), nullable=True)
    cache_creation_price_per_million: Mapped[Decimal | None] = mapped_column(
        Numeric(14, 6), nullable=True
    )
    reasoning_price_per_million: Mapped[Decimal | None] = mapped_column(
        Numeric(14, 6), nullable=True
    )
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default=CURRENCY_USD)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ModelAssignment(Base):
    """Назначение цепочки моделей: на workspace, на project или на роль проекта.

    Назначение проекта переопределяет назначение workspace; назначение роли проекта
    переопределяет назначение проекта. Роль без назначения откатывается к проекту,
    затем к workspace (D6, D8).
    """

    __tablename__ = "model_assignments"
    __table_args__ = (
        CheckConstraint(
            "scope IN ('workspace', 'project', 'role')"
            " AND (project_id IS NULL) = (scope = 'workspace')"
            " AND (role_key IS NOT NULL) = (scope = 'role')",
            name="model_assignments_scope",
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
            postgresql_where=text("project_id IS NOT NULL AND role_key IS NULL"),
        ),
        Index(
            "uq_model_assignments_role",
            "project_id",
            "role_key",
            unique=True,
            postgresql_where=text("role_key IS NOT NULL"),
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
    # Ключ роли офиса: заполняется только при scope = role (D8).
    role_key: Mapped[str | None] = mapped_column(String(32), nullable=True)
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


class AgentSession(Base):
    """Сессия агента в проекте: общая для участников проекта.

    Вид сессии: `main` — диалог участника, `subagent` — дочерняя сессия саб-агента,
    `role` — сессия роли офиса, которой исполняется шаг задачи (D4). Сессия роли
    хранит роль, задачу и шаг; в списке сессий проекта её нет.

    `last_stream_seq` — последний `seq` событий потока сессии: по нему клиент узнаёт,
    что курсор устарел (события удалены по сроку хранения).
    """

    __tablename__ = "agent_sessions"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'archived')", name="agent_sessions_status"),
        CheckConstraint(SESSION_KIND_CHECK, name="agent_sessions_kind"),
        CheckConstraint(ASSISTANT_MODE_CHECK, name="agent_sessions_assistant_mode"),
        Index("ix_agent_sessions_workspace_id", "workspace_id"),
        Index("ix_agent_sessions_project_id", "project_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=SESSION_ACTIVE)
    # Основная сессия проекта или дочерняя сессия саб-агента (D9).
    kind: Mapped[str] = mapped_column(
        String(16), nullable=False, default=SESSION_KIND_MAIN, server_default=SESSION_KIND_MAIN
    )
    # Режим основной сессии ассистента: `coordinator` или `pair` (v2, D1).
    assistant_mode: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=ASSISTANT_MODE_COORDINATOR,
        server_default=ASSISTANT_MODE_COORDINATOR,
    )
    # Сессия и ход родителя: заполняются только для саб-агента (D9).
    # Ссылка на родительский ход soft: внешний ключ создал бы цикл со ссылкой
    # agent_turns.session_id -> agent_sessions.id, и Alembic перестал бы сверять
    # эти ограничения.
    parent_session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_sessions.id", ondelete="SET NULL"), nullable=True
    )
    parent_turn_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # Сессия роли офиса: роль, задача и шаг (D4). Ссылка на шаг soft: внешний ключ
    # создал бы цикл с task_steps.session_id, и Alembic перестал бы сверять ограничения.
    role_key: Mapped[str | None] = mapped_column(String(32), nullable=True)
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=True
    )
    step_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # Soft-ссылка на узел DAG `node_executions` (без циклического FK).
    node_execution_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=True
    )
    last_stream_seq: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AgentTurn(Base):
    """Ход агента: состояние, фактическая модель, попытки цепочки и причина отказа.

    Частичный уникальный индекс не даёт создать второй активный ход в сессии (D3).
    """

    __tablename__ = "agent_turns"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'running', 'waiting_human', 'succeeded', 'failed', 'cancelled')",
            name="agent_turns_status",
        ),
        Index(
            "uq_agent_turns_active",
            "session_id",
            unique=True,
            postgresql_where=text("status IN ('queued', 'running', 'waiting_human')"),
        ),
        Index("ix_agent_turns_session_id", "session_id"),
        Index(
            "ix_agent_turns_lease",
            "status",
            "lease_expires_at",
            postgresql_where=text("status = 'running'"),
        ),
        Index("ix_agent_turns_job_id", "job_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_sessions.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=TURN_QUEUED)
    model_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("provider_models.id"), nullable=True
    )
    # Модель, которую провайдер обслужил на самом деле (D15): шлюз может ответить не той
    # моделью, что запрошена. Пусто, если провайдер не сообщил модель.
    served_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True
    )
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    current_iteration: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    active_elapsed_ms: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    wip_ref: Mapped[str | None] = mapped_column(String(256), nullable=True)
    attempts: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False, default=list)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AgentMessage(Base):
    """Сообщение сессии: роль, текст и порядковый номер.

    `covers_through_seq` у сообщения с ролью `summary` отмечает границу сжатой истории:
    всё до этого `seq` уже представлено summary. `client_message_id` обеспечивает
    идемпотентность отправки сообщения клиентом.
    """

    __tablename__ = "agent_messages"
    __table_args__ = (
        CheckConstraint(
            "role IN ('user', 'assistant', 'summary', 'tool')", name="agent_messages_role"
        ),
        UniqueConstraint("session_id", "seq", name="uq_agent_messages_session_id"),
        Index(
            "uq_agent_messages_client_id",
            "session_id",
            "client_message_id",
            unique=True,
            postgresql_where=text("client_message_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_sessions.id", ondelete="CASCADE"), nullable=False
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    blocks: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB, nullable=True)
    seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    client_message_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    covers_through_seq: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    turn_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_turns.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class AgentStreamEvent(Base):
    """Событие потока сессии: фрагменты ответа и итог хода.

    Таблица append-only: у сессии один писатель, поэтому `seq` монотонен и совпадает с
    порядком записи. События хранятся не дольше `BERRY_AGENT_STREAM_RETENTION_HOURS` —
    в журнал event log они не попадают (D2).
    """

    __tablename__ = "agent_stream_events"
    __table_args__ = (
        CheckConstraint(STREAM_EVENT_TYPE_CHECK, name="agent_stream_events_type"),
        UniqueConstraint("session_id", "seq", name="uq_agent_stream_events_session_id"),
        Index("ix_agent_stream_events_created_at", "created_at"),
    )

    id: Mapped[int] = mapped_column(
        BigInteger, Identity(start=1, increment=1, always=True), primary_key=True
    )
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_sessions.id", ondelete="CASCADE"), nullable=False
    )
    turn_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_turns.id", ondelete="CASCADE"), nullable=False
    )
    seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    type: Mapped[str] = mapped_column(String(32), nullable=False)
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class AgentUsage(Base):
    """Использование модели за один вызов: токены и стоимость.

    Таблица состояния, а не проекция: итоги по сессии читаются напрямую, а событие
    `agent.usage_recorded` остаётся в журнале для аудита и будущих метрик COO (D4).
    """

    __tablename__ = "agent_usage"
    __table_args__ = (
        CheckConstraint(
            "purpose IN ('turn', 'compaction', 'subagent')", name="agent_usage_purpose"
        ),
        Index("ix_agent_usage_session_id", "session_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_sessions.id", ondelete="CASCADE"), nullable=False
    )
    turn_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_turns.id", ondelete="CASCADE"), nullable=True
    )
    model_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("provider_models.id"), nullable=True
    )
    provider_type: Mapped[str] = mapped_column(String(32), nullable=False)
    model_identifier: Mapped[str] = mapped_column(String(128), nullable=False)
    served_model_identifier: Mapped[str | None] = mapped_column(String(128), nullable=True)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cached_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_creation_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    reasoning_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    cost: Mapped[Decimal | None] = mapped_column(Numeric(14, 6), nullable=True)
    currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    purpose: Mapped[str] = mapped_column(String(16), nullable=False, default=USAGE_PURPOSE_TURN)
    # Саб-агент: расход пишется в сессию родителя со ссылкой на дочернюю (D9).
    subagent_session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_sessions.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
