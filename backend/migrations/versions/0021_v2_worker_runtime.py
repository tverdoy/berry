"""Worker runtime v2: dead_letter, lease agent_turns, periodic_schedules, fillfactor и индексы (D11).

Revision ID: 0021_v2_worker_runtime
Revises: 0020_v2_event_log_partitioning
Create Date: 2026-12-09

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0021_v2_worker_runtime"
down_revision: str | None = "0020_v2_event_log_partitioning"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Расширяем статус jobs значением 'dead_letter' для защиты от poison-pill циклов.
    op.drop_constraint(op.f("ck_jobs_jobs_status"), "jobs", type_="check")
    op.create_check_constraint(
        op.f("ck_jobs_jobs_status"),
        "jobs",
        "status IN ('queued', 'running', 'done', 'failed', 'dead_letter')",
    )

    # 2. Lease на agent_turns и ON DELETE SET NULL на agent_turns.job_id для очистки jobs.
    op.add_column(
        "agent_turns",
        sa.Column("lease_owner", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "agent_turns",
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.drop_constraint(op.f("fk_agent_turns_job_id_jobs"), "agent_turns", type_="foreignkey")
    op.create_foreign_key(
        op.f("fk_agent_turns_job_id_jobs"),
        "agent_turns",
        "jobs",
        ["job_id"],
        ["id"],
        ondelete="SET NULL",
    )

    # 3. Координированный планировщик периодических задач с FOR UPDATE SKIP LOCKED и singleton.
    op.create_table(
        "periodic_schedules",
        sa.Column("job_type", sa.String(length=128), nullable=False),
        sa.Column("queue", sa.String(length=64), nullable=False, server_default="default"),
        sa.Column("interval_seconds", sa.Integer(), nullable=False),
        sa.Column(
            "next_run_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("singleton", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("last_job_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("job_type", name=op.f("pk_periodic_schedules")),
        sa.ForeignKeyConstraint(
            ["last_job_id"],
            ["jobs.id"],
            name=op.f("fk_periodic_schedules_last_job_id_jobs"),
            ondelete="SET NULL",
        ),
    )
    op.create_index("ix_periodic_schedules_next_run_at", "periodic_schedules", ["next_run_at"])

    # 4. HOT-оптимизация для таблиц с частыми UPDATE (last_stream_seq, last_used_at).
    op.execute(sa.text("ALTER TABLE agent_sessions SET (fillfactor = 80)"))
    op.execute(sa.text("ALTER TABLE personal_access_tokens SET (fillfactor = 80)"))

    # 5. Индексы горячих путей создаются неблокирующе (CONCURRENTLY вне транзакции).
    with op.get_context().autocommit_block():
        op.create_index(
            "ix_jobs_type_status",
            "jobs",
            ["type", "status"],
            postgresql_concurrently=True,
        )
        op.create_index(
            "ix_jobs_finished_at",
            "jobs",
            ["finished_at"],
            postgresql_where=sa.text("status IN ('done', 'failed', 'dead_letter')"),
            postgresql_concurrently=True,
        )
        op.create_index(
            "ix_agent_turns_lease",
            "agent_turns",
            ["status", "lease_expires_at"],
            postgresql_where=sa.text("status = 'running'"),
            postgresql_concurrently=True,
        )
        op.create_index(
            "ix_agent_turns_job_id",
            "agent_turns",
            ["job_id"],
            postgresql_concurrently=True,
        )
        op.create_index(
            "ix_tasks_project_status",
            "tasks",
            ["project_id", "status"],
            postgresql_concurrently=True,
        )
        op.create_index(
            "ix_notifications_user_unread",
            "notifications",
            ["user_id", "created_at"],
            postgresql_where=sa.text("read_at IS NULL"),
            postgresql_concurrently=True,
        )
        op.create_index(
            "ix_approvals_status_expires",
            "approvals",
            ["status", "expires_at"],
            postgresql_where=sa.text("status = 'pending'"),
            postgresql_concurrently=True,
        )
        op.create_index(
            "ix_questions_status_expires",
            "questions",
            ["status", "expires_at"],
            postgresql_where=sa.text("status = 'pending'"),
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(
            "ix_questions_status_expires", table_name="questions", postgresql_concurrently=True
        )
        op.drop_index(
            "ix_approvals_status_expires", table_name="approvals", postgresql_concurrently=True
        )
        op.drop_index(
            "ix_notifications_user_unread",
            table_name="notifications",
            postgresql_concurrently=True,
        )
        op.drop_index("ix_tasks_project_status", table_name="tasks", postgresql_concurrently=True)
        op.drop_index(
            "ix_agent_turns_job_id", table_name="agent_turns", postgresql_concurrently=True
        )
        op.drop_index(
            "ix_agent_turns_lease", table_name="agent_turns", postgresql_concurrently=True
        )
        op.drop_index("ix_jobs_finished_at", table_name="jobs", postgresql_concurrently=True)
        op.drop_index("ix_jobs_type_status", table_name="jobs", postgresql_concurrently=True)

    op.execute(sa.text("ALTER TABLE personal_access_tokens RESET (fillfactor)"))
    op.execute(sa.text("ALTER TABLE agent_sessions RESET (fillfactor)"))
    op.drop_index("ix_periodic_schedules_next_run_at", table_name="periodic_schedules")
    op.drop_table("periodic_schedules")

    op.drop_constraint(op.f("fk_agent_turns_job_id_jobs"), "agent_turns", type_="foreignkey")
    op.create_foreign_key(
        op.f("fk_agent_turns_job_id_jobs"),
        "agent_turns",
        "jobs",
        ["job_id"],
        ["id"],
    )
    op.drop_column("agent_turns", "lease_expires_at")
    op.drop_column("agent_turns", "lease_owner")

    op.execute(sa.text("UPDATE jobs SET status = 'failed' WHERE status = 'dead_letter'"))
    op.drop_constraint(op.f("ck_jobs_jobs_status"), "jobs", type_="check")
    op.create_check_constraint(
        op.f("ck_jobs_jobs_status"),
        "jobs",
        "status IN ('queued', 'running', 'done', 'failed')",
    )
