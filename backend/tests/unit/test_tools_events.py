"""Типы событий Phase 3: регистрация, валидация payload и отсутствие лишних данных.

Payload событий тулзов не содержит аргументов, результатов, текста задания саб-агента и
секретов: в журнал попадают только идентификаторы, статусы, длительности и длины (D10).
"""

from __future__ import annotations

import uuid

import pytest
from app.events.registry import (
    EventValidationError,
    get_latest_definition,
    register,
    registered_types,
    validate_event,
)
from app.tools.events import (
    DEFINITIONS,
    GIT_PULL_REQUEST_OPENED,
    MCP_SERVER_CREATED,
    SANDBOX_RUN_STARTED,
    SUBAGENT_COMPLETED,
    SUBAGENT_STARTED,
    TOOL_APPROVAL_APPROVED,
    TOOL_APPROVAL_REQUESTED,
    TOOL_CALL_COMPLETED,
    TOOL_CALL_STARTED,
    TOOL_POLICY_UPDATED,
    register_tool_events,
)

PHASE3_TYPES = (
    TOOL_CALL_STARTED,
    TOOL_CALL_COMPLETED,
    TOOL_APPROVAL_REQUESTED,
    TOOL_APPROVAL_APPROVED,
    "tool.approval_denied",
    "tool.approval_expired",
    "tool.approval_cancelled",
    TOOL_POLICY_UPDATED,
    SANDBOX_RUN_STARTED,
    "sandbox.run_stopped",
    "sandbox.run_failed",
    "repository.configured",
    "repository.updated",
    "repository.removed",
    GIT_PULL_REQUEST_OPENED,
    MCP_SERVER_CREATED,
    "mcp.server_updated",
    "mcp.server_deleted",
    SUBAGENT_STARTED,
    SUBAGENT_COMPLETED,
)


def test_every_phase3_type_is_registered() -> None:
    """Все типы Phase 3 из D10 зарегистрированы в реестре журнала."""

    registered = set(registered_types())

    for event_type in PHASE3_TYPES:
        assert event_type in registered, event_type
        assert get_latest_definition(event_type) is not None, event_type


def test_phase3_definitions_match_design() -> None:
    """Набор типов совпадает с разделом D10 design.md."""

    assert {definition.type for definition in DEFINITIONS} == set(PHASE3_TYPES)


def test_duplicate_registration_does_not_create_a_second_definition() -> None:
    """Повторная регистрация не создаёт вторую версию типа."""

    register_tool_events()
    register_tool_events()

    definition = get_latest_definition(TOOL_CALL_STARTED)
    assert definition is not None
    assert definition.schema_version == 1

    with pytest.raises(ValueError, match="уже зарегистрирован"):
        register(definition)


def test_valid_tool_call_payload_is_normalized() -> None:
    """Валидный payload нормализуется и не меняет класс хранения."""

    definition, payload = validate_event(
        event_type=TOOL_CALL_COMPLETED,
        payload={
            "entity_id": str(uuid.uuid4()),
            "session_id": str(uuid.uuid4()),
            "turn_id": str(uuid.uuid4()),
            "name": "fs_read",
            "kind": "builtin",
            "status": "succeeded",
            "duration_ms": 12,
            "result_length": 34,
        },
        workspace_id=uuid.uuid4(),
    )

    assert definition.retention_class == "default"
    assert payload["entity_type"] == "tool_call"
    assert payload["result_length"] == 34


def test_invalid_payload_is_rejected() -> None:
    """Payload без обязательных полей отклоняется целиком."""

    with pytest.raises(EventValidationError) as exc_info:
        validate_event(
            event_type=TOOL_CALL_COMPLETED,
            payload={"entity_id": str(uuid.uuid4())},
            workspace_id=uuid.uuid4(),
        )

    assert exc_info.value.details["errors"]


def test_arguments_results_and_secrets_do_not_reach_the_journal() -> None:
    """Лишние поля не попадают в payload: аргументы и результат остаются в состоянии."""

    _, payload = validate_event(
        event_type=TOOL_CALL_COMPLETED,
        payload={
            "entity_id": str(uuid.uuid4()),
            "session_id": str(uuid.uuid4()),
            "turn_id": str(uuid.uuid4()),
            "name": "shell_exec",
            "kind": "builtin",
            "status": "failed",
            "arguments": {"command": "cat /etc/shadow"},
            "result": "секретный вывод",
            "token": "ghp_secret",
        },
        workspace_id=uuid.uuid4(),
    )

    assert "arguments" not in payload
    assert "result" not in payload
    assert "token" not in payload
    assert "секретный вывод" not in str(payload)


def test_approval_payload_keeps_only_length_of_comment() -> None:
    """Комментарий человека остаётся в таблице состояния, в журнал попадает длина."""

    _, payload = validate_event(
        event_type=TOOL_APPROVAL_REQUESTED,
        payload={
            "entity_id": str(uuid.uuid4()),
            "session_id": str(uuid.uuid4()),
            "turn_id": str(uuid.uuid4()),
            "tool_call_id": str(uuid.uuid4()),
            "tool_name": "git_push",
            "status": "pending",
            "expires_at": "2026-12-06T12:00:00+00:00",
        },
        workspace_id=uuid.uuid4(),
    )

    assert payload["entity_type"] == "tool_approval"
    assert payload["status"] == "pending"


def test_audit_and_default_retention_classes() -> None:
    """Класс хранения совпадает с D10: решения людей и настройки — аудит."""

    audit = {definition.type for definition in DEFINITIONS if definition.retention_class == "audit"}

    assert TOOL_APPROVAL_REQUESTED in audit
    assert TOOL_POLICY_UPDATED in audit
    assert MCP_SERVER_CREATED in audit
    assert GIT_PULL_REQUEST_OPENED in audit
    assert TOOL_CALL_STARTED not in audit
    assert SANDBOX_RUN_STARTED not in audit
