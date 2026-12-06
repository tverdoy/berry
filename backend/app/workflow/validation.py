"""Проверка плана до записи: чистая функция без обращения к БД (D2, D4).

Проверки: неизвестный тип ноды и неизвестная роль, уникальность ключей нод, рёбра (одно ребро
на условие, существующие ноды), стартовая нода, достижимость завершающей ноды
`human_approval` из каждой ноды, отсутствие циклов без ребра `rework` или `human_reject`,
размер плана и лимиты в пределах настроек.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from app.core.config import Settings, get_settings
from app.workflow.catalog import AgentNode, PlanDefinition
from app.workflow.contracts import (
    NODE_TYPE_HUMAN_APPROVAL,
    NODE_TYPES,
    OUTCOME_HUMAN_REJECT,
    OUTCOME_REWORK,
)

PROBLEM_UNKNOWN_NODE_TYPE = "unknown_node_type"
PROBLEM_UNKNOWN_ROLE = "unknown_role"
PROBLEM_DUPLICATE_NODE_KEY = "duplicate_node_key"
PROBLEM_AMBIGUOUS_EDGES = "ambiguous_edges"
PROBLEM_UNKNOWN_EDGE_SOURCE = "unknown_edge_source"
PROBLEM_UNKNOWN_EDGE_TARGET = "unknown_edge_target"
PROBLEM_INVALID_START_NODE = "invalid_start_node"
PROBLEM_ACCEPTANCE_UNREACHABLE = "acceptance_unreachable"
PROBLEM_UNBOUNDED_CYCLE = "unbounded_cycle"
PROBLEM_PLAN_TOO_LARGE = "plan_too_large"
PROBLEM_LIMIT_ABOVE_DEFAULT = "limit_above_default"
PROBLEM_INVALID_STRUCTURE = "invalid_plan_structure"

PROBLEM_CODES = (
    PROBLEM_UNKNOWN_NODE_TYPE,
    PROBLEM_UNKNOWN_ROLE,
    PROBLEM_DUPLICATE_NODE_KEY,
    PROBLEM_AMBIGUOUS_EDGES,
    PROBLEM_UNKNOWN_EDGE_SOURCE,
    PROBLEM_UNKNOWN_EDGE_TARGET,
    PROBLEM_INVALID_START_NODE,
    PROBLEM_ACCEPTANCE_UNREACHABLE,
    PROBLEM_UNBOUNDED_CYCLE,
    PROBLEM_PLAN_TOO_LARGE,
    PROBLEM_LIMIT_ABOVE_DEFAULT,
    PROBLEM_INVALID_STRUCTURE,
)

# Условия, которые ограничивают цикл: цикл без них не ограничен (D4).
CYCLE_LIMITING_CONDITIONS = (OUTCOME_REWORK, OUTCOME_HUMAN_REJECT)

_WHITE, _GRAY, _BLACK = 0, 1, 2


@dataclass(frozen=True, slots=True)
class PlanProblem:
    """Проблема валидации: код, сообщение и ключ ноды, если он относится к ноде."""

    code: str
    message: str
    node_key: str | None = None


@dataclass(frozen=True, slots=True)
class PlanValidation:
    """Итог проверки: разобранный план и список проблем."""

    plan: PlanDefinition | None
    problems: tuple[PlanProblem, ...]

    @property
    def is_valid(self) -> bool:
        return self.plan is not None and not self.problems

    def codes(self) -> tuple[str, ...]:
        return tuple(problem.code for problem in self.problems)


def _check_keys(plan: PlanDefinition) -> list[PlanProblem]:
    seen: set[str] = set()
    problems: list[PlanProblem] = []
    for node in plan.nodes:
        if node.key in seen:
            problems.append(
                PlanProblem(
                    PROBLEM_DUPLICATE_NODE_KEY,
                    f"Ключ ноды повторяется: {node.key}",
                    node.key,
                )
            )
        seen.add(node.key)
    return problems


def _check_edges(plan: PlanDefinition) -> list[PlanProblem]:
    keys = set(plan.node_keys())
    problems: list[PlanProblem] = []
    counts: dict[tuple[str, str], int] = {}
    for edge in plan.edges:
        if edge.from_key not in keys:
            problems.append(
                PlanProblem(
                    PROBLEM_UNKNOWN_EDGE_SOURCE,
                    f"Ребро из несуществующей ноды: {edge.from_key}",
                    edge.from_key,
                )
            )
        if edge.to_key not in keys:
            problems.append(
                PlanProblem(
                    PROBLEM_UNKNOWN_EDGE_TARGET,
                    f"Ребро в несуществующую ноду: {edge.to_key}",
                    edge.to_key,
                )
            )
        pair = (edge.from_key, edge.condition)
        counts[pair] = counts.get(pair, 0) + 1
    for (from_key, condition), count in counts.items():
        if count > 1:
            problems.append(
                PlanProblem(
                    PROBLEM_AMBIGUOUS_EDGES,
                    f"Из ноды {from_key} выходит несколько рёбер с условием {condition}",
                    from_key,
                )
            )
    return problems


def _check_start(plan: PlanDefinition) -> list[PlanProblem]:
    if plan.start not in set(plan.node_keys()):
        return [
            PlanProblem(
                PROBLEM_INVALID_START_NODE,
                f"Стартовая нода не найдена: {plan.start}",
                plan.start,
            )
        ]
    return []


def _check_roles(plan: PlanDefinition, known_roles: frozenset[str]) -> list[PlanProblem]:
    problems: list[PlanProblem] = []
    for node in plan.nodes:
        if isinstance(node, AgentNode) and node.role not in known_roles:
            problems.append(
                PlanProblem(
                    PROBLEM_UNKNOWN_ROLE,
                    f"Роль вне каталога офиса: {node.role}",
                    node.key,
                )
            )
    return problems


def _check_acceptance(plan: PlanDefinition) -> list[PlanProblem]:
    """Из каждой ноды должен быть путь к ноде human_approval (D6)."""

    keys = set(plan.node_keys())
    incoming: dict[str, set[str]] = {key: set() for key in keys}
    for edge in plan.edges:
        if edge.from_key in keys and edge.to_key in keys:
            incoming[edge.to_key].add(edge.from_key)

    reached = {node.key for node in plan.nodes if node.type == NODE_TYPE_HUMAN_APPROVAL}
    stack = list(reached)
    while stack:
        current = stack.pop()
        for source in incoming[current]:
            if source not in reached:
                reached.add(source)
                stack.append(source)

    return [
        PlanProblem(
            PROBLEM_ACCEPTANCE_UNREACHABLE,
            f"Из ноды {node.key} нельзя дойти до ноды human_approval",
            node.key,
        )
        for node in plan.nodes
        if node.key not in reached
    ]


def _check_cycles(plan: PlanDefinition) -> list[PlanProblem]:
    """Цикл из рёбер success и failure не ограничен: rework и human_reject его ограничивают."""

    keys = set(plan.node_keys())
    graph: dict[str, list[str]] = {key: [] for key in keys}
    for edge in plan.edges:
        if edge.condition in CYCLE_LIMITING_CONDITIONS:
            continue
        if edge.from_key in keys and edge.to_key in keys:
            graph[edge.from_key].append(edge.to_key)

    problems: list[PlanProblem] = []
    state: dict[str, int] = dict.fromkeys(keys, _WHITE)
    for root in graph:
        if state[root] != _WHITE:
            continue
        state[root] = _GRAY
        stack: list[tuple[str, Any]] = [(root, iter(graph[root]))]
        while stack:
            node_key, children = stack[-1]
            advanced = False
            for child in children:
                if state[child] == _GRAY:
                    problems.append(
                        PlanProblem(
                            PROBLEM_UNBOUNDED_CYCLE,
                            f"Цикл без ребра rework или human_reject через ноду {child}",
                            child,
                        )
                    )
                elif state[child] == _WHITE:
                    state[child] = _GRAY
                    stack.append((child, iter(graph[child])))
                    advanced = True
                    break
            if not advanced:
                state[node_key] = _BLACK
                stack.pop()
    return problems


def _check_size(plan: PlanDefinition, settings: Settings) -> list[PlanProblem]:
    if len(plan.nodes) > settings.workflow_max_nodes:
        return [
            PlanProblem(
                PROBLEM_PLAN_TOO_LARGE,
                f"В плане {len(plan.nodes)} нод, предел настройки {settings.workflow_max_nodes}",
            )
        ]
    return []


def _check_limits(plan: PlanDefinition, settings: Settings) -> list[PlanProblem]:
    """План может только снизить лимиты настроек (D12)."""

    limits = plan.limits
    checks: tuple[tuple[str, float | int | None, float | int], ...] = (
        ("cost_usd", limits.cost_usd, settings.workflow_budget_cost_usd),
        ("tokens", limits.tokens, settings.workflow_budget_tokens),
        ("max_iterations", limits.max_iterations, settings.workflow_max_iterations),
        ("max_rework", limits.max_rework, settings.workflow_max_rework),
    )
    problems: list[PlanProblem] = []
    for name, value, default in checks:
        if value is not None and value > default:
            problems.append(
                PlanProblem(
                    PROBLEM_LIMIT_ABOVE_DEFAULT,
                    f"Лимит плана {name}={value} выше настройки {default}",
                )
            )
    for node in plan.nodes:
        if node.max_attempts is not None and node.max_attempts > settings.workflow_max_attempts:
            problems.append(
                PlanProblem(
                    PROBLEM_LIMIT_ABOVE_DEFAULT,
                    f"max_attempts ноды {node.key} выше настройки "
                    f"{settings.workflow_max_attempts}",
                    node.key,
                )
            )
    return problems


def validate_plan(
    raw: Mapping[str, Any],
    *,
    known_roles: frozenset[str],
    settings: Settings | None = None,
) -> PlanValidation:
    """Проверяет план до записи и возвращает разобранный план со списком проблем.

    `known_roles` — каталог ролей офиса: нода `agent` ссылается на роль вне каталога и даёт
    проблему `unknown_role`. Функция не обращается к БД (D2).
    """

    settings = settings or get_settings()
    problems: list[PlanProblem] = []

    nodes_raw = raw.get("nodes")
    if not isinstance(nodes_raw, list):
        problems.append(
            PlanProblem(PROBLEM_INVALID_STRUCTURE, "План должен содержать список нод")
        )
        return PlanValidation(None, tuple(problems))

    for item in nodes_raw:
        if not isinstance(item, Mapping):
            problems.append(
                PlanProblem(PROBLEM_INVALID_STRUCTURE, "Нода плана должна быть объектом")
            )
            continue
        node_type = item.get("type")
        if node_type not in NODE_TYPES:
            key = item.get("key")
            problems.append(
                PlanProblem(
                    PROBLEM_UNKNOWN_NODE_TYPE,
                    f"Неизвестный тип ноды: {node_type}",
                    key if isinstance(key, str) else None,
                )
            )
    if problems:
        return PlanValidation(None, tuple(problems))

    try:
        plan = PlanDefinition.model_validate(dict(raw))
    except ValidationError as exc:
        for error in exc.errors(include_url=False):
            problems.append(
                PlanProblem(PROBLEM_INVALID_STRUCTURE, str(error.get("msg", "Некорректная схема")))
            )
        return PlanValidation(None, tuple(problems))

    problems.extend(_check_keys(plan))
    problems.extend(_check_edges(plan))
    problems.extend(_check_start(plan))
    problems.extend(_check_roles(plan, known_roles))
    problems.extend(_check_acceptance(plan))
    problems.extend(_check_cycles(plan))
    problems.extend(_check_size(plan, settings))
    problems.extend(_check_limits(plan, settings))
    return PlanValidation(plan, tuple(problems))
