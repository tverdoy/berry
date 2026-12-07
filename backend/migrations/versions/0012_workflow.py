"""Движок workflow: планы, версии, прогоны, попытки нод и ссылка шага на попытку

Revision ID: 0012_workflow
Revises: 0011_approvals
Create Date: 2026-12-06

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0012_workflow"
down_revision: str | None = "0011_approvals"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

VERSION_STATUSES = ("pending_approval", "active", "superseded", "rejected")
RUN_STATUSES = ("running", "waiting_human", "completed", "failed", "cancelled")
RUN_ACTIVE_STATUSES = ("running", "waiting_human")
ATTEMPT_STATUSES = ("queued", "running", "waiting_human", "succeeded", "failed", "cancelled")
ATTEMPT_ACTIVE_STATUSES = ("queued", "running", "waiting_human")
NODE_TYPES = ("agent", "human_approval", "gate", "question")
OUTCOMES = ("success", "rework", "failure", "human_reject")


def _in_clause(column: str, values: tuple[str, ...]) -> str:
    """Условие column IN (...) из набора допустимых значений."""

    literals = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({literals})"


def upgrade() -> None:
    # План задачи: у задачи не больше одного плана (D2, D7).
    op.create_table(
        "workflow_plans",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("task_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_workflow_plans_workspace_id_workspaces"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_workflow_plans_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["tasks.id"],
            name=op.f("fk_workflow_plans_task_id_tasks"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_workflow_plans")),
        sa.UniqueConstraint("task_id", name="uq_workflow_plans_task_id"),
    )
    op.create_index("ix_workflow_plans_workspace_id", "workflow_plans", ["workspace_id"])
    op.create_index("ix_workflow_plans_project_id", "workflow_plans", ["project_id"])

    # Версия плана: ноды, рёбра и лимиты в JSONB, версия неизменяема (D2, D7).
    op.create_table(
        "workflow_versions",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("plan_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column(
            "status", sa.String(length=32), nullable=False, server_default="pending_approval"
        ),
        sa.Column("definition", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_by_step_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("created_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        # Ссылка на подтверждение soft: вместе с approvals.plan_version_id она образовала бы
        # цикл внешних ключей, который Alembic перестаёт сверять.
        sa.Column("approval_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("decided_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            _in_clause("status", VERSION_STATUSES),
            name=op.f("ck_workflow_versions_workflow_versions_status"),
        ),
        sa.CheckConstraint(
            "version >= 1",
            name=op.f("ck_workflow_versions_workflow_versions_version"),
        ),
        sa.ForeignKeyConstraint(
            ["plan_id"],
            ["workflow_plans.id"],
            name=op.f("fk_workflow_versions_plan_id_workflow_plans"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["created_by_step_id"],
            ["task_steps.id"],
            name=op.f("fk_workflow_versions_created_by_step_id_task_steps"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["created_by_user_id"],
            ["users.id"],
            name=op.f("fk_workflow_versions_created_by_user_id_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["decided_by"],
            ["users.id"],
            name=op.f("fk_workflow_versions_decided_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_workflow_versions")),
        sa.UniqueConstraint("plan_id", "version", name="uq_workflow_versions_plan_id"),
    )
    # У плана не больше одной активной версии.
    op.create_index(
        "uq_workflow_versions_active",
        "workflow_versions",
        ["plan_id"],
        unique=True,
        postgresql_where=sa.text(_in_clause("status", ("active",))),
    )

    # Прогон плана на задаче (D10, D12).
    op.create_table(
        "workflow_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("task_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("plan_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("version_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="running"),
        sa.Column("current_node_key", sa.String(length=64), nullable=True),
        # Ссылка на текущую попытку soft: вместе с node_attempts.run_id она образовала бы цикл.
        sa.Column("current_attempt_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("iterations", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("rework_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "spent_cost_usd", sa.Numeric(precision=14, scale=6), nullable=False, server_default="0"
        ),
        sa.Column("spent_tokens", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("limits", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column(
            "started_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            _in_clause("status", RUN_STATUSES),
            name=op.f("ck_workflow_runs_workflow_runs_status"),
        ),
        sa.CheckConstraint(
            "iterations >= 0",
            name=op.f("ck_workflow_runs_workflow_runs_iterations"),
        ),
        sa.CheckConstraint(
            "rework_count >= 0",
            name=op.f("ck_workflow_runs_workflow_runs_rework_count"),
        ),
        sa.CheckConstraint(
            "spent_cost_usd >= 0",
            name=op.f("ck_workflow_runs_workflow_runs_spent_cost_usd"),
        ),
        sa.CheckConstraint(
            "spent_tokens >= 0",
            name=op.f("ck_workflow_runs_workflow_runs_spent_tokens"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_workflow_runs_workspace_id_workspaces"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_workflow_runs_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["tasks.id"],
            name=op.f("fk_workflow_runs_task_id_tasks"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["plan_id"],
            ["workflow_plans.id"],
            name=op.f("fk_workflow_runs_plan_id_workflow_plans"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["version_id"],
            ["workflow_versions.id"],
            name=op.f("fk_workflow_runs_version_id_workflow_versions"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_workflow_runs")),
    )
    # У задачи не больше одного активного прогона.
    op.create_index(
        "uq_workflow_runs_active",
        "workflow_runs",
        ["task_id"],
        unique=True,
        postgresql_where=sa.text(_in_clause("status", RUN_ACTIVE_STATUSES)),
    )
    op.create_index("ix_workflow_runs_workspace_id", "workflow_runs", ["workspace_id"])
    op.create_index("ix_workflow_runs_project_id", "workflow_runs", ["project_id"])
    op.create_index("ix_workflow_runs_plan_id", "workflow_runs", ["plan_id"])

    # Попытка ноды плана: lease, heartbeat, срок и ретраи (D8, D13).
    op.create_table(
        "node_attempts",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("task_id", postgresql.UUID(as_uuid=True), nullable=False),
        # Ссылка на шаг задачи soft: вместе с task_steps.attempt_id она образовала бы цикл,
        # а офис не импортирует слой движка (D1).
        sa.Column("step_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("node_key", sa.String(length=64), nullable=False),
        sa.Column("node_type", sa.String(length=32), nullable=False),
        sa.Column("role_key", sa.String(length=32), nullable=True),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="queued"),
        sa.Column("outcome", sa.String(length=16), nullable=True),
        sa.Column("input_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("output_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("session_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("turn_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("lease_owner", sa.String(length=128), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            _in_clause("status", ATTEMPT_STATUSES),
            name=op.f("ck_node_attempts_node_attempts_status"),
        ),
        sa.CheckConstraint(
            _in_clause("node_type", NODE_TYPES),
            name=op.f("ck_node_attempts_node_attempts_node_type"),
        ),
        sa.CheckConstraint(
            "attempt >= 1",
            name=op.f("ck_node_attempts_node_attempts_attempt"),
        ),
        sa.CheckConstraint(
            f"outcome IS NULL OR {_in_clause('outcome', OUTCOMES)}",
            name=op.f("ck_node_attempts_node_attempts_outcome"),
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["workflow_runs.id"],
            name=op.f("fk_node_attempts_run_id_workflow_runs"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["tasks.id"],
            name=op.f("fk_node_attempts_task_id_tasks"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["agent_sessions.id"],
            name=op.f("fk_node_attempts_session_id_agent_sessions"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["turn_id"],
            ["agent_turns.id"],
            name=op.f("fk_node_attempts_turn_id_agent_turns"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_node_attempts")),
        sa.UniqueConstraint("run_id", "node_key", "attempt", name="uq_node_attempts_run_id"),
    )
    # У прогона не больше одной активной попытки.
    op.create_index(
        "uq_node_attempts_active",
        "node_attempts",
        ["run_id"],
        unique=True,
        postgresql_where=sa.text(_in_clause("status", ATTEMPT_ACTIVE_STATUSES)),
    )
    op.create_index("ix_node_attempts_task_id", "node_attempts", ["task_id"])
    op.create_index("ix_node_attempts_turn_id", "node_attempts", ["turn_id"])

    # Шаг задачи ссылается на попытку ноды: ссылка soft по той же причине, что и step_id.
    op.add_column(
        "task_steps", sa.Column("attempt_id", postgresql.UUID(as_uuid=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("task_steps", "attempt_id")

    op.drop_index("ix_node_attempts_turn_id", table_name="node_attempts")
    op.drop_index("ix_node_attempts_task_id", table_name="node_attempts")
    op.drop_index("uq_node_attempts_active", table_name="node_attempts")
    op.drop_table("node_attempts")

    op.drop_index("ix_workflow_runs_plan_id", table_name="workflow_runs")
    op.drop_index("ix_workflow_runs_project_id", table_name="workflow_runs")
    op.drop_index("ix_workflow_runs_workspace_id", table_name="workflow_runs")
    op.drop_index("uq_workflow_runs_active", table_name="workflow_runs")
    op.drop_table("workflow_runs")

    op.drop_index("uq_workflow_versions_active", table_name="workflow_versions")
    op.drop_table("workflow_versions")

    op.drop_index("ix_workflow_plans_project_id", table_name="workflow_plans")
    op.drop_index("ix_workflow_plans_workspace_id", table_name="workflow_plans")
    op.drop_table("workflow_plans")
