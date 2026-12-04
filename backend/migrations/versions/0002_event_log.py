"""Event log: append-only журнал, проекции и снапшоты

Revision ID: 0002_event_log
Revises: 0001_foundation
Create Date: 2026-12-04

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002_event_log"
down_revision: str | None = "0001_foundation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Append-only на уровне БД: UPDATE запрещён всегда, DELETE — только в режиме политики
# удержания, который включается на время транзакции (SET LOCAL berry.retention = 'on').
APPEND_ONLY_FUNCTION = """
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
    op.create_table(
        "events",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "seq",
            sa.BigInteger(),
            sa.Identity(start=1, increment=1, always=True),
            nullable=False,
        ),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("actor_type", sa.String(length=16), nullable=False),
        sa.Column("actor_id", sa.String(length=128), nullable=True),
        sa.Column("type", sa.String(length=128), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("correlation_id", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False),
        sa.Column(
            "retention_class", sa.String(length=16), nullable=False, server_default="default"
        ),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("actor_type IN ('user', 'agent', 'system')", name="events_actor_type"),
        sa.CheckConstraint(
            "retention_class IN ('default', 'audit')", name="events_retention_class"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_events")),
        sa.UniqueConstraint("seq", name="uq_events_seq"),
    )
    # Ключ идемпотентности уникален в пределах workspace; NULLS NOT DISTINCT нужен,
    # чтобы глобальные события доступа без workspace тоже дедуплицировались.
    op.create_index(
        "uq_events_idempotency",
        "events",
        ["workspace_id", "idempotency_key"],
        unique=True,
        postgresql_nulls_not_distinct=True,
    )
    op.create_index("ix_events_workspace_seq", "events", ["workspace_id", "seq"])
    op.create_index("ix_events_workspace_type_seq", "events", ["workspace_id", "type", "seq"])
    op.create_index("ix_events_occurred_at", "events", ["occurred_at"])
    op.create_index("ix_events_correlation_id", "events", ["correlation_id"])
    op.create_index("ix_events_retention", "events", ["retention_class", "occurred_at"])
    op.execute(
        "CREATE INDEX ix_events_entity ON events "
        "(jsonb_extract_path_text(payload, 'entity_type'), "
        "jsonb_extract_path_text(payload, 'entity_id'), seq)"
    )
    op.execute(APPEND_ONLY_FUNCTION)
    op.execute(
        "CREATE TRIGGER events_append_only BEFORE UPDATE OR DELETE ON events "
        "FOR EACH ROW EXECUTE FUNCTION events_append_only()"
    )

    op.create_table(
        "projection_checkpoints",
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("last_seq", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("name", name=op.f("pk_projection_checkpoints")),
    )
    op.create_table(
        "projection_snapshots",
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("base_seq", sa.BigInteger(), nullable=False),
        sa.Column("state", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("name", name=op.f("pk_projection_snapshots")),
    )
    op.create_table(
        "workspace_activity",
        sa.Column("workspace_key", sa.String(length=64), nullable=False),
        sa.Column("event_type", sa.String(length=128), nullable=False),
        sa.Column("event_count", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("last_seq", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("last_occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("workspace_key", "event_type", name=op.f("pk_workspace_activity")),
    )


def downgrade() -> None:
    op.drop_table("workspace_activity")
    op.drop_table("projection_snapshots")
    op.drop_table("projection_checkpoints")
    op.execute("DROP TRIGGER IF EXISTS events_append_only ON events")
    op.execute("DROP FUNCTION IF EXISTS events_append_only()")
    op.drop_index("ix_events_entity", table_name="events")
    op.drop_index("ix_events_retention", table_name="events")
    op.drop_index("ix_events_correlation_id", table_name="events")
    op.drop_index("ix_events_occurred_at", table_name="events")
    op.drop_index("ix_events_workspace_type_seq", table_name="events")
    op.drop_index("ix_events_workspace_seq", table_name="events")
    op.drop_index("uq_events_idempotency", table_name="events")
    op.drop_table("events")
