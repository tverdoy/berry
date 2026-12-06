"""Общие фикстуры: тестовая БД, чистое состояние между тестами, тестовые типы событий."""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import app.agent  # регистрация типов событий agent runtime и провайдеров
import app.identity
import app.office  # noqa: F401 - регистрация типов событий офиса и таблиц Phase 4
import pytest
import pytest_asyncio
import sqlalchemy.ext.asyncio as sa_asyncio
from app.core.context import Actor, context_scope
from app.core.db import dispose_engine
from app.core.logging import configure_logging
from app.events.registry import EventDefinition, register, unregister
from app.identity.models import Project, User, Workspace
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
)

BACKEND_DIR = Path(__file__).resolve().parents[1]
TEST_DATABASE_URL = os.environ.get(
    "BERRY_TEST_DATABASE_URL",
    "postgresql+asyncpg://berry:berry@localhost:5433/berry_test",
)

# Настройки должны быть установлены до первого вызова get_settings().
os.environ["BERRY_DATABASE_URL"] = TEST_DATABASE_URL
os.environ["BERRY_ENVIRONMENT"] = "test"
os.environ.setdefault("BERRY_LOG_LEVEL", "WARNING")
os.environ.setdefault("BERRY_OTEL_ENABLED", "false")
# Мастер-ключ шифрования секретов: без него сервисы провайдеров не работают.
os.environ.setdefault("BERRY_MASTER_KEY", bytes(range(32)).hex())

# Логирование настраивается до первого использования логгеров: иначе записи уйдут
# в конфигурацию structlog по умолчанию, без контекста и редакции секретов.
configure_logging()

TRUNCATE_TABLES = (
    "events, projection_checkpoints, projection_snapshots, workspace_activity, jobs, "
    "users, workspaces, memberships, projects, project_members, sessions, invites, "
    "personal_access_tokens, login_attempts, model_assignment_targets, model_assignments, "
    "provider_models, model_providers, agent_usage, agent_stream_events, agent_messages, "
    "agent_turns, agent_sessions, agent_tool_calls, approvals, project_tool_policies, "
    "sandbox_runs, project_repositories, pull_requests, mcp_servers, tasks, task_steps, "
    "task_comments, questions, artifacts, notifications"
)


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


@pytest.fixture(scope="session", autouse=True)
def apply_migrations() -> None:
    """Применяет миграции к тестовой БД один раз за прогон."""

    alembic = shutil.which("alembic")
    assert alembic is not None, "alembic не найден в PATH: запускайте тесты через uv run pytest"
    subprocess.run(  # noqa: S603 - запуск alembic из виртуального окружения тестов
        [alembic, "upgrade", "head"],
        cwd=BACKEND_DIR,
        env={**os.environ},
        check=True,
        capture_output=True,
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


@pytest_asyncio.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    # Через атрибут модуля: движок, созданный после включения трассировки, инструментируется.
    engine = sa_asyncio.create_async_engine(TEST_DATABASE_URL)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


@pytest_asyncio.fixture(autouse=True)
async def app_engine_lifecycle() -> AsyncIterator[None]:
    """Глобальный движок приложения привязан к event loop теста.

    pytest-asyncio создаёт новый цикл на каждый тест, поэтому пул соединений закрывается
    до и после теста: иначе следующий тест получил бы соединение из чужого цикла.
    """

    await dispose_engine()
    yield
    await dispose_engine()


@pytest_asyncio.fixture(autouse=True)
async def clean_database(engine: AsyncEngine) -> AsyncIterator[None]:
    """Чистит таблицы перед каждым тестом."""

    async with engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE {TRUNCATE_TABLES} RESTART IDENTITY CASCADE"))
    yield


@pytest_asyncio.fixture
async def db_session(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    async with session_factory() as session:
        yield session
        await session.rollback()


PUBLIC_TEST_ADDRESS = "93.184.216.34"


@pytest.fixture(autouse=True)
def public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Имя хоста провайдера разрешается в публичный адрес: тесты не ходят в сеть."""

    async def fake_resolve(host: str) -> list[str]:
        return [PUBLIC_TEST_ADDRESS]

    monkeypatch.setattr("app.agent.urls.resolve_host", fake_resolve)


@pytest.fixture
async def workspace_id(db_session: AsyncSession) -> uuid.UUID:
    """Workspace с владельцем: минимальная tenancy для сервисных тестов."""

    user = User(username=f"owner-{uuid.uuid4().hex[:8]}", password_hash="hash")
    db_session.add(user)
    await db_session.flush()
    workspace = Workspace(name="Acme", slug=f"acme-{uuid.uuid4().hex[:8]}", created_by=user.id)
    db_session.add(workspace)
    await db_session.flush()
    return workspace.id


@pytest.fixture
async def project_id(db_session: AsyncSession, workspace_id: uuid.UUID) -> uuid.UUID:
    project = Project(workspace_id=workspace_id, name="Product", visibility="workspace")
    db_session.add(project)
    await db_session.flush()
    return project.id
