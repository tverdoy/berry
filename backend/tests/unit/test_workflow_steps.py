"""Шаг попытки и handoff по плану: сообщение попытки и набор исходов (D5, D8)."""

from __future__ import annotations

import uuid
from typing import Any

from app.workflow.contracts import OUTCOME_FAILURE, OUTCOME_REWORK, OUTCOME_SUCCESS
from app.workflow.models import NodeAttempt
from app.workflow.steps import DEFAULT_NODE_ROLE, attempt_message
from app.workflow.tools.handoff import HANDOFF_OUTCOMES


def _attempt(**values: Any) -> NodeAttempt:
    """Попытка ноды без базы: нужны только ключ ноды и номер попытки."""

    return NodeAttempt(
        run_id=uuid.uuid4(),
        task_id=uuid.uuid4(),
        node_key=values.get("node_key", "analyst"),
        node_type="agent",
        role_key=values.get("role_key", "analyst"),
        attempt=values.get("attempt", 1),
        status="queued",
    )


def test_attempt_message_names_node_and_attempt() -> None:
    """Сообщение попытки содержит ноду, номер попытки и роль (D8)."""

    message = attempt_message(attempt=_attempt(), role_key="analyst", model_runs=True)

    assert "analyst" in message
    assert "попытка 1" in message
    assert "handoff" in message


def test_attempt_message_for_node_without_model() -> None:
    """Нода без модели: сообщение говорит, что работа не выполняется (D9)."""

    message = attempt_message(attempt=_attempt(node_key="ask"), role_key="ceo", model_runs=False)

    assert "ask" in message
    assert "без модели" in message
    assert "handoff" not in message


def test_handoff_outcomes_are_edge_conditions() -> None:
    """Handoff в прогоне объявляет исход из набора условий рёбер плана (D5)."""

    assert HANDOFF_OUTCOMES == (OUTCOME_SUCCESS, OUTCOME_REWORK, OUTCOME_FAILURE)


def test_default_node_role_is_office_role() -> None:
    """Нода без модели без прежней роли получает роль офиса по умолчанию (D9)."""

    assert DEFAULT_NODE_ROLE == "ceo"
