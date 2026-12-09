"""Типы событий офиса Phase 4: регистрация, класс хранения и запрет текстов в payload.

Payload офиса не содержит текстов задачи, комментария, вопроса, ответа, описания результата
приёмки, значений payload handoff и содержимого артефактов: модели запрещают лишние поля,
поэтому публикация с текстом отклоняется целиком (D11).
"""

from __future__ import annotations

import uuid

import app.office  # noqa: F401 - регистрация типов событий офиса
import pytest
from app.events.registry import (
    EventValidationError,
    get_latest_definition,
    register,
    registered_types,
    validate_event,
)
from app.office.events import (
    APPROVAL_APPROVED,
    APPROVAL_CANCELLED,
    APPROVAL_DENIED,
    APPROVAL_EXPIRED,
    APPROVAL_REQUESTED,
    ARTIFACT_CREATED,
    ARTIFACT_UPDATED,
    DEFINITIONS,
    HANDOFF_CREATED,
    NOTIFICATION_CREATED,
    QUESTION_ANSWERED,
    QUESTION_ASKED,
    QUESTION_CANCELLED,
    QUESTION_EXPIRED,
    TASK_CANCELLED,
    TASK_COMMENT_ADDED,
    TASK_CREATED,
    TASK_STATUS_CHANGED,
    TASK_STEP_FINISHED,
    TASK_STEP_RESUMED,
    TASK_STEP_STARTED,
    TASK_STEP_STATUS_CHANGED,
    register_office_events,
)

OFFICE_TYPES = (
    TASK_CREATED,
    TASK_STATUS_CHANGED,
    TASK_COMMENT_ADDED,
    TASK_CANCELLED,
    TASK_STEP_STARTED,
    TASK_STEP_FINISHED,
    TASK_STEP_RESUMED,
    TASK_STEP_STATUS_CHANGED,
    HANDOFF_CREATED,
    QUESTION_ASKED,
    QUESTION_ANSWERED,
    QUESTION_EXPIRED,
    QUESTION_CANCELLED,
    APPROVAL_REQUESTED,
    APPROVAL_APPROVED,
    APPROVAL_DENIED,
    APPROVAL_EXPIRED,
    APPROVAL_CANCELLED,
    ARTIFACT_CREATED,
    ARTIFACT_UPDATED,
    NOTIFICATION_CREATED,
)

APPROVAL_TYPES = (
    APPROVAL_REQUESTED,
    APPROVAL_APPROVED,
    APPROVAL_DENIED,
    APPROVAL_EXPIRED,
    APPROVAL_CANCELLED,
)

RETIRED_TOOL_APPROVAL_TYPES = (
    "tool.approval_requested",
    "tool.approval_approved",
    "tool.approval_denied",
    "tool.approval_expired",
    "tool.approval_cancelled",
)


def _entity_ids() -> dict[str, str]:
    """Идентификаторы сущности: офис публикует только их, статусы, роли и длины."""

    return {
        "entity_id": str(uuid.uuid4()),
        "workspace_id": str(uuid.uuid4()),
        "project_id": str(uuid.uuid4()),
    }


def _step_ids() -> dict[str, str]:
    """Идентификаторы задачи, шага, сессии и хода: нужны вопросам и подтверждениям."""

    return {
        "task_id": str(uuid.uuid4()),
        "step_id": str(uuid.uuid4()),
        "session_id": str(uuid.uuid4()),
        "turn_id": str(uuid.uuid4()),
    }


def test_every_office_type_is_registered() -> None:
    """Все типы Phase 4 из D11 зарегистрированы в реестре журнала."""

    registered = set(registered_types())

    for event_type in OFFICE_TYPES:
        assert event_type in registered, event_type
        assert get_latest_definition(event_type) is not None, event_type


def test_office_definitions_match_design() -> None:
    """Набор типов совпадает с разделом D11 design.md."""

    assert {definition.type for definition in DEFINITIONS} == set(OFFICE_TYPES)


QUESTION_TYPES = (
    QUESTION_ASKED,
    QUESTION_ANSWERED,
    QUESTION_EXPIRED,
    QUESTION_CANCELLED,
)


def test_approval_types_are_audit_and_question_types_are_metrics() -> None:
    """Подтверждения — audit (365д), вопросы — metrics (365д), остальное — default (D10)."""

    for definition in DEFINITIONS:
        if definition.type in APPROVAL_TYPES:
            expected = "audit"
        elif definition.type in QUESTION_TYPES:
            expected = "metrics"
        else:
            expected = "default"
        assert definition.retention_class == expected, definition.type


def test_tool_approval_types_are_no_longer_published() -> None:
    """Семья tool.approval_* снята с публикации: подтверждения живут в офисе (D6)."""

    registered = set(registered_types())

    for event_type in RETIRED_TOOL_APPROVAL_TYPES:
        assert event_type not in registered, event_type


def test_duplicate_registration_does_not_create_a_second_definition() -> None:
    """Повторная регистрация не создаёт вторую версию типа."""

    register_office_events()
    register_office_events()

    definition = get_latest_definition(TASK_CREATED)
    assert definition is not None
    assert definition.schema_version == 1

    with pytest.raises(ValueError, match="уже зарегистрирован"):
        register(definition)


def test_office_event_requires_workspace() -> None:
    """Доменное событие офиса без workspace отклоняется."""

    with pytest.raises(EventValidationError, match="обязателен workspace_id"):
        validate_event(
            event_type=TASK_CREATED,
            payload={**_entity_ids(), "status": "new"},
            workspace_id=None,
        )


def test_valid_task_created_payload_is_normalized() -> None:
    """Валидный payload задачи нормализуется: вместо названия — его длина."""

    definition, payload = validate_event(
        event_type=TASK_CREATED,
        payload={
            **_entity_ids(),
            "status": "new",
            "created_by": str(uuid.uuid4()),
            "title_length": 14,
        },
        workspace_id=uuid.uuid4(),
    )

    assert definition.retention_class == "default"
    assert payload["entity_type"] == "task"
    assert payload["title_length"] == 14


def test_task_title_and_description_are_rejected() -> None:
    """Название и описание задачи в журнал не попадают: публикация отклоняется."""

    for extra in ({"title": "Сделать вход"}, {"description": "Описание задачи"}):
        with pytest.raises(EventValidationError) as exc_info:
            validate_event(
                event_type=TASK_CREATED,
                payload={**_entity_ids(), "status": "new", **extra},
                workspace_id=uuid.uuid4(),
            )

        assert exc_info.value.details["errors"]


def test_comment_text_is_rejected() -> None:
    """Текст комментария остаётся в таблице состояния, в журнал не попадает."""

    with pytest.raises(EventValidationError):
        validate_event(
            event_type=TASK_COMMENT_ADDED,
            payload={
                **_entity_ids(),
                "task_id": str(uuid.uuid4()),
                "content": "Согласовано",
                "content_length": 9,
            },
            workspace_id=uuid.uuid4(),
        )


def test_question_text_is_rejected() -> None:
    """Текст вопроса роли человеку в журнал не попадает."""

    with pytest.raises(EventValidationError):
        validate_event(
            event_type=QUESTION_ASKED,
            payload={
                **_entity_ids(),
                **_step_ids(),
                "status": "pending",
                "expires_at": "2026-12-06T12:00:00+00:00",
                "question": "Какой порт занять?",
                "context": "контекст вопроса",
            },
            workspace_id=uuid.uuid4(),
        )


def test_answer_text_is_rejected() -> None:
    """Ответ человека в журнал не попадает: публикуется только его длина."""

    with pytest.raises(EventValidationError):
        validate_event(
            event_type=QUESTION_ANSWERED,
            payload={
                **_entity_ids(),
                **_step_ids(),
                "status": "answered",
                "answered_by": str(uuid.uuid4()),
                "answer_length": 12,
                "answer": "Займи порт 8000",
            },
            workspace_id=uuid.uuid4(),
        )


def test_acceptance_result_description_is_rejected() -> None:
    """Описание результата приёмки задачи в журнал не попадает."""

    with pytest.raises(EventValidationError):
        validate_event(
            event_type=APPROVAL_REQUESTED,
            payload={
                "entity_id": str(uuid.uuid4()),
                "kind": "task_acceptance",
                "workspace_id": str(uuid.uuid4()),
                "session_id": str(uuid.uuid4()),
                "turn_id": str(uuid.uuid4()),
                "task_id": str(uuid.uuid4()),
                "step_id": str(uuid.uuid4()),
                "status": "pending",
                "expires_at": "2026-12-06T12:00:00+00:00",
                "summary": "Готово: вход работает",
            },
            workspace_id=uuid.uuid4(),
        )


def test_handoff_payload_values_are_rejected() -> None:
    """Значения payload handoff в журнал не попадают: публикуется только размер."""

    payload = {
        **_entity_ids(),
        "task_id": str(uuid.uuid4()),
        "from_step_id": str(uuid.uuid4()),
        "to_step_id": str(uuid.uuid4()),
        "from_role": "analyst",
        "to_role": "developer",
        "payload_size": 128,
    }

    _, normalized = validate_event(
        event_type=HANDOFF_CREATED,
        payload=payload,
        workspace_id=uuid.uuid4(),
    )
    assert normalized["payload_size"] == 128

    with pytest.raises(EventValidationError):
        validate_event(
            event_type=HANDOFF_CREATED,
            payload={**payload, "payload": {"goal": "Сделать вход"}},
            workspace_id=uuid.uuid4(),
        )


def test_artifact_content_is_rejected() -> None:
    """Содержимое артефакта в журнал не попадает: публикуется только длина."""

    with pytest.raises(EventValidationError):
        validate_event(
            event_type=ARTIFACT_CREATED,
            payload={
                "entity_id": str(uuid.uuid4()),
                "workspace_id": str(uuid.uuid4()),
                "task_id": str(uuid.uuid4()),
                "kind": "report",
                "content_length": 42,
                "content": "Отчёт о работе",
            },
            workspace_id=uuid.uuid4(),
        )


def test_approval_payload_keeps_only_length_of_comment() -> None:
    """Комментарий человека остаётся в состоянии, в журнал попадает длина."""

    _, payload = validate_event(
        event_type=APPROVAL_APPROVED,
        payload={
            "entity_id": str(uuid.uuid4()),
            "kind": "tool_call",
            "workspace_id": str(uuid.uuid4()),
            "session_id": str(uuid.uuid4()),
            "turn_id": str(uuid.uuid4()),
            "tool_call_id": str(uuid.uuid4()),
            "tool_name": "git_push",
            "status": "approved",
            "decided_by": str(uuid.uuid4()),
            "comment_length": 5,
        },
        workspace_id=uuid.uuid4(),
    )

    assert payload["entity_type"] == "approval"
    assert payload["kind"] == "tool_call"
    assert payload["comment_length"] == 5
    assert "comment" not in payload


def test_task_acceptance_approval_has_no_tool_call() -> None:
    """У подтверждения приёмки задачи вызова тулза нет: поля необязательны (D6)."""

    _, payload = validate_event(
        event_type=APPROVAL_REQUESTED,
        payload={
            "entity_id": str(uuid.uuid4()),
            "kind": "task_acceptance",
            "workspace_id": str(uuid.uuid4()),
            "session_id": str(uuid.uuid4()),
            "turn_id": str(uuid.uuid4()),
            "task_id": str(uuid.uuid4()),
            "step_id": str(uuid.uuid4()),
            "status": "pending",
            "expires_at": "2026-12-06T12:00:00+00:00",
        },
        workspace_id=uuid.uuid4(),
    )

    assert payload["kind"] == "task_acceptance"
    assert payload["tool_call_id"] is None
    assert payload["tool_name"] is None


def test_plan_change_approval_keeps_ids_without_session() -> None:
    """Подтверждение версии плана: вид, задача, прогон и версия, но не описание (D7)."""

    base = {
        "entity_id": str(uuid.uuid4()),
        "kind": "plan_change",
        "workspace_id": str(uuid.uuid4()),
        "project_id": str(uuid.uuid4()),
        "task_id": str(uuid.uuid4()),
        "run_id": str(uuid.uuid4()),
        "plan_version_id": str(uuid.uuid4()),
        "status": "pending",
        "expires_at": "2026-12-07T12:00:00+00:00",
    }

    _, payload = validate_event(
        event_type=APPROVAL_REQUESTED,
        payload=base,
        workspace_id=uuid.uuid4(),
    )

    assert payload["kind"] == "plan_change"
    assert payload["session_id"] is None
    assert payload["turn_id"] is None
    assert payload["run_id"] == base["run_id"]
    assert payload["plan_version_id"] == base["plan_version_id"]
    assert payload["project_id"] == base["project_id"]

    with pytest.raises(EventValidationError):
        validate_event(
            event_type=APPROVAL_REQUESTED,
            payload={**base, "summary": "Добавлена нода tester"},
            workspace_id=uuid.uuid4(),
        )
