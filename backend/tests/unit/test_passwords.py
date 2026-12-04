"""Unit-тесты хеширования паролей: argon2id, соль, отсутствие открытого пароля."""

from __future__ import annotations

import pytest
from app.core.errors import ValidationError
from app.identity.passwords import (
    MAX_PASSWORD_LENGTH,
    MIN_PASSWORD_LENGTH,
    hash_password,
    needs_rehash,
    validate_password_strength,
    verify_password,
)

PASSWORD = "correct-horse-battery"


def test_hash_is_argon2id_with_salt() -> None:
    first = hash_password(PASSWORD)
    second = hash_password(PASSWORD)

    assert first.startswith("$argon2id$")
    assert PASSWORD not in first
    assert first != second  # соль случайна


def test_verify_accepts_correct_password() -> None:
    password_hash = hash_password(PASSWORD)

    assert verify_password(password_hash, PASSWORD) is True


def test_verify_rejects_wrong_password() -> None:
    password_hash = hash_password(PASSWORD)

    assert verify_password(password_hash, "wrong-password-value") is False


def test_verify_rejects_broken_hash() -> None:
    assert verify_password("not-a-hash", PASSWORD) is False


def test_needs_rehash_for_current_parameters() -> None:
    assert needs_rehash(hash_password(PASSWORD)) is False
    assert needs_rehash("broken") is True


def test_password_policy_rejects_short_password() -> None:
    with pytest.raises(ValidationError, match=str(MIN_PASSWORD_LENGTH)):
        validate_password_strength("short")


def test_password_policy_rejects_too_long_password() -> None:
    with pytest.raises(ValidationError, match=str(MAX_PASSWORD_LENGTH)):
        validate_password_strength("x" * (MAX_PASSWORD_LENGTH + 1))


def test_password_policy_accepts_valid_password() -> None:
    validate_password_strength(PASSWORD)
