"""Реестр провайдеров моделей: провайдеры, модели, назначения и fallback-цепочки

Revision ID: 0005_model_providers
Revises: 0004_identity
Create Date: 2026-12-05

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005_model_providers"
down_revision: str | None = "0004_identity"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "model_providers",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("type", sa.String(length=32), nullable=False),
        sa.Column("base_url", sa.String(length=512), nullable=False),
        sa.Column("encrypted_key", sa.Text(), nullable=False),
        sa.Column("key_mask", sa.String(length=32), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "type IN ('openai_compatible', 'anthropic')",
            name=op.f("ck_model_providers_model_providers_type"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_model_providers_workspace_id_workspaces"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_model_providers")),
        sa.UniqueConstraint("workspace_id", "name", name="uq_model_providers_workspace_id"),
    )
    op.create_index("ix_model_providers_workspace_id", "model_providers", ["workspace_id"])

    op.create_table(
        "provider_models",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("provider_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("model_id", sa.String(length=128), nullable=False),
        sa.Column("display_name", sa.String(length=128), nullable=False),
        sa.Column("supports_streaming", sa.Boolean(), nullable=False),
        sa.Column("supports_tools", sa.Boolean(), nullable=False),
        sa.Column("supports_images", sa.Boolean(), nullable=False),
        sa.Column("supports_prompt_caching", sa.Boolean(), nullable=False),
        sa.Column("context_window", sa.Integer(), nullable=False),
        sa.Column("max_output_tokens", sa.Integer(), nullable=False),
        sa.Column("input_price_per_million", sa.Numeric(precision=14, scale=6), nullable=True),
        sa.Column("output_price_per_million", sa.Numeric(precision=14, scale=6), nullable=True),
        sa.Column("cached_price_per_million", sa.Numeric(precision=14, scale=6), nullable=True),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "currency = 'USD'", name=op.f("ck_provider_models_provider_models_currency")
        ),
        sa.CheckConstraint(
            "context_window > 0", name=op.f("ck_provider_models_provider_models_context_window")
        ),
        sa.CheckConstraint(
            "max_output_tokens > 0",
            name=op.f("ck_provider_models_provider_models_max_output_tokens"),
        ),
        sa.ForeignKeyConstraint(
            ["provider_id"],
            ["model_providers.id"],
            name=op.f("fk_provider_models_provider_id_model_providers"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_provider_models")),
        sa.UniqueConstraint("provider_id", "model_id", name="uq_provider_models_provider_id"),
    )
    op.create_index("ix_provider_models_provider_id", "provider_models", ["provider_id"])

    op.create_table(
        "model_assignments",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("scope", sa.String(length=16), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "(project_id IS NULL) = (scope = 'workspace')",
            name=op.f("ck_model_assignments_model_assignments_scope"),
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_model_assignments_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_model_assignments_workspace_id_workspaces"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_model_assignments")),
    )
    op.create_index(
        "uq_model_assignments_workspace",
        "model_assignments",
        ["workspace_id"],
        unique=True,
        postgresql_where=sa.text("project_id IS NULL"),
    )
    op.create_index(
        "uq_model_assignments_project",
        "model_assignments",
        ["project_id"],
        unique=True,
        postgresql_where=sa.text("project_id IS NOT NULL"),
    )

    op.create_table(
        "model_assignment_targets",
        sa.Column("assignment_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("model_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.CheckConstraint(
            "position >= 1 AND position <= 5",
            name=op.f("ck_model_assignment_targets_model_assignment_targets_position"),
        ),
        sa.ForeignKeyConstraint(
            ["assignment_id"],
            ["model_assignments.id"],
            name=op.f("fk_model_assignment_targets_assignment_id_model_assignments"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["model_id"],
            ["provider_models.id"],
            name=op.f("fk_model_assignment_targets_model_id_provider_models"),
        ),
        sa.PrimaryKeyConstraint(
            "assignment_id", "position", name=op.f("pk_model_assignment_targets")
        ),
        sa.UniqueConstraint(
            "assignment_id", "model_id", name="uq_model_assignment_targets_assignment_id"
        ),
    )
    op.create_index(
        "ix_model_assignment_targets_model_id", "model_assignment_targets", ["model_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_model_assignment_targets_model_id", table_name="model_assignment_targets")
    op.drop_table("model_assignment_targets")
    op.drop_index("uq_model_assignments_project", table_name="model_assignments")
    op.drop_index("uq_model_assignments_workspace", table_name="model_assignments")
    op.drop_table("model_assignments")
    op.drop_index("ix_provider_models_provider_id", table_name="provider_models")
    op.drop_table("provider_models")
    op.drop_index("ix_model_providers_workspace_id", table_name="model_providers")
    op.drop_table("model_providers")
