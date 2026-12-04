"""Unit-тесты валидации событий: тип, версия схемы, payload и правила workspace."""

from __future__ import annotations

import uuid

import pytest
from app.events.registry import (
    EventValidationError,
    global_types,
    is_global_type,
    validate_event,
)


def test_valid_event_is_normalized(event_types: None) -> None:
    definition, payload = validate_event(
        event_type="board.task_created",
        payload={"entity_id": "task-1", "title": "Сделать вход"},
        workspace_id=uuid.uuid4(),
    )

    assert definition.schema_version == 1
    assert payload == {
        "entity_type": "task",
        "entity_id": "task-1",
        "title": "Сделать вход",
    }


def test_unknown_type_is_rejected(event_types: None) -> None:
    with pytest.raises(EventValidationError, match="Неизвестный тип события"):
        validate_event(
            event_type="board.unknown",
            payload={},
            workspace_id=uuid.uuid4(),
        )


def test_invalid_payload_is_rejected(event_types: None) -> None:
    with pytest.raises(EventValidationError) as exc_info:
        validate_event(
            event_type="board.task_created",
            payload={"entity_id": "task-1", "title": ""},
            workspace_id=uuid.uuid4(),
        )

    assert exc_info.value.details["errors"]


def test_missing_required_field_is_rejected(event_types: None) -> None:
    with pytest.raises(EventValidationError):
        validate_event(
            event_type="board.task_created",
            payload={"title": "Без идентификатора"},
            workspace_id=uuid.uuid4(),
        )


def test_domain_event_requires_workspace(event_types: None) -> None:
    with pytest.raises(EventValidationError, match="обязателен workspace_id"):
        validate_event(
            event_type="board.task_created",
            payload={"entity_id": "task-1", "title": "Задача"},
            workspace_id=None,
        )


def test_global_access_event_allows_missing_workspace(event_types: None) -> None:
    definition, payload = validate_event(
        event_type="identity.login_failed",
        payload={"username": "alice", "reason": "invalid_credentials"},
        workspace_id=None,
    )

    assert definition.workspace_scope == "optional"
    assert definition.retention_class == "audit"
    assert payload["source"] == "api"
    assert is_global_type("identity.login_failed")
    assert "board.task_created" not in global_types()


def test_unknown_schema_version_is_rejected(event_types: None) -> None:
    with pytest.raises(EventValidationError, match="Неизвестная версия схемы"):
        validate_event(
            event_type="board.task_created",
            payload={"entity_id": "task-1", "title": "Задача"},
            schema_version=2,
            workspace_id=uuid.uuid4(),
        )
