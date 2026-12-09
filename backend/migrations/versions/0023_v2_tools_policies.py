"""Миграция Group 5 (v2): правила команд тулзов, обнаруженные MCP-тулзы и tool_output_chunk.

Revision ID: 0023_v2_tools_policies
Revises: 0022_v2_sandbox_git_env
Create Date: 2026-12-09
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0023_v2_tools_policies"
down_revision = "0022_v2_sandbox_git_env"
branch_labels = None
depends_on = None

OLD_STREAM_EVENT_TYPES = (
    "turn_started",
    "delta",
    "turn_completed",
    "turn_failed",
    "turn_cancelled",
    "tool_call_started",
    "tool_call_completed",
    "approval_requested",
    "approval_resolved",
    "subagent_started",
    "subagent_completed",
    "question_asked",
    "question_answered",
    "surface_open",
)

NEW_STREAM_EVENT_TYPES = (
    *OLD_STREAM_EVENT_TYPES,
    "tool_output_chunk",
)


def _in_clause(column: str, values: tuple[str, ...]) -> str:
    literals = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({literals})"


def upgrade() -> None:
    op.add_column(
        "project_tool_policies",
        sa.Column("command_rules", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column(
        "mcp_servers",
        sa.Column(
            "discovered_tools",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.drop_constraint(
        "agent_stream_events_type",
        "agent_stream_events",
        type_="check",
    )
    op.create_check_constraint(
        "agent_stream_events_type",
        "agent_stream_events",
        _in_clause("type", NEW_STREAM_EVENT_TYPES),
    )


def downgrade() -> None:
    op.drop_constraint(
        "agent_stream_events_type",
        "agent_stream_events",
        type_="check",
    )
    op.create_check_constraint(
        "agent_stream_events_type",
        "agent_stream_events",
        _in_clause("type", OLD_STREAM_EVENT_TYPES),
    )
    op.drop_column("mcp_servers", "discovered_tools")
    op.drop_column("project_tool_policies", "command_rules")
