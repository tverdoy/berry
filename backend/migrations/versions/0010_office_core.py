"""Офисное ядро: задачи, шаги, комментарии, вопросы, артефакты, уведомления

Revision ID: 0010_office_core
Revises: 0009_mcp
Create Date: 2026-12-06

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0010_office_core"
down_revision: str | None = "0009_mcp"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TASK_STATUSES = (
    "new",
    "in_progress",
    "blocked_on_human",
    "awaiting_acceptance",
    "blocked",
    "done",
    "cancelled",
)
STEP_STATUSES = ("queued", "running", "waiting_human", "succeeded", "failed", "cancelled")
STEP_ACTIVE_STATUSES = ("queued", "running", "waiting_human")
STEP_SOURCES = ("agent", "human")
QUESTION_STATUSES = ("pending", "answered", "expired", "cancelled")
ARTIFACT_KINDS = ("spec", "report", "diff", "pull_request", "link", "file")
NOTIFICATION_KINDS = ("question_asked", "acceptance_requested", "task_blocked", "task_done")
SESSION_KINDS = ("main", "subagent", "role")
STREAM_EVENT_TYPES = (
    "turn_started",
    "delta",
    "turn_completed",
    "turn_failed",
    "turn_cancelled",
    "tool_call_started",
    "tool_call_completed",
    "approval_requested",
    "approval_resolved",
    "subagent_started",
    "subagent_completed",
    "question_asked",
    "question_answered",
    "surface_open",
)


def _in_clause(column: str, values: tuple[str, ...]) -> str:
    """Условие column IN (...) из набора допустимых значений."""

    literals = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({literals})"


def upgrade() -> None:
    # Задача проекта на доске (board).
    op.create_table(
        "tasks",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("title", sa.String(length=500), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="new"),
        sa.Column("current_role", sa.String(length=32), nullable=True),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            _in_clause("status", TASK_STATUSES),
            name=op.f("ck_tasks_tasks_status"),
        ),
        sa.CheckConstraint(
            "length(title) > 0",
            name=op.f("ck_tasks_tasks_title"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_tasks_workspace_id_workspaces"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_tasks_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_tasks_created_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tasks")),
    )
    op.create_index("ix_tasks_workspace_id", "tasks", ["workspace_id"])
    op.create_index("ix_tasks_project_id", "tasks", ["project_id"])

    # Шаг задачи: роль, сессия и ход, входной payload и итог (D3).
    op.create_table(
        "task_steps",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("task_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("role_key", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="queued"),
        sa.Column("session_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("turn_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("from_role", sa.String(length=32), nullable=True),
        sa.Column("source", sa.String(length=8), nullable=False, server_default="agent"),
        sa.Column("input_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            _in_clause("status", STEP_STATUSES),
            name=op.f("ck_task_steps_task_steps_status"),
        ),
        sa.CheckConstraint(
            _in_clause("source", STEP_SOURCES),
            name=op.f("ck_task_steps_task_steps_source"),
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["tasks.id"],
            name=op.f("fk_task_steps_task_id_tasks"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["agent_sessions.id"],
            name=op.f("fk_task_steps_session_id_agent_sessions"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["turn_id"],
            ["agent_turns.id"],
            name=op.f("fk_task_steps_turn_id_agent_turns"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_task_steps")),
        sa.UniqueConstraint("task_id", "seq", name="uq_task_steps_task_id"),
    )
    # У задачи не больше одного активного шага (D3).
    op.create_index(
        "uq_task_steps_active",
        "task_steps",
        ["task_id"],
        unique=True,
        postgresql_where=sa.text(_in_clause("status", STEP_ACTIVE_STATUSES)),
    )
    op.create_index("ix_task_steps_session_id", "task_steps", ["session_id"])

    # Комментарии задачи.
    op.create_table(
        "task_comments",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("task_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("author_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["tasks.id"],
            name=op.f("fk_task_comments_task_id_tasks"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["author_id"],
            ["users.id"],
            name=op.f("fk_task_comments_author_id_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_task_comments")),
    )
    op.create_index("ix_task_comments_task_id", "task_comments", ["task_id"])

    # Вопрос роли человеку (D5).
    op.create_table(
        "questions",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("task_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("step_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("session_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("turn_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("context", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column("answer", sa.Text(), nullable=True),
        sa.Column("answered_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "asked_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("answered_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            _in_clause("status", QUESTION_STATUSES),
            name=op.f("ck_questions_questions_status"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_questions_workspace_id_workspaces"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_questions_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["tasks.id"],
            name=op.f("fk_questions_task_id_tasks"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["step_id"],
            ["task_steps.id"],
            name=op.f("fk_questions_step_id_task_steps"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["agent_sessions.id"],
            name=op.f("fk_questions_session_id_agent_sessions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["turn_id"],
            ["agent_turns.id"],
            name=op.f("fk_questions_turn_id_agent_turns"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["answered_by"],
            ["users.id"],
            name=op.f("fk_questions_answered_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_questions")),
    )
    # В шаге не больше одного ожидающего вопроса (D5).
    op.create_index(
        "uq_questions_pending_step",
        "questions",
        ["step_id"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_index("ix_questions_project_id", "questions", ["project_id"])
    op.create_index("ix_questions_task_id", "questions", ["task_id"])

    # Артефакты задачи (D9).
    op.create_table(
        "artifacts",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("task_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("step_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("title", sa.String(length=500), nullable=False),
        sa.Column("content", sa.Text(), nullable=True),
        sa.Column("url", sa.String(length=2048), nullable=True),
        sa.Column("metadata", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            _in_clause("kind", ARTIFACT_KINDS),
            name=op.f("ck_artifacts_artifacts_kind"),
        ),
        sa.CheckConstraint(
            "content IS NOT NULL OR url IS NOT NULL",
            name=op.f("ck_artifacts_artifacts_content_or_url"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_artifacts_workspace_id_workspaces"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["tasks.id"],
            name=op.f("fk_artifacts_task_id_tasks"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["step_id"],
            ["task_steps.id"],
            name=op.f("fk_artifacts_step_id_task_steps"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_artifacts")),
    )
    op.create_index("ix_artifacts_task_id", "artifacts", ["task_id"])

    # Уведомления участникам (D10). Ссылка на подтверждение добавляется миграцией
    # 0011_approvals: таблица подтверждений переименовывается после создания офиса.
    op.create_table(
        "notifications",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("task_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("question_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("approval_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            _in_clause("kind", NOTIFICATION_KINDS),
            name=op.f("ck_notifications_notifications_kind"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_notifications_workspace_id_workspaces"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_notifications_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["tasks.id"],
            name=op.f("fk_notifications_task_id_tasks"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["question_id"],
            ["questions.id"],
            name=op.f("fk_notifications_question_id_questions"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_notifications")),
    )
    op.create_index("ix_notifications_user_id", "notifications", ["user_id"])
    op.create_index("ix_notifications_workspace_id", "notifications", ["workspace_id"])

    # Сессия роли офиса: роль, задача и шаг (D4). Ссылка на шаг остаётся без внешнего
    # ключа: вместе с task_steps.session_id она образовала бы цикл.
    op.add_column("agent_sessions", sa.Column("role_key", sa.String(length=32), nullable=True))
    op.add_column(
        "agent_sessions", sa.Column("task_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.add_column(
        "agent_sessions", sa.Column("step_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.create_foreign_key(
        op.f("fk_agent_sessions_task_id_tasks"),
        "agent_sessions",
        "tasks",
        ["task_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.drop_constraint(
        op.f("ck_agent_sessions_agent_sessions_kind"), "agent_sessions", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_agent_sessions_agent_sessions_kind"),
        "agent_sessions",
        _in_clause("kind", SESSION_KINDS),
    )

    # Назначение модели на роль проекта (D8).
    op.add_column("model_assignments", sa.Column("role_key", sa.String(length=32), nullable=True))
    op.drop_constraint(
        op.f("ck_model_assignments_model_assignments_scope"), "model_assignments", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_model_assignments_model_assignments_scope"),
        "model_assignments",
        "scope IN ('workspace', 'project', 'role')"
        " AND (project_id IS NULL) = (scope = 'workspace')"
        " AND (role_key IS NOT NULL) = (scope = 'role')",
    )
    op.drop_index("uq_model_assignments_project", table_name="model_assignments")
    op.create_index(
        "uq_model_assignments_project",
        "model_assignments",
        ["project_id"],
        unique=True,
        postgresql_where=sa.text("project_id IS NOT NULL AND role_key IS NULL"),
    )
    op.create_index(
        "uq_model_assignments_role",
        "model_assignments",
        ["project_id", "role_key"],
        unique=True,
        postgresql_where=sa.text("role_key IS NOT NULL"),
    )

    # События потока офиса: вопрос, ответ на него и открытие поверхности (D11).
    op.drop_constraint(
        op.f("ck_agent_stream_events_agent_stream_events_type"),
        "agent_stream_events",
        type_="check",
    )
    op.create_check_constraint(
        op.f("ck_agent_stream_events_agent_stream_events_type"),
        "agent_stream_events",
        _in_clause("type", STREAM_EVENT_TYPES),
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_agent_stream_events_agent_stream_events_type"),
        "agent_stream_events",
        type_="check",
    )
    op.create_check_constraint(
        op.f("ck_agent_stream_events_agent_stream_events_type"),
        "agent_stream_events",
        _in_clause("type", STREAM_EVENT_TYPES[:-3]),
    )

    op.drop_index("uq_model_assignments_role", table_name="model_assignments")
    op.drop_index("uq_model_assignments_project", table_name="model_assignments")
    op.create_index(
        "uq_model_assignments_project",
        "model_assignments",
        ["project_id"],
        unique=True,
        postgresql_where=sa.text("project_id IS NOT NULL"),
    )
    op.drop_constraint(
        op.f("ck_model_assignments_model_assignments_scope"), "model_assignments", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_model_assignments_model_assignments_scope"),
        "model_assignments",
        "(project_id IS NULL) = (scope = 'workspace')",
    )
    op.drop_column("model_assignments", "role_key")

    op.drop_constraint(
        op.f("ck_agent_sessions_agent_sessions_kind"), "agent_sessions", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_agent_sessions_agent_sessions_kind"),
        "agent_sessions",
        _in_clause("kind", SESSION_KINDS[:-1]),
    )
    op.drop_constraint(
        op.f("fk_agent_sessions_task_id_tasks"), "agent_sessions", type_="foreignkey"
    )
    op.drop_column("agent_sessions", "step_id")
    op.drop_column("agent_sessions", "task_id")
    op.drop_column("agent_sessions", "role_key")

    op.drop_index("ix_notifications_workspace_id", table_name="notifications")
    op.drop_index("ix_notifications_user_id", table_name="notifications")
    op.drop_table("notifications")
    op.drop_index("ix_artifacts_task_id", table_name="artifacts")
    op.drop_table("artifacts")
    op.drop_index("ix_questions_task_id", table_name="questions")
    op.drop_index("ix_questions_project_id", table_name="questions")
    op.drop_index("uq_questions_pending_step", table_name="questions")
    op.drop_table("questions")
    op.drop_index("ix_task_comments_task_id", table_name="task_comments")
    op.drop_table("task_comments")
    op.drop_index("ix_task_steps_session_id", table_name="task_steps")
    op.drop_index("uq_task_steps_active", table_name="task_steps")
    op.drop_table("task_steps")
    op.drop_index("ix_tasks_project_id", table_name="tasks")
    op.drop_index("ix_tasks_workspace_id", table_name="tasks")
    op.drop_table("tasks")
