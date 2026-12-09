"""Unit-тесты слоя тулзов: срок подтверждения, проверка аргументов, редакция результата.

Проверяются чистые функции сервиса approval и исполнителя: они не ходят в базу,
поэтому проверка идёт без integration-окружения.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.core.redaction import MASK
from app.office.approvals import approval_expiry
from app.tools.executor import mask_secrets, truncate_result, validate_arguments


def _now() -> datetime:
    return datetime(2026, 12, 6, 12, 0, tzinfo=UTC)


def test_expiry_uses_timeout_without_deadline() -> None:
    """Без дедлайна хода срок равен настройке ожидания."""

    expires = approval_expiry(now=_now(), timeout_seconds=600, deadline=None)

    assert expires == _now() + timedelta(seconds=600)


def test_expiry_is_limited_by_turn_deadline() -> None:
    """Дедлайн хода ограничивает срок ожидания."""

    deadline = _now() + timedelta(seconds=30)

    expires = approval_expiry(now=_now(), timeout_seconds=600, deadline=deadline)

    assert expires == deadline


def test_expiry_keeps_timeout_when_deadline_is_later() -> None:
    """Дедлайн позже срока ожидания: срок остаётся настройкой."""

    deadline = _now() + timedelta(seconds=900)

    expires = approval_expiry(now=_now(), timeout_seconds=600, deadline=deadline)

    assert expires == _now() + timedelta(seconds=600)


def test_valid_arguments_pass_schema() -> None:
    schema = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1},
        },
        "required": ["path"],
    }

    assert validate_arguments({"path": "a.txt", "limit": 5}, schema) is None


def test_missing_required_argument_is_reported() -> None:
    schema = {
        "type": "object",
        "properties": {"path": {"type": "string"}},
        "required": ["path"],
    }

    problem = validate_arguments({}, schema)

    assert problem is not None
    assert "path" in problem


def test_wrong_argument_type_is_reported() -> None:
    schema = {"type": "object", "properties": {"path": {"type": "string"}}}

    problem = validate_arguments({"path": 42}, schema)

    assert problem is not None
    assert "string" in problem


def test_unexpected_argument_is_reported() -> None:
    schema = {
        "type": "object",
        "properties": {"path": {"type": "string"}},
        "additionalProperties": False,
    }

    problem = validate_arguments({"path": "a.txt", "extra": 1}, schema)

    assert problem is not None
    assert "extra" in problem


def test_enum_and_array_items_are_checked() -> None:
    schema = {
        "type": "object",
        "properties": {
            "mode": {"type": "string", "enum": ["read", "write"]},
            "paths": {"type": "array", "items": {"type": "string"}},
        },
    }

    assert validate_arguments({"mode": "read", "paths": ["a"]}, schema) is None
    assert validate_arguments({"mode": "delete", "paths": ["a"]}, schema) is not None
    assert validate_arguments({"mode": "read", "paths": [1]}, schema) is not None


def test_secret_value_is_masked_in_result() -> None:
    masked = mask_secrets("токен ghp_secretvalue1234 использован", ("ghp_secretvalue1234",))

    assert "ghp_secretvalue1234" not in masked
    assert MASK in masked


def test_short_secret_is_not_masked() -> None:
    """Короткое значение совпадает с обычным словом: маскирование испортило бы текст."""

    assert mask_secrets("обычный текст", ("тек",)) == "обычный текст"


def test_result_is_truncated_to_limit() -> None:
    truncated = truncate_result("x" * 500, 120)

    assert len(truncated.encode("utf-8")) <= 120
    assert "[... truncated" in truncated
    assert truncate_result("коротко", 100) == "коротко"


def test_truncation_keeps_valid_utf8() -> None:
    truncated_tiny = truncate_result("а" * 10, 5)
    assert truncated_tiny == "аа"

    truncated_marked = truncate_result("а" * 100, 100)
    assert len(truncated_marked.encode("utf-8")) <= 100
    assert "[... truncated" in truncated_marked
    assert truncated_marked.startswith("а")
