"""Типы событий Phase 3: регистрация, валидация payload и отсутствие лишних данных.

Payload событий тулзов не содержит аргументов, результатов, текста задания саб-агента и
секретов: в журнал попадают только идентификаторы, статусы, длительности и длины (D10).
Подтверждения вызовов и приёмка задач живут в `app/office/events.py` (D6).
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
    TOOL_CALL_COMPLETED,
    TOOL_CALL_STARTED,
    TOOL_POLICY_UPDATED,
    register_tool_events,
)

PHASE3_TYPES = (
    TOOL_CALL_STARTED,
    TOOL_CALL_COMPLETED,
    TOOL_POLICY_UPDATED,
    SANDBOX_RUN_STARTED,
    "sandbox.run_stopped",
    "sandbox.run_failed",
    "repository.configured",
    "repository.updated",
    "repository.removed",
    GIT_PULL_REQUEST_OPENED,
    "git.pull_request_updated",
    "environment.configured",
    "environment.built",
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


def test_audit_and_default_retention_classes() -> None:
    """Класс хранения совпадает с D10: настройки и решения людей — аудит."""

    audit = {definition.type for definition in DEFINITIONS if definition.retention_class == "audit"}

    assert TOOL_POLICY_UPDATED in audit
    assert MCP_SERVER_CREATED in audit
    assert GIT_PULL_REQUEST_OPENED in audit
    assert TOOL_CALL_STARTED not in audit
    assert SANDBOX_RUN_STARTED not in audit


def test_sandbox_run_started_has_two_schema_versions() -> None:
    """Режим демона добавлен новой версией схемы, прежняя осталась (D3)."""

    definition = get_latest_definition(SANDBOX_RUN_STARTED)

    assert definition is not None
    assert definition.schema_version == 2
    assert "docker_mode" in definition.payload_model.model_fields


def test_both_versions_of_sandbox_run_started_are_accepted() -> None:
    """Версии 1 и 2 читаются как записанные: история журнала не переписывается (D3)."""

    payload = {
        "entity_id": str(uuid.uuid4()),
        "session_id": str(uuid.uuid4()),
        "turn_id": str(uuid.uuid4()),
        "image": "alpine:3.20",
        "branch": None,
    }

    definition_v1, normalized_v1 = validate_event(
        event_type=SANDBOX_RUN_STARTED,
        payload=payload,
        schema_version=1,
        workspace_id=uuid.uuid4(),
    )
    definition_v2, normalized_v2 = validate_event(
        event_type=SANDBOX_RUN_STARTED,
        payload={**payload, "docker_mode": "rootless"},
        schema_version=2,
        workspace_id=uuid.uuid4(),
    )

    assert definition_v1.schema_version == 1
    assert "docker_mode" not in normalized_v1
    assert definition_v2.schema_version == 2
    assert normalized_v2["docker_mode"] == "rootless"


def test_sandbox_run_started_without_mode_is_rejected_in_version_two() -> None:
    """Версия 2 требует режим: публикация без него отклоняется целиком (D3)."""

    with pytest.raises(EventValidationError):
        validate_event(
            event_type=SANDBOX_RUN_STARTED,
            payload={
                "entity_id": str(uuid.uuid4()),
                "session_id": str(uuid.uuid4()),
                "turn_id": str(uuid.uuid4()),
                "image": "alpine:3.20",
            },
            schema_version=2,
            workspace_id=uuid.uuid4(),
        )


def test_latest_sandbox_run_started_requires_the_mode() -> None:
    """Публикация без явной версии берёт последнюю и требует режим (D3)."""

    with pytest.raises(EventValidationError):
        validate_event(
            event_type=SANDBOX_RUN_STARTED,
            payload={
                "entity_id": str(uuid.uuid4()),
                "session_id": str(uuid.uuid4()),
                "turn_id": str(uuid.uuid4()),
                "image": "alpine:3.20",
            },
            workspace_id=uuid.uuid4(),
        )
