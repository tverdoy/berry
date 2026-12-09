"""Контракты движка workflow Phase 5: статусы, исходы, коды ошибок и повторяемые коды отказа.

Модуль нейтрален: в нём нет импортов `app.agent`, `app.tools` и `app.identity`,
поэтому его можно импортировать из слоя офиса, слоя тулзов и миграций (D1).

Через эти структуры не передаются содержимое плана, значения payload попыток и описания
изменений плана: в журнал событий, метрики и спаны попадают только идентификаторы,
статусы, коды, счётчики и суммы (D14).
"""

from __future__ import annotations

from typing import Final

# Статусы прогона плана на задаче (workflow-runs).
RUN_RUNNING = "running"
RUN_WAITING_HUMAN = "waiting_human"
RUN_COMPLETED = "completed"
RUN_FAILED = "failed"
RUN_CANCELLED = "cancelled"
RUN_STATUSES = (
    RUN_RUNNING,
    RUN_WAITING_HUMAN,
    RUN_COMPLETED,
    RUN_FAILED,
    RUN_CANCELLED,
)
# Активный прогон: у задачи не больше одного такого прогона.
RUN_ACTIVE_STATUSES = (RUN_RUNNING, RUN_WAITING_HUMAN)
RUN_FINAL_STATUSES = (RUN_COMPLETED, RUN_FAILED, RUN_CANCELLED)

# Статусы попытки ноды (node-attempts).
ATTEMPT_QUEUED = "queued"
ATTEMPT_RUNNING = "running"
ATTEMPT_WAITING_HUMAN = "waiting_human"
ATTEMPT_SUCCEEDED = "succeeded"
ATTEMPT_FAILED = "failed"
ATTEMPT_CANCELLED = "cancelled"
ATTEMPT_STATUSES = (
    ATTEMPT_QUEUED,
    ATTEMPT_RUNNING,
    ATTEMPT_WAITING_HUMAN,
    ATTEMPT_SUCCEEDED,
    ATTEMPT_FAILED,
    ATTEMPT_CANCELLED,
)
# Активная попытка: у прогона не больше одной такой попытки.
ATTEMPT_ACTIVE_STATUSES = (ATTEMPT_QUEUED, ATTEMPT_RUNNING, ATTEMPT_WAITING_HUMAN)
ATTEMPT_FINAL_STATUSES = (ATTEMPT_SUCCEEDED, ATTEMPT_FAILED, ATTEMPT_CANCELLED)

# Исходы попытки и условия ребра плана: из ноды выходит не более одного ребра на условие (D4).
OUTCOME_SUCCESS = "success"
OUTCOME_REWORK = "rework"
OUTCOME_FAILURE = "failure"
OUTCOME_HUMAN_REJECT = "human_reject"
OUTCOME_CONFLICT = "conflict"
OUTCOMES = (
    OUTCOME_SUCCESS,
    OUTCOME_REWORK,
    OUTCOME_FAILURE,
    OUTCOME_HUMAN_REJECT,
    OUTCOME_CONFLICT,
)

# Типы нод плана (D3); параметры типов и схемы плана — в `app.workflow.catalog`.
NODE_TYPE_AGENT: Final = "agent"
NODE_TYPE_HUMAN_APPROVAL: Final = "human_approval"
NODE_TYPE_GATE: Final = "gate"
NODE_TYPE_COMMAND_GATE: Final = "command_gate"
NODE_TYPE_QUESTION: Final = "question"
NODE_TYPE_PARALLEL_FANOUT: Final = "parallel_fanout"
NODE_TYPE_JOIN: Final = "join"
NODE_TYPE_MERGE: Final = "merge"
NODE_TYPES = (
    NODE_TYPE_AGENT,
    NODE_TYPE_HUMAN_APPROVAL,
    NODE_TYPE_GATE,
    NODE_TYPE_COMMAND_GATE,
    NODE_TYPE_QUESTION,
    NODE_TYPE_PARALLEL_FANOUT,
    NODE_TYPE_JOIN,
    NODE_TYPE_MERGE,
)
# Базовые типы нод старой таблицы `node_attempts` (legacy expand/contract).
LEGACY_NODE_TYPES = (NODE_TYPE_AGENT, NODE_TYPE_HUMAN_APPROVAL, NODE_TYPE_GATE, NODE_TYPE_QUESTION)
LEGACY_OUTCOMES = (OUTCOME_SUCCESS, OUTCOME_REWORK, OUTCOME_FAILURE, OUTCOME_HUMAN_REJECT)

# Режимы ожидания веток на узле `join` (D3).
JOIN_MODE_ALL_SUCCEEDED: Final = "all_succeeded"
JOIN_MODE_FAIL_FAST: Final = "fail_fast"
JOIN_MODES = (JOIN_MODE_ALL_SUCCEEDED, JOIN_MODE_FAIL_FAST)

# Статусы версии плана (D7): версия неизменяема, смена активной версии — через подтверждение.
VERSION_PENDING_APPROVAL = "pending_approval"
VERSION_ACTIVE = "active"
VERSION_SUPERSEDED = "superseded"
VERSION_REJECTED = "rejected"
VERSION_EXPIRED = "expired"
VERSION_STATUSES = (
    VERSION_PENDING_APPROVAL,
    VERSION_ACTIVE,
    VERSION_SUPERSEDED,
    VERSION_REJECTED,
    VERSION_EXPIRED,
)

# Коды ошибок плана: модель получает их в результате тулза планирования.
ERROR_INVALID_PLAN = "invalid_plan"
ERROR_PLAN_NOT_FOUND = "plan_not_found"
ERROR_PLAN_CHANGE_CONFLICT = "plan_change_conflicts_with_active_nodes"
ERROR_COMMAND_GATE_FORBIDDEN = "command_gate_forbidden"
PLAN_ERROR_CODES = (
    ERROR_INVALID_PLAN,
    ERROR_PLAN_NOT_FOUND,
    ERROR_PLAN_CHANGE_CONFLICT,
    ERROR_COMMAND_GATE_FORBIDDEN,
)

# Коды причины отказа прогона: прогон переходит в `failed`, задача — в `blocked`.
ERROR_NO_ROUTE = "no_route"
ERROR_BUDGET_EXHAUSTED = "budget_exhausted"
ERROR_ITERATION_LIMIT_REACHED = "iteration_limit_reached"
ERROR_REWORK_LIMIT_REACHED = "rework_limit_reached"
ERROR_CIRCUIT_BREAKER_OPEN = "circuit_breaker_open"
RUN_ERROR_CODES = (
    ERROR_NO_ROUTE,
    ERROR_BUDGET_EXHAUSTED,
    ERROR_ITERATION_LIMIT_REACHED,
    ERROR_REWORK_LIMIT_REACHED,
    ERROR_CIRCUIT_BREAKER_OPEN,
)

# Коды отказа попытки ноды.
ERROR_EXECUTOR_LOST = "executor_lost"
ERROR_NODE_TIMEOUT = "node_timeout"
ERROR_WORKER_INTERRUPTED = "worker_interrupted"
ERROR_TURN_TIMEOUT = "turn_timeout"
ERROR_NO_HANDOFF = "no_handoff"
ERROR_HANDOFF_NOT_IN_PLAN = "handoff_not_in_plan"
ERROR_OUTCOME_REQUIRED = "outcome_required"
ERROR_INVALID_HANDOFF_PAYLOAD = "invalid_handoff_payload"
ERROR_QUESTION_TIMEOUT = "question_timeout"
ERROR_APPROVAL_TIMEOUT = "approval_timeout"
ERROR_TOOL_ITERATION_LIMIT = "tool_iteration_limit"
ERROR_UNEXPECTED_TOOL_CALL = "unexpected_tool_call"
ERROR_MODEL_NOT_CONFIGURED = "model_not_configured"
ERROR_NODE_EXECUTION_ERROR = "node_execution_error"
ERROR_CANCELLED = "cancelled"

# Коды ошибок провайдера модели. Набор совпадает с `app.agent.errors.ProviderErrorCode`;
# совпадение проверяет тест, потому что контракты не импортируют слой агента (D1, D13).
PROVIDER_ERROR_CODES = (
    "provider_auth",
    "provider_rate_limited",
    "provider_timeout",
    "provider_unavailable",
    "provider_bad_request",
    "context_too_large",
    "provider_protocol",
    "incomplete_stream",
)

ATTEMPT_ERROR_CODES = (
    ERROR_EXECUTOR_LOST,
    ERROR_NODE_TIMEOUT,
    ERROR_WORKER_INTERRUPTED,
    ERROR_TURN_TIMEOUT,
    *PROVIDER_ERROR_CODES,
    ERROR_NO_HANDOFF,
    ERROR_HANDOFF_NOT_IN_PLAN,
    ERROR_OUTCOME_REQUIRED,
    ERROR_INVALID_HANDOFF_PAYLOAD,
    ERROR_QUESTION_TIMEOUT,
    ERROR_APPROVAL_TIMEOUT,
    ERROR_TOOL_ITERATION_LIMIT,
    ERROR_UNEXPECTED_TOOL_CALL,
    ERROR_MODEL_NOT_CONFIGURED,
    ERROR_COMMAND_GATE_FORBIDDEN,
    ERROR_NODE_EXECUTION_ERROR,
    ERROR_CANCELLED,
)

# Повторяемые коды отказа: попытка повторяется, пока число попыток ноды меньше max_attempts (D13).
RETRYABLE_ATTEMPT_ERROR_CODES = frozenset(
    {
        ERROR_EXECUTOR_LOST,
        ERROR_NODE_TIMEOUT,
        ERROR_WORKER_INTERRUPTED,
        ERROR_TURN_TIMEOUT,
        *PROVIDER_ERROR_CODES,
    }
)
# Неповторяемые коды: повтор не должен повторять ошибку конфигурации или решение модели (D13).
NON_RETRYABLE_ATTEMPT_ERROR_CODES = frozenset(ATTEMPT_ERROR_CODES) - RETRYABLE_ATTEMPT_ERROR_CODES

WORKFLOW_ERROR_CODES = tuple(
    dict.fromkeys((*PLAN_ERROR_CODES, *RUN_ERROR_CODES, *ATTEMPT_ERROR_CODES))
)
