"""Подтверждение новой версии плана: вид plan_change и ссылка на версию

Revision ID: 0013_approvals_plan_change
Revises: 0012_workflow
Create Date: 2026-12-06

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0013_approvals_plan_change"
down_revision: str | None = "0012_workflow"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_APPROVAL_KINDS = ("tool_call", "task_acceptance")
APPROVAL_KINDS = ("tool_call", "task_acceptance", "plan_change")


def _in_clause(column: str, values: tuple[str, ...]) -> str:
    """Условие column IN (...) из набора допустимых значений."""

    literals = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({literals})"


def upgrade() -> None:
    # Подтверждение версии плана: версия, на которую оно ссылается (D7).
    op.add_column(
        "approvals", sa.Column("plan_version_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.create_foreign_key(
        op.f("fk_approvals_plan_version_id_workflow_versions"),
        "approvals",
        "workflow_versions",
        ["plan_version_id"],
        ["id"],
        ondelete="CASCADE",
    )
    # Существующие подтверждения сохраняются со своими статусами: вид plan_change добавляется
    # в допустимые значения, а не переписывает прежние строки.
    op.drop_constraint(op.f("ck_approvals_approvals_kind"), "approvals", type_="check")
    op.create_check_constraint(
        op.f("ck_approvals_approvals_kind"),
        "approvals",
        _in_clause("kind", APPROVAL_KINDS),
    )


def downgrade() -> None:
    # Подтверждения версий планов в старой схеме не представимы: строки вида plan_change
    # удаляются, подтверждения вызовов и приёмки задач сохраняются со своими статусами.
    op.execute(sa.text("DELETE FROM approvals WHERE kind = 'plan_change'"))
    op.drop_constraint(op.f("ck_approvals_approvals_kind"), "approvals", type_="check")
    op.create_check_constraint(
        op.f("ck_approvals_approvals_kind"),
        "approvals",
        _in_clause("kind", OLD_APPROVAL_KINDS),
    )
    op.drop_constraint(
        op.f("fk_approvals_plan_version_id_workflow_versions"), "approvals", type_="foreignkey"
    )
    op.drop_column("approvals", "plan_version_id")
