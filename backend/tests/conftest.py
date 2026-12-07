"""Общие фикстуры: тестовая БД, чистое состояние между тестами, тестовые типы событий."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import uuid
import warnings
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import app.agent  # регистрация типов событий agent runtime и провайдеров
import app.identity
import app.office  # регистрация типов событий офиса и таблиц Phase 4
import app.workflow  # noqa: F401 - регистрация типов событий движка и таблиц Phase 5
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
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
)

BACKEND_DIR = Path(__file__).resolve().parents[1]
DEFAULT_TEST_DATABASE_URL = "postgresql+asyncpg://berry:berry@localhost:5433/berry_test"
# Явно заданный BERRY_TEST_DATABASE_URL — общая БД: её не создают и не удаляют.
EXPLICIT_TEST_DATABASE_URL = os.environ.get("BERRY_TEST_DATABASE_URL")


def _admin_database_url() -> str:
    """Служебная БД `postgres` того же сервера: создание и удаление БД прогона."""

    return (
        make_url(TEST_DATABASE_URL).set(database="postgres").render_as_string(hide_password=False)
    )


def _database_url_for(name: str) -> str:
    """URL тестовой БД с заданным именем: параметры подключения берутся из дефолта."""

    return (
        make_url(DEFAULT_TEST_DATABASE_URL).set(database=name).render_as_string(hide_password=False)
    )


if EXPLICIT_TEST_DATABASE_URL is not None:
    TEST_DATABASE_URL = EXPLICIT_TEST_DATABASE_URL
    # None — БД не изолируется: поведение полностью прежнее.
    ISOLATED_TEST_DATABASE: str | None = None
else:
    # Отдельная БД на прогон: параллельные прогоны pytest не делят таблицы,
    # поэтому TRUNCATE и блокировки одного прогона не ломают другой.
    ISOLATED_TEST_DATABASE = f"berry_test_{os.getpid()}"
    TEST_DATABASE_URL = _database_url_for(ISOLATED_TEST_DATABASE)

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
    "task_comments, questions, artifacts, notifications, workflow_plans, workflow_versions, "
    "workflow_runs, node_attempts, coo_metric_buckets, coo_analyses, coo_findings, improvements"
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


async def _recreate_database(name: str) -> None:
    """Создаёт чистую БД прогона: одноимённая БД от прошлого запуска удаляется."""

    engine = sa_asyncio.create_async_engine(_admin_database_url(), isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
            await conn.execute(text(f'CREATE DATABASE "{name}"'))
    finally:
        await engine.dispose()


async def _drop_database(name: str) -> None:
    """Удаляет БД прогона вместе с оставшимися подключениями."""

    engine = sa_asyncio.create_async_engine(_admin_database_url(), isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    finally:
        await engine.dispose()


@pytest.fixture(scope="session", autouse=True)
def apply_migrations() -> Iterator[None]:
    """Готовит тестовую БД один раз за прогон: создаёт, накатывает миграции, удаляет."""

    if ISOLATED_TEST_DATABASE is not None:
        asyncio.run(_recreate_database(ISOLATED_TEST_DATABASE))
    alembic = shutil.which("alembic")
    assert alembic is not None, "alembic не найден в PATH: запускайте тесты через uv run pytest"
    subprocess.run(  # noqa: S603 - запуск alembic из виртуального окружения тестов
        [alembic, "upgrade", "head"],
        cwd=BACKEND_DIR,
        env={**os.environ},
        check=True,
        capture_output=True,
    )
    try:
        yield
    finally:
        if ISOLATED_TEST_DATABASE is not None:
            try:
                asyncio.run(_drop_database(ISOLATED_TEST_DATABASE))
            except Exception as error:  # уборка не должна ломать итог прогона
                warnings.warn(
                    f"Не удалось удалить тестовую БД {ISOLATED_TEST_DATABASE}: {error}",
                    stacklevel=2,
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
