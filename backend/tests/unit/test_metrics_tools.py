"""Метрики Phase 3 и офиса Phase 4: тулзы, подтверждения, песочница, MCP, саб-агенты, PR.

Эндпоинт /metrics отдаёт новые серии, а метка tool ограничена служебными значениями:
имена MCP-серверов и их тулзов в метрики не попадают. Подтверждения вызовов и приёмка задач
считаются одной серией с меткой kind (D11).
"""

from __future__ import annotations

import httpx
from app.main import create_app
from app.observability.metrics import (
    TOOL_KIND_BUILTIN,
    TOOL_KIND_MCP,
    TOOL_KIND_SUBAGENT,
    WORKER_ACTIVE_TURNS,
    WORKER_WAITING_TURNS,
    record_approval,
    record_backup_success,
    record_coo_analysis,
    record_coo_finding,
    record_coo_improvement,
    record_coo_improvement_decision,
    record_mcp_call,
    record_office_artifact,
    record_office_question,
    record_office_step,
    record_office_task,
    record_pull_request,
    record_restore_check_failure,
    record_restore_check_success,
    record_sandbox_daemon,
    record_sandbox_exec,
    record_sandbox_run,
    record_subagent,
    record_surface_queue_item,
    record_surface_stream_event,
    record_tool_call,
    record_turn_wait,
    record_worker_waiting_pool_saturated,
    record_workflow_budget_exhausted,
    record_workflow_node_attempt,
    record_workflow_rework,
    record_workflow_run,
    render_metrics,
    tool_metric_label,
)

PHASE_THREE_SERIES = (
    "agent_tool_calls_total",
    "agent_tool_call_duration_seconds",
    "sandbox_runs_total",
    "sandbox_run_duration_seconds",
    "sandbox_exec_total",
    "sandbox_exec_duration_seconds",
    "mcp_calls_total",
    "mcp_call_duration_seconds",
    "agent_subagents_total",
    "git_pull_requests_total",
)

OFFICE_SERIES = (
    "office_tasks_total",
    "office_task_steps_total",
    "office_step_duration_seconds",
    "office_questions_total",
    "office_question_wait_seconds",
    "office_approvals_total",
    "office_approval_wait_seconds",
    "office_artifacts_total",
)

# Phase 5: прогоны, попытки нод, переделки и исчерпание бюджета.
WORKFLOW_SERIES = (
    "workflow_runs_total",
    "workflow_node_attempts_total",
    "workflow_node_duration_seconds",
    "workflow_rework_total",
    "workflow_budget_exhausted_total",
)

# Phase 8: режим демона песочницы, пулы ходов, бэкап и проверка восстановления.
PHASE_EIGHT_SERIES = (
    "sandbox_daemon_reachable",
    "sandbox_daemon_info",
    "worker_active_turns",
    "worker_waiting_turns",
    "worker_waiting_pool_saturated_total",
    "worker_turn_wait_seconds",
    "backup_last_success_timestamp_seconds",
    "backup_last_duration_seconds",
    "restore_check_failures_total",
    "restore_check_last_success_timestamp_seconds",
)

# Phase 7: метрики слоя COO.
COO_SERIES = (
    "coo_analyses_total",
    "coo_findings_total",
    "coo_improvements_total",
    "coo_improvement_decision_seconds",
    "coo_analysis_duration_seconds",
)

# Phase 6: поток поверхностей и очереди человека.
SURFACE_SERIES = (
    "surface_stream_events_total",
    "surface_queue_items_total",
)

ALL_SERIES = (
    *PHASE_THREE_SERIES,
    *OFFICE_SERIES,
    *WORKFLOW_SERIES,
    *PHASE_EIGHT_SERIES,
    *SURFACE_SERIES,
    *COO_SERIES,
)


def _record_all() -> None:
    """Записывает по одному событию каждого типа: серии появляются в выводе."""

    record_tool_call(tool="fs_read", kind=TOOL_KIND_BUILTIN, result="success", duration=0.1)
    record_approval(kind="tool_call", result="approved", wait_seconds=12.5)
    record_approval(kind="task_acceptance", result="denied", wait_seconds=5.0)
    record_sandbox_run(result="success", duration=30.0)
    record_sandbox_exec(result="success", duration=0.5)
    record_mcp_call(transport="http", result="success", duration=1.5)
    record_subagent(result="success")
    record_pull_request(result="success")
    record_office_task(result="done")
    record_office_step(role="developer", result="succeeded", duration=12.0)
    record_office_question(result="answered", wait_seconds=30.0)
    record_office_artifact(kind="report")
    record_workflow_run(result="completed")
    record_workflow_node_attempt(node_type="agent", result="succeeded", duration=12.0)
    record_workflow_rework(node_key="developer")
    record_workflow_budget_exhausted(reason="budget_exhausted")
    record_coo_analysis(result="succeeded", duration=1.5)
    record_coo_finding(kind="cycle_time_outlier", severity="warning")
    record_coo_improvement(status="proposed")
    record_coo_improvement_decision(seconds=3600.0)
    record_surface_stream_event(event_type="task.status_changed")
    record_surface_queue_item(kind="question", result="shown")
    _record_phase_eight()


def _record_phase_eight() -> None:
    """Записывает метрики Phase 8: режим демона, пулы ходов, бэкап и восстановление."""

    record_sandbox_daemon(reachable=True, mode="rootless")
    WORKER_ACTIVE_TURNS.set(2)
    WORKER_WAITING_TURNS.set(1)
    record_worker_waiting_pool_saturated()
    record_turn_wait(kind="approval", seconds=12.5)
    record_backup_success(duration=4.5, timestamp=1700000000.0)
    record_restore_check_failure()


def test_metrics_expose_phase_three_and_office_series() -> None:
    _record_all()

    body, content_type = render_metrics()

    assert content_type.startswith("text/plain")
    text = body.decode("utf-8")
    for series in ALL_SERIES:
        assert series in text, series


def test_series_carry_expected_labels() -> None:
    _record_all()

    text = render_metrics()[0].decode("utf-8")

    assert 'agent_tool_calls_total{kind="builtin",result="success",tool="fs_read"}' in text
    assert 'sandbox_runs_total{result="success"}' in text
    assert 'sandbox_exec_total{result="success"}' in text
    assert 'mcp_calls_total{result="success",transport="http"}' in text
    assert 'agent_subagents_total{result="success"}' in text
    assert 'git_pull_requests_total{result="success"}' in text
    assert 'office_tasks_total{result="done"}' in text
    assert 'office_task_steps_total{result="succeeded",role="developer"}' in text
    assert 'office_questions_total{result="answered"}' in text
    assert 'office_approvals_total{kind="tool_call",result="approved"}' in text
    assert 'office_approvals_total{kind="task_acceptance",result="denied"}' in text
    assert 'office_artifacts_total{kind="report"}' in text
    assert "office_approval_wait_seconds_count" in text
    assert "office_question_wait_seconds_count" in text
    assert "office_step_duration_seconds_count" in text
    assert 'workflow_runs_total{result="completed"}' in text
    assert 'workflow_node_attempts_total{node_type="agent",result="succeeded"}' in text
    assert 'workflow_rework_total{node_key="developer"}' in text
    assert 'workflow_budget_exhausted_total{reason="budget_exhausted"}' in text
    assert "workflow_node_duration_seconds_count" in text
    assert 'coo_analyses_total{result="succeeded"}' in text
    assert 'coo_findings_total{kind="cycle_time_outlier",severity="warning"}' in text
    assert 'coo_improvements_total{status="proposed"}' in text
    assert "coo_improvement_decision_seconds_count" in text
    assert "coo_analysis_duration_seconds_count" in text
    assert 'surface_stream_events_total{type="task.status_changed"}' in text
    assert 'surface_queue_items_total{kind="question",result="shown"}' in text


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


def test_phase_eight_series_are_exported() -> None:
    """Метрики Phase 8 появляются в ответе /metrics (D7, D8, D13)."""

    _record_phase_eight()

    text = render_metrics()[0].decode("utf-8")

    for series in PHASE_EIGHT_SERIES:
        assert series in text, series
    assert 'sandbox_daemon_info{mode="rootless"} 1.0' in text
    assert "sandbox_daemon_reachable 1.0" in text
    assert "worker_active_turns" in text
    assert "worker_waiting_turns" in text
    # Счётчики накапливаются между тестами, поэтому проверяется только их наличие.
    assert "worker_waiting_pool_saturated_total" in text
    assert "restore_check_failures_total" in text


def _metric_value(text: str, name: str) -> float:
    """Значение метрики из текста вывода: формат числа меняется, значение — нет."""

    for line in text.splitlines():
        if line.startswith(f"{name} "):
            return float(line.split(" ", 1)[1])
    raise AssertionError(name)


def test_backup_and_restore_metrics_track_procedure_results() -> None:
    """Свежесть бэкапа, длительность и отказы проверки восстановления фиксируются."""

    record_backup_success(duration=7.5, timestamp=1700000000.0)
    record_restore_check_success(timestamp=1700000100.0)
    record_restore_check_failure()

    text = render_metrics()[0].decode("utf-8")

    assert _metric_value(text, "backup_last_success_timestamp_seconds") == 1700000000.0
    assert _metric_value(text, "backup_last_duration_seconds") == 7.5
    assert _metric_value(text, "restore_check_last_success_timestamp_seconds") == 1700000100.0
    assert "restore_check_failures_total" in text


def test_daemon_metric_hides_the_daemon_address() -> None:
    """В метриках режима только имя режима: адрес демона наружу не выдаётся (D3)."""

    record_sandbox_daemon(reachable=True, mode="remote")

    text = render_metrics()[0].decode("utf-8")

    assert 'sandbox_daemon_info{mode="remote"} 1.0' in text
    assert 'sandbox_daemon_info{mode="rootless"} 0.0' in text
    assert "tcp://" not in text


async def test_metrics_endpoint_serves_phase_three_and_office_series() -> None:
    """Эндпоинты `/metrics` API и воркера отдают серии Phase 3 и офиса без пересечений (10.2)."""

    from app.observability.metrics import render_worker_metrics

    _record_all()
    app = create_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.get("/metrics")

    assert response.status_code == 200
    combined = response.text + "\n" + render_worker_metrics()[0].decode("utf-8")
    for series in ALL_SERIES:
        assert series in combined, series
