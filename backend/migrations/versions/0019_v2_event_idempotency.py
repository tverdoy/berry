"""Таблица event_idempotency и композитные чекпоинты проекций (txid, seq) (v2, D10)

Revision ID: 0019_v2_event_idempotency
Revises: 0018_v2_iam_redaction
Create Date: 2026-12-09

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from app.core.db_types import XID8
from sqlalchemy.dialects import postgresql

revision: str = "0019_v2_event_idempotency"
down_revision: str | None = "0018_v2_iam_redaction"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

GLOBAL_WORKSPACE_SENTINEL = "00000000-0000-0000-0000-000000000000"


def upgrade() -> None:
    # Непартиционированная таблица идемпотентности позволяет проверять уникальность
    # ключа блокировкой ровно одного ключа без глобального pg_advisory_xact_lock.
    op.create_table(
        "event_idempotency",
        sa.Column("workspace_key", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False),
        sa.Column("event_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("event_seq", sa.BigInteger(), nullable=False),
        sa.Column("retention_class", sa.String(length=16), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint(
            "workspace_key", "idempotency_key", name=op.f("pk_event_idempotency")
        ),
    )
    op.create_index(
        "ix_event_idempotency_retention",
        "event_idempotency",
        ["retention_class", "occurred_at"],
    )

    # Бэкфилл ключей идемпотентности из существующей истории журнала.
    op.execute(
        sa.text(
            """
            INSERT INTO event_idempotency (
                workspace_key,
                idempotency_key,
                event_id,
                event_seq,
                retention_class,
                occurred_at
            )
            SELECT
                COALESCE(workspace_id, '00000000-0000-0000-0000-000000000000'::uuid),
                idempotency_key,
                id,
                seq,
                retention_class,
                occurred_at
            FROM events
            ON CONFLICT (workspace_key, idempotency_key) DO NOTHING
            """
        )
    )

    # Композитные курсоры проекций и снапшотов (txid, seq) для MVCC-чтения без пропусков.
    op.add_column(
        "projection_checkpoints",
        sa.Column("last_txid", XID8(), nullable=False, server_default=sa.text("'0'::xid8")),
    )
    op.add_column(
        "projection_snapshots",
        sa.Column("base_txid", XID8(), nullable=False, server_default=sa.text("'0'::xid8")),
    )


def downgrade() -> None:
    op.drop_column("projection_snapshots", "base_txid")
    op.drop_column("projection_checkpoints", "last_txid")
    op.drop_index("ix_event_idempotency_retention", table_name="event_idempotency")
    op.drop_table("event_idempotency")
