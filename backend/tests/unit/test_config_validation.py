"""Конфигурация production проверяется до старта процесса."""

from __future__ import annotations

import pytest
from app.core.config import (
    DEFAULT_DATABASE_URL,
    ConfigurationError,
    Settings,
    validate_settings,
)

CUSTOM_DATABASE_URL = "postgresql+asyncpg://berry:strong-password@db:5432/berry"


def test_development_defaults_are_allowed() -> None:
    validate_settings(Settings(environment="development"))


def test_production_requires_secure_session_cookie() -> None:
    settings = Settings(
        environment="production",
        session_cookie_secure=False,
        database_url=CUSTOM_DATABASE_URL,
    )

    with pytest.raises(ConfigurationError, match="BERRY_SESSION_COOKIE_SECURE"):
        validate_settings(settings)


def test_production_rejects_default_database_credentials() -> None:
    settings = Settings(
        environment="production",
        session_cookie_secure=True,
        database_url=DEFAULT_DATABASE_URL,
    )

    with pytest.raises(ConfigurationError, match="BERRY_DATABASE_URL"):
        validate_settings(settings)


def test_production_with_secure_settings_is_allowed() -> None:
    settings = Settings(
        environment="production",
        session_cookie_secure=True,
        database_url=CUSTOM_DATABASE_URL,
    )

    validate_settings(settings)
