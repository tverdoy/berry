"""Unit-тесты типов событий agent runtime: метаданные без текста сообщений и секретов."""

from __future__ import annotations

import uuid

import app.agent  # noqa: F401 - регистрация типов событий agent runtime
import pytest
from app.agent.events import RUNTIME_DEFINITIONS
from app.events.registry import EventValidationError, registered_types, validate_event


def test_every_runtime_type_is_registered_with_expected_retention() -> None:
    for definition in RUNTIME_DEFINITIONS:
        assert definition.type in registered_types()
        expected = "metrics" if definition.type == "agent.usage_recorded" else "default"
        assert definition.retention_class == expected, definition.type
        assert definition.workspace_scope == "required"


def test_message_event_keeps_metadata_and_drops_text() -> None:
    _, payload = validate_event(
        event_type="agent.message_added",
        payload={
            "entity_id": str(uuid.uuid4()),
            "session_id": str(uuid.uuid4()),
            "role": "user",
            "seq": 3,
            "content_length": 42,
            "content": "секретный текст сообщения",
            "api_key": "sk-live-secret-value",
        },
        workspace_id=uuid.uuid4(),
    )

    assert payload["entity_type"] == "agent_message"
    assert payload["role"] == "user"
    assert payload["seq"] == 3
    assert payload["content_length"] == 42
    assert payload["turn_id"] is None
    assert "content" not in payload
    assert "api_key" not in payload
    assert "секретный текст сообщения" not in str(payload)
    assert "sk-live-secret-value" not in str(payload)


def test_session_event_keeps_title_length_without_title() -> None:
    _, payload = validate_event(
        event_type="agent.session_created",
        payload={
            "entity_id": str(uuid.uuid4()),
            "project_id": str(uuid.uuid4()),
            "title": "Обсуждение релиза",
            "title_length": 18,
        },
        workspace_id=uuid.uuid4(),
    )

    assert payload["entity_type"] == "agent_session"
    assert payload["title_length"] == 18
    assert "title" not in payload
    assert "Обсуждение релиза" not in str(payload)


def test_turn_failed_requires_error_code() -> None:
    with pytest.raises(EventValidationError) as exc_info:
        validate_event(
            event_type="agent.turn_failed",
            payload={"entity_id": str(uuid.uuid4()), "session_id": str(uuid.uuid4())},
            workspace_id=uuid.uuid4(),
        )

    assert exc_info.value.details["errors"]


def test_turn_failed_drops_error_message_text() -> None:
    _, payload = validate_event(
        event_type="agent.turn_failed",
        payload={
            "entity_id": str(uuid.uuid4()),
            "session_id": str(uuid.uuid4()),
            "error_code": "provider_timeout",
            "error_message": "тело ответа провайдера с ключом sk-live-secret-value",
        },
        workspace_id=uuid.uuid4(),
    )

    assert payload["error_code"] == "provider_timeout"
    assert payload["attempts"] == 1
    assert "error_message" not in payload
    assert "sk-live-secret-value" not in str(payload)


def test_message_event_rejects_invalid_seq_and_length() -> None:
    with pytest.raises(EventValidationError) as exc_info:
        validate_event(
            event_type="agent.message_added",
            payload={
                "entity_id": str(uuid.uuid4()),
                "session_id": str(uuid.uuid4()),
                "role": "user",
                "seq": 0,
                "content_length": -1,
            },
            workspace_id=uuid.uuid4(),
        )

    assert exc_info.value.details["errors"]


def test_usage_event_keeps_tokens_and_exact_cost() -> None:
    _, payload = validate_event(
        event_type="agent.usage_recorded",
        payload={
            "entity_id": str(uuid.uuid4()),
            "session_id": str(uuid.uuid4()),
            "turn_id": str(uuid.uuid4()),
            "provider_type": "openai_compatible",
            "model_identifier": "gpt-4o-mini",
            "input_tokens": 1200,
            "output_tokens": 300,
            "cached_tokens": 100,
            "cost": "0.004125",
            "currency": "USD",
            "purpose": "turn",
        },
        workspace_id=uuid.uuid4(),
    )

    assert payload["entity_type"] == "agent_usage"
    assert payload["input_tokens"] == 1200
    assert payload["output_tokens"] == 300
    assert payload["cached_tokens"] == 100
    assert payload["cost"] == "0.004125"
    assert payload["currency"] == "USD"


def test_usage_event_allows_missing_cost() -> None:
    _, payload = validate_event(
        event_type="agent.usage_recorded",
        payload={
            "entity_id": str(uuid.uuid4()),
            "session_id": str(uuid.uuid4()),
            "provider_type": "anthropic",
            "model_identifier": "claude-sonnet-4",
            "input_tokens": 10,
            "output_tokens": 5,
            "purpose": "compaction",
        },
        workspace_id=uuid.uuid4(),
    )

    assert payload["cost"] is None
    assert payload["currency"] is None
    assert payload["cached_tokens"] == 0


def test_compaction_event_keeps_boundary_and_drops_summary_text() -> None:
    _, payload = validate_event(
        event_type="agent.context_compacted",
        payload={
            "entity_id": str(uuid.uuid4()),
            "session_id": str(uuid.uuid4()),
            "covers_through_seq": 12,
            "kept_messages": 6,
            "summary_length": 240,
            "summary": "сжатый текст переписки",
        },
        workspace_id=uuid.uuid4(),
    )

    assert payload["covers_through_seq"] == 12
    assert payload["kept_messages"] == 6
    assert payload["summary_length"] == 240
    assert "summary" not in payload
    assert "сжатый текст переписки" not in str(payload)


def test_runtime_event_requires_workspace() -> None:
    with pytest.raises(EventValidationError, match="обязателен workspace_id"):
        validate_event(
            event_type="agent.turn_started",
            payload={"entity_id": str(uuid.uuid4()), "session_id": str(uuid.uuid4())},
            workspace_id=None,
        )
