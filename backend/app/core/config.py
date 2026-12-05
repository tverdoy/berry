"""Конфигурация приложения. Все переменные окружения читаются с префиксом `BERRY_`."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_DATABASE_URL = "postgresql+asyncpg://berry:berry@localhost:5433/berry"


class ConfigurationError(RuntimeError):
    """Конфигурация непригодна для запуска в выбранном окружении."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="BERRY_",
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    environment: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"
    log_format: Literal["json", "console"] = "json"

    # Postgres — единственный источник истины (состояние, event log, очередь).
    database_url: str = DEFAULT_DATABASE_URL
    db_pool_size: int = 10
    db_max_overflow: int = 10
    db_echo: bool = False

    api_host: str = "0.0.0.0"
    api_port: int = 8000
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:5173"])

    # Сессии и CSRF.
    session_cookie_name: str = "berry_session"
    csrf_cookie_name: str = "berry_csrf"
    session_ttl_seconds: int = 60 * 60 * 24 * 14
    session_cookie_secure: bool = False

    # Обратный прокси: заголовок X-Forwarded-For учитывается только при явном доверии,
    # иначе клиент мог бы подменить источник и обойти блокировку попыток входа.
    trust_proxy_headers: bool = False

    # Защита входа.
    login_rate_limit_attempts: int = 5
    login_rate_limit_window_seconds: int = 300
    login_lockout_seconds: int = 900

    # Приглашения и токены.
    invite_ttl_seconds: int = 60 * 60 * 72
    pat_default_ttl_seconds: int = 60 * 60 * 24 * 90

    # Секреты at rest: мастер-ключ envelope-шифрования ключей провайдеров (D8).
    # Формат — 32 байта в hex или base64 (url-safe); в production обязателен.
    master_key: str | None = None

    # Agent runtime: вызовы моделей, ходы, поток и компактизация контекста.
    agent_provider_timeout_seconds: float = Field(default=60.0, gt=0)
    agent_turn_timeout_seconds: float = Field(default=600.0, gt=0)
    agent_compaction_threshold: float = Field(default=0.8, gt=0, le=1)
    agent_compaction_keep_messages: int = Field(default=6, ge=1)
    agent_stream_retention_hours: int = Field(default=24, ge=1)
    agent_max_concurrent_turns: int = Field(default=4, ge=1)
    # Приватные, loopback и link-local адреса провайдеров (Ollama, vLLM в локальной сети)
    # запрещены по умолчанию: адрес задаёт пользователь, а запрос делает сервер (D9).
    agent_allow_private_provider_urls: bool = False

    # Политика удержания event log.
    event_retention_days: int = 90
    audit_retention_days: int = 365

    # Воркер фоновых задач.
    worker_id: str = "worker-1"
    worker_poll_interval_seconds: float = 1.0
    worker_lease_seconds: int = 60
    worker_heartbeat_seconds: int = 15
    worker_retry_backoff_seconds: int = 5

    # Трассировка.
    otel_enabled: bool = True
    otel_service_name: str = "berry-api"
    otel_exporter_otlp_endpoint: str | None = None

    @property
    def is_production(self) -> bool:
        return self.environment == "production"


def validate_settings(settings: Settings) -> None:
    """Проверяет, что конфигурация безопасна для окружения.

    В production запуск с cookie без флага Secure, с паролем БД по умолчанию или без
    мастер-ключа шифрования секретов запрещён: процесс не стартует, пока оператор не задаст
    безопасные значения. Заданный мастер-ключ проверяется на формат в любом окружении.
    """

    if settings.master_key is not None:
        # Локальный импорт: crypto импортирует конфигурацию, поэтому импорт на уровне
        # модуля создал бы циклическую зависимость.
        from app.core.crypto import parse_master_key

        parse_master_key(settings.master_key)

    if not settings.is_production:
        return
    problems: list[str] = []
    if settings.master_key is None:
        problems.append("BERRY_MASTER_KEY обязателен в production")
    if not settings.session_cookie_secure:
        problems.append("BERRY_SESSION_COOKIE_SECURE=true обязателен в production")
    if settings.database_url == DEFAULT_DATABASE_URL:
        problems.append("BERRY_DATABASE_URL не должен использовать пароль по умолчанию")
    if problems:
        raise ConfigurationError("Небезопасная конфигурация для production: " + "; ".join(problems))


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
