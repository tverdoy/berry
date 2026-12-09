"""Валидация плана: каждая проблема и валидный план (D4)."""

from __future__ import annotations

from typing import Any

from app.core.config import Settings
from app.workflow.validation import (
    PROBLEM_ACCEPTANCE_UNREACHABLE,
    PROBLEM_AMBIGUOUS_EDGES,
    PROBLEM_CODES,
    PROBLEM_DUPLICATE_NODE_KEY,
    PROBLEM_INVALID_START_NODE,
    PROBLEM_INVALID_STRUCTURE,
    PROBLEM_LIMIT_ABOVE_DEFAULT,
    PROBLEM_PLAN_TOO_LARGE,
    PROBLEM_UNBOUNDED_CYCLE,
    PROBLEM_UNREACHABLE_NODE,
    PROBLEM_UNKNOWN_EDGE_SOURCE,
    PROBLEM_UNKNOWN_EDGE_TARGET,
    PROBLEM_UNKNOWN_NODE_TYPE,
    PROBLEM_UNKNOWN_ROLE,
    validate_plan,
)

KNOWN_ROLES = frozenset({"team_lead", "analyst", "developer", "tester"})


def _plan(**overrides: Any) -> dict[str, Any]:
    plan: dict[str, Any] = {
        "start": "analyst",
        "nodes": [
            {"key": "analyst", "type": "agent", "title": "Аналитик", "role": "analyst"},
            {"key": "developer", "type": "agent", "title": "Разработчик", "role": "developer"},
            {"key": "approve", "type": "human_approval", "title": "Приёмка"},
        ],
        "edges": [
            {"from_key": "analyst", "to_key": "developer", "condition": "success"},
            {"from_key": "developer", "to_key": "approve", "condition": "success"},
        ],
        "limits": {},
    }
    plan.update(overrides)
    return plan


def _validate(plan: dict[str, Any], *, settings: Settings | None = None) -> tuple[str, ...]:
    result = validate_plan(plan, known_roles=KNOWN_ROLES, settings=settings)
    return result.codes()


def test_valid_plan_has_no_problems() -> None:
    result = validate_plan(_plan(), known_roles=KNOWN_ROLES)

    assert result.is_valid
    assert result.problems == ()
    assert result.plan is not None
    assert result.plan.start == "analyst"


def test_unknown_node_type() -> None:
    plan = _plan()
    plan["nodes"] = [{"key": "analyst", "type": "unknown", "title": "Аналитик"}]

    assert _validate(plan) == (PROBLEM_UNKNOWN_NODE_TYPE,)


def test_unknown_role() -> None:
    plan = _plan()
    plan["nodes"] = [
        {"key": "analyst", "type": "agent", "title": "Аналитик", "role": "designer"},
        {"key": "approve", "type": "human_approval", "title": "Приёмка"},
    ]
    plan["edges"] = [{"from_key": "analyst", "to_key": "approve", "condition": "success"}]

    assert _validate(plan) == (PROBLEM_UNKNOWN_ROLE,)


def test_duplicate_node_key() -> None:
    plan = _plan()
    plan["nodes"] = [
        {"key": "analyst", "type": "agent", "title": "Аналитик", "role": "analyst"},
        {"key": "analyst", "type": "agent", "title": "Дубль", "role": "analyst"},
        {"key": "approve", "type": "human_approval", "title": "Приёмка"},
    ]
    plan["edges"] = [{"from_key": "analyst", "to_key": "approve", "condition": "success"}]

    assert PROBLEM_DUPLICATE_NODE_KEY in _validate(plan)


def test_two_edges_with_the_same_condition() -> None:
    plan = _plan()
    plan["edges"] = [
        {"from_key": "analyst", "to_key": "developer", "condition": "success"},
        {"from_key": "analyst", "to_key": "approve", "condition": "success"},
        {"from_key": "developer", "to_key": "approve", "condition": "success"},
    ]

    assert PROBLEM_AMBIGUOUS_EDGES in _validate(plan)


def test_edge_to_unknown_node() -> None:
    plan = _plan()
    plan["edges"] = [
        {"from_key": "analyst", "to_key": "developer", "condition": "success"},
        {"from_key": "developer", "to_key": "missing", "condition": "success"},
    ]

    codes = _validate(plan)
    assert PROBLEM_UNKNOWN_EDGE_TARGET in codes


def test_edge_from_unknown_node() -> None:
    plan = _plan()
    plan["edges"] = [
        {"from_key": "analyst", "to_key": "developer", "condition": "success"},
        {"from_key": "developer", "to_key": "approve", "condition": "success"},
        {"from_key": "missing", "to_key": "approve", "condition": "failure"},
    ]

    assert PROBLEM_UNKNOWN_EDGE_SOURCE in _validate(plan)


def test_start_node_must_exist() -> None:
    assert _validate(_plan(start="missing")) == (PROBLEM_INVALID_START_NODE,)


def test_acceptance_is_optional_and_must_be_reachable_when_present() -> None:
    """В v2 `human_approval` опционален (например, для `code_review`), но если присутствует — достижим."""

    plan = _plan()
    plan["nodes"] = [
        {"key": "analyst", "type": "agent", "title": "Аналитик", "role": "analyst"},
        {"key": "developer", "type": "agent", "title": "Разработчик", "role": "developer"},
    ]
    plan["edges"] = [{"from_key": "analyst", "to_key": "developer", "condition": "success"}]
    assert _validate(plan) == ()

    # Если нода `human_approval` объявлена, но недостижима от `start`, валидация отклоняет план.
    plan_with_unreachable = _plan()
    plan_with_unreachable["edges"] = [
        {"from_key": "analyst", "to_key": "developer", "condition": "success"}
    ]
    codes = _validate(plan_with_unreachable)
    assert PROBLEM_UNREACHABLE_NODE in codes


def test_cycle_without_rework_is_unbounded() -> None:
    plan = _plan()
    plan["edges"] = [
        {"from_key": "analyst", "to_key": "developer", "condition": "success"},
        {"from_key": "developer", "to_key": "analyst", "condition": "failure"},
        {"from_key": "developer", "to_key": "approve", "condition": "success"},
    ]

    assert PROBLEM_UNBOUNDED_CYCLE in _validate(plan)


def test_cycle_with_rework_is_allowed() -> None:
    plan = _plan()
    plan["edges"] = [
        {"from_key": "analyst", "to_key": "developer", "condition": "success"},
        {"from_key": "developer", "to_key": "analyst", "condition": "rework"},
        {"from_key": "developer", "to_key": "approve", "condition": "success"},
    ]

    assert _validate(plan) == ()


def test_cycle_with_human_reject_is_allowed() -> None:
    plan = _plan()
    plan["edges"] = [
        {"from_key": "analyst", "to_key": "developer", "condition": "success"},
        {"from_key": "developer", "to_key": "approve", "condition": "success"},
        {"from_key": "approve", "to_key": "developer", "condition": "human_reject"},
    ]

    assert _validate(plan) == ()


def test_plan_too_large() -> None:
    codes = _validate(_plan(), settings=Settings(workflow_max_nodes=2))

    assert PROBLEM_PLAN_TOO_LARGE in codes


def test_limits_above_defaults_are_rejected() -> None:
    plan = _plan(limits={"max_iterations": 500, "cost_usd": 100.0})

    codes = _validate(plan)
    assert codes.count(PROBLEM_LIMIT_ABOVE_DEFAULT) == 2


def test_node_max_attempts_above_default_is_rejected() -> None:
    plan = _plan()
    plan["nodes"] = [
        {
            "key": "analyst",
            "type": "agent",
            "title": "Аналитик",
            "role": "analyst",
            "max_attempts": 10,
        },
        {"key": "approve", "type": "human_approval", "title": "Приёмка"},
    ]
    plan["edges"] = [{"from_key": "analyst", "to_key": "approve", "condition": "success"}]

    assert PROBLEM_LIMIT_ABOVE_DEFAULT in _validate(plan)


def test_plan_without_nodes_is_structurally_invalid() -> None:
    assert _validate({"start": "analyst"}) == (PROBLEM_INVALID_STRUCTURE,)


def test_unknown_field_is_structurally_invalid() -> None:
    assert _validate(_plan(unknown=1)) == (PROBLEM_INVALID_STRUCTURE,)


def test_problem_codes_are_unique() -> None:
    assert len(PROBLEM_CODES) == len(set(PROBLEM_CODES))
