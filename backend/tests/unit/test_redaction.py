"""Unit-тесты редакции секретов: счётчики токенов моделей остаются видимыми."""

from __future__ import annotations

from app.core.redaction import MASK, is_sensitive_key, redact


def test_token_counters_are_not_treated_as_secrets() -> None:
    payload = {
        "input_tokens": 1200,
        "output_tokens": 300,
        "cached_tokens": 100,
        "model_identifier": "gpt-4o-mini",
    }

    assert redact(payload) == payload
    assert not is_sensitive_key("input_tokens")
    assert not is_sensitive_key("OUTPUT_TOKENS")


def test_secret_token_keys_are_still_masked() -> None:
    payload = {
        "access_token": "ber_pat_abcdefghijklmnop",
        "api_key": "sk-live-secret-value",
        "token": 123456,
        "password": "hunter2",
    }

    redacted = redact(payload)

    assert redacted["access_token"] == MASK
    assert redacted["api_key"] == MASK
    assert redacted["token"] == MASK
    assert redacted["password"] == MASK


def test_workflow_budget_counters_are_not_treated_as_secrets() -> None:
    """Лимит и расход прогона остаются видимыми: события бюджета теряли бы сумму и порог."""

    payload = {
        "spent_cost_usd": 1.5,
        "spent_tokens": 120000,
        "limits": {"cost_usd": 5.0, "tokens": 200000, "max_iterations": 10},
    }

    assert redact(payload) == payload
    assert not is_sensitive_key("tokens")
    assert not is_sensitive_key("spent_tokens")


def test_nested_token_counters_survive_redaction() -> None:
    payload = {"usage": {"input_tokens": 10, "output_tokens": 5}, "token": "secret-value"}

    redacted = redact(payload)

    assert redacted["usage"] == {"input_tokens": 10, "output_tokens": 5}
    assert redacted["token"] == MASK
