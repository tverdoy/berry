"""Тулзы, approval, песочница, git-доставка и дочерние сессии

Revision ID: 0008_tool_sandbox
Revises: 0007_served_model
Create Date: 2026-12-06

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0008_tool_sandbox"
down_revision: str | None = "0007_served_model"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Наборы допустимых значений повторяют контракты слоя тулзов (app/tools/contracts.py).
TOOL_CALL_STATUSES = ("pending_approval", "running", "succeeded", "failed", "denied", "cancelled")
TOOL_CALL_KINDS = ("builtin", "mcp", "subagent")
APPROVAL_STATUSES = ("pending", "approved", "denied", "expired", "cancelled")
SANDBOX_STATUSES = ("creating", "running", "stopping", "stopped", "failed")
TOOL_MODES = ("disabled", "allowed", "approval_required")
SESSION_KINDS = ("main", "subagent")
USAGE_PURPOSES = ("turn", "compaction", "subagent")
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
)


def _in_clause(column: str, values: tuple[str, ...]) -> str:
    """Условие `column IN (...)` из набора допустимых значений."""

    literals = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({literals})"


def upgrade() -> None:
    # Сессия агента: вид сессии и ссылка на родителя для саб-агента (D9).
    op.add_column(
        "agent_sessions",
        sa.Column("kind", sa.String(length=16), nullable=False, server_default="main"),
    )
    op.add_column(
        "agent_sessions",
        sa.Column("parent_session_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "agent_sessions", sa.Column("parent_turn_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.create_check_constraint(
        op.f("ck_agent_sessions_agent_sessions_kind"),
        "agent_sessions",
        _in_clause("kind", SESSION_KINDS),
    )
    op.create_foreign_key(
        op.f("fk_agent_sessions_parent_session_id_agent_sessions"),
        "agent_sessions",
        "agent_sessions",
        ["parent_session_id"],
        ["id"],
        ondelete="SET NULL",
    )
    # Ссылка на родительский ход остаётся без внешнего ключа: вместе со ссылкой
    # agent_turns.session_id -> agent_sessions.id она образовала бы цикл, который
    # Alembic перестаёт сверять.

    # Расход саб-агента пишется в сессию родителя (D9).
    op.add_column(
        "agent_usage",
        sa.Column("subagent_session_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        op.f("fk_agent_usage_subagent_session_id_agent_sessions"),
        "agent_usage",
        "agent_sessions",
        ["subagent_session_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.drop_constraint(op.f("ck_agent_usage_agent_usage_purpose"), "agent_usage", type_="check")
    op.create_check_constraint(
        op.f("ck_agent_usage_agent_usage_purpose"),
        "agent_usage",
        _in_clause("purpose", USAGE_PURPOSES),
    )

    # Сообщения роли tool: результаты вызовов тулзов в контексте хода (D2).
    op.drop_constraint(
        op.f("ck_agent_messages_agent_messages_role"), "agent_messages", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_agent_messages_agent_messages_role"),
        "agent_messages",
        "role IN ('user', 'assistant', 'summary', 'tool')",
    )

    # События потока: вызовы тулзов, подтверждения и саб-агенты (D11).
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

    # Политика тулзов проекта (D3).
    op.create_table(
        "project_tool_policies",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tool_name", sa.String(length=128), nullable=False),
        sa.Column("mode", sa.String(length=32), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            _in_clause("mode", TOOL_MODES),
            name=op.f("ck_project_tool_policies_project_tool_policies_mode"),
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_project_tool_policies_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_project_tool_policies")),
        sa.UniqueConstraint("project_id", "tool_name", name="uq_project_tool_policies_project_id"),
    )
    op.create_index("ix_project_tool_policies_project_id", "project_tool_policies", ["project_id"])

    # Песочница хода (D5).
    op.create_table(
        "sandbox_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("session_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("turn_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="creating"),
        sa.Column("image", sa.String(length=256), nullable=False),
        sa.Column("container_name", sa.String(length=128), nullable=True),
        sa.Column("workspace_path", sa.String(length=1024), nullable=False),
        sa.Column("branch", sa.String(length=256), nullable=True),
        sa.Column("base_commit", sa.String(length=64), nullable=True),
        sa.Column("reason", sa.String(length=64), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            _in_clause("status", SANDBOX_STATUSES),
            name=op.f("ck_sandbox_runs_sandbox_runs_status"),
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["agent_sessions.id"],
            name=op.f("fk_sandbox_runs_session_id_agent_sessions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["turn_id"],
            ["agent_turns.id"],
            name=op.f("fk_sandbox_runs_turn_id_agent_turns"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sandbox_runs")),
        sa.UniqueConstraint("turn_id", name="uq_sandbox_runs_turn_id"),
    )
    op.create_index("ix_sandbox_runs_session_id", "sandbox_runs", ["session_id"])

    # Вызов тулза в ходе (D2). Ссылка на MCP-сервер добавляется миграцией 0009.
    op.create_table(
        "agent_tool_calls",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("session_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("turn_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("seq", sa.BigInteger(), nullable=False),
        sa.Column("iteration", sa.Integer(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False, server_default="builtin"),
        sa.Column("arguments", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "status", sa.String(length=16), nullable=False, server_default="pending_approval"
        ),
        sa.Column("result", sa.Text(), nullable=True),
        sa.Column("is_error", sa.Boolean(), nullable=False),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("approval_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("sandbox_run_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("subagent_session_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            _in_clause("status", TOOL_CALL_STATUSES),
            name=op.f("ck_agent_tool_calls_agent_tool_calls_status"),
        ),
        sa.CheckConstraint(
            _in_clause("kind", TOOL_CALL_KINDS),
            name=op.f("ck_agent_tool_calls_agent_tool_calls_kind"),
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["agent_sessions.id"],
            name=op.f("fk_agent_tool_calls_session_id_agent_sessions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["turn_id"],
            ["agent_turns.id"],
            name=op.f("fk_agent_tool_calls_turn_id_agent_turns"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_agent_tool_calls")),
        sa.UniqueConstraint("session_id", "seq", name="uq_agent_tool_calls_session_id"),
    )
    op.create_index("ix_agent_tool_calls_session_id", "agent_tool_calls", ["session_id"])
    op.create_index("ix_agent_tool_calls_turn_id", "agent_tool_calls", ["turn_id"])

    # Запрос подтверждения вызова (D4).
    op.create_table(
        "tool_approvals",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("session_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("turn_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tool_call_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tool_name", sa.String(length=128), nullable=False),
        sa.Column("arguments", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column(
            "requested_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("comment", sa.Text(), nullable=True),
        sa.CheckConstraint(
            _in_clause("status", APPROVAL_STATUSES),
            name=op.f("ck_tool_approvals_tool_approvals_status"),
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["agent_sessions.id"],
            name=op.f("fk_tool_approvals_session_id_agent_sessions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["turn_id"],
            ["agent_turns.id"],
            name=op.f("fk_tool_approvals_turn_id_agent_turns"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tool_call_id"],
            ["agent_tool_calls.id"],
            name=op.f("fk_tool_approvals_tool_call_id_agent_tool_calls"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["decided_by"],
            ["users.id"],
            name=op.f("fk_tool_approvals_decided_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tool_approvals")),
        sa.UniqueConstraint("tool_call_id", name="uq_tool_approvals_tool_call_id"),
    )
    op.create_index("ix_tool_approvals_session_id", "tool_approvals", ["session_id"])
    op.create_index("ix_tool_approvals_status", "tool_approvals", ["status"])

    # Внешние ключи на песочницу и саб-агента добавляются после создания таблиц.
    # Ссылка на запрос подтверждения остаётся без внешнего ключа: обратная ссылка
    # tool_approvals.tool_call_id уже есть, и вместе они образовали бы цикл.
    op.create_foreign_key(
        op.f("fk_agent_tool_calls_sandbox_run_id_sandbox_runs"),
        "agent_tool_calls",
        "sandbox_runs",
        ["sandbox_run_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        op.f("fk_agent_tool_calls_subagent_session_id_agent_sessions"),
        "agent_tool_calls",
        "agent_sessions",
        ["subagent_session_id"],
        ["id"],
        ondelete="SET NULL",
    )

    # Репозиторий проекта: адрес, ветка и зашифрованный токен (D7).
    op.create_table(
        "project_repositories",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False, server_default="github"),
        sa.Column("url", sa.String(length=1024), nullable=False),
        sa.Column("default_branch", sa.String(length=256), nullable=False),
        sa.Column("encrypted_token", sa.Text(), nullable=True),
        sa.Column("token_mask", sa.String(length=32), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_project_repositories_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_project_repositories")),
        sa.UniqueConstraint("project_id", name="uq_project_repositories_project_id"),
    )
    op.create_index("ix_project_repositories_project_id", "project_repositories", ["project_id"])

    # Открытые pull request проекта (D7).
    op.create_table(
        "pull_requests",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("session_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("turn_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("repository", sa.String(length=512), nullable=False),
        sa.Column("number", sa.Integer(), nullable=True),
        sa.Column("url", sa.String(length=1024), nullable=True),
        sa.Column("title", sa.String(length=512), nullable=True),
        sa.Column("head_branch", sa.String(length=256), nullable=False),
        sa.Column("base_branch", sa.String(length=256), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_pull_requests_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["agent_sessions.id"],
            name=op.f("fk_pull_requests_session_id_agent_sessions"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["turn_id"],
            ["agent_turns.id"],
            name=op.f("fk_pull_requests_turn_id_agent_turns"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_pull_requests")),
    )
    op.create_index("ix_pull_requests_project_id", "pull_requests", ["project_id"])
    op.create_index("ix_pull_requests_session_id", "pull_requests", ["session_id"])


def downgrade() -> None:
    op.drop_index("ix_pull_requests_session_id", table_name="pull_requests")
    op.drop_index("ix_pull_requests_project_id", table_name="pull_requests")
    op.drop_table("pull_requests")

    op.drop_index("ix_project_repositories_project_id", table_name="project_repositories")
    op.drop_table("project_repositories")

    op.drop_constraint(
        op.f("fk_agent_tool_calls_subagent_session_id_agent_sessions"),
        "agent_tool_calls",
        type_="foreignkey",
    )
    op.drop_constraint(
        op.f("fk_agent_tool_calls_sandbox_run_id_sandbox_runs"),
        "agent_tool_calls",
        type_="foreignkey",
    )
    op.drop_index("ix_tool_approvals_status", table_name="tool_approvals")
    op.drop_index("ix_tool_approvals_session_id", table_name="tool_approvals")
    op.drop_table("tool_approvals")

    op.drop_index("ix_agent_tool_calls_turn_id", table_name="agent_tool_calls")
    op.drop_index("ix_agent_tool_calls_session_id", table_name="agent_tool_calls")
    op.drop_table("agent_tool_calls")

    op.drop_index("ix_sandbox_runs_session_id", table_name="sandbox_runs")
    op.drop_table("sandbox_runs")

    op.drop_index("ix_project_tool_policies_project_id", table_name="project_tool_policies")
    op.drop_table("project_tool_policies")

    op.drop_constraint(
        op.f("ck_agent_messages_agent_messages_role"), "agent_messages", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_agent_messages_agent_messages_role"),
        "agent_messages",
        "role IN ('user', 'assistant', 'summary')",
    )

    op.drop_constraint(
        op.f("ck_agent_stream_events_agent_stream_events_type"),
        "agent_stream_events",
        type_="check",
    )
    op.create_check_constraint(
        op.f("ck_agent_stream_events_agent_stream_events_type"),
        "agent_stream_events",
        "type IN ('turn_started', 'delta', 'turn_completed', 'turn_failed', 'turn_cancelled')",
    )

    op.drop_constraint(
        op.f("fk_agent_usage_subagent_session_id_agent_sessions"),
        "agent_usage",
        type_="foreignkey",
    )
    op.drop_column("agent_usage", "subagent_session_id")
    op.drop_constraint(op.f("ck_agent_usage_agent_usage_purpose"), "agent_usage", type_="check")
    op.create_check_constraint(
        op.f("ck_agent_usage_agent_usage_purpose"),
        "agent_usage",
        "purpose IN ('turn', 'compaction')",
    )

    op.drop_constraint(
        op.f("fk_agent_sessions_parent_session_id_agent_sessions"),
        "agent_sessions",
        type_="foreignkey",
    )
    op.drop_constraint(
        op.f("ck_agent_sessions_agent_sessions_kind"), "agent_sessions", type_="check"
    )
    op.drop_column("agent_sessions", "parent_turn_id")
    op.drop_column("agent_sessions", "parent_session_id")
    op.drop_column("agent_sessions", "kind")
