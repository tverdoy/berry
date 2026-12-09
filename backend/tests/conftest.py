"""Общие фикстуры без зависимости от PostgreSQL: логирование, контекст, тестовые события."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from app.bootstrap import ensure_bootstrapped
from app.core.context import Actor, context_scope
from app.core.logging import configure_logging
from app.events.registry import EventDefinition, register, unregister
from pydantic import BaseModel, Field
from sqlalchemy.engine import make_url

DEFAULT_TEST_DATABASE_URL = "postgresql+asyncpg://berry:berry@localhost:5433/berry_test"
EXPLICIT_TEST_DATABASE_URL = os.environ.get("BERRY_TEST_DATABASE_URL")
if EXPLICIT_TEST_DATABASE_URL is not None:
    TEST_DATABASE_URL = EXPLICIT_TEST_DATABASE_URL
    ISOLATED_TEST_DATABASE: str | None = None
else:
    ISOLATED_TEST_DATABASE = f"berry_test_{os.getpid()}"
    TEST_DATABASE_URL = (
        make_url(DEFAULT_TEST_DATABASE_URL)
        .set(database=ISOLATED_TEST_DATABASE)
        .render_as_string(hide_password=False)
    )

# Настройки для unit-тестов без подключения к БД.
os.environ["BERRY_ENVIRONMENT"] = "test"
os.environ.setdefault("BERRY_LOG_LEVEL", "WARNING")
os.environ.setdefault("BERRY_OTEL_ENABLED", "false")
os.environ.setdefault("BERRY_MASTER_KEY", bytes(range(32)).hex())

# Логирование настраивается до первого использования логгеров: иначе записи уйдут
# в конфигурацию structlog по умолчанию, без контекста и редакции секретов.
configure_logging()
ensure_bootstrapped()


class TaskCreatedPayload(BaseModel):
    entity_type: str = "task"
    entity_id: str
    title: str = Field(min_length=1)


class ProjectCreatedPayload(BaseModel):
    entity_type: str = "project"
    entity_id: str
    name: str


class ProviderConfiguredPayload(BaseModel):
    entity_type: str = "provider"
    entity_id: str
    api_key: str


TEST_DEFINITIONS = (
    EventDefinition(
        type="board.task_created",
        payload_model=TaskCreatedPayload,
        retention_class="default",
        description="Тестовое доменное событие",
    ),
    EventDefinition(
        type="office.project_created",
        payload_model=ProjectCreatedPayload,
        retention_class="default",
    ),
    EventDefinition(
        type="test.provider_configured",
        payload_model=ProviderConfiguredPayload,
        retention_class="audit",
    ),
)


@pytest.fixture
def event_types() -> Iterator[None]:
    """Регистрирует тестовые типы событий на время теста."""

    for definition in TEST_DEFINITIONS:
        register(definition)
    yield
    for definition in TEST_DEFINITIONS:
        unregister(definition.type, definition.schema_version)


@pytest.fixture
def request_context() -> Iterator[None]:
    """Контекст выполнения: correlation_id и субъект действия."""

    with context_scope(correlation_id="test-correlation-id", actor=Actor(type="user", id="user-1")):
        yield


PUBLIC_TEST_ADDRESS = "93.184.216.34"


@pytest.fixture(autouse=True)
def public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Имя хоста провайдера разрешается в публичный адрес: тесты не ходят в сеть."""

    async def fake_resolve(host: str) -> list[str]:
        return [PUBLIC_TEST_ADDRESS]

    monkeypatch.setattr("app.agent.urls.resolve_host", fake_resolve)
