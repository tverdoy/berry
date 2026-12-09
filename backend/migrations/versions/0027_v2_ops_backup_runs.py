"""Таблица ops_backup_runs для учёта бэкапов и проверок восстановления (D14, 10.2).

Revision ID: 0027_v2_ops_backup_runs
Revises: 0026_v2_engineering_ops
Create Date: 2026-12-10
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0027_v2_ops_backup_runs"
down_revision: str | None = "0026_v2_engineering_ops"
branch_labels: tuple[str, ...] | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "ops_backup_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("duration_seconds", sa.Float(), nullable=False, server_default="0"),
        sa.Column("manifest_sha256", sa.String(length=64), nullable=True),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "kind IN ('backup', 'restore_check')",
            name="ck_ops_backup_runs_ops_backup_runs_kind",
        ),
        sa.CheckConstraint(
            "status IN ('succeeded', 'failed')",
            name="ck_ops_backup_runs_ops_backup_runs_status",
        ),
    )
    op.create_index(
        "ix_ops_backup_runs_kind_finished",
        "ops_backup_runs",
        ["kind", "finished_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_ops_backup_runs_kind_finished", table_name="ops_backup_runs")
    op.drop_table("ops_backup_runs")
