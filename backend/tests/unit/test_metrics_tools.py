"""Метрики Phase 3: тулзы, approval, песочница, MCP, саб-агенты и PR (D12).

Эндпоинт /metrics отдаёт новые серии, а метка tool ограничена служебными значениями:
имена MCP-серверов и их тулзов в метрики не попадают.
"""

from __future__ import annotations

import httpx
from app.main import create_app
from app.observability.metrics import (
    TOOL_KIND_BUILTIN,
    TOOL_KIND_MCP,
    TOOL_KIND_SUBAGENT,
    record_approval,
    record_mcp_call,
    record_pull_request,
    record_sandbox_exec,
    record_sandbox_run,
    record_subagent,
    record_tool_call,
    render_metrics,
    tool_metric_label,
)

PHASE_THREE_SERIES = (
    "agent_tool_calls_total",
    "agent_tool_call_duration_seconds",
    "agent_approvals_total",
    "agent_approval_wait_seconds",
    "sandbox_runs_total",
    "sandbox_run_duration_seconds",
    "sandbox_exec_total",
    "sandbox_exec_duration_seconds",
    "mcp_calls_total",
    "mcp_call_duration_seconds",
    "agent_subagents_total",
    "git_pull_requests_total",
)


def _record_all() -> None:
    """Записывает по одному событию каждого типа: серии появляются в выводе."""

    record_tool_call(tool="fs_read", kind=TOOL_KIND_BUILTIN, result="success", duration=0.1)
    record_approval(result="approved", wait_seconds=12.5)
    record_sandbox_run(result="success", duration=30.0)
    record_sandbox_exec(result="success", duration=0.5)
    record_mcp_call(transport="http", result="success", duration=1.5)
    record_subagent(result="success")
    record_pull_request(result="success")


def test_metrics_expose_phase_three_series() -> None:
    _record_all()

    body, content_type = render_metrics()

    assert content_type.startswith("text/plain")
    text = body.decode("utf-8")
    for series in PHASE_THREE_SERIES:
        assert series in text, series


def test_phase_three_series_carry_expected_labels() -> None:
    _record_all()

    text = render_metrics()[0].decode("utf-8")

    assert 'agent_tool_calls_total{kind="builtin",result="success",tool="fs_read"}' in text
    assert 'agent_approvals_total{result="approved"}' in text
    assert 'sandbox_runs_total{result="success"}' in text
    assert 'sandbox_exec_total{result="success"}' in text
    assert 'mcp_calls_total{result="success",transport="http"}' in text
    assert 'agent_subagents_total{result="success"}' in text
    assert 'git_pull_requests_total{result="success"}' in text
    assert "agent_approval_wait_seconds_count" in text


def test_tool_label_hides_mcp_server_and_tool_names() -> None:
    # Имя MCP-сервера и его тулза в метрики не попадают: метка ограничена служебным значением.
    record_tool_call(
        tool="mcp__github__create_issue",
        kind=TOOL_KIND_MCP,
        result="success",
        duration=0.2,
    )

    text = render_metrics()[0].decode("utf-8")

    assert "mcp__github__create_issue" not in text
    assert 'tool="mcp"' in text


def test_tool_label_for_builtin_tool_keeps_its_name() -> None:
    assert tool_metric_label(tool="fs_read", kind=TOOL_KIND_BUILTIN) == "fs_read"
    assert tool_metric_label(tool="mcp__github__create_issue", kind=TOOL_KIND_MCP) == "mcp"
    assert tool_metric_label(tool="subagent_spawn", kind=TOOL_KIND_SUBAGENT) == "subagent"


async def test_metrics_endpoint_serves_phase_three_series() -> None:
    """Эндпоинт /metrics отдаёт новые серии Phase 3."""

    _record_all()
    app = create_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.get("/metrics")

    assert response.status_code == 200
    body = response.text
    for series in PHASE_THREE_SERIES:
        assert series in body, series
