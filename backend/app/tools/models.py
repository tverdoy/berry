"""Таблицы Phase 3: вызовы тулзов, approval, политика, песочница, репозиторий, PR, MCP.

Это таблицы состояния, а не проекции: по вызову тулза и по запросу подтверждения
нужны выборки, отмена хода и аудит, поэтому состояние лежит в Postgres (D2, D4).
Секреты хранятся только в зашифрованном виде: открытые значения не попадают ни в
таблицы, ни в логи, ни в события (D8).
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

from app.core.db import Base
from app.office.contracts import APPROVAL_KIND_TOOL_CALL, APPROVAL_KINDS
from app.tools.contracts import (
    APPROVAL_PENDING,
    APPROVAL_STATUSES,
    MCP_TRANSPORTS,
    SANDBOX_CREATING,
    SANDBOX_STATUSES,
    TOOL_CALL_PENDING_APPROVAL,
    TOOL_CALL_STATUSES,
    TOOL_KIND_BUILTIN,
    TOOL_KINDS,
    TOOL_MODE_ALLOWED,
    TOOL_MODES,
)

# Таблицы движка нужны для внешнего ключа подтверждения версии плана (Phase 5).
from app.workflow import models as workflow_models  # noqa: F401

# Провайдеры git: первая реализация — GitHub (D7).
GIT_PROVIDER_GITHUB = "github"


def _in_clause(column: str, values: tuple[str, ...]) -> str:
    """Условие `column IN (...)` из набора допустимых значений.

    Наборы значений берутся из контрактов слоя, поэтому ограничение таблицы и
    константы исполнителя не расходятся.
    """

    literals = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({literals})"


class SandboxRun(Base):
    """Песочница хода: контейнер, рабочая копия, ветка и базовый коммит.

    Песочница создаётся лениво и останавливается при завершении хода в любом
    исходе; осиротевшая запись переводится в `stopped` с кодом `orphaned` (D5, D17).
    """

    __tablename__ = "sandbox_runs"
    __table_args__ = (
        CheckConstraint(_in_clause("status", SANDBOX_STATUSES), name="sandbox_runs_status"),
        UniqueConstraint("turn_id", name="uq_sandbox_runs_turn_id"),
        Index("ix_sandbox_runs_session_id", "session_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_sessions.id", ondelete="CASCADE"), nullable=False
    )
    turn_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_turns.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=SANDBOX_CREATING, server_default=SANDBOX_CREATING
    )
    image: Mapped[str] = mapped_column(String(256), nullable=False)
    container_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    workspace_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    branch: Mapped[str | None] = mapped_column(String(256), nullable=True)
    base_commit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Причина остановки или отказа: `orphaned`, `turn_completed`, `cancelled`.
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AgentToolCall(Base):
    """Вызов тулза в ходе: аргументы, статус, результат и связанные записи.

    `seq` берётся из общей нумерации сессии, поэтому порядок сообщений и вызовов
    один (D2). Аргументы и результат хранятся в состоянии, но в события и поток
    не попадают (D10, D11).
    """

    __tablename__ = "agent_tool_calls"
    __table_args__ = (
        CheckConstraint(_in_clause("status", TOOL_CALL_STATUSES), name="agent_tool_calls_status"),
        CheckConstraint(_in_clause("kind", TOOL_KINDS), name="agent_tool_calls_kind"),
        UniqueConstraint("session_id", "seq", name="uq_agent_tool_calls_session_id"),
        Index("ix_agent_tool_calls_session_id", "session_id"),
        Index("ix_agent_tool_calls_turn_id", "turn_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_sessions.id", ondelete="CASCADE"), nullable=False
    )
    turn_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_turns.id", ondelete="CASCADE"), nullable=False
    )
    seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    iteration: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    kind: Mapped[str] = mapped_column(
        String(16), nullable=False, default=TOOL_KIND_BUILTIN, server_default=TOOL_KIND_BUILTIN
    )
    arguments: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=TOOL_CALL_PENDING_APPROVAL,
        server_default=TOOL_CALL_PENDING_APPROVAL,
    )
    result: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_error: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Ссылка на запрос подтверждения: soft, без внешнего ключа — обратная ссылка
    # tool_approvals.tool_call_id уже есть, и вместе они образовали бы цикл, который
    # Alembic перестаёт сверять (D2, D4).
    approval_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
    )
    sandbox_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sandbox_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    subagent_session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agent_sessions.id", ondelete="SET NULL"),
        nullable=True,
    )
    mcp_server_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("mcp_servers.id", ondelete="SET NULL"),
        nullable=True,
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ToolApproval(Base):
    """Подтверждение офиса: вызов тулза или приёмка задачи (D6).

    Один вызов тулза — не более одного подтверждения: `tool_call_id` уникален
    частичным индексом. У подтверждения приёмки вызова нет: его поля — задача,
    шаг и описание результата. Создание помечает `requested_at`, решение —
    `decided_at` и `decided_by`. Аргументы, описание результата и комментарий
    хранятся в состоянии, но в события не попадают (D4, D10).
    """

    __tablename__ = "approvals"
    __table_args__ = (
        CheckConstraint(_in_clause("status", APPROVAL_STATUSES), name="approvals_status"),
        CheckConstraint(_in_clause("kind", APPROVAL_KINDS), name="approvals_kind"),
        Index(
            "uq_approvals_tool_call_id",
            "tool_call_id",
            unique=True,
            postgresql_where=text("tool_call_id IS NOT NULL"),
        ),
        Index("ix_approvals_session_id", "session_id"),
        Index("ix_approvals_status", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_sessions.id", ondelete="CASCADE"), nullable=False
    )
    turn_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_turns.id", ondelete="CASCADE"), nullable=False
    )
    tool_call_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agent_tool_calls.id", ondelete="CASCADE"),
        nullable=True,
    )
    tool_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    arguments: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    # Вид подтверждения: вызов тулза или приёмка задачи (D6).
    kind: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=APPROVAL_KIND_TOOL_CALL,
        server_default=APPROVAL_KIND_TOOL_CALL,
    )
    # Приёмка задачи: задача, шаг и описание результата.
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=True
    )
    step_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("task_steps.id", ondelete="CASCADE"), nullable=True
    )
    # Подтверждение новой версии плана: версия, на которую оно ссылается (Phase 5).
    plan_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workflow_versions.id", ondelete="CASCADE"), nullable=True
    )
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=APPROVAL_PENDING, server_default=APPROVAL_PENDING
    )
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)


class ProjectToolPolicy(Base):
    """Переопределение режима тулза для проекта.

    Отсутствие строки означает режим по умолчанию из каталога (D3).
    """

    __tablename__ = "project_tool_policies"
    __table_args__ = (
        CheckConstraint(_in_clause("mode", TOOL_MODES), name="project_tool_policies_mode"),
        UniqueConstraint("project_id", "tool_name", name="uq_project_tool_policies_project_id"),
        Index("ix_project_tool_policies_project_id", "project_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    tool_name: Mapped[str] = mapped_column(String(128), nullable=False)
    mode: Mapped[str] = mapped_column(String(32), nullable=False, default=TOOL_MODE_ALLOWED)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ProjectRepository(Base):
    """Репозиторий проекта: адрес, ветка по умолчанию и зашифрованный токен.

    Открытое значение токена не хранится: в таблице только конверт и маска (D7, D8).
    """

    __tablename__ = "project_repositories"
    __table_args__ = (
        UniqueConstraint("project_id", name="uq_project_repositories_project_id"),
        Index("ix_project_repositories_project_id", "project_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[str] = mapped_column(
        String(32), nullable=False, default=GIT_PROVIDER_GITHUB, server_default=GIT_PROVIDER_GITHUB
    )
    url: Mapped[str] = mapped_column(String(1024), nullable=False)
    default_branch: Mapped[str] = mapped_column(String(256), nullable=False)
    encrypted_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    token_mask: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class PullRequest(Base):
    """Открытый pull request проекта: ветка, база и адрес в провайдере (D7)."""

    __tablename__ = "pull_requests"
    __table_args__ = (
        Index("ix_pull_requests_project_id", "project_id"),
        Index("ix_pull_requests_session_id", "session_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_sessions.id", ondelete="SET NULL"), nullable=True
    )
    turn_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_turns.id", ondelete="SET NULL"), nullable=True
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    repository: Mapped[str] = mapped_column(String(512), nullable=False)
    number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    title: Mapped[str | None] = mapped_column(String(512), nullable=True)
    head_branch: Mapped[str] = mapped_column(String(256), nullable=False)
    base_branch: Mapped[str] = mapped_column(String(256), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="open")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class McpServer(Base):
    """MCP-сервер проекта: транспорт, адрес или команда, секреты и таймаут.

    Значения заголовков и переменных окружения хранятся только в зашифрованном
    виде; имена открыты и отдаются API вместе с маской (D8, D14).
    """

    __tablename__ = "mcp_servers"
    __table_args__ = (
        CheckConstraint(_in_clause("transport", MCP_TRANSPORTS), name="mcp_servers_transport"),
        UniqueConstraint("project_id", "name", name="uq_mcp_servers_project_id"),
        Index("ix_mcp_servers_project_id", "project_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    transport: Mapped[str] = mapped_column(String(16), nullable=False)
    url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    command: Mapped[str | None] = mapped_column(String(512), nullable=True)
    args: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    encrypted_headers: Mapped[str | None] = mapped_column(Text, nullable=True)
    encrypted_env: Mapped[str | None] = mapped_column(Text, nullable=True)
    header_names: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    env_names: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    requires_approval: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    timeout_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=30)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
