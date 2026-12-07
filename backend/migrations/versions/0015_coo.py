"""Слой COO: корзины метрик, анализы, находки, IMP и вид уведомления imp_proposed

Revision ID: 0015_coo
Revises: 0014_approvals_plan_run
Create Date: 2026-12-07

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0015_coo"
down_revision: str | None = "0014_approvals_plan_run"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_NOTIFICATION_KINDS = ("question_asked", "acceptance_requested", "task_blocked", "task_done")
NOTIFICATION_KINDS = (*OLD_NOTIFICATION_KINDS, "imp_proposed")


def _in_clause(column: str, values: tuple[str, ...]) -> str:
    """Условие column IN (...) из набора допустимых значений."""

    literals = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({literals})"


def upgrade() -> None:
    op.create_table(
        "coo_analyses",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("window_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("findings_count", sa.Integer(), nullable=False),
        sa.Column("consistency", sa.String(length=16), nullable=True),
        sa.Column("base_seq", sa.BigInteger(), nullable=True),
        sa.Column("trigger", sa.String(length=16), nullable=False),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('running', 'succeeded', 'failed')",
            name=op.f("ck_coo_analyses_coo_analyses_status"),
        ),
        sa.CheckConstraint(
            "trigger IN ('periodic', 'manual')", name=op.f("ck_coo_analyses_coo_analyses_trigger")
        ),
        sa.CheckConstraint(
            "consistency IS NULL OR consistency IN ('current', 'eventual')",
            name=op.f("ck_coo_analyses_coo_analyses_consistency"),
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_coo_analyses_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_coo_analyses_workspace_id_workspaces"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_coo_analyses")),
        sa.UniqueConstraint(
            "project_id", "window_start", "window_end", name="uq_coo_analyses_project_window"
        ),
    )
    op.create_index(
        "ix_coo_analyses_project_started",
        "coo_analyses",
        ["project_id", "started_at"],
        unique=False,
    )
    op.create_table(
        "coo_metric_buckets",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("bucket_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("metric_key", sa.String(length=64), nullable=False),
        sa.Column("dimension", sa.String(length=128), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.Column("sum_value", sa.Float(), nullable=False),
        sa.Column("histogram", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_coo_metric_buckets_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_coo_metric_buckets_workspace_id_workspaces"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_coo_metric_buckets")),
        sa.UniqueConstraint(
            "workspace_id",
            "project_id",
            "bucket_start",
            "metric_key",
            "dimension",
            name="uq_coo_metric_buckets_key",
        ),
    )
    op.create_index(
        "ix_coo_metric_buckets_project_bucket",
        "coo_metric_buckets",
        ["project_id", "bucket_start"],
        unique=False,
    )
    op.create_table(
        "improvements",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("title", sa.String(length=500), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("problem", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=False),
        sa.Column("finding_ids", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("evidence", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("task_id", sa.UUID(), nullable=True),
        sa.Column("result_task_id", sa.UUID(), nullable=True),
        sa.Column("created_by_session_id", sa.UUID(), nullable=True),
        sa.Column("created_by_user_id", sa.UUID(), nullable=True),
        sa.Column("decided_by", sa.UUID(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_comment", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "severity IN ('info', 'warning', 'critical')",
            name=op.f("ck_improvements_improvements_severity"),
        ),
        sa.CheckConstraint(
            "status IN ('proposed', 'accepted', 'rejected', 'converted')",
            name=op.f("ck_improvements_improvements_status"),
        ),
        sa.ForeignKeyConstraint(
            ["created_by_user_id"],
            ["users.id"],
            name=op.f("fk_improvements_created_by_user_id_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["decided_by"],
            ["users.id"],
            name=op.f("fk_improvements_decided_by_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_improvements_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_improvements_workspace_id_workspaces"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_improvements")),
    )
    op.create_index(
        "ix_improvements_project_status", "improvements", ["project_id", "status"], unique=False
    )
    op.create_index("ix_improvements_task_id", "improvements", ["task_id"], unique=False)
    # Пока предложение открыто, второе на ту же тему проекта не создаётся.
    op.create_index(
        "uq_improvements_open_topic",
        "improvements",
        ["project_id", "title"],
        unique=True,
        postgresql_where=sa.text("status IN ('proposed', 'accepted')"),
    )
    op.create_table(
        "coo_findings",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("analysis_id", sa.UUID(), nullable=False),
        sa.Column("kind", sa.String(length=64), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("subject_type", sa.String(length=32), nullable=False),
        sa.Column("subject_id", sa.String(length=128), nullable=False),
        sa.Column("task_id", sa.UUID(), nullable=True),
        sa.Column("run_id", sa.UUID(), nullable=True),
        sa.Column("metric_key", sa.String(length=64), nullable=True),
        sa.Column("observed_value", sa.Float(), nullable=True),
        sa.Column("baseline_value", sa.Float(), nullable=True),
        sa.Column("threshold", sa.Float(), nullable=True),
        sa.Column("evidence", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("tentative", sa.Boolean(), nullable=False),
        sa.Column(
            "detected_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('stuck', 'cycle_time_outlier', 'rework_spike', 'human_wait_overrun', "
            "'cost_overrun', 'failure_cluster', 'imp_triage_stalled')",
            name=op.f("ck_coo_findings_coo_findings_kind"),
        ),
        sa.CheckConstraint(
            "severity IN ('info', 'warning', 'critical')",
            name=op.f("ck_coo_findings_coo_findings_severity"),
        ),
        sa.CheckConstraint(
            "status IN ('open', 'converted', 'dismissed')",
            name=op.f("ck_coo_findings_coo_findings_status"),
        ),
        sa.CheckConstraint(
            "subject_type IN ('task', 'run', 'attempt', 'question', 'approval', 'node_type', "
            "'project', 'imp')",
            name=op.f("ck_coo_findings_coo_findings_subject_type"),
        ),
        sa.ForeignKeyConstraint(
            ["analysis_id"],
            ["coo_analyses.id"],
            name=op.f("fk_coo_findings_analysis_id_coo_analyses"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_coo_findings_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_coo_findings_workspace_id_workspaces"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_coo_findings")),
    )
    op.create_index("ix_coo_findings_analysis_id", "coo_findings", ["analysis_id"], unique=False)
    op.create_index(
        "ix_coo_findings_project_status", "coo_findings", ["project_id", "status"], unique=False
    )
    # Повторное срабатывание правила на том же объекте не создаёт вторую находку;
    # NULLS NOT DISTINCT нужен, чтобы находка без метрики тоже не дублировалась.
    op.create_index(
        "uq_coo_findings_rule_subject",
        "coo_findings",
        ["project_id", "kind", "subject_type", "subject_id", "metric_key"],
        unique=True,
        postgresql_nulls_not_distinct=True,
    )
    # Задача помнит предложение улучшения, из которого создана: soft-ссылка без внешнего ключа.
    op.add_column("tasks", sa.Column("imp_id", sa.UUID(), nullable=True))
    # Уведомление вида imp_proposed ссылается на предложение улучшения: тоже soft-ссылка,
    # потому что слой офиса не импортирует слой COO (D17).
    op.add_column("notifications", sa.Column("imp_id", sa.UUID(), nullable=True))
    # Вид уведомления imp_proposed входит в перечень значений CHECK notifications_kind (D17):
    # констрейнт пересоздаётся с новым списком, существующие уведомления сохраняются.
    op.drop_constraint(op.f("ck_notifications_notifications_kind"), "notifications", type_="check")
    op.create_check_constraint(
        op.f("ck_notifications_notifications_kind"),
        "notifications",
        _in_clause("kind", NOTIFICATION_KINDS),
    )


def downgrade() -> None:
    # Уведомления вида imp_proposed в старой схеме не представимы: строки удаляются,
    # остальные уведомления сохраняются со своими видами.
    op.execute(sa.text("DELETE FROM notifications WHERE kind = 'imp_proposed'"))
    op.drop_constraint(op.f("ck_notifications_notifications_kind"), "notifications", type_="check")
    op.create_check_constraint(
        op.f("ck_notifications_notifications_kind"),
        "notifications",
        _in_clause("kind", OLD_NOTIFICATION_KINDS),
    )
    op.drop_column("notifications", "imp_id")
    op.drop_column("tasks", "imp_id")
    op.drop_index("uq_coo_findings_rule_subject", table_name="coo_findings")
    op.drop_index("ix_coo_findings_project_status", table_name="coo_findings")
    op.drop_index("ix_coo_findings_analysis_id", table_name="coo_findings")
    op.drop_table("coo_findings")
    op.drop_index("uq_improvements_open_topic", table_name="improvements")
    op.drop_index("ix_improvements_task_id", table_name="improvements")
    op.drop_index("ix_improvements_project_status", table_name="improvements")
    op.drop_table("improvements")
    op.drop_index("ix_coo_metric_buckets_project_bucket", table_name="coo_metric_buckets")
    op.drop_table("coo_metric_buckets")
    op.drop_index("ix_coo_analyses_project_started", table_name="coo_analyses")
    op.drop_table("coo_analyses")
