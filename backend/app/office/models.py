"""Таблицы офиса Phase 4: задачи, шаги, комментарии, вопросы, артефакты, уведомления.

Это таблицы состояния, а не проекции: по задаче нужны выборки, таймлайн, отмена и
аудит, поэтому состояние лежит в Postgres (D3). Тексты задач, комментариев, вопросов,
ответов и значения payload handoff хранятся здесь и не попадают в события, метрики
и спаны (D11).

Таблица `approvals` — единая сущность подтверждений: вызов тулза и приёмка задачи
различаются видом `kind` (D6).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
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
from app.office.contracts import (
    APPROVAL_KIND_TOOL_CALL,
    APPROVAL_KINDS,
    APPROVAL_PENDING,
    APPROVAL_STATUSES,
    ARTIFACT_KINDS,
    NOTIFICATION_KINDS,
    QUESTION_PENDING,
    QUESTION_STATUSES,
    STEP_ACTIVE_STATUSES,
    STEP_QUEUED,
    STEP_SOURCE_AGENT,
    STEP_SOURCES,
    STEP_STATUSES,
    TASK_NEW,
    TASK_STATUSES,
)


def _in_clause(column: str, values: tuple[str, ...]) -> str:
    """Условие column IN (...) из набора допустимых значений контрактов офиса."""

    literals = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({literals})"


def _active_step_clause() -> str:
    """Условие активного шага: у задачи не больше одного такого шага (D3)."""

    return _in_clause("status", STEP_ACTIVE_STATUSES)


class Task(Base):
    """Задача проекта на доске: название, описание, статус и текущая роль.

    Тексты названия и описания — состояние; в события попадает только длина названия.
    """

    __tablename__ = "tasks"
    __table_args__ = (
        CheckConstraint(_in_clause("status", TASK_STATUSES), name="tasks_status"),
        CheckConstraint("length(title) > 0", name="tasks_title"),
        Index("ix_tasks_workspace_id", "workspace_id"),
        Index("ix_tasks_project_id", "project_id"),
        Index("ix_tasks_project_status", "project_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    # Soft-ссылка на предложение улучшения, из которого создана задача (D9): без внешнего
    # ключа, потому что слой офиса не импортирует слой COO.
    imp_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=TASK_NEW, server_default=TASK_NEW
    )
    # Роль, которая сейчас ведёт задачу; пусто, пока шаг не создан.
    current_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Персистентная ветка задачи и последний зафиксированный коммит (v2, D5).
    git_branch: Mapped[str | None] = mapped_column(String(256), nullable=True)
    head_commit_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Автор-человек; у задачи, созданной агентом, автора нет.
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class TaskStep(Base):
    """Шаг задачи: роль, сессия и ход, входной payload и итог (D3).

    Отдельной таблицы handoff нет: вход следующего шага — input_payload и from_role.
    Частичный уникальный индекс не даёт создать второй активный шаг.
    """

    __tablename__ = "task_steps"
    __table_args__ = (
        CheckConstraint(_in_clause("status", STEP_STATUSES), name="task_steps_status"),
        CheckConstraint(_in_clause("source", STEP_SOURCES), name="task_steps_source"),
        UniqueConstraint("task_id", "seq", name="uq_task_steps_task_id"),
        Index(
            "uq_task_steps_active",
            "task_id",
            unique=True,
            postgresql_where=text(_active_step_clause()),
        ),
        Index("ix_task_steps_session_id", "session_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    task_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    role_key: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=STEP_QUEUED, server_default=STEP_QUEUED
    )
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_sessions.id", ondelete="SET NULL"), nullable=True
    )
    turn_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_turns.id", ondelete="SET NULL"), nullable=True
    )
    # Ссылка на попытку ноды движка soft: офис не импортирует слой движка (D1), поэтому
    # внешнего ключа нет. Попытка удаляется вместе с задачей, как и шаг.
    attempt_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # Роль отправителя handoff; у шага, запущенного человеком, пусто.
    from_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    source: Mapped[str] = mapped_column(
        String(8), nullable=False, default=STEP_SOURCE_AGENT, server_default=STEP_SOURCE_AGENT
    )
    # Значения payload handoff: в события не попадают, только размер (D11).
    input_payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class TaskComment(Base):
    """Комментарий к задаче: текст, автор и время."""

    __tablename__ = "task_comments"
    __table_args__ = (Index("ix_task_comments_task_id", "task_id"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    task_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    author_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Question(Base):
    """Вопрос роли или безмодельного узла человеку: текст, контекст, срок и ответ (D5, v2).

    Для безмодельных узлов `question` поля `step_id`, `session_id` и `turn_id` могут быть NULL,
    а связь обеспечивается реальным FK `node_execution_id`.
    """

    __tablename__ = "questions"
    __table_args__ = (
        CheckConstraint(_in_clause("status", QUESTION_STATUSES), name="questions_status"),
        Index(
            "uq_questions_pending_step",
            "step_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
        Index(
            "uq_questions_pending_node_execution",
            "node_execution_id",
            unique=True,
            postgresql_where=text("status = 'pending' AND node_execution_id IS NOT NULL"),
        ),
        Index("ix_questions_project_id", "project_id"),
        Index("ix_questions_task_id", "task_id"),
        Index("ix_questions_node_execution_id", "node_execution_id"),
        Index(
            "ix_questions_status_expires",
            "status",
            "expires_at",
            postgresql_where=text("status = 'pending'"),
        ),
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
    step_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("task_steps.id", ondelete="CASCADE"), nullable=True
    )
    node_execution_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("node_executions.id", ondelete="CASCADE"), nullable=True
    )
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_sessions.id", ondelete="CASCADE"), nullable=True
    )
    turn_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_turns.id", ondelete="CASCADE"), nullable=True
    )
    question: Mapped[str] = mapped_column(Text, nullable=False)
    context: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=QUESTION_PENDING, server_default=QUESTION_PENDING
    )
    answer: Mapped[str | None] = mapped_column(Text, nullable=True)
    answered_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    asked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Artifact(Base):
    """Артефакт задачи: spec, отчёт, diff, pull request, ссылка или файл (D9, v2)."""

    __tablename__ = "artifacts"
    __table_args__ = (
        CheckConstraint(_in_clause("kind", ARTIFACT_KINDS), name="artifacts_kind"),
        CheckConstraint("content IS NOT NULL OR url IS NOT NULL", name="artifacts_content_or_url"),
        CheckConstraint("version >= 1", name="artifacts_version"),
        Index("ix_artifacts_task_id", "task_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    task_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    step_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("task_steps.id", ondelete="SET NULL"), nullable=True
    )
    node_execution_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("node_executions.id", ondelete="SET NULL"), nullable=True
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    content: Mapped[str | None] = mapped_column(Text, nullable=True)
    url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    # Имя атрибута с подчёркиванием: metadata зарезервировано декларативным классом.
    metadata_: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB, nullable=False, default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ArtifactRevision(Base):
    """История версий редактируемых артефактов (например `spec`) (v2, D1)."""

    __tablename__ = "artifact_revisions"
    __table_args__ = (
        CheckConstraint("version >= 1", name="artifact_revisions_version"),
        UniqueConstraint("artifact_id", "version", name="uq_artifact_revisions_artifact_version"),
        Index("ix_artifact_revisions_artifact_id", "artifact_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    artifact_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("artifacts.id", ondelete="CASCADE"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    edited_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


# Сессия и ход обязательны только у вызова тулза; безмодельные узлы `human_approval` и
# `plan_change` работают напрямую на `execution_runs`/`node_executions` (v2, D1).
APPROVAL_SESSION_REQUIRED = (
    "(kind <> 'tool_call') OR (session_id IS NOT NULL AND turn_id IS NOT NULL)"
)
# Подтверждение версии плана ссылается на задачу, версию плана и прогон (legacy или v2).
APPROVAL_PLAN_CHANGE_LINKS = (
    "(kind <> 'plan_change') OR "
    "(task_id IS NOT NULL AND plan_version_id IS NOT NULL "
    "AND (run_id IS NOT NULL OR execution_run_id IS NOT NULL))"
)


class Approval(Base):
    """Подтверждение офиса: вызов тулза, приёмка задачи или смена версии плана (D6, D7, v2)."""

    __tablename__ = "approvals"
    __table_args__ = (
        CheckConstraint(_in_clause("status", APPROVAL_STATUSES), name="approvals_status"),
        CheckConstraint(_in_clause("kind", APPROVAL_KINDS), name="approvals_kind"),
        CheckConstraint(APPROVAL_SESSION_REQUIRED, name="approvals_session_required"),
        CheckConstraint(APPROVAL_PLAN_CHANGE_LINKS, name="approvals_plan_change_links"),
        Index(
            "uq_approvals_tool_call_id",
            "tool_call_id",
            unique=True,
            postgresql_where=text("tool_call_id IS NOT NULL"),
        ),
        Index("ix_approvals_session_id", "session_id"),
        Index("ix_approvals_run_id", "run_id"),
        Index("ix_approvals_execution_run_id", "execution_run_id"),
        Index("ix_approvals_node_execution_id", "node_execution_id"),
        Index("ix_approvals_task_id", "task_id"),
        Index("ix_approvals_status", "status"),
        Index(
            "ix_approvals_status_expires",
            "status",
            "expires_at",
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_sessions.id", ondelete="CASCADE"), nullable=True
    )
    turn_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_turns.id", ondelete="CASCADE"), nullable=True
    )
    tool_call_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agent_tool_calls.id", ondelete="CASCADE"),
        nullable=True,
    )
    tool_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    arguments: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    arguments_redacted: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    kind: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=APPROVAL_KIND_TOOL_CALL,
        server_default=APPROVAL_KIND_TOOL_CALL,
    )
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=True
    )
    step_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("task_steps.id", ondelete="CASCADE"), nullable=True
    )
    plan_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workflow_versions.id", ondelete="CASCADE"),
        nullable=True,
    )
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workflow_runs.id", ondelete="CASCADE"),
        nullable=True,
    )
    execution_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("execution_runs.id", ondelete="CASCADE"),
        nullable=True,
    )
    node_execution_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("node_executions.id", ondelete="CASCADE"),
        nullable=True,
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


class AgentProfile(Base):
    """Настраиваемый профиль агента уровня workspace или проекта (v2, D1)."""

    __tablename__ = "agent_profiles"
    __table_args__ = (
        Index(
            "uq_agent_profiles_workspace_role",
            "workspace_id",
            "role_key",
            unique=True,
            postgresql_where=text("project_id IS NULL"),
        ),
        Index(
            "uq_agent_profiles_project_role",
            "workspace_id",
            "project_id",
            "role_key",
            unique=True,
            postgresql_where=text("project_id IS NOT NULL"),
        ),
        Index("ix_agent_profiles_workspace_id", "workspace_id"),
        Index("ix_agent_profiles_project_id", "project_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=True
    )
    role_key: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    purpose: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    instructions: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    tool_groups: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    tool_names: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    allow_mcp: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    can_request_acceptance: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    skill_ids: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    environment_profile: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_builtin: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ProjectSkill(Base):
    """Переиспользуемый навык (инструкция) для профилей агентов workspace/проекта (v2, D1)."""

    __tablename__ = "project_skills"
    __table_args__ = (
        Index(
            "uq_project_skills_workspace_slug",
            "workspace_id",
            "slug",
            unique=True,
            postgresql_where=text("project_id IS NULL"),
        ),
        Index(
            "uq_project_skills_project_slug",
            "workspace_id",
            "project_id",
            "slug",
            unique=True,
            postgresql_where=text("project_id IS NOT NULL"),
        ),
        Index("ix_project_skills_workspace_id", "workspace_id"),
        Index("ix_project_skills_project_id", "project_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=True
    )
    slug: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    content: Mapped[str] = mapped_column(Text, nullable=False)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class Notification(Base):
    """Уведомление участнику: вид, задача и связанный вопрос или подтверждение (D10)."""

    __tablename__ = "notifications"
    __table_args__ = (
        CheckConstraint(_in_clause("kind", NOTIFICATION_KINDS), name="notifications_kind"),
        Index("ix_notifications_user_id", "user_id"),
        Index("ix_notifications_workspace_id", "workspace_id"),
        Index(
            "ix_notifications_user_unread",
            "user_id",
            "created_at",
            postgresql_where=text("read_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=True
    )
    question_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("questions.id", ondelete="CASCADE"), nullable=True
    )
    approval_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("approvals.id", ondelete="CASCADE"), nullable=True
    )
    # Предложение улучшения, о котором сообщает уведомление вида imp_proposed (D17):
    # soft-ссылка без внешнего ключа — слой офиса не импортирует слой COO.
    imp_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
