"""Класс удержания metrics: события метрик COO хранятся по своему сроку

Revision ID: 0016_event_retention_metrics
Revises: 0015_coo
Create Date: 2026-12-07

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016_event_retention_metrics"
down_revision: str | None = "0015_coo"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_RETENTION_CLASSES = ("default", "audit")
RETENTION_CLASSES = ("default", "audit", "metrics")


def _in_clause(column: str, values: tuple[str, ...]) -> str:
    """Условие column IN (...) из набора допустимых значений."""

    literals = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({literals})"


def upgrade() -> None:
    # Класс metrics добавляется в допустимые значения: события классов default и audit
    # сохраняются со своими классами, история не переписывается (D10).
    op.drop_constraint(op.f("ck_events_events_retention_class"), "events", type_="check")
    op.create_check_constraint(
        op.f("ck_events_events_retention_class"),
        "events",
        _in_clause("retention_class", RETENTION_CLASSES),
    )


def downgrade() -> None:
    # События класса metrics в старой схеме не представимы: они переводятся в default,
    # события классов default и audit сохраняются. Триггер append-only временно снимается
    # в рамках транзакции отката и восстанавливается сразу после обновления.
    op.execute(sa.text("DROP TRIGGER IF EXISTS events_append_only ON events"))
    op.execute(
        sa.text("UPDATE events SET retention_class = 'default' WHERE retention_class = 'metrics'")
    )
    op.drop_constraint(op.f("ck_events_events_retention_class"), "events", type_="check")
    op.create_check_constraint(
        op.f("ck_events_events_retention_class"),
        "events",
        _in_clause("retention_class", OLD_RETENTION_CLASSES),
    )
    op.execute(
        sa.text(
            "CREATE TRIGGER events_append_only BEFORE UPDATE OR DELETE ON events "
            "FOR EACH ROW EXECUTE FUNCTION events_append_only()"
        )
    )
