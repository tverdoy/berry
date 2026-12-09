"""Таблицы Phase 3: вызовы тулзов, политика, песочница, репозиторий, PR, MCP.

Это таблицы состояния, а не проекции: по вызову тулза нужны выборки, отмена хода
и аудит, поэтому состояние лежит в Postgres (D2, D4). Таблица подтверждений
(`approvals`) переехала в слой офиса: `app.office.models.Approval` (D6).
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
from app.tools.contracts import (
    ENV_BUILD_IDLE,
    ENV_BUILD_STATUSES,
    GIT_PROVIDER_GITEA,
    GIT_PROVIDER_GITHUB,
    GIT_PROVIDER_GITLAB,
    MCP_NETWORK_MODES,
    MCP_NETWORK_NONE,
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

# Режим запуска демона песочницы в записях, созданных до Phase 8 (D3).
SANDBOX_DOCKER_MODE_UNKNOWN = "unknown"

__all_git_providers__ = (GIT_PROVIDER_GITHUB, GIT_PROVIDER_GITLAB, GIT_PROVIDER_GITEA)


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
        Index(
            "uq_sandbox_runs_active_turn",
            "turn_id",
            unique=True,
            postgresql_where=text("status IN ('creating', 'running', 'stopping')"),
        ),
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
    # Режим запуска демона песочницы: local_rootful, rootless, remote или proxy (D3).
    # В записях, созданных до Phase 8, значение unknown.
    docker_mode: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=SANDBOX_DOCKER_MODE_UNKNOWN,
        server_default=SANDBOX_DOCKER_MODE_UNKNOWN,
    )
    # Сетевой режим контейнера (`none`, `internal`) и режим монтирования (`volume`, `bind`).
    network_mode: Mapped[str] = mapped_column(
        String(32), nullable=False, default="none", server_default="none"
    )
    mount_mode: Mapped[str] = mapped_column(
        String(32), nullable=False, default="volume", server_default="volume"
    )
    # Причина остановки или отказа: `orphaned`, `turn_completed`, `cancelled`, `waiting_human`.
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    workspace_cleaned_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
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
    provider_call_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    kind: Mapped[str] = mapped_column(
        String(16), nullable=False, default=TOOL_KIND_BUILTIN, server_default=TOOL_KIND_BUILTIN
    )
    arguments: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    arguments_redacted: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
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
    # Опциональные regex-правила команд (`allow_patterns`/`approval_patterns`/`deny_patterns`).
    command_rules: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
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
    api_base_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    url: Mapped[str] = mapped_column(String(1024), nullable=False)
    default_branch: Mapped[str] = mapped_column(String(256), nullable=False)
    encrypted_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    token_mask: Mapped[str | None] = mapped_column(String(32), nullable=True)
    webhook_secret_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    webhook_secret_mask: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class PullRequest(Base):
    """Открытый pull request проекта: ветка, база, провайдер, статус CI и ревью (v2, D5)."""

    __tablename__ = "pull_requests"
    __table_args__ = (
        Index("ix_pull_requests_project_id", "project_id"),
        Index("ix_pull_requests_session_id", "session_id"),
        Index("ix_pull_requests_project_head", "project_id", "head_branch"),
        Index("ix_pull_requests_task_id", "task_id"),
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
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    repository: Mapped[str] = mapped_column(String(512), nullable=False)
    number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    title: Mapped[str | None] = mapped_column(String(512), nullable=True)
    head_branch: Mapped[str] = mapped_column(String(256), nullable=False)
    base_branch: Mapped[str] = mapped_column(String(256), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="open")
    ci_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    review_summary: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ProjectEnvironment(Base):
    """Среда выполнения проекта: базовый образ, сборка кэша и sidecar-сервисы (v2, D4)."""

    __tablename__ = "project_environments"
    __table_args__ = (
        CheckConstraint(
            _in_clause("build_status", ENV_BUILD_STATUSES),
            name="project_environments_build_status",
        ),
        UniqueConstraint("project_id", name="uq_project_environments_project_id"),
        Index("ix_project_environments_project_id", "project_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    base_image: Mapped[str] = mapped_column(
        String(256), nullable=False, default="alpine:3.20", server_default="alpine:3.20"
    )
    dockerfile_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    build_context: Mapped[str | None] = mapped_column(String(512), nullable=True)
    setup_commands: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    cache_paths: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    sidecars: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    cpu_limit: Mapped[str] = mapped_column(
        String(16), nullable=False, default="1.0", server_default="1.0"
    )
    memory_mb: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1024, server_default="1024"
    )
    disk_quota_mb: Mapped[int] = mapped_column(
        Integer, nullable=False, default=4096, server_default="4096"
    )
    pids_limit: Mapped[int] = mapped_column(
        Integer, nullable=False, default=256, server_default="256"
    )
    allowed_domains: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    built_image_tag: Mapped[str | None] = mapped_column(String(256), nullable=True)
    built_commit_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    build_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=ENV_BUILD_IDLE, server_default=ENV_BUILD_IDLE
    )
    build_log: Mapped[str | None] = mapped_column(Text, nullable=True)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class McpServer(Base):
    """MCP-сервер проекта: транспорт, адрес или команда, секреты и таймаут.

    Значения заголовков и переменных окружения хранятся только в зашифрованном
    виде; имена открыты и отдаются API вместе с маской (D8, D14).
    """

    __tablename__ = "mcp_servers"
    __table_args__ = (
        CheckConstraint(_in_clause("transport", MCP_TRANSPORTS), name="mcp_servers_transport"),
        CheckConstraint(
            _in_clause("network_mode", MCP_NETWORK_MODES), name="mcp_servers_network_mode"
        ),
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
    image: Mapped[str | None] = mapped_column(String(256), nullable=True)
    network_mode: Mapped[str] = mapped_column(
        String(32), nullable=False, default=MCP_NETWORK_NONE, server_default=MCP_NETWORK_NONE
    )
    allowed_domains: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    encrypted_headers: Mapped[str | None] = mapped_column(Text, nullable=True)
    encrypted_env: Mapped[str | None] = mapped_column(Text, nullable=True)
    header_names: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    env_names: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    requires_approval: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    timeout_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=30)
    # Кэш обнаруженных тулзов MCP-сервера для выдачи `GET /tools` без внешнего I/O в транзакции.
    discovered_tools: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
