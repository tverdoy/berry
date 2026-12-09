"""Миграция Group 7 (v2): единый durable DAG-движок, профили, навыки, плейбуки и ревизии артефактов.

Revision ID: 0025_v2_workflow_profiles
Revises: 0024_v2_agent_runtime
Create Date: 2026-12-09
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0025_v2_workflow_profiles"
down_revision = "0024_v2_agent_runtime"
branch_labels = None
depends_on = None

OLD_VERSION_STATUSES = ("pending_approval", "active", "superseded", "rejected")
NEW_VERSION_STATUSES = ("pending_approval", "active", "superseded", "rejected", "expired")

OLD_NOTIFICATION_KINDS = (
    "question_asked",
    "acceptance_requested",
    "task_blocked",
    "task_done",
    "imp_proposed",
)
NEW_NOTIFICATION_KINDS = (
    "question_asked",
    "acceptance_requested",
    "approval_requested",
    "task_blocked",
    "task_done",
    "imp_proposed",
)

RUN_STATUSES = ("running", "waiting_human", "completed", "failed", "cancelled")
RUN_ACTIVE_STATUSES = ("running", "waiting_human")
EXECUTION_STATUSES = ("queued", "running", "waiting_human", "succeeded", "failed", "cancelled")
EXECUTION_ACTIVE_STATUSES = ("queued", "running", "waiting_human")
NODE_TYPES = (
    "agent",
    "human_approval",
    "gate",
    "command_gate",
    "question",
    "parallel_fanout",
    "join",
    "merge",
)
OUTCOMES = ("success", "rework", "failure", "human_reject", "conflict")

OLD_APPROVAL_SESSION_REQUIRED = (
    "(kind = 'plan_change') OR (session_id IS NOT NULL AND turn_id IS NOT NULL)"
)
NEW_APPROVAL_SESSION_REQUIRED = (
    "(kind <> 'tool_call') OR (session_id IS NOT NULL AND turn_id IS NOT NULL)"
)
OLD_APPROVAL_PLAN_CHANGE_LINKS = (
    "(kind <> 'plan_change') OR "
    "(task_id IS NOT NULL AND plan_version_id IS NOT NULL AND run_id IS NOT NULL)"
)
NEW_APPROVAL_PLAN_CHANGE_LINKS = (
    "(kind <> 'plan_change') OR "
    "(task_id IS NOT NULL AND plan_version_id IS NOT NULL "
    "AND (run_id IS NOT NULL OR execution_run_id IS NOT NULL))"
)


def _in_clause(column: str, values: tuple[str, ...]) -> str:
    literals = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({literals})"


def upgrade() -> None:
    # 1. agent_profiles
    op.create_table(
        "agent_profiles",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "project_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("projects.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("role_key", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("purpose", sa.Text(), nullable=False, server_default=""),
        sa.Column("instructions", sa.Text(), nullable=False, server_default=""),
        sa.Column(
            "tool_groups",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "tool_names",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("allow_mcp", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "can_request_acceptance",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "skill_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("environment_profile", sa.String(length=64), nullable=True),
        sa.Column("is_builtin", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index(
        "uq_agent_profiles_workspace_role",
        "agent_profiles",
        ["workspace_id", "role_key"],
        unique=True,
        postgresql_where=sa.text("project_id IS NULL"),
    )
    op.create_index(
        "uq_agent_profiles_project_role",
        "agent_profiles",
        ["workspace_id", "project_id", "role_key"],
        unique=True,
        postgresql_where=sa.text("project_id IS NOT NULL"),
    )
    op.create_index("ix_agent_profiles_workspace_id", "agent_profiles", ["workspace_id"])
    op.create_index("ix_agent_profiles_project_id", "agent_profiles", ["project_id"])

    # 2. project_skills
    op.create_table(
        "project_skills",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "project_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("projects.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("slug", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index(
        "uq_project_skills_workspace_slug",
        "project_skills",
        ["workspace_id", "slug"],
        unique=True,
        postgresql_where=sa.text("project_id IS NULL"),
    )
    op.create_index(
        "uq_project_skills_project_slug",
        "project_skills",
        ["workspace_id", "project_id", "slug"],
        unique=True,
        postgresql_where=sa.text("project_id IS NOT NULL"),
    )
    op.create_index("ix_project_skills_workspace_id", "project_skills", ["workspace_id"])
    op.create_index("ix_project_skills_project_id", "project_skills", ["project_id"])

    # 3. playbook_templates
    op.create_table(
        "playbook_templates",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "project_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("projects.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("slug", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("definition", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("is_builtin", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index(
        "uq_playbook_templates_workspace_slug",
        "playbook_templates",
        ["workspace_id", "slug"],
        unique=True,
        postgresql_where=sa.text("project_id IS NULL"),
    )
    op.create_index(
        "uq_playbook_templates_project_slug",
        "playbook_templates",
        ["workspace_id", "project_id", "slug"],
        unique=True,
        postgresql_where=sa.text("project_id IS NOT NULL"),
    )
    op.create_index("ix_playbook_templates_workspace_id", "playbook_templates", ["workspace_id"])
    op.create_index("ix_playbook_templates_project_id", "playbook_templates", ["project_id"])

    # 4. execution_runs
    op.create_table(
        "execution_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "project_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("projects.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "task_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tasks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "plan_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workflow_plans.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "version_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workflow_versions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("playbook_slug", sa.String(length=64), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="running"),
        sa.Column("current_node_key", sa.String(length=64), nullable=True),
        sa.Column("current_execution_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("waiting_nodes_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("iterations", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("rework_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "spent_cost_usd",
            sa.Numeric(precision=14, scale=6),
            nullable=False,
            server_default="0",
        ),
        sa.Column("spent_tokens", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column(
            "limits",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            _in_clause("status", RUN_STATUSES),
            name=op.f("ck_execution_runs_execution_runs_status"),
        ),
        sa.CheckConstraint(
            "waiting_nodes_count >= 0",
            name=op.f("ck_execution_runs_execution_runs_waiting_nodes_count"),
        ),
        sa.CheckConstraint(
            "iterations >= 0",
            name=op.f("ck_execution_runs_execution_runs_iterations"),
        ),
        sa.CheckConstraint(
            "rework_count >= 0",
            name=op.f("ck_execution_runs_execution_runs_rework_count"),
        ),
        sa.CheckConstraint(
            "spent_cost_usd >= 0",
            name=op.f("ck_execution_runs_execution_runs_spent_cost_usd"),
        ),
        sa.CheckConstraint(
            "spent_tokens >= 0",
            name=op.f("ck_execution_runs_execution_runs_spent_tokens"),
        ),
    )
    op.create_index(
        "uq_execution_runs_active",
        "execution_runs",
        ["task_id"],
        unique=True,
        postgresql_where=sa.text(_in_clause("status", RUN_ACTIVE_STATUSES)),
    )
    op.create_index("ix_execution_runs_workspace_id", "execution_runs", ["workspace_id"])
    op.create_index("ix_execution_runs_project_id", "execution_runs", ["project_id"])
    op.create_index("ix_execution_runs_plan_id", "execution_runs", ["plan_id"])
    op.create_index(
        "ix_execution_runs_task_created",
        "execution_runs",
        ["task_id", "created_at", "id"],
    )

    # 5. node_executions
    op.create_table(
        "node_executions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "run_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("execution_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "task_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tasks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "plan_version_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workflow_versions.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("node_key", sa.String(length=64), nullable=False),
        sa.Column("node_type", sa.String(length=32), nullable=False),
        sa.Column("role_key", sa.String(length=32), nullable=True),
        sa.Column("from_role", sa.String(length=32), nullable=True),
        sa.Column("source", sa.String(length=8), nullable=False, server_default="agent"),
        sa.Column("visit_seq", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("retry_seq", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("fanout_group_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "parent_execution_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("node_executions.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("git_branch", sa.String(length=256), nullable=True),
        sa.Column("head_commit_sha", sa.String(length=64), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="queued"),
        sa.Column("outcome", sa.String(length=16), nullable=True),
        sa.Column(
            "input_payload",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("output_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column(
            "session_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("agent_sessions.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "turn_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("agent_turns.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("lease_owner", sa.String(length=128), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            _in_clause("status", EXECUTION_STATUSES),
            name=op.f("ck_node_executions_node_executions_status"),
        ),
        sa.CheckConstraint(
            _in_clause("node_type", NODE_TYPES),
            name=op.f("ck_node_executions_node_executions_node_type"),
        ),
        sa.CheckConstraint(
            "source IN ('agent', 'human')",
            name=op.f("ck_node_executions_node_executions_source"),
        ),
        sa.CheckConstraint(
            "visit_seq >= 1",
            name=op.f("ck_node_executions_node_executions_visit_seq"),
        ),
        sa.CheckConstraint(
            "retry_seq >= 0",
            name=op.f("ck_node_executions_node_executions_retry_seq"),
        ),
        sa.CheckConstraint(
            "attempt >= 1",
            name=op.f("ck_node_executions_node_executions_attempt"),
        ),
        sa.CheckConstraint(
            f"outcome IS NULL OR {_in_clause('outcome', OUTCOMES)}",
            name=op.f("ck_node_executions_node_executions_outcome"),
        ),
        sa.UniqueConstraint(
            "run_id",
            "node_key",
            "visit_seq",
            "retry_seq",
            name="uq_node_executions_run_node_visit_retry",
        ),
    )
    op.create_index(
        "uq_node_executions_active_node",
        "node_executions",
        ["run_id", "node_key"],
        unique=True,
        postgresql_where=sa.text(_in_clause("status", EXECUTION_ACTIVE_STATUSES)),
    )
    op.create_index("ix_node_executions_run_id", "node_executions", ["run_id"])
    op.create_index("ix_node_executions_task_id", "node_executions", ["task_id"])
    op.create_index("ix_node_executions_turn_id", "node_executions", ["turn_id"])
    op.create_index("ix_node_executions_session_id", "node_executions", ["session_id"])
    op.create_index("ix_node_executions_fanout_group_id", "node_executions", ["fanout_group_id"])

    # 6. node_steering_notes
    op.create_table(
        "node_steering_notes",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "task_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tasks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "run_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("execution_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "node_execution_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("node_executions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "turn_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("agent_turns.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column(
            "author_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index(
        "ix_node_steering_notes_node_execution_id",
        "node_steering_notes",
        ["node_execution_id"],
    )
    op.create_index("ix_node_steering_notes_turn_id", "node_steering_notes", ["turn_id"])
    op.create_index("ix_node_steering_notes_task_id", "node_steering_notes", ["task_id"])

    # 7. artifact_revisions
    op.create_table(
        "artifact_revisions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "artifact_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("artifacts.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column(
            "edited_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "version >= 1",
            name=op.f("ck_artifact_revisions_artifact_revisions_version"),
        ),
        sa.UniqueConstraint(
            "artifact_id",
            "version",
            name="uq_artifact_revisions_artifact_version",
        ),
    )
    op.create_index("ix_artifact_revisions_artifact_id", "artifact_revisions", ["artifact_id"])

    # 8. Расширение существующих таблиц (expand-only)
    op.add_column(
        "workflow_versions",
        sa.Column("created_by_execution_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.drop_constraint("workflow_versions_status", "workflow_versions", type_="check")
    op.create_check_constraint(
        "workflow_versions_status",
        "workflow_versions",
        _in_clause("status", NEW_VERSION_STATUSES),
    )

    op.add_column(
        "agent_sessions",
        sa.Column(
            "assistant_mode",
            sa.String(length=16),
            nullable=False,
            server_default="coordinator",
        ),
    )
    op.add_column(
        "agent_sessions",
        sa.Column("node_execution_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_check_constraint(
        "agent_sessions_assistant_mode",
        "agent_sessions",
        "assistant_mode IN ('coordinator', 'pair')",
    )

    op.add_column(
        "artifacts",
        sa.Column(
            "node_execution_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("node_executions.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "artifacts",
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
    )
    op.add_column(
        "artifacts",
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_check_constraint("artifacts_version", "artifacts", "version >= 1")

    op.add_column(
        "approvals",
        sa.Column(
            "execution_run_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("execution_runs.id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    op.add_column(
        "approvals",
        sa.Column(
            "node_execution_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("node_executions.id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    op.drop_constraint("approvals_session_required", "approvals", type_="check")
    op.create_check_constraint(
        "approvals_session_required",
        "approvals",
        NEW_APPROVAL_SESSION_REQUIRED,
    )
    op.drop_constraint("approvals_plan_change_links", "approvals", type_="check")
    op.create_check_constraint(
        "approvals_plan_change_links",
        "approvals",
        NEW_APPROVAL_PLAN_CHANGE_LINKS,
    )

    op.alter_column("questions", "step_id", nullable=True)
    op.alter_column("questions", "session_id", nullable=True)
    op.alter_column("questions", "turn_id", nullable=True)
    op.add_column(
        "questions",
        sa.Column(
            "node_execution_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("node_executions.id", ondelete="CASCADE"),
            nullable=True,
        ),
    )

    op.drop_constraint("notifications_kind", "notifications", type_="check")
    op.create_check_constraint(
        "notifications_kind",
        "notifications",
        _in_clause("kind", NEW_NOTIFICATION_KINDS),
    )

    # 9. Неблокирующие CONCURRENTLY индексы на существующих таблицах
    with op.get_context().autocommit_block():
        op.create_index(
            "ix_approvals_execution_run_id",
            "approvals",
            ["execution_run_id"],
            postgresql_concurrently=True,
        )
        op.create_index(
            "ix_approvals_node_execution_id",
            "approvals",
            ["node_execution_id"],
            postgresql_concurrently=True,
        )
        op.create_index(
            "ix_approvals_task_id",
            "approvals",
            ["task_id"],
            postgresql_concurrently=True,
        )
        op.create_index(
            "uq_questions_pending_node_execution",
            "questions",
            ["node_execution_id"],
            unique=True,
            postgresql_where=sa.text("status = 'pending' AND node_execution_id IS NOT NULL"),
            postgresql_concurrently=True,
        )
        op.create_index(
            "ix_questions_node_execution_id",
            "questions",
            ["node_execution_id"],
            postgresql_concurrently=True,
        )

    # 10. Идемпотентный бэкфилл данных из legacy таблиц
    op.execute(
        sa.text(
            """
            INSERT INTO execution_runs (
                id, workspace_id, project_id, task_id, plan_id, version_id,
                status, current_node_key, current_execution_id, waiting_nodes_count,
                iterations, rework_count, spent_cost_usd, spent_tokens, limits,
                error_code, started_at, finished_at, created_at, updated_at
            )
            SELECT
                wr.id, wr.workspace_id, wr.project_id, wr.task_id, wr.plan_id, wr.version_id,
                wr.status, wr.current_node_key, wr.current_attempt_id,
                CASE WHEN wr.status = 'waiting_human' THEN 1 ELSE 0 END,
                wr.iterations, wr.rework_count, wr.spent_cost_usd, wr.spent_tokens, wr.limits,
                wr.error_code, wr.started_at, wr.finished_at, wr.created_at, wr.updated_at
            FROM workflow_runs AS wr
            ON CONFLICT (id) DO NOTHING
            """
        )
    )
    op.execute(
        sa.text(
            """
            INSERT INTO node_executions (
                id, run_id, task_id, plan_version_id, node_key, node_type, role_key,
                from_role, source, visit_seq, retry_seq, attempt, status, outcome,
                input_payload, output_payload, error_code, session_id, turn_id,
                lease_owner, lease_expires_at, heartbeat_at, deadline_at,
                started_at, finished_at, created_at
            )
            SELECT
                na.id, na.run_id, na.task_id, wr.version_id, na.node_key, na.node_type, na.role_key,
                ts.from_role, COALESCE(ts.source, 'agent'), na.attempt, 0, na.attempt,
                na.status, na.outcome, na.input_payload, na.output_payload, na.error_code,
                na.session_id, na.turn_id, na.lease_owner, na.lease_expires_at,
                na.heartbeat_at, na.deadline_at, na.started_at, na.finished_at, na.created_at
            FROM node_attempts AS na
            JOIN workflow_runs AS wr ON wr.id = na.run_id
            LEFT JOIN task_steps AS ts ON ts.id = na.step_id
            ON CONFLICT (id) DO NOTHING
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE approvals
            SET execution_run_id = run_id
            WHERE run_id IS NOT NULL AND execution_run_id IS NULL
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE approvals AS a
            SET node_execution_id = na.id
            FROM node_attempts AS na
            WHERE a.step_id IS NOT NULL
              AND a.step_id = na.step_id
              AND a.node_execution_id IS NULL
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE questions AS q
            SET node_execution_id = na.id
            FROM node_attempts AS na
            WHERE q.step_id IS NOT NULL
              AND q.step_id = na.step_id
              AND q.node_execution_id IS NULL
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE artifacts AS a
            SET node_execution_id = na.id
            FROM node_attempts AS na
            WHERE a.step_id IS NOT NULL
              AND a.step_id = na.step_id
              AND a.node_execution_id IS NULL
            """
        )
    )
    op.execute(
        sa.text(
            """
            INSERT INTO artifact_revisions (id, artifact_id, version, content, created_at)
            SELECT gen_random_uuid(), a.id, 1, a.content, a.created_at
            FROM artifacts AS a
            WHERE a.kind = 'spec' AND a.content IS NOT NULL
            ON CONFLICT (artifact_id, version) DO NOTHING
            """
        )
    )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(
            "ix_questions_node_execution_id",
            table_name="questions",
            postgresql_concurrently=True,
        )
        op.drop_index(
            "uq_questions_pending_node_execution",
            table_name="questions",
            postgresql_concurrently=True,
        )
        op.drop_index(
            "ix_approvals_task_id",
            table_name="approvals",
            postgresql_concurrently=True,
        )
        op.drop_index(
            "ix_approvals_node_execution_id",
            table_name="approvals",
            postgresql_concurrently=True,
        )
        op.drop_index(
            "ix_approvals_execution_run_id",
            table_name="approvals",
            postgresql_concurrently=True,
        )

    op.drop_constraint("notifications_kind", "notifications", type_="check")
    op.execute(
        sa.text(
            "UPDATE notifications SET kind = 'acceptance_requested' "
            "WHERE kind = 'approval_requested'"
        )
    )
    op.create_check_constraint(
        "notifications_kind",
        "notifications",
        _in_clause("kind", OLD_NOTIFICATION_KINDS),
    )

    op.drop_column("questions", "node_execution_id")
    op.execute(
        sa.text(
            "DELETE FROM questions WHERE step_id IS NULL OR session_id IS NULL OR turn_id IS NULL"
        )
    )
    op.alter_column("questions", "turn_id", nullable=False)
    op.alter_column("questions", "session_id", nullable=False)
    op.alter_column("questions", "step_id", nullable=False)

    op.drop_constraint("approvals_plan_change_links", "approvals", type_="check")
    op.drop_constraint("approvals_session_required", "approvals", type_="check")
    op.execute(
        sa.text(
            "DELETE FROM approvals WHERE "
            "(kind <> 'plan_change' AND (session_id IS NULL OR turn_id IS NULL)) "
            "OR (kind = 'plan_change' AND run_id IS NULL)"
        )
    )
    op.create_check_constraint(
        "approvals_session_required",
        "approvals",
        OLD_APPROVAL_SESSION_REQUIRED,
    )
    op.create_check_constraint(
        "approvals_plan_change_links",
        "approvals",
        OLD_APPROVAL_PLAN_CHANGE_LINKS,
    )
    op.drop_column("approvals", "node_execution_id")
    op.drop_column("approvals", "execution_run_id")

    op.drop_constraint("artifacts_version", "artifacts", type_="check")
    op.drop_column("artifacts", "updated_at")
    op.drop_column("artifacts", "version")
    op.drop_column("artifacts", "node_execution_id")

    op.drop_constraint("agent_sessions_assistant_mode", "agent_sessions", type_="check")
    op.drop_column("agent_sessions", "node_execution_id")
    op.drop_column("agent_sessions", "assistant_mode")

    op.drop_constraint("workflow_versions_status", "workflow_versions", type_="check")
    op.execute(
        sa.text("UPDATE workflow_versions SET status = 'rejected' WHERE status = 'expired'")
    )
    op.create_check_constraint(
        "workflow_versions_status",
        "workflow_versions",
        _in_clause("status", OLD_VERSION_STATUSES),
    )
    op.drop_column("workflow_versions", "created_by_execution_id")

    op.drop_table("artifact_revisions")
    op.drop_table("node_steering_notes")
    op.drop_table("node_executions")
    op.drop_table("execution_runs")
    op.drop_table("playbook_templates")
    op.drop_table("project_skills")
    op.drop_table("agent_profiles")
