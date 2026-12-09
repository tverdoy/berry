"""Типы событий движка workflow: регистрация, класс хранения и запрет содержимого в payload.

Payload движка не содержит содержимого нод плана, значений payload попыток и описания
изменений плана: модели запрещают лишние поля, поэтому публикация с содержимым
отклоняется целиком (D14).
"""

from __future__ import annotations

import uuid

import app.workflow  # noqa: F401 - регистрация типов событий движка
import pytest
from app.events.registry import (
    EventValidationError,
    get_latest_definition,
    register,
    registered_types,
    validate_event,
)
from app.workflow.events import (
    ATTEMPT_FINISHED,
    ATTEMPT_STARTED,
    BUDGET_CHANGED,
    BUDGET_EXHAUSTED,
    DEFINITIONS,
    LIMITS_REACHED,
    NODE_FINISHED,
    NODE_STARTED,
    PLAN_CREATED,
    PLAN_VERSION_ACTIVATED,
    RUN_CANCELLED,
    RUN_FINISHED,
    RUN_STARTED,
    STEERING_SENT,
    VERSION_APPROVED,
    VERSION_CREATED,
    VERSION_EXPIRED,
    VERSION_REJECTED,
    register_workflow_events,
)

WORKFLOW_TYPES = (
    PLAN_CREATED,
    VERSION_CREATED,
    VERSION_APPROVED,
    VERSION_REJECTED,
    VERSION_EXPIRED,
    PLAN_VERSION_ACTIVATED,
    RUN_STARTED,
    RUN_FINISHED,
    RUN_CANCELLED,
    ATTEMPT_STARTED,
    ATTEMPT_FINISHED,
    NODE_STARTED,
    NODE_FINISHED,
    STEERING_SENT,
    BUDGET_CHANGED,
    BUDGET_EXHAUSTED,
    LIMITS_REACHED,
)

# Решения человека — audit (365д), метрики прогона и узлов — metrics (365д), остальное — default.
AUDIT_TYPES = (
    VERSION_APPROVED,
    VERSION_REJECTED,
    VERSION_EXPIRED,
    PLAN_VERSION_ACTIVATED,
    BUDGET_CHANGED,
)
METRICS_TYPES = (RUN_FINISHED, RUN_CANCELLED, ATTEMPT_FINISHED, NODE_FINISHED)


def _ids() -> dict[str, str]:
    """Идентификаторы сущностей: движок публикует только их, статусы, коды и суммы."""

    return {
        "entity_id": str(uuid.uuid4()),
        "workspace_id": str(uuid.uuid4()),
        "project_id": str(uuid.uuid4()),
        "task_id": str(uuid.uuid4()),
    }


def _version_payload() -> dict[str, object]:
    return {
        **_ids(),
        "plan_id": str(uuid.uuid4()),
        "version": 1,
        "status": "active",
        "node_count": 4,
        "edge_count": 3,
    }


def _attempt_payload() -> dict[str, object]:
    return {
        **_ids(),
        "run_id": str(uuid.uuid4()),
        "node_key": "analyst",
        "node_type": "agent",
        "role_key": "analyst",
        "attempt_number": 1,
        "status": "queued",
        "payload_size": 128,
    }


def _version_decided_payload() -> dict[str, object]:
    return {
        **_ids(),
        "plan_id": str(uuid.uuid4()),
        "version": 2,
        "status": "active",
        "approval_id": str(uuid.uuid4()),
        "decided_by": str(uuid.uuid4()),
        "previous_version_id": str(uuid.uuid4()),
    }


def test_every_workflow_type_is_registered() -> None:
    """Все типы Phase 5 из D14 зарегистрированы в реестре журнала."""

    registered = set(registered_types())

    for event_type in WORKFLOW_TYPES:
        assert event_type in registered, event_type
        assert get_latest_definition(event_type) is not None, event_type


def test_workflow_definitions_match_design() -> None:
    assert {definition.type for definition in DEFINITIONS} == set(WORKFLOW_TYPES)


def test_decisions_and_budget_change_are_audit() -> None:
    for definition in DEFINITIONS:
        if definition.type in AUDIT_TYPES:
            expected = "audit"
        elif definition.type in METRICS_TYPES:
            expected = "metrics"
        else:
            expected = "default"
        assert definition.retention_class == expected, definition.type


def test_duplicate_registration_does_not_create_a_second_definition() -> None:
    register_workflow_events()
    register_workflow_events()

    definition = get_latest_definition(VERSION_CREATED)
    assert definition is not None
    assert definition.schema_version == 1

    with pytest.raises(ValueError, match="уже зарегистрирован"):
        register(definition)


def test_workflow_event_requires_workspace() -> None:
    with pytest.raises(EventValidationError, match="обязателен workspace_id"):
        validate_event(
            event_type=PLAN_CREATED,
            payload={
                k: v for k, v in _ids().items() if k in {"entity_id", "project_id", "task_id"}
            },
            workspace_id=None,
        )


def test_version_created_keeps_plan_size_only() -> None:
    _, payload = validate_event(
        event_type=VERSION_CREATED,
        payload=_version_payload(),
        workspace_id=uuid.uuid4(),
    )

    assert payload["entity_type"] == "workflow_version"
    assert payload["node_count"] == 4
    assert payload["edge_count"] == 3


@pytest.mark.parametrize(
    "extra",
    [
        {"nodes": [{"key": "analyst", "type": "agent"}]},
        {"definition": {"nodes": [], "edges": []}},
        {"title": "План разработки"},
    ],
)
def test_plan_contents_are_rejected(extra: dict[str, object]) -> None:
    """Содержимое нод плана в журнал не попадает: публикация отклоняется."""

    with pytest.raises(EventValidationError) as exc_info:
        validate_event(
            event_type=VERSION_CREATED,
            payload={**_version_payload(), **extra},
            workspace_id=uuid.uuid4(),
        )

    assert exc_info.value.details["errors"]


@pytest.mark.parametrize(
    "extra",
    [
        {"input_payload": {"goal": "Сделать вход"}},
        {"output_payload": {"result": "готово"}},
        {"prompt": "Системный промпт роли"},
    ],
)
def test_attempt_payload_values_are_rejected(extra: dict[str, object]) -> None:
    """Значения payload попытки и промпт в журнал не попадают."""

    with pytest.raises(EventValidationError):
        validate_event(
            event_type=ATTEMPT_STARTED,
            payload={**_attempt_payload(), **extra},
            workspace_id=uuid.uuid4(),
        )


def test_attempt_started_keeps_payload_size_only() -> None:
    _, payload = validate_event(
        event_type=ATTEMPT_STARTED,
        payload=_attempt_payload(),
        workspace_id=uuid.uuid4(),
    )

    assert payload["entity_type"] == "node_attempt"
    assert payload["attempt_number"] == 1
    assert payload["payload_size"] == 128
    assert "input_payload" not in payload


@pytest.mark.parametrize(
    "extra",
    [
        {"summary": "Добавить ноду тестировщика"},
        {"changes": ["добавлена нода tester"]},
        {"description": "Описание изменений плана"},
    ],
)
def test_plan_change_description_is_rejected(extra: dict[str, object]) -> None:
    """Описание изменений плана в журнал не попадает."""

    with pytest.raises(EventValidationError):
        validate_event(
            event_type=VERSION_APPROVED,
            payload={**_version_decided_payload(), **extra},
            workspace_id=uuid.uuid4(),
        )


def test_budget_changed_keeps_limits_and_spent() -> None:
    _, payload = validate_event(
        event_type=BUDGET_CHANGED,
        payload={
            **_ids(),
            "previous_limits": {"cost_usd": 5.0},
            "limits": {"cost_usd": 10.0},
            "spent_cost_usd": 1.5,
            "spent_tokens": 1000,
            "changed_by": str(uuid.uuid4()),
        },
        workspace_id=uuid.uuid4(),
    )

    assert payload["limits"] == {"cost_usd": 10.0}
    assert payload["spent_cost_usd"] == 1.5


def test_run_finished_keeps_counters_and_code() -> None:
    _, payload = validate_event(
        event_type=RUN_FINISHED,
        payload={
            **_ids(),
            "run_id": str(uuid.uuid4()),
            "plan_id": str(uuid.uuid4()),
            "version_id": str(uuid.uuid4()),
            "status": "failed",
            "error_code": "budget_exhausted",
            "iterations": 7,
            "rework_count": 2,
            "spent_cost_usd": 5.0,
            "spent_tokens": 120000,
        },
        workspace_id=uuid.uuid4(),
    )

    assert payload["status"] == "failed"
    assert payload["error_code"] == "budget_exhausted"
    assert payload["iterations"] == 7


def test_run_events_carry_run_id() -> None:
    """События прогона содержат идентификаторы задачи, прогона и версии (D14)."""

    run_id = str(uuid.uuid4())
    _, payload = validate_event(
        event_type=RUN_STARTED,
        payload={
            **_ids(),
            "run_id": run_id,
            "plan_id": str(uuid.uuid4()),
            "version_id": str(uuid.uuid4()),
            "status": "running",
            "start_node_key": "analyst",
            "limits": {"cost_usd": 5.0},
        },
        workspace_id=uuid.uuid4(),
    )

    assert payload["run_id"] == run_id


def test_run_event_without_run_id_is_rejected() -> None:
    """Без идентификатора прогона событие не публикуется."""

    with pytest.raises(EventValidationError):
        validate_event(
            event_type=RUN_CANCELLED,
            payload={
                **_ids(),
                "plan_id": str(uuid.uuid4()),
                "version_id": str(uuid.uuid4()),
                "status": "cancelled",
            },
            workspace_id=uuid.uuid4(),
        )


def test_attempt_event_uses_attempt_number() -> None:
    """Номер попытки публикуется полем `attempt_number`: прежнее имя отклоняется."""

    with pytest.raises(EventValidationError):
        validate_event(
            event_type=ATTEMPT_STARTED,
            payload={**_attempt_payload(), "attempt": 1},
            workspace_id=uuid.uuid4(),
        )
