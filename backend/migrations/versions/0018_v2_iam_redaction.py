"""IAM v2 и редакция секретов: is_superadmin, allow_member_acceptance, arguments_redacted.

Revision ID: 0018_v2_iam_redaction
Revises: 0017_hardening
Create Date: 2026-12-09
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0018_v2_iam_redaction"
down_revision: str | None = "0017_hardening"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "is_superadmin",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    # Для существующих установок при апгрейде: самый ранний активный владелец workspace
    # (исходный пользователь bootstrap) получает статус суперадминистратора, если
    # ни одного суперадминистратора ещё нет.
    op.execute(
        sa.text(
            """
            UPDATE users
            SET is_superadmin = true
            WHERE id = (
                SELECT u.id
                FROM users u
                JOIN memberships m ON m.user_id = u.id
                WHERE m.role = 'owner' AND u.is_active = true
                ORDER BY u.created_at ASC, u.id ASC
                LIMIT 1
            )
            AND NOT EXISTS (SELECT 1 FROM users WHERE is_superadmin = true)
            """
        )
    )
    op.add_column(
        "projects",
        sa.Column(
            "allow_member_acceptance",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "agent_tool_calls",
        sa.Column("arguments_redacted", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column(
        "approvals",
        sa.Column("arguments_redacted", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("approvals", "arguments_redacted")
    op.drop_column("agent_tool_calls", "arguments_redacted")
    op.drop_column("projects", "allow_member_acceptance")
    op.drop_column("users", "is_superadmin")
