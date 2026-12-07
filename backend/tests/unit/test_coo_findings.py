"""Форма доказательств находки: только числа, коды и моменты времени (D7, D16).

Тексты задач, вопросов и ответов в доказательствах не допускаются: проверка формы —
первый барьер перед записью находки и публикацией события.
"""

from __future__ import annotations

import pytest
from app.coo.findings import (
    ALLOWED_CODE_KEYS,
    ALLOWED_EVIDENCE_KEYS,
    ALLOWED_TIME_KEYS,
    validate_evidence,
)
from app.core.errors import ValidationError


def test_numeric_evidence_is_accepted() -> None:
    evidence = validate_evidence({"observed_value": 12.5, "samples": 3, "share": 0.5})

    assert evidence == {"observed_value": 12.5, "samples": 3, "share": 0.5}


def test_code_evidence_is_accepted() -> None:
    evidence = validate_evidence({"status": "in_progress", "error_code": "timeout"})

    assert evidence == {"status": "in_progress", "error_code": "timeout"}


def test_time_evidence_is_accepted() -> None:
    moment = "2026-12-07T12:00:00+00:00"

    assert validate_evidence({"expires_at": moment}) == {"expires_at": moment}


def test_missing_value_is_kept() -> None:
    assert validate_evidence({"last_event_at": None}) == {"last_event_at": None}


def test_unknown_key_is_rejected() -> None:
    with pytest.raises(ValidationError):
        validate_evidence({"title": "Название задачи"})


def test_text_value_is_rejected() -> None:
    with pytest.raises(ValidationError):
        validate_evidence({"observed_value": "Текст вопроса"})


def test_sequence_value_is_rejected() -> None:
    with pytest.raises(ValidationError):
        validate_evidence({"samples": [1, 2, 3]})


def test_text_keys_are_limited() -> None:
    # Строковое значение допустимо только под ключом-кодом или ключом-моментом времени.
    assert ALLOWED_CODE_KEYS | ALLOWED_TIME_KEYS <= ALLOWED_EVIDENCE_KEYS
    assert not ALLOWED_CODE_KEYS & ALLOWED_TIME_KEYS
