"""Единая сущность подтверждений: tool_approvals переименовывается в approvals

Revision ID: 0011_approvals
Revises: 0010_office_core
Create Date: 2026-12-06

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0011_approvals"
down_revision: str | None = "0010_office_core"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APPROVAL_STATUSES = ("pending", "approved", "denied", "expired", "cancelled")
APPROVAL_KINDS = ("tool_call", "task_acceptance")

# Внешние ключи подтверждения: старые и новые имена по соглашению об именах.
FOREIGN_KEYS = (
    ("session_id", "agent_sessions", "CASCADE"),
    ("turn_id", "agent_turns", "CASCADE"),
    ("tool_call_id", "agent_tool_calls", "CASCADE"),
    ("decided_by", "users", "SET NULL"),
)


def _in_clause(column: str, values: tuple[str, ...]) -> str:
    """Условие column IN (...) из набора допустимых значений."""

    literals = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({literals})"


def upgrade() -> None:
    # Единая сущность подтверждений: вызов тулза и приёмка задачи (D6).
    op.rename_table("tool_approvals", "approvals")

    # Ограничения и индексы переименовываются под новое имя таблицы.
    op.drop_constraint(
        op.f("ck_tool_approvals_tool_approvals_status"), "approvals", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_approvals_approvals_status"),
        "approvals",
        _in_clause("status", APPROVAL_STATUSES),
    )
    op.drop_constraint(op.f("pk_tool_approvals"), "approvals", type_="primary")
    op.create_primary_key(op.f("pk_approvals"), "approvals", ["id"])
    for column, referred, ondelete in FOREIGN_KEYS:
        op.drop_constraint(
            op.f(f"fk_tool_approvals_{column}_{referred}"), "approvals", type_="foreignkey"
        )
        op.create_foreign_key(
            op.f(f"fk_approvals_{column}_{referred}"),
            "approvals",
            referred,
            [column],
            ["id"],
            ondelete=ondelete,
        )
    op.drop_index("ix_tool_approvals_session_id", table_name="approvals")
    op.create_index("ix_approvals_session_id", "approvals", ["session_id"])
    op.drop_index("ix_tool_approvals_status", table_name="approvals")
    op.create_index("ix_approvals_status", "approvals", ["status"])

    # Вызов тулза — не более одного подтверждения: уникальность становится частичной,
    # потому что у приёмки задачи вызова нет.
    op.drop_constraint(op.f("uq_tool_approvals_tool_call_id"), "approvals", type_="unique")
    op.alter_column("approvals", "tool_call_id", existing_type=postgresql.UUID(as_uuid=True), nullable=True)
    op.create_index(
        "uq_approvals_tool_call_id",
        "approvals",
        ["tool_call_id"],
        unique=True,
        postgresql_where=sa.text("tool_call_id IS NOT NULL"),
    )

    # Вид подтверждения и поля приёмки задачи; существующие строки — вызовы тулзов.
    op.add_column(
        "approvals",
        sa.Column("kind", sa.String(length=16), nullable=False, server_default="tool_call"),
    )
    op.add_column(
        "approvals", sa.Column("task_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.add_column(
        "approvals", sa.Column("step_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.add_column("approvals", sa.Column("summary", sa.Text(), nullable=True))
    op.alter_column("approvals", "tool_name", existing_type=sa.String(length=128), nullable=True)
    op.alter_column(
        "approvals",
        "arguments",
        existing_type=postgresql.JSONB(astext_type=sa.Text()),
        nullable=True,
    )
    op.create_check_constraint(
        op.f("ck_approvals_approvals_kind"),
        "approvals",
        _in_clause("kind", APPROVAL_KINDS),
    )
    op.create_foreign_key(
        op.f("fk_approvals_task_id_tasks"),
        "approvals",
        "tasks",
        ["task_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        op.f("fk_approvals_step_id_task_steps"),
        "approvals",
        "task_steps",
        ["step_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        op.f("fk_notifications_approval_id_approvals"),
        "notifications",
        "approvals",
        ["approval_id"],
        ["id"],
        ondelete="CASCADE",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("fk_notifications_approval_id_approvals"), "notifications", type_="foreignkey"
    )
    op.drop_constraint(op.f("fk_approvals_step_id_task_steps"), "approvals", type_="foreignkey")
    op.drop_constraint(op.f("fk_approvals_task_id_tasks"), "approvals", type_="foreignkey")
    op.drop_constraint(op.f("ck_approvals_approvals_kind"), "approvals", type_="check")
    op.drop_column("approvals", "summary")
    op.drop_column("approvals", "step_id")
    op.drop_column("approvals", "task_id")
    op.drop_column("approvals", "kind")

    # Приёмки задач в старой схеме не представимы: строки без вызова тулза удаляются,
    # подтверждения вызовов и их статусы сохраняются.
    op.execute(sa.text("DELETE FROM approvals WHERE tool_call_id IS NULL"))
    op.drop_index("uq_approvals_tool_call_id", table_name="approvals")
    op.alter_column("approvals", "tool_call_id", existing_type=postgresql.UUID(as_uuid=True), nullable=False)
    op.create_unique_constraint("uq_tool_approvals_tool_call_id", "approvals", ["tool_call_id"])
    op.alter_column("approvals", "tool_name", existing_type=sa.String(length=128), nullable=False)
    op.alter_column(
        "approvals",
        "arguments",
        existing_type=postgresql.JSONB(astext_type=sa.Text()),
        nullable=False,
    )

    # Ограничения и индексы возвращают имена старой таблицы.
    op.drop_index("ix_approvals_status", table_name="approvals")
    op.create_index("ix_tool_approvals_status", "approvals", ["status"])
    op.drop_index("ix_approvals_session_id", table_name="approvals")
    op.create_index("ix_tool_approvals_session_id", "approvals", ["session_id"])
    for column, referred, ondelete in FOREIGN_KEYS:
        op.drop_constraint(
            op.f(f"fk_approvals_{column}_{referred}"), "approvals", type_="foreignkey"
        )
        op.create_foreign_key(
            op.f(f"fk_tool_approvals_{column}_{referred}"),
            "approvals",
            referred,
            [column],
            ["id"],
            ondelete=ondelete,
        )
    op.drop_constraint(op.f("pk_approvals"), "approvals", type_="primary")
    op.create_primary_key(op.f("pk_tool_approvals"), "approvals", ["id"])
    op.drop_constraint(op.f("ck_approvals_approvals_status"), "approvals", type_="check")
    op.create_check_constraint(
        op.f("ck_tool_approvals_tool_approvals_status"),
        "approvals",
        _in_clause("status", APPROVAL_STATUSES),
    )
    op.rename_table("approvals", "tool_approvals")
