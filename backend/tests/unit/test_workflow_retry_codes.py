"""Повторяемые и неповторяемые коды отказа `NodeExecution` и разделение `visit_seq`/`retry_seq` (v2, D13)."""

from __future__ import annotations

import uuid

from app.agent.errors import ProviderErrorCode
from app.workflow.attempts import max_retries_for, should_retry
from app.workflow.catalog import AgentNode
from app.workflow.contracts import (
    ATTEMPT_ERROR_CODES,
    ERROR_APPROVAL_TIMEOUT,
    ERROR_CANCELLED,
    ERROR_COMMAND_GATE_FORBIDDEN,
    ERROR_EXECUTOR_LOST,
    ERROR_HANDOFF_NOT_IN_PLAN,
    ERROR_INVALID_HANDOFF_PAYLOAD,
    ERROR_MODEL_NOT_CONFIGURED,
    ERROR_NO_HANDOFF,
    ERROR_NODE_EXECUTION_ERROR,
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
from app.workflow.models import NodeExecution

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
        ERROR_COMMAND_GATE_FORBIDDEN,
        ERROR_NODE_EXECUTION_ERROR,
        ERROR_CANCELLED,
    }
)


def _execution(*, visit_seq: int = 1, retry_seq: int = 0) -> NodeExecution:
    return NodeExecution(
        run_id=uuid.uuid4(),
        task_id=uuid.uuid4(),
        node_key="implement",
        node_type="agent",
        attempt=visit_seq,
        visit_seq=visit_seq,
        retry_seq=retry_seq,
        status="failed",
    )


def _node(*, max_retries: int | None = None, max_attempts: int | None = None) -> AgentNode:
    return AgentNode(
        key="implement",
        title="Инженер",
        role="engineer",
        max_retries=max_retries,
        max_attempts=max_attempts,
    )


def test_retryable_codes_match_design() -> None:
    assert RETRYABLE_ATTEMPT_ERROR_CODES == RETRYABLE_CODES


def test_non_retryable_codes_match_design() -> None:
    assert NON_RETRYABLE_ATTEMPT_ERROR_CODES == NON_RETRYABLE_CODES
    assert not (RETRYABLE_ATTEMPT_ERROR_CODES & NON_RETRYABLE_ATTEMPT_ERROR_CODES)
    assert RETRYABLE_ATTEMPT_ERROR_CODES | NON_RETRYABLE_ATTEMPT_ERROR_CODES == frozenset(
        ATTEMPT_ERROR_CODES
    )


def test_provider_codes_match_agent_layer() -> None:
    assert {code.value for code in ProviderErrorCode} == set(PROVIDER_ERROR_CODES)


def test_retryable_error_uses_retry_seq_independently_of_visit_seq() -> None:
    """Ретрай зависит от `retry_seq < max_retries`, а rework-визит (`visit_seq`) сбрасывает счётчик."""

    node = _node(max_retries=1)
    # 5-й rework-визит, но ещё 0 ретраев -> ретрай разрешён!
    assert should_retry(
        attempt=_execution(visit_seq=5, retry_seq=0), node=node, error_code=ERROR_EXECUTOR_LOST
    )
    # После 1-го ретрая (`retry_seq == max_retries`) -> больше не ретраим.
    assert not should_retry(
        attempt=_execution(visit_seq=5, retry_seq=1), node=node, error_code=ERROR_EXECUTOR_LOST
    )


def test_non_retryable_error_is_not_retried() -> None:
    assert not should_retry(
        attempt=_execution(visit_seq=1, retry_seq=0), node=_node(), error_code=ERROR_NO_HANDOFF
    )


def test_max_retries_limit_from_node_or_settings() -> None:
    assert max_retries_for(_node(max_retries=2)) == 2
    assert max_retries_for(_node(max_attempts=3)) == 2
    assert max_retries_for(_node()) >= 0
