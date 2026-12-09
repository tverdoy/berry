"""v2 Engineering Ops: coo_observations, частичный индекс находок и замкнутый цикл IMP.

Revision ID: 0026_v2_engineering_ops
Revises: 0025_v2_workflow_profiles
Create Date: 2026-12-10
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0026_v2_engineering_ops"
down_revision = "0025_v2_workflow_profiles"
branch_labels = None
depends_on = None

OBSERVATION_KINDS = "'node', 'run', 'run_cancelled', 'human_wait', 'usage'"
IMP_CATEGORIES = "'prompt', 'playbook', 'model', 'environment', 'policy', 'process'"
IMPACT_STATUSES = "'pending', 'improved', 'no_change', 'regressed', 'insufficient_data'"
SUBJECT_TYPES_V2 = (
    "'task', 'run', 'attempt', 'question', 'approval', 'node_type', "
    "'role', 'node', 'model', 'project', 'imp'"
)
SUBJECT_TYPES_V1 = "'task', 'run', 'attempt', 'question', 'approval', 'node_type', 'project', 'imp'"


def upgrade() -> None:
    # 1. Новая таблица фактов `coo_observations` для точных p50/p90 с 1-го дня (D12).
    op.create_table(
        "coo_observations",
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
        sa.Column("event_seq", sa.BigInteger(), nullable=False),
        sa.Column("event_txid", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("task_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("run_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("role_key", sa.String(length=64), nullable=True),
        sa.Column("node_key", sa.String(length=128), nullable=True),
        sa.Column("node_type", sa.String(length=32), nullable=True),
        sa.Column("model_id", sa.String(length=128), nullable=True),
        sa.Column("outcome", sa.String(length=32), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("wait_kind", sa.String(length=32), nullable=True),
        sa.Column("active_duration_ms", sa.BigInteger(), nullable=True),
        sa.Column("wall_duration_ms", sa.BigInteger(), nullable=True),
        sa.Column("cost_usd", sa.Float(), nullable=True),
        sa.Column("tokens", sa.Integer(), nullable=True),
        sa.CheckConstraint(
            f"kind IN ({OBSERVATION_KINDS})",
            name=op.f("ck_coo_observations_coo_observations_kind"),
        ),
        sa.UniqueConstraint("event_seq", "kind", name="uq_coo_observations_event_kind"),
    )
    op.create_index(
        "ix_coo_observations_project_time",
        "coo_observations",
        ["project_id", "occurred_at"],
    )
    op.create_index(
        "ix_coo_observations_project_kind_time",
        "coo_observations",
        ["project_id", "kind", "occurred_at"],
    )
    op.create_index("ix_coo_observations_task", "coo_observations", ["task_id"])

    # 2. Асинхронный цикл `coo_analyses` (session_id, turn_id, error_code).
    op.add_column(
        "coo_analyses", sa.Column("session_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.add_column(
        "coo_analyses", sa.Column("turn_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.add_column("coo_analyses", sa.Column("error_code", sa.String(length=64), nullable=True))

    # 3. Измерение находки и расширение `subject_type` в `coo_findings`.
    op.add_column("coo_findings", sa.Column("dimension", sa.String(length=128), nullable=True))
    op.drop_constraint(
        op.f("ck_coo_findings_coo_findings_subject_type"), "coo_findings", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_coo_findings_coo_findings_subject_type"),
        "coo_findings",
        f"subject_type IN ({SUBJECT_TYPES_V2})",
    )

    # 4. Замкнутый цикл `improvements`: категория, предлагаемое изменение, cooldown и эффект.
    op.add_column("improvements", sa.Column("category", sa.String(length=32), nullable=True))
    op.add_column("improvements", sa.Column("proposed_change", sa.Text(), nullable=True))
    op.add_column("improvements", sa.Column("dedup_key", sa.String(length=255), nullable=True))
    op.add_column(
        "improvements", sa.Column("cooldown_until", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "improvements",
        sa.Column("metric_snapshot_before", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column(
        "improvements",
        sa.Column("metric_snapshot_after", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column("improvements", sa.Column("impact_status", sa.String(length=32), nullable=True))
    op.add_column(
        "improvements",
        sa.Column("impact_checked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_check_constraint(
        op.f("ck_improvements_improvements_category"),
        "improvements",
        f"category IS NULL OR category IN ({IMP_CATEGORIES})",
    )
    op.create_check_constraint(
        op.f("ck_improvements_improvements_impact_status"),
        "improvements",
        f"impact_status IS NULL OR impact_status IN ({IMPACT_STATUSES})",
    )

    # 5. Неблокирующие индексы на существующих таблицах (CONCURRENTLY).
    with op.get_context().autocommit_block():
        op.create_index(
            "ix_coo_analyses_turn_id",
            "coo_analyses",
            ["turn_id"],
            postgresql_concurrently=True,
        )
        op.drop_index(
            "uq_coo_findings_rule_subject",
            table_name="coo_findings",
            postgresql_concurrently=True,
            if_exists=True,
        )
        op.create_index(
            "uq_coo_findings_open",
            "coo_findings",
            ["project_id", "kind", "subject_type", "subject_id", "metric_key", "dimension"],
            unique=True,
            postgresql_nulls_not_distinct=True,
            postgresql_where=sa.text("status = 'open'"),
            postgresql_concurrently=True,
        )
        op.create_index(
            "ix_improvements_project_dedup",
            "improvements",
            ["project_id", "dedup_key"],
            postgresql_concurrently=True,
        )
        op.create_index(
            "ix_improvements_result_task_id",
            "improvements",
            ["result_task_id"],
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(
            "ix_improvements_result_task_id",
            table_name="improvements",
            postgresql_concurrently=True,
            if_exists=True,
        )
        op.drop_index(
            "ix_improvements_project_dedup",
            table_name="improvements",
            postgresql_concurrently=True,
            if_exists=True,
        )
        op.drop_index(
            "uq_coo_findings_open",
            table_name="coo_findings",
            postgresql_concurrently=True,
            if_exists=True,
        )
        op.create_index(
            "uq_coo_findings_rule_subject",
            "coo_findings",
            ["project_id", "kind", "subject_type", "subject_id", "metric_key"],
            unique=True,
            postgresql_nulls_not_distinct=True,
            postgresql_concurrently=True,
        )
        op.drop_index(
            "ix_coo_analyses_turn_id",
            table_name="coo_analyses",
            postgresql_concurrently=True,
            if_exists=True,
        )

    op.drop_constraint(
        op.f("ck_improvements_improvements_impact_status"), "improvements", type_="check"
    )
    op.drop_constraint(op.f("ck_improvements_improvements_category"), "improvements", type_="check")
    op.drop_column("improvements", "impact_checked_at")
    op.drop_column("improvements", "impact_status")
    op.drop_column("improvements", "metric_snapshot_after")
    op.drop_column("improvements", "metric_snapshot_before")
    op.drop_column("improvements", "cooldown_until")
    op.drop_column("improvements", "dedup_key")
    op.drop_column("improvements", "proposed_change")
    op.drop_column("improvements", "category")

    op.drop_constraint(
        op.f("ck_coo_findings_coo_findings_subject_type"), "coo_findings", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_coo_findings_coo_findings_subject_type"),
        "coo_findings",
        f"subject_type IN ({SUBJECT_TYPES_V1})",
    )
    op.drop_column("coo_findings", "dimension")

    op.drop_column("coo_analyses", "error_code")
    op.drop_column("coo_analyses", "turn_id")
    op.drop_column("coo_analyses", "session_id")

    op.drop_index("ix_coo_observations_task", table_name="coo_observations")
    op.drop_index("ix_coo_observations_project_kind_time", table_name="coo_observations")
    op.drop_index("ix_coo_observations_project_time", table_name="coo_observations")
    op.drop_table("coo_observations")
