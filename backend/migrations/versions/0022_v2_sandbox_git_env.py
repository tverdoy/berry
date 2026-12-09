"""Песочница v2, персистентные ветки задач, проектные среды, мульти-провайдер Git и сетевой MCP (D4, D5, D6).

Revision ID: 0022_v2_sandbox_git_env
Revises: 0021_v2_worker_runtime
Create Date: 2026-12-09
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0022_v2_sandbox_git_env"
down_revision = "0021_v2_worker_runtime"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. tasks: персистентная ветка и последний зафиксированный коммит задачи.
    op.add_column("tasks", sa.Column("git_branch", sa.String(length=256), nullable=True))
    op.add_column("tasks", sa.Column("head_commit_sha", sa.String(length=64), nullable=True))

    # 2. sandbox_runs: режимы сети/монтирования, время уборки тома, замена уникального ограничения
    #    на частичный уникальный индекс активных запусков (повторный запуск и suspend/resume).
    op.add_column(
        "sandbox_runs",
        sa.Column(
            "network_mode",
            sa.String(length=32),
            nullable=False,
            server_default="none",
        ),
    )
    op.add_column(
        "sandbox_runs",
        sa.Column(
            "mount_mode",
            sa.String(length=32),
            nullable=False,
            server_default="volume",
        ),
    )
    op.add_column(
        "sandbox_runs",
        sa.Column("workspace_cleaned_at", sa.DateTime(timezone=True), nullable=True),
    )
    # deprecation_ok: замена полного unique(turn_id) на частичный unique активного контейнера.
    op.drop_constraint("uq_sandbox_runs_turn_id", "sandbox_runs", type_="unique")

    # 3. project_repositories: per-repo URL API (GHE/GitLab/Gitea) и секрет HMAC-вебхука.
    op.add_column(
        "project_repositories",
        sa.Column("api_base_url", sa.String(length=512), nullable=True),
    )
    op.add_column(
        "project_repositories",
        sa.Column("webhook_secret_encrypted", sa.Text(), nullable=True),
    )
    op.add_column(
        "project_repositories",
        sa.Column("webhook_secret_mask", sa.String(length=32), nullable=True),
    )

    # 4. pull_requests: привязка к задаче, статус CI, сводка ревью и время обновления.
    op.add_column(
        "pull_requests",
        sa.Column(
            "task_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tasks.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "pull_requests",
        sa.Column("ci_status", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "pull_requests",
        sa.Column("review_summary", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column(
        "pull_requests",
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )

    # 5. mcp_servers: сетевая политика выделенного контейнера stdio MCP и опциональный образ.
    op.add_column(
        "mcp_servers",
        sa.Column("image", sa.String(length=256), nullable=True),
    )
    op.add_column(
        "mcp_servers",
        sa.Column(
            "network_mode",
            sa.String(length=32),
            nullable=False,
            server_default="none",
        ),
    )
    op.add_column(
        "mcp_servers",
        sa.Column(
            "allowed_domains",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.create_check_constraint(
        "mcp_servers_network_mode",
        "mcp_servers",
        "network_mode IN ('none', 'egress_proxy')",
    )

    # 6. project_environments: конфигурация среды выполнения проекта и sidecar-сервисов.
    op.create_table(
        "project_environments",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "project_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("projects.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "base_image",
            sa.String(length=256),
            nullable=False,
            server_default="alpine:3.20",
        ),
        sa.Column("dockerfile_path", sa.String(length=512), nullable=True),
        sa.Column("build_context", sa.String(length=512), nullable=True),
        sa.Column(
            "setup_commands",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "cache_paths",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "sidecars",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "cpu_limit",
            sa.String(length=16),
            nullable=False,
            server_default="1.0",
        ),
        sa.Column(
            "memory_mb",
            sa.Integer(),
            nullable=False,
            server_default="1024",
        ),
        sa.Column(
            "disk_quota_mb",
            sa.Integer(),
            nullable=False,
            server_default="4096",
        ),
        sa.Column(
            "pids_limit",
            sa.Integer(),
            nullable=False,
            server_default="256",
        ),
        sa.Column(
            "allowed_domains",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("built_image_tag", sa.String(length=256), nullable=True),
        sa.Column("built_commit_sha", sa.String(length=64), nullable=True),
        sa.Column(
            "build_status",
            sa.String(length=32),
            nullable=False,
            server_default="idle",
        ),
        sa.Column("build_log", sa.Text(), nullable=True),
        sa.Column(
            "approved_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "build_status IN ('idle', 'building', 'ready', 'failed')",
            name="ck_project_environments_project_environments_build_status",
        ),
        sa.UniqueConstraint("project_id", name="uq_project_environments_project_id"),
    )
    op.create_index(
        "ix_project_environments_project_id",
        "project_environments",
        ["project_id"],
    )

    # 7. Неблокирующие индексы на существующих таблицах (CONCURRENTLY).
    with op.get_context().autocommit_block():
        op.create_index(
            "uq_sandbox_runs_active_turn",
            "sandbox_runs",
            ["turn_id"],
            unique=True,
            postgresql_where=sa.text("status IN ('creating', 'running', 'stopping')"),
            postgresql_concurrently=True,
        )
        op.create_index(
            "ix_pull_requests_project_head",
            "pull_requests",
            ["project_id", "head_branch"],
            postgresql_concurrently=True,
        )
        op.create_index(
            "ix_pull_requests_task_id",
            "pull_requests",
            ["task_id"],
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(
            "ix_pull_requests_task_id",
            table_name="pull_requests",
            postgresql_concurrently=True,
            if_exists=True,
        )
        op.drop_index(
            "ix_pull_requests_project_head",
            table_name="pull_requests",
            postgresql_concurrently=True,
            if_exists=True,
        )
        op.drop_index(
            "uq_sandbox_runs_active_turn",
            table_name="sandbox_runs",
            postgresql_concurrently=True,
            if_exists=True,
        )

    op.drop_index("ix_project_environments_project_id", table_name="project_environments")
    op.drop_table("project_environments")

    op.drop_constraint("mcp_servers_network_mode", "mcp_servers", type_="check")
    op.drop_column("mcp_servers", "allowed_domains")
    op.drop_column("mcp_servers", "network_mode")
    op.drop_column("mcp_servers", "image")

    op.drop_column("pull_requests", "updated_at")
    op.drop_column("pull_requests", "review_summary")
    op.drop_column("pull_requests", "ci_status")
    op.drop_column("pull_requests", "task_id")

    op.drop_column("project_repositories", "webhook_secret_mask")
    op.drop_column("project_repositories", "webhook_secret_encrypted")
    op.drop_column("project_repositories", "api_base_url")

    op.create_unique_constraint("uq_sandbox_runs_turn_id", "sandbox_runs", ["turn_id"])
    op.drop_column("sandbox_runs", "workspace_cleaned_at")
    op.drop_column("sandbox_runs", "mount_mode")
    op.drop_column("sandbox_runs", "network_mode")

    op.drop_column("tasks", "head_commit_sha")
    op.drop_column("tasks", "git_branch")
