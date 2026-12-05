"""Event log: триггер append-only не отменяет удаление в режиме удержания

Триггер возвращал NULL для BEFORE DELETE, что молча отменяло удаление строки даже при
включённом режиме политики удержания. Теперь в режиме удержания возвращается OLD.

Revision ID: 0003_event_log_retention_delete
Revises: 0002_event_log
Create Date: 2026-12-04

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0003_event_log_retention_delete"
down_revision: str | None = "0002_event_log"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APPEND_ONLY_FUNCTION = """
CREATE OR REPLACE FUNCTION events_append_only() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        RAISE EXCEPTION 'event log is append-only: UPDATE is not allowed'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    IF TG_OP = 'DELETE' THEN
        IF current_setting('berry.retention', true) IS DISTINCT FROM 'on' THEN
            RAISE EXCEPTION 'event log is append-only: DELETE is allowed only by the retention policy'
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        RETURN OLD;
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;
"""

PREVIOUS_FUNCTION = """
CREATE OR REPLACE FUNCTION events_append_only() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        RAISE EXCEPTION 'event log is append-only: UPDATE is not allowed'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    IF TG_OP = 'DELETE' AND current_setting('berry.retention', true) IS DISTINCT FROM 'on' THEN
        RAISE EXCEPTION 'event log is append-only: DELETE is allowed only by the retention policy'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;
"""


def upgrade() -> None:
    op.execute(APPEND_ONLY_FUNCTION)


def downgrade() -> None:
    op.execute(PREVIOUS_FUNCTION)
