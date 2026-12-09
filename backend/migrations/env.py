"""Окружение миграций Alembic (async)."""

from __future__ import annotations

import asyncio
import re
from logging.config import fileConfig
from typing import Any

# Модели должны быть импортированы, чтобы попасть в метаданные.
import app.agent.models
import app.coo.models
import app.events.models
import app.identity.models
import app.observability.models
import app.office.models
import app.tools.models
import app.worker.models
import app.workflow.models  # noqa: F401
from alembic import context
from app.core.config import get_settings
from app.core.db import Base
from app.core.db_types import XID8
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config
from sqlalchemy.schema import SchemaItem

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata

# Декларативные дочерние партиции `events` создаются динамически и не отражаются в ORM.
EVENT_PARTITION_PATTERN = re.compile(r"^events_(default|audit|metrics)(_\d{4}_\d{2})?$")


def include_object(
    obj: SchemaItem,
    name: str | None,
    type_: str,
    reflected: bool,
    compare_to: SchemaItem | None,
) -> bool:
    """Исключает дочерние партиции `events` из сверки `alembic check` и autogenerate."""

    del obj, compare_to
    if type_ == "table" and reflected and name and EVENT_PARTITION_PATTERN.match(name):
        return False
    return True


def render_item(type_: str, obj: Any, autogen_context: Any) -> str | bool:
    """Генерирует корректный импорт пользовательского типа `XID8` в миграциях."""

    if type_ == "type" and isinstance(obj, XID8):
        autogen_context.imports.add("from app.core.db_types import XID8")
        return "XID8()"
    return False


def get_url() -> str:
    return get_settings().database_url


def run_migrations_offline() -> None:
    context.configure(
        url=get_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        include_object=include_object,
        render_item=render_item,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        transaction_per_migration=True,
        include_object=include_object,
        render_item=render_item,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    configuration = config.get_section(config.config_ini_section, {})
    configuration["sqlalchemy.url"] = get_url()
    connectable = async_engine_from_config(
        configuration, prefix="sqlalchemy.", poolclass=pool.NullPool
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
