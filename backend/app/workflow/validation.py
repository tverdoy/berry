"""Проверка DAG-плана до записи и проверка совместимости `plan_change` (v2, D2, D3, D4).

Ключевые правила v2:
- каждая проблема валидации (`PlanProblem`) несёт точный путь (`loc`);
- `human_approval` ОПЦИОНАЛЕН: валидатор принимает планы без `human_approval` (например
  `code_review`), если все достижимые пути имеют корректное терминальное завершение;
- проверяются новые узлы `command_gate`, `parallel_fanout`, `join`, `merge` и недостижимые узлы;
- `validate_plan_change()` проверяет, что новая версия плана не удаляет и не меняет тип
  или состав fan-out у уже активных `node_key` (`409 plan_change_conflicts_with_active_nodes`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from app.core.config import Settings, get_settings
from app.workflow.catalog import (
    AgentNode,
    CommandGateNode,
    JoinNode,
    ParallelFanoutNode,
    PlanDefinition,
)
from app.workflow.contracts import (
    NODE_TYPES,
    OUTCOME_CONFLICT,
    OUTCOME_HUMAN_REJECT,
    OUTCOME_REWORK,
    OUTCOME_SUCCESS,
)

PROBLEM_UNKNOWN_NODE_TYPE = "unknown_node_type"
PROBLEM_UNKNOWN_ROLE = "unknown_role"
PROBLEM_DUPLICATE_NODE_KEY = "duplicate_node_key"
PROBLEM_AMBIGUOUS_EDGES = "ambiguous_edges"
PROBLEM_UNKNOWN_EDGE_SOURCE = "unknown_edge_source"
PROBLEM_UNKNOWN_EDGE_TARGET = "unknown_edge_target"
PROBLEM_INVALID_START_NODE = "invalid_start_node"
PROBLEM_ACCEPTANCE_UNREACHABLE = "acceptance_unreachable"
PROBLEM_UNREACHABLE_NODE = "unreachable_node"
PROBLEM_NO_TERMINAL_PATH = "no_terminal_path"
PROBLEM_INVALID_FANOUT = "invalid_fanout"
PROBLEM_INVALID_JOIN = "invalid_join"
PROBLEM_COMMAND_GATE_FORBIDDEN = "command_gate_forbidden"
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
    PROBLEM_UNREACHABLE_NODE,
    PROBLEM_NO_TERMINAL_PATH,
    PROBLEM_INVALID_FANOUT,
    PROBLEM_INVALID_JOIN,
    PROBLEM_COMMAND_GATE_FORBIDDEN,
    PROBLEM_UNBOUNDED_CYCLE,
    PROBLEM_PLAN_TOO_LARGE,
    PROBLEM_LIMIT_ABOVE_DEFAULT,
    PROBLEM_INVALID_STRUCTURE,
)

# Условия, ограничивающие цикл (учитываются в rework_count/лимитах прогона).
CYCLE_LIMITING_CONDITIONS = (OUTCOME_REWORK, OUTCOME_HUMAN_REJECT, OUTCOME_CONFLICT)

_WHITE, _GRAY, _BLACK = 0, 1, 2


@dataclass(frozen=True, slots=True)
class PlanProblem:
    """Проблема валидации: код, сообщение, ключ узла и точный путь поля `loc`."""

    code: str
    message: str
    node_key: str | None = None
    loc: tuple[str | int, ...] = ()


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


def _node_index_map(plan: PlanDefinition) -> dict[str, int]:
    return {node.key: idx for idx, node in enumerate(plan.nodes)}


def _check_keys(plan: PlanDefinition) -> list[PlanProblem]:
    seen: set[str] = set()
    problems: list[PlanProblem] = []
    for idx, node in enumerate(plan.nodes):
        if node.key in seen:
            problems.append(
                PlanProblem(
                    PROBLEM_DUPLICATE_NODE_KEY,
                    f"Ключ ноды повторяется: {node.key}",
                    node.key,
                    loc=("nodes", idx, "key"),
                )
            )
        seen.add(node.key)
    return problems


def _check_edges(plan: PlanDefinition) -> list[PlanProblem]:
    keys = set(plan.node_keys())
    problems: list[PlanProblem] = []
    counts: dict[tuple[str, str], list[int]] = {}
    for idx, edge in enumerate(plan.edges):
        if edge.from_key not in keys:
            problems.append(
                PlanProblem(
                    PROBLEM_UNKNOWN_EDGE_SOURCE,
                    f"Ребро из несуществующей ноды: {edge.from_key}",
                    edge.from_key,
                    loc=("edges", idx, "from_key"),
                )
            )
        if edge.to_key not in keys:
            problems.append(
                PlanProblem(
                    PROBLEM_UNKNOWN_EDGE_TARGET,
                    f"Ребро в несуществующую ноду: {edge.to_key}",
                    edge.to_key,
                    loc=("edges", idx, "to_key"),
                )
            )
        pair = (edge.from_key, edge.condition)
        counts.setdefault(pair, []).append(idx)
    for (from_key, condition), indices in counts.items():
        if len(indices) > 1:
            problems.append(
                PlanProblem(
                    PROBLEM_AMBIGUOUS_EDGES,
                    f"Из ноды {from_key} выходит несколько рёбер с условием {condition}",
                    from_key,
                    loc=("edges", indices[1], "condition"),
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
                loc=("start",),
            )
        ]
    return []


def _check_roles(plan: PlanDefinition, known_roles: frozenset[str]) -> list[PlanProblem]:
    problems: list[PlanProblem] = []
    for idx, node in enumerate(plan.nodes):
        if isinstance(node, AgentNode) and node.role not in known_roles:
            problems.append(
                PlanProblem(
                    PROBLEM_UNKNOWN_ROLE,
                    f"Роль вне каталога офиса: {node.role}",
                    node.key,
                    loc=("nodes", idx, "role"),
                )
            )
    return problems


def _check_fanout_and_join(plan: PlanDefinition) -> list[PlanProblem]:
    keys = set(plan.node_keys())
    nodes_by_key = {node.key: node for node in plan.nodes}
    problems: list[PlanProblem] = []
    for idx, node in enumerate(plan.nodes):
        if isinstance(node, ParallelFanoutNode):
            seen_branches: set[str] = set()
            for b_idx, branch_key in enumerate(node.branches):
                if branch_key not in keys:
                    problems.append(
                        PlanProblem(
                            PROBLEM_INVALID_FANOUT,
                            f"Ветка parallel_fanout ссылается на несуществующий узел: {branch_key}",
                            node.key,
                            loc=("nodes", idx, "branches", b_idx),
                        )
                    )
                elif branch_key == node.key:
                    problems.append(
                        PlanProblem(
                            PROBLEM_INVALID_FANOUT,
                            f"Узел parallel_fanout {node.key} не может ссылаться сам на себя",
                            node.key,
                            loc=("nodes", idx, "branches", b_idx),
                        )
                    )
                elif branch_key in seen_branches:
                    problems.append(
                        PlanProblem(
                            PROBLEM_INVALID_FANOUT,
                            f"Повторяющаяся ветка {branch_key} в parallel_fanout {node.key}",
                            node.key,
                            loc=("nodes", idx, "branches", b_idx),
                        )
                    )
                seen_branches.add(branch_key)
        elif isinstance(node, JoinNode) and node.fanout_key is not None:
            ref = nodes_by_key.get(node.fanout_key)
            if ref is None or not isinstance(ref, ParallelFanoutNode):
                problems.append(
                    PlanProblem(
                        PROBLEM_INVALID_JOIN,
                        f"Узел join {node.key} ссылается на несуществующий parallel_fanout: "
                        f"{node.fanout_key}",
                        node.key,
                        loc=("nodes", idx, "fanout_key"),
                    )
                )
    return problems


def _check_reachability_and_termination(plan: PlanDefinition) -> list[PlanProblem]:
    """Проверяет достижимость всех узлов из `start` и наличие терминального пути.

    Узел `human_approval` опционален (v2, D3): план без `human_approval` валиден, если
    из каждого достижимого узла существует путь к терминальному завершению (узлу без
    исходящего ребра `success` и не являющемуся `parallel_fanout`).
    """

    keys = set(plan.node_keys())
    if plan.start not in keys:
        return []
    index_by_key = _node_index_map(plan)
    outgoing: dict[str, set[str]] = {key: set() for key in keys}
    incoming: dict[str, set[str]] = {key: set() for key in keys}
    has_success_edge: set[str] = set()

    for node in plan.nodes:
        if isinstance(node, ParallelFanoutNode):
            for branch_key in node.branches:
                if branch_key in keys:
                    outgoing[node.key].add(branch_key)
                    incoming[branch_key].add(node.key)
                    has_success_edge.add(node.key)

    for edge in plan.edges:
        if edge.from_key in keys and edge.to_key in keys:
            outgoing[edge.from_key].add(edge.to_key)
            incoming[edge.to_key].add(edge.from_key)
            if edge.condition == OUTCOME_SUCCESS:
                has_success_edge.add(edge.from_key)

    # 1. Прямой обход от start: ищем недостижимые узлы.
    reachable: set[str] = {plan.start}
    stack = [plan.start]
    while stack:
        current = stack.pop()
        for target in outgoing[current]:
            if target not in reachable:
                reachable.add(target)
                stack.append(target)

    problems: list[PlanProblem] = []
    for idx, node in enumerate(plan.nodes):
        if node.key not in reachable:
            problems.append(
                PlanProblem(
                    PROBLEM_UNREACHABLE_NODE,
                    f"Узел {node.key} недостижим из стартового узла {plan.start}",
                    node.key,
                    loc=("nodes", idx),
                )
            )

    # 2. Обратный обход от терминальных узлов: каждый достижимый узел обязан иметь путь к выходу.
    terminals = {
        node.key
        for node in plan.nodes
        if node.key in reachable
        and node.key not in has_success_edge
        and not isinstance(node, ParallelFanoutNode)
    }
    can_terminate = set(terminals)
    rev_stack = list(terminals)
    while rev_stack:
        current = rev_stack.pop()
        for source in incoming[current]:
            if source in reachable and source not in can_terminate:
                can_terminate.add(source)
                rev_stack.append(source)

    for node_key in sorted(reachable - can_terminate):
        problems.append(
            PlanProblem(
                PROBLEM_NO_TERMINAL_PATH,
                f"Из узла {node_key} нет пути к терминальному завершению плана",
                node_key,
                loc=("nodes", index_by_key[node_key]),
            )
        )
    return problems


def _check_cycles(plan: PlanDefinition) -> list[PlanProblem]:
    """Цикл из рёбер без `rework`/`human_reject`/`conflict` не ограничен."""

    keys = set(plan.node_keys())
    index_by_key = _node_index_map(plan)
    graph: dict[str, list[str]] = {key: [] for key in keys}
    for node in plan.nodes:
        if isinstance(node, ParallelFanoutNode):
            for branch_key in node.branches:
                if branch_key in keys:
                    graph[node.key].append(branch_key)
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
                            f"Цикл без ребра rework, human_reject или conflict через узел {child}",
                            child,
                            loc=("nodes", index_by_key[child]),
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
                loc=("nodes",),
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
                    loc=("limits", name),
                )
            )
    for idx, node in enumerate(plan.nodes):
        if node.max_attempts is not None and node.max_attempts > settings.workflow_max_attempts:
            problems.append(
                PlanProblem(
                    PROBLEM_LIMIT_ABOVE_DEFAULT,
                    f"max_attempts ноды {node.key} выше настройки {settings.workflow_max_attempts}",
                    node.key,
                    loc=("nodes", idx, "max_attempts"),
                )
            )
        if node.max_retries is not None and node.max_retries > settings.workflow_max_attempts:
            problems.append(
                PlanProblem(
                    PROBLEM_LIMIT_ABOVE_DEFAULT,
                    f"max_retries ноды {node.key} выше настройки {settings.workflow_max_attempts}",
                    node.key,
                    loc=("nodes", idx, "max_retries"),
                )
            )
    return problems


def _check_command_gate_policy(
    plan: PlanDefinition, *, shell_exec_mode: str | None
) -> list[PlanProblem]:
    if shell_exec_mode != "disabled":
        return []
    problems: list[PlanProblem] = []
    for idx, node in enumerate(plan.nodes):
        if isinstance(node, CommandGateNode):
            problems.append(
                PlanProblem(
                    PROBLEM_COMMAND_GATE_FORBIDDEN,
                    f"Узел command_gate {node.key} запрещён: shell_exec отключён политикой проекта",
                    node.key,
                    loc=("nodes", idx, "type"),
                )
            )
    return problems


def has_command_gate(plan: PlanDefinition) -> bool:
    """Возвращает True, если план содержит хотя бы один узел `command_gate`."""

    return any(isinstance(node, CommandGateNode) for node in plan.nodes)


def validate_plan_change(
    *,
    current_plan: PlanDefinition,
    new_plan: PlanDefinition,
    active_node_keys: Sequence[str],
) -> tuple[str, ...]:
    """Проверяет совместимость новой версии плана с активными узлами прогона (v2, D3).

    Возвращает кортеж конфликтующих `node_key` (пустой — план совместим). Новая версия
    НЕ МОЖЕТ удалять активный `node_key`, менять его `type` или менять состав `branches`
    активного/ожидающего `parallel_fanout`.
    """

    conflicts: list[str] = []
    for key in sorted(set(active_node_keys)):
        old_node = current_plan.node(key)
        new_node = new_plan.node(key)
        if new_node is None:
            conflicts.append(key)
            continue
        if old_node is not None and old_node.type != new_node.type:
            conflicts.append(key)
            continue
        if (
            isinstance(old_node, ParallelFanoutNode)
            and isinstance(new_node, ParallelFanoutNode)
            and set(old_node.branches) != set(new_node.branches)
        ):
            conflicts.append(key)
            continue
    return tuple(conflicts)


def validate_plan(
    raw: Mapping[str, Any],
    *,
    known_roles: frozenset[str],
    settings: Settings | None = None,
    shell_exec_mode: str | None = None,
) -> PlanValidation:
    """Проверяет план до записи и возвращает разобранный план со списком проблем с `loc`."""

    settings = settings or get_settings()
    problems: list[PlanProblem] = []

    nodes_raw = raw.get("nodes")
    if not isinstance(nodes_raw, list):
        problems.append(
            PlanProblem(
                PROBLEM_INVALID_STRUCTURE,
                "План должен содержать список нод",
                loc=("nodes",),
            )
        )
        return PlanValidation(None, tuple(problems))

    for idx, item in enumerate(nodes_raw):
        if not isinstance(item, Mapping):
            problems.append(
                PlanProblem(
                    PROBLEM_INVALID_STRUCTURE,
                    "Нода плана должна быть объектом",
                    loc=("nodes", idx),
                )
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
                    loc=("nodes", idx, "type"),
                )
            )
    if problems:
        return PlanValidation(None, tuple(problems))

    try:
        plan = PlanDefinition.model_validate(dict(raw))
    except ValidationError as exc:
        for error in exc.errors(include_url=False):
            loc = tuple(part for part in error.get("loc", ()) if isinstance(part, (str, int)))
            problems.append(
                PlanProblem(
                    PROBLEM_INVALID_STRUCTURE,
                    str(error.get("msg", "Некорректная схема")),
                    loc=loc,
                )
            )
        return PlanValidation(None, tuple(problems))

    problems.extend(_check_keys(plan))
    problems.extend(_check_edges(plan))
    problems.extend(_check_start(plan))
    problems.extend(_check_roles(plan, known_roles))
    problems.extend(_check_fanout_and_join(plan))
    problems.extend(_check_reachability_and_termination(plan))
    problems.extend(_check_cycles(plan))
    problems.extend(_check_size(plan, settings))
    problems.extend(_check_limits(plan, settings))
    problems.extend(_check_command_gate_policy(plan, shell_exec_mode=shell_exec_mode))
    return PlanValidation(plan, tuple(problems))
