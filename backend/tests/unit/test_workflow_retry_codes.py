"""Повторяемые и неповторяемые коды отказа попытки ноды (D13).

Набор задаётся в `app.workflow.contracts` и проверяется здесь: повтор не должен
повторять ошибку конфигурации или решение модели.
"""

from __future__ import annotations

import uuid

from app.agent.errors import ProviderErrorCode
from app.workflow.attempts import max_attempts_for, should_retry
from app.workflow.catalog import AgentNode
from app.workflow.contracts import (
    ATTEMPT_ERROR_CODES,
    ERROR_APPROVAL_TIMEOUT,
    ERROR_CANCELLED,
    ERROR_EXECUTOR_LOST,
    ERROR_HANDOFF_NOT_IN_PLAN,
    ERROR_INVALID_HANDOFF_PAYLOAD,
    ERROR_MODEL_NOT_CONFIGURED,
    ERROR_NO_HANDOFF,
    ERROR_NODE_TIMEOUT,
    ERROR_OUTCOME_REQUIRED,
    ERROR_QUESTION_TIMEOUT,
    ERROR_TOOL_ITERATION_LIMIT,
    ERROR_TURN_TIMEOUT,
    ERROR_UNEXPECTED_TOOL_CALL,
    ERROR_WORKER_INTERRUPTED,
    NON_RETRYABLE_ATTEMPT_ERROR_CODES,
    PROVIDER_ERROR_CODES,
    RETRYABLE_ATTEMPT_ERROR_CODES,
)
from app.workflow.models import NodeAttempt

RETRYABLE_CODES = frozenset(
    {
        ERROR_EXECUTOR_LOST,
        ERROR_NODE_TIMEOUT,
        ERROR_WORKER_INTERRUPTED,
        ERROR_TURN_TIMEOUT,
        *PROVIDER_ERROR_CODES,
    }
)

NON_RETRYABLE_CODES = frozenset(
    {
        ERROR_NO_HANDOFF,
        ERROR_HANDOFF_NOT_IN_PLAN,
        ERROR_OUTCOME_REQUIRED,
        ERROR_INVALID_HANDOFF_PAYLOAD,
        ERROR_QUESTION_TIMEOUT,
        ERROR_APPROVAL_TIMEOUT,
        ERROR_TOOL_ITERATION_LIMIT,
        ERROR_UNEXPECTED_TOOL_CALL,
        ERROR_MODEL_NOT_CONFIGURED,
        ERROR_CANCELLED,
    }
)


def _attempt(number: int) -> NodeAttempt:
    return NodeAttempt(
        run_id=uuid.uuid4(),
        task_id=uuid.uuid4(),
        node_key="developer",
        node_type="agent",
        attempt=number,
        status="failed",
    )


def _node(max_attempts: int | None = None) -> AgentNode:
    return AgentNode(
        key="developer",
        title="Разработчик",
        role="developer",
        max_attempts=max_attempts,
    )


def test_retryable_codes_match_design() -> None:
    """Набор повторяемых кодов совпадает с решением D13."""

    assert RETRYABLE_ATTEMPT_ERROR_CODES == RETRYABLE_CODES


def test_non_retryable_codes_match_design() -> None:
    """Неповторяемые коды — остальные коды отказа попытки."""

    assert NON_RETRYABLE_ATTEMPT_ERROR_CODES == NON_RETRYABLE_CODES
    assert not (RETRYABLE_ATTEMPT_ERROR_CODES & NON_RETRYABLE_ATTEMPT_ERROR_CODES)
    assert RETRYABLE_ATTEMPT_ERROR_CODES | NON_RETRYABLE_ATTEMPT_ERROR_CODES == frozenset(
        ATTEMPT_ERROR_CODES
    )


def test_provider_codes_match_agent_layer() -> None:
    """Коды провайдера совпадают со слоем агента: расхождение ломает ретраи."""

    assert {code.value for code in ProviderErrorCode} == set(PROVIDER_ERROR_CODES)


def test_retryable_error_is_retried_until_limit() -> None:
    """Повторяемый отказ повторяется, пока число попыток меньше предела ноды."""

    node = _node(max_attempts=2)
    assert should_retry(attempt=_attempt(1), node=node, error_code=ERROR_EXECUTOR_LOST)
    assert not should_retry(attempt=_attempt(2), node=node, error_code=ERROR_EXECUTOR_LOST)


def test_non_retryable_error_is_not_retried() -> None:
    """Неповторяемый отказ не повторяется."""

    assert not should_retry(attempt=_attempt(1), node=_node(), error_code=ERROR_NO_HANDOFF)


def test_limit_of_node_or_settings() -> None:
    """Предел попыток — своё значение ноды или настройка."""

    assert max_attempts_for(_node(max_attempts=2)) == 2
    assert max_attempts_for(_node()) >= 1
