"""Контракты движка workflow: нейтральность модуля, наборы статусов, исходов и кодов отказа."""

from __future__ import annotations

import ast
from pathlib import Path

from app.agent.errors import ProviderErrorCode
from app.workflow import contracts

FORBIDDEN_LAYERS = ("app.agent", "app.tools", "app.identity")

EXPECTED_RETRYABLE = frozenset(
    {
        "executor_lost",
        "node_timeout",
        "worker_interrupted",
        "turn_timeout",
        "provider_auth",
        "provider_rate_limited",
        "provider_timeout",
        "provider_unavailable",
        "provider_bad_request",
        "context_too_large",
        "provider_protocol",
        "incomplete_stream",
    }
)

EXPECTED_NON_RETRYABLE = frozenset(
    {
        "no_handoff",
        "handoff_not_in_plan",
        "outcome_required",
        "invalid_handoff_payload",
        "question_timeout",
        "approval_timeout",
        "tool_iteration_limit",
        "unexpected_tool_call",
        "model_not_configured",
        "command_gate_forbidden",
        "node_execution_error",
        "cancelled",
    }
)


def _imported_modules() -> set[str]:
    tree = ast.parse(Path(contracts.__file__).read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            modules.add(node.module)
    return modules


def test_contracts_do_not_import_other_layers() -> None:
    """Контракты движка не зависят от слоёв агента, тулзов и identity (D1)."""

    for module in _imported_modules():
        for layer in FORBIDDEN_LAYERS:
            assert module != layer, module
            assert not module.startswith(f"{layer}."), module


def test_run_statuses_and_active_subset() -> None:
    assert contracts.RUN_STATUSES == (
        "running",
        "waiting_human",
        "completed",
        "failed",
        "cancelled",
    )
    assert contracts.RUN_ACTIVE_STATUSES == ("running", "waiting_human")
    assert contracts.RUN_FINAL_STATUSES == ("completed", "failed", "cancelled")
    assert set(contracts.RUN_ACTIVE_STATUSES) | set(contracts.RUN_FINAL_STATUSES) == set(
        contracts.RUN_STATUSES
    )


def test_attempt_statuses_and_active_subset() -> None:
    assert contracts.ATTEMPT_STATUSES == (
        "queued",
        "running",
        "waiting_human",
        "succeeded",
        "failed",
        "cancelled",
    )
    assert contracts.ATTEMPT_ACTIVE_STATUSES == ("queued", "running", "waiting_human")
    assert contracts.ATTEMPT_FINAL_STATUSES == ("succeeded", "failed", "cancelled")
    assert set(contracts.ATTEMPT_ACTIVE_STATUSES) | set(contracts.ATTEMPT_FINAL_STATUSES) == set(
        contracts.ATTEMPT_STATUSES
    )


def test_outcomes_and_node_types() -> None:
    assert contracts.OUTCOMES == ("success", "rework", "failure", "human_reject", "conflict")
    assert contracts.NODE_TYPES == (
        "agent",
        "human_approval",
        "gate",
        "command_gate",
        "question",
        "parallel_fanout",
        "join",
        "merge",
    )


def test_version_statuses() -> None:
    assert contracts.VERSION_STATUSES == (
        "pending_approval",
        "active",
        "superseded",
        "rejected",
        "expired",
    )


def test_provider_codes_match_agent_layer() -> None:
    """Набор кодов провайдера совпадает со слоем агента: расхождение ловится здесь."""

    assert set(contracts.PROVIDER_ERROR_CODES) == {code.value for code in ProviderErrorCode}


def test_retryable_codes_match_design() -> None:
    assert contracts.RETRYABLE_ATTEMPT_ERROR_CODES == EXPECTED_RETRYABLE


def test_non_retryable_codes_match_design() -> None:
    assert contracts.NON_RETRYABLE_ATTEMPT_ERROR_CODES == EXPECTED_NON_RETRYABLE


def test_attempt_error_codes_are_partitioned() -> None:
    """Каждый код отказа попытки либо повторяемый, либо нет: третьего не дано (D13)."""

    assert not (
        contracts.RETRYABLE_ATTEMPT_ERROR_CODES & contracts.NON_RETRYABLE_ATTEMPT_ERROR_CODES
    )
    assert (
        contracts.RETRYABLE_ATTEMPT_ERROR_CODES | contracts.NON_RETRYABLE_ATTEMPT_ERROR_CODES
        == frozenset(contracts.ATTEMPT_ERROR_CODES)
    )
    assert len(contracts.ATTEMPT_ERROR_CODES) == len(set(contracts.ATTEMPT_ERROR_CODES))


def test_model_not_configured_is_not_retryable() -> None:
    """Повтор не должен повторять ошибку конфигурации (D13)."""

    assert contracts.ERROR_MODEL_NOT_CONFIGURED in contracts.NON_RETRYABLE_ATTEMPT_ERROR_CODES
    assert contracts.ERROR_MODEL_NOT_CONFIGURED not in contracts.RETRYABLE_ATTEMPT_ERROR_CODES


def test_workflow_error_codes_are_unique_and_complete() -> None:
    assert len(contracts.WORKFLOW_ERROR_CODES) == len(set(contracts.WORKFLOW_ERROR_CODES))
    for code in (
        *contracts.PLAN_ERROR_CODES,
        *contracts.RUN_ERROR_CODES,
        *contracts.ATTEMPT_ERROR_CODES,
    ):
        assert code in contracts.WORKFLOW_ERROR_CODES, code


def test_run_error_codes_cover_design() -> None:
    for code in (
        "no_route",
        "budget_exhausted",
        "iteration_limit_reached",
        "rework_limit_reached",
        "circuit_breaker_open",
    ):
        assert code in contracts.RUN_ERROR_CODES, code


def test_plan_error_codes_cover_design() -> None:
    for code in ("invalid_plan", "plan_not_found"):
        assert code in contracts.PLAN_ERROR_CODES, code
