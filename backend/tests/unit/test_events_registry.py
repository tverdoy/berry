"""Unit-тесты валидации событий: тип, версия схемы, payload и правила workspace."""

from __future__ import annotations

import uuid

import app.agent  # noqa: F401 - регистрация типов событий провайдеров и agent runtime
import pytest
from app.events.registry import (
    EventValidationError,
    get_definition,
    get_latest_definition,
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


def test_provider_event_is_audit_and_normalized() -> None:
    definition, payload = validate_event(
        event_type="provider.created",
        payload={
            "entity_id": str(uuid.uuid4()),
            "name": "OpenAI",
            "type": "openai_compatible",
            "base_url": "https://api.openai.com/v1",
            "enabled": True,
        },
        workspace_id=uuid.uuid4(),
    )

    assert definition.retention_class == "audit"
    assert definition.workspace_scope == "required"
    assert payload["entity_type"] == "provider"


def test_provider_event_rejects_incomplete_payload() -> None:
    with pytest.raises(EventValidationError) as exc_info:
        validate_event(
            event_type="provider.created",
            payload={"entity_id": str(uuid.uuid4()), "name": "OpenAI"},
            workspace_id=uuid.uuid4(),
        )

    assert exc_info.value.details["errors"]


def test_provider_event_drops_the_key_from_payload() -> None:
    _, payload = validate_event(
        event_type="provider.updated",
        payload={
            "entity_id": str(uuid.uuid4()),
            "name": "OpenAI",
            "type": "openai_compatible",
            "base_url": "https://api.openai.com/v1",
            "enabled": True,
            "api_key": "sk-live-secret-value",
        },
        workspace_id=uuid.uuid4(),
    )

    assert "api_key" not in payload
    assert "sk-live-secret-value" not in str(payload)


def test_provider_event_carries_has_proxy_and_drops_proxy_url() -> None:
    _, created_payload = validate_event(
        event_type="provider.created",
        payload={
            "entity_id": str(uuid.uuid4()),
            "name": "OpenAI",
            "type": "openai_compatible",
            "base_url": "https://api.openai.com/v1",
            "enabled": True,
            "has_proxy": True,
            "proxy_url": "socks5://alice:top-secret-pass@127.0.0.1:1080",
        },
        workspace_id=uuid.uuid4(),
    )
    _, updated_payload = validate_event(
        event_type="provider.updated",
        payload={
            "entity_id": str(uuid.uuid4()),
            "name": "OpenAI",
            "type": "openai_compatible",
            "base_url": "https://api.openai.com/v1",
            "enabled": True,
            "has_proxy": False,
            "changed_fields": ["proxy_url"],
            "proxy_url": "http://bob:another-secret@127.0.0.1:8080",
        },
        workspace_id=uuid.uuid4(),
    )

    assert created_payload["has_proxy"] is True
    assert "proxy_url" not in created_payload
    assert "top-secret-pass" not in str(created_payload)
    assert updated_payload["has_proxy"] is False
    assert updated_payload["changed_fields"] == ["proxy_url"]
    assert "proxy_url" not in updated_payload
    assert "another-secret" not in str(updated_payload)


def test_assignment_event_keeps_previous_and_new_chain() -> None:
    _, payload = validate_event(
        event_type="model.assignment_updated",
        payload={
            "entity_id": str(uuid.uuid4()),
            "scope": "project",
            "project_id": str(uuid.uuid4()),
            "previous_model_ids": [str(uuid.uuid4())],
            "new_model_ids": [str(uuid.uuid4()), str(uuid.uuid4())],
        },
        workspace_id=uuid.uuid4(),
    )

    assert len(payload["previous_model_ids"]) == 1
    assert len(payload["new_model_ids"]) == 2


def test_provider_event_requires_workspace() -> None:
    with pytest.raises(EventValidationError, match="обязателен workspace_id"):
        validate_event(
            event_type="provider.deleted",
            payload={"entity_id": str(uuid.uuid4()), "name": "OpenAI"},
            workspace_id=None,
        )


def test_two_schema_versions_of_one_type_coexist() -> None:
    """Версии 1 и 2 одного типа зарегистрированы рядом: история не переписывается (D3)."""

    first = get_definition("sandbox.run_started", 1)
    second = get_definition("sandbox.run_started", 2)

    assert first is not None
    assert second is not None
    assert first.payload_model is not second.payload_model
    latest = get_latest_definition("sandbox.run_started")
    assert latest is not None
    assert latest.schema_version == 2


def test_event_without_version_uses_the_latest_schema() -> None:
    """Публикация без версии схемы использует последнюю зарегистрированную (D3)."""

    definition, _ = validate_event(
        event_type="sandbox.run_started",
        payload={
            "entity_id": str(uuid.uuid4()),
            "session_id": str(uuid.uuid4()),
            "turn_id": str(uuid.uuid4()),
            "image": "alpine:3.20",
            "docker_mode": "remote",
        },
        workspace_id=uuid.uuid4(),
    )

    assert definition.schema_version == 2
