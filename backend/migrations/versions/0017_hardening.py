"""Режим запуска демона песочницы в записи песочницы

Revision ID: 0017_hardening
Revises: 0016_event_retention_metrics
Create Date: 2026-12-07

Номер миграции определяется порядком мерджа: Phase 5 занимает 0012-0014, Phase 7 —
0015-0016. При слиянии с этими ветками `down_revision` переставляется на голову
объединённой линии.

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017_hardening"
down_revision: str | None = "0016_event_retention_metrics"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Режим запуска демона в записях, созданных до Phase 8 (D3).
SANDBOX_DOCKER_MODE_UNKNOWN = "unknown"


def upgrade() -> None:
    # Режим запуска демона песочницы: в записях, созданных до Phase 8, — unknown.
    op.add_column(
        "sandbox_runs",
        sa.Column(
            "docker_mode",
            sa.String(length=32),
            nullable=False,
            server_default=SANDBOX_DOCKER_MODE_UNKNOWN,
        ),
    )


def downgrade() -> None:
    op.drop_column("sandbox_runs", "docker_mode")
