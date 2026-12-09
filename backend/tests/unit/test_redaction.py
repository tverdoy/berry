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


def test_multiline_text_and_bearer_secrets_are_redacted() -> None:
    from app.core.redaction import redact_path, redact_text

    text = (
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdef123456\n"
        "Basic dXNlcjpwYXNzMTIzNA==\n"
        "GitHub: github_pat_11ABCDEF1234567890abcdef and ghp_1234567890abcdef1234\n"
        "GitLab: glpat-abcdef1234567890abcd\n"
        "AWS: AKIAIOSFODNN7EXAMPLE GCP: AIzaSyD-1234567890abcdefghijklmnopqrs\n"
        "Slack: xoxb-1234567890-abcdef123456\n"
        "DB: postgresql://berry:supersecret@db.internal:5432/berry\n"
        "URL: https://example.com/cb?api_key=my_secret_123&ok=1\n"
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA\n-----END RSA PRIVATE KEY-----\n"
    )

    cleaned = redact_text(text)

    for leaked in (
        "eyJhbGciOiJIUzI1NiJ9",
        "dXNlcjpwYXNzMTIzNA==",
        "github_pat_11ABCDEF",
        "ghp_1234567890",
        "glpat-abcdef",
        "AKIAIOSFODNN7EXAMPLE",
        "AIzaSyD-",
        "xoxb-1234567890",
        "supersecret",
        "my_secret_123",
        "MIIEpAIBAAKCAQEA",
    ):
        assert leaked not in cleaned
    assert "ok=1" in cleaned
    assert "my_secret_123" not in redact_path("/api/cb?token=my_secret_123&ok=1")
