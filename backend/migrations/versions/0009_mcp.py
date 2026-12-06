"""MCP-серверы проекта и ссылка вызова тулза на сервер

Revision ID: 0009_mcp
Revises: 0008_tool_sandbox
Create Date: 2026-12-06

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0009_mcp"
down_revision: str | None = "0008_tool_sandbox"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MCP_TRANSPORTS = ("http", "stdio")


def _in_clause(column: str, values: tuple[str, ...]) -> str:
    """Условие column IN (...) из набора допустимых значений."""

    literals = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({literals})"


def upgrade() -> None:
    # Реестр MCP-серверов проекта (D8). Значения заголовков и переменных окружения
    # хранятся только в зашифрованном виде; имена открыты.
    op.create_table(
        "mcp_servers",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("transport", sa.String(length=16), nullable=False),
        sa.Column("url", sa.String(length=1024), nullable=True),
        sa.Column("command", sa.String(length=512), nullable=True),
        sa.Column("args", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("encrypted_headers", sa.Text(), nullable=True),
        sa.Column("encrypted_env", sa.Text(), nullable=True),
        sa.Column("header_names", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("env_names", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("requires_approval", sa.Boolean(), nullable=False),
        sa.Column("timeout_seconds", sa.Integer(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            _in_clause("transport", MCP_TRANSPORTS),
            name=op.f("ck_mcp_servers_mcp_servers_transport"),
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_mcp_servers_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_mcp_servers")),
        sa.UniqueConstraint("project_id", "name", name="uq_mcp_servers_project_id"),
    )
    op.create_index("ix_mcp_servers_project_id", "mcp_servers", ["project_id"])

    # Вызов тулза ссылается на сервер MCP: без сервера вызов встроенный (D2).
    op.add_column(
        "agent_tool_calls",
        sa.Column("mcp_server_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        op.f("fk_agent_tool_calls_mcp_server_id_mcp_servers"),
        "agent_tool_calls",
        "mcp_servers",
        ["mcp_server_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("fk_agent_tool_calls_mcp_server_id_mcp_servers"),
        "agent_tool_calls",
        type_="foreignkey",
    )
    op.drop_column("agent_tool_calls", "mcp_server_id")

    op.drop_index("ix_mcp_servers_project_id", table_name="mcp_servers")
    op.drop_table("mcp_servers")
