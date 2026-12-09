"""Миграция Group 6 (v2): Agent Runtime v2 — waiting_human, blocks, provider_call_id, dialect flags.

Revision ID: 0024_v2_agent_runtime
Revises: 0023_v2_tools_policies
Create Date: 2026-12-09
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0024_v2_agent_runtime"
down_revision = "0023_v2_tools_policies"
branch_labels = None
depends_on = None

OLD_TURN_STATUSES = ("queued", "running", "succeeded", "failed", "cancelled")
NEW_TURN_STATUSES = ("queued", "running", "waiting_human", "succeeded", "failed", "cancelled")

OLD_TOOL_CALL_STATUSES = (
    "pending_approval",
    "running",
    "succeeded",
    "failed",
    "denied",
    "cancelled",
)
NEW_TOOL_CALL_STATUSES = ("queued", *OLD_TOOL_CALL_STATUSES)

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
    "tool_output_chunk",
)
NEW_STREAM_EVENT_TYPES = (
    *OLD_STREAM_EVENT_TYPES,
    "thinking_delta",
    "turn_waiting_human",
)


def _in_clause(column: str, values: tuple[str, ...]) -> str:
    literals = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({literals})"


def upgrade() -> None:
    # 1. agent_turns: waiting_human в CHECK и uq_agent_turns_active, current_iteration, active_elapsed_ms, wip_ref
    op.add_column(
        "agent_turns",
        sa.Column("current_iteration", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "agent_turns",
        sa.Column("active_elapsed_ms", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "agent_turns",
        sa.Column("wip_ref", sa.String(length=256), nullable=True),
    )
    op.drop_constraint("agent_turns_status", "agent_turns", type_="check")
    op.create_check_constraint(
        "agent_turns_status",
        "agent_turns",
        _in_clause("status", NEW_TURN_STATUSES),
    )
    with op.get_context().autocommit_block():
        op.drop_index(
            "uq_agent_turns_active", table_name="agent_turns", postgresql_concurrently=True
        )
        op.create_index(
            "uq_agent_turns_active",
            "agent_turns",
            ["session_id"],
            unique=True,
            postgresql_where=sa.text("status IN ('queued', 'running', 'waiting_human')"),
            postgresql_concurrently=True,
        )

    # 2. agent_messages: структурированные блоки транскрипта
    op.add_column(
        "agent_messages",
        sa.Column("blocks", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )

    # 3. agent_tool_calls: provider_call_id и статус queued для pre-inserted батча
    op.add_column(
        "agent_tool_calls",
        sa.Column("provider_call_id", sa.String(length=128), nullable=True),
    )
    op.drop_constraint("agent_tool_calls_status", "agent_tool_calls", type_="check")
    op.create_check_constraint(
        "agent_tool_calls_status",
        "agent_tool_calls",
        _in_clause("status", NEW_TOOL_CALL_STATUSES),
    )

    # 4. agent_stream_events: thinking_delta и turn_waiting_human
    op.drop_constraint("agent_stream_events_type", "agent_stream_events", type_="check")
    op.create_check_constraint(
        "agent_stream_events_type",
        "agent_stream_events",
        _in_clause("type", NEW_STREAM_EVENT_TYPES),
    )

    # 5. model_providers: per-provider extra_headers
    op.add_column(
        "model_providers",
        sa.Column(
            "extra_headers",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )

    # 6. provider_models: capability-флаги диалектов и цены cache_creation / reasoning
    op.add_column(
        "provider_models",
        sa.Column(
            "supports_extended_thinking",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "provider_models",
        sa.Column(
            "supports_stream_options",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
    )
    op.add_column(
        "provider_models",
        sa.Column(
            "supports_temperature",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
    )
    op.add_column(
        "provider_models",
        sa.Column(
            "max_tokens_param",
            sa.String(length=32),
            nullable=False,
            server_default="max_tokens",
        ),
    )
    op.add_column(
        "provider_models",
        sa.Column(
            "cache_creation_price_per_million",
            sa.Numeric(precision=14, scale=6),
            nullable=True,
        ),
    )
    op.add_column(
        "provider_models",
        sa.Column(
            "reasoning_price_per_million",
            sa.Numeric(precision=14, scale=6),
            nullable=True,
        ),
    )

    # 7. agent_usage: cache_creation_tokens и reasoning_tokens
    op.add_column(
        "agent_usage",
        sa.Column("cache_creation_tokens", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "agent_usage",
        sa.Column("reasoning_tokens", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("agent_usage", "reasoning_tokens")
    op.drop_column("agent_usage", "cache_creation_tokens")

    op.drop_column("provider_models", "reasoning_price_per_million")
    op.drop_column("provider_models", "cache_creation_price_per_million")
    op.drop_column("provider_models", "max_tokens_param")
    op.drop_column("provider_models", "supports_temperature")
    op.drop_column("provider_models", "supports_stream_options")
    op.drop_column("provider_models", "supports_extended_thinking")

    op.drop_column("model_providers", "extra_headers")

    op.drop_constraint("agent_stream_events_type", "agent_stream_events", type_="check")
    op.create_check_constraint(
        "agent_stream_events_type",
        "agent_stream_events",
        _in_clause("type", OLD_STREAM_EVENT_TYPES),
    )

    op.drop_constraint("agent_tool_calls_status", "agent_tool_calls", type_="check")
    op.create_check_constraint(
        "agent_tool_calls_status",
        "agent_tool_calls",
        _in_clause("status", OLD_TOOL_CALL_STATUSES),
    )
    op.drop_column("agent_tool_calls", "provider_call_id")

    op.drop_column("agent_messages", "blocks")

    with op.get_context().autocommit_block():
        op.drop_index(
            "uq_agent_turns_active", table_name="agent_turns", postgresql_concurrently=True
        )
        op.create_index(
            "uq_agent_turns_active",
            "agent_turns",
            ["session_id"],
            unique=True,
            postgresql_where=sa.text("status IN ('queued', 'running')"),
            postgresql_concurrently=True,
        )
    op.drop_constraint("agent_turns_status", "agent_turns", type_="check")
    op.create_check_constraint(
        "agent_turns_status",
        "agent_turns",
        _in_clause("status", OLD_TURN_STATUSES),
    )
    op.drop_column("agent_turns", "wip_ref")
    op.drop_column("agent_turns", "active_elapsed_ms")
    op.drop_column("agent_turns", "current_iteration")
