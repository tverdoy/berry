"""Контракты офиса: нейтральность модуля, наборы статусов и видов, контекст роли."""

from __future__ import annotations

import ast
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest
from app.office import contracts
from app.tools.contracts import APPROVAL_STATUSES as TOOL_APPROVAL_STATUSES

FORBIDDEN_LAYERS = ("app.agent", "app.tools", "app.identity")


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
    """Контракты офиса не зависят от слоёв агента, тулзов и identity (D1)."""

    for module in _imported_modules():
        for layer in FORBIDDEN_LAYERS:
            assert module != layer, module
            assert not module.startswith(f"{layer}."), module


def test_task_statuses_and_final_statuses() -> None:
    assert contracts.TASK_STATUSES == (
        "new",
        "in_progress",
        "blocked_on_human",
        "awaiting_acceptance",
        "blocked",
        "done",
        "cancelled",
    )
    assert contracts.TASK_FINAL_STATUSES == ("done", "cancelled")
    assert set(contracts.TASK_FINAL_STATUSES) <= set(contracts.TASK_STATUSES)


def test_step_statuses_and_active_subset() -> None:
    assert set(contracts.STEP_ACTIVE_STATUSES) <= set(contracts.STEP_STATUSES)
    assert contracts.STEP_ACTIVE_STATUSES == ("queued", "running", "waiting_human")
    assert contracts.STEP_SOURCES == ("agent", "human")


def test_approval_kinds_and_statuses_match_tool_layer() -> None:
    """Статусы подтверждений совпадают со слоем тулзов: расхождение ловится здесь."""

    assert contracts.APPROVAL_STATUSES == TOOL_APPROVAL_STATUSES
    assert contracts.APPROVAL_KINDS == ("tool_call", "task_acceptance", "plan_change")


def test_artifact_and_notification_kinds() -> None:
    assert contracts.ARTIFACT_KINDS == (
        "spec",
        "report",
        "diff",
        "pull_request",
        "link",
        "file",
    )
    assert contracts.NOTIFICATION_KINDS == (
        "question_asked",
        "acceptance_requested",
        "approval_requested",
        "task_blocked",
        "task_done",
        "imp_proposed",
    )


def test_error_codes_are_unique_and_complete() -> None:
    assert len(contracts.OFFICE_ERROR_CODES) == len(set(contracts.OFFICE_ERROR_CODES))
    for code in (
        "handoff_not_allowed",
        "invalid_handoff_payload",
        "handoff_already_done",
        "task_busy",
        "step_limit_reached",
        "no_handoff",
        "question_already_pending",
        "question_timeout",
        "acceptance_denied",
        "approval_timeout",
        "invalid_surface",
    ):
        assert code in contracts.OFFICE_ERROR_CODES, code


def test_role_context_defaults_and_immutability() -> None:
    context = contracts.RoleContext(role_key="analyst", name="Аналитик", instructions="Инструкция")

    assert context.tool_names == frozenset()
    assert context.handoff_targets == frozenset()
    assert context.allow_mcp is False
    assert context.can_request_acceptance is False

    with pytest.raises(FrozenInstanceError):
        context.role_key = "developer"  # type: ignore[misc]
