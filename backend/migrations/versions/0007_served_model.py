"""Модель, которая ответила на ход: served_model в ходе и расходе

Revision ID: 0007_served_model
Revises: 0006_agent_runtime
Create Date: 2026-12-05

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007_served_model"
down_revision: str | None = "0006_agent_runtime"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Идентификатор модели из ответа провайдера (D15): шлюз может обслужить не ту
    # модель, что запрошена, поэтому значение хранится рядом с настроенной.
    op.add_column("agent_turns", sa.Column("served_model", sa.String(length=128), nullable=True))
    op.add_column(
        "agent_usage",
        sa.Column("served_model_identifier", sa.String(length=128), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("agent_usage", "served_model_identifier")
    op.drop_column("agent_turns", "served_model")
