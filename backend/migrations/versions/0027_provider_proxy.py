"""Опциональный прокси провайдера моделей: encrypted_proxy_url и proxy_url_mask.

Revision ID: 0027_provider_proxy
Revises: 0026_v2_engineering_ops
Create Date: 2026-12-10
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0027_provider_proxy"
down_revision = "0026_v2_engineering_ops"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("model_providers", sa.Column("encrypted_proxy_url", sa.Text(), nullable=True))
    op.add_column(
        "model_providers", sa.Column("proxy_url_mask", sa.String(length=512), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("model_providers", "proxy_url_mask")
    op.drop_column("model_providers", "encrypted_proxy_url")
