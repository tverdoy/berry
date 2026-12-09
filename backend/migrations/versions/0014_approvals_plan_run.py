"""Подтверждение версии плана: ссылка на прогон и необязательные сессия и ход

Revision ID: 0014_approvals_plan_run
Revises: 0013_approvals_plan_change
Create Date: 2026-12-07

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0014_approvals_plan_run"
down_revision: str | None = "0013_approvals_plan_change"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SESSION_REQUIRED = "(kind = 'plan_change') OR (session_id IS NOT NULL AND turn_id IS NOT NULL)"
PLAN_CHANGE_LINKS = (
    "(kind <> 'plan_change') OR "
    "(task_id IS NOT NULL AND plan_version_id IS NOT NULL AND run_id IS NOT NULL)"
)


def upgrade() -> None:
    # Подтверждение версии плана ссылается на прогон, во время которого оно создано (D7).
    op.add_column("approvals", sa.Column("run_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        op.f("fk_approvals_run_id_workflow_runs"),
        "approvals",
        "workflow_runs",
        ["run_id"],
        ["id"],
        ondelete="CASCADE",
    )
    with op.get_context().autocommit_block():
        op.create_index(
            op.f("ix_approvals_run_id"),
            "approvals",
            ["run_id"],
            unique=False,
            postgresql_concurrently=True,
        )
    # Подтверждение версии плана может создать человек: сессии и хода у него нет.
    op.alter_column(
        "approvals", "session_id", existing_type=postgresql.UUID(as_uuid=True), nullable=True
    )
    op.alter_column(
        "approvals", "turn_id", existing_type=postgresql.UUID(as_uuid=True), nullable=True
    )
    op.create_check_constraint(
        op.f("ck_approvals_approvals_session_required"), "approvals", SESSION_REQUIRED
    )
    op.create_check_constraint(
        op.f("ck_approvals_approvals_plan_change_links"), "approvals", PLAN_CHANGE_LINKS
    )


def downgrade() -> None:
    # Подтверждения версий планов в старой схеме не представимы: строки вида plan_change
    # удаляются, подтверждения вызовов и приёмки задач сохраняются со своими статусами.
    op.execute(sa.text("DELETE FROM approvals WHERE kind = 'plan_change'"))
    op.drop_constraint(op.f("ck_approvals_approvals_plan_change_links"), "approvals", type_="check")
    op.drop_constraint(op.f("ck_approvals_approvals_session_required"), "approvals", type_="check")
    op.alter_column(
        "approvals", "turn_id", existing_type=postgresql.UUID(as_uuid=True), nullable=False
    )
    op.alter_column(
        "approvals", "session_id", existing_type=postgresql.UUID(as_uuid=True), nullable=False
    )
    op.drop_index(op.f("ix_approvals_run_id"), table_name="approvals")
    op.drop_constraint(op.f("fk_approvals_run_id_workflow_runs"), "approvals", type_="foreignkey")
    op.drop_column("approvals", "run_id")
