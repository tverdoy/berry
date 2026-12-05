"""Конфигурация проверяется до старта процесса: production, мастер-ключ и настройки рантайма."""

from __future__ import annotations

import base64

import pytest
from app.core.config import (
    DEFAULT_DATABASE_URL,
    ConfigurationError,
    Settings,
    validate_settings,
)
from pydantic import ValidationError

CUSTOM_DATABASE_URL = "postgresql+asyncpg://berry:strong-password@db:5432/berry"
MASTER_KEY = bytes(range(32)).hex()


def test_development_defaults_are_allowed() -> None:
    validate_settings(Settings(environment="development"))


def test_production_requires_secure_session_cookie() -> None:
    settings = Settings(
        environment="production",
        session_cookie_secure=False,
        database_url=CUSTOM_DATABASE_URL,
        master_key=MASTER_KEY,
    )

    with pytest.raises(ConfigurationError, match="BERRY_SESSION_COOKIE_SECURE"):
        validate_settings(settings)


def test_production_rejects_default_database_credentials() -> None:
    settings = Settings(
        environment="production",
        session_cookie_secure=True,
        database_url=DEFAULT_DATABASE_URL,
        master_key=MASTER_KEY,
    )

    with pytest.raises(ConfigurationError, match="BERRY_DATABASE_URL"):
        validate_settings(settings)


def test_production_requires_master_key() -> None:
    # Явный None перекрывает BERRY_MASTER_KEY из окружения тестов.
    settings = Settings(
        environment="production",
        session_cookie_secure=True,
        database_url=CUSTOM_DATABASE_URL,
        master_key=None,
    )

    with pytest.raises(ConfigurationError, match="BERRY_MASTER_KEY"):
        validate_settings(settings)


def test_production_with_secure_settings_is_allowed() -> None:
    settings = Settings(
        environment="production",
        session_cookie_secure=True,
        database_url=CUSTOM_DATABASE_URL,
        master_key=MASTER_KEY,
    )

    validate_settings(settings)


def test_malformed_master_key_is_rejected_in_any_environment() -> None:
    settings = Settings(environment="development", master_key="not-a-key")

    with pytest.raises(ConfigurationError, match="BERRY_MASTER_KEY"):
        validate_settings(settings)


def test_master_key_in_base64_is_accepted() -> None:
    settings = Settings(
        environment="development",
        master_key=base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("="),
    )

    validate_settings(settings)


def test_agent_runtime_defaults_match_design() -> None:
    settings = Settings()

    assert settings.agent_compaction_threshold == 0.8
    assert settings.agent_compaction_keep_messages == 6
    assert settings.agent_stream_retention_hours == 24
    assert settings.agent_max_concurrent_turns == 4
    assert settings.agent_allow_private_provider_urls is False


@pytest.mark.parametrize(
    "overrides",
    [
        {"agent_compaction_threshold": 0.0},
        {"agent_compaction_threshold": 1.5},
        {"agent_compaction_keep_messages": 0},
        {"agent_max_concurrent_turns": 0},
        {"agent_stream_retention_hours": 0},
        {"agent_provider_timeout_seconds": 0.0},
        {"agent_turn_timeout_seconds": -1.0},
    ],
)
def test_agent_runtime_settings_out_of_range_are_rejected(
    overrides: dict[str, float],
) -> None:
    with pytest.raises(ValidationError):
        Settings(**overrides)  # type: ignore[arg-type]
