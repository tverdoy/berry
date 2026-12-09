"""Маршруты Phase 3: MCP-серверы проекта.

Обработчики тонкие: проверка прав через policy-слой, доменная операция, публикация
события аудита, ответ. Значения заголовков и переменных окружения API не возвращает
ни одной роли — только имена (D8, D14).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_actor,
    get_actor_short_lived,
    require_csrf,
    require_csrf_short_lived,
)
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session, session_scope
from app.events.publisher import publish
from app.identity.policy import Action, ActorContext, authorize
from app.tools.events import MCP_SERVER_CREATED, MCP_SERVER_DELETED, MCP_SERVER_UPDATED
from app.tools.mcp.service import (
    McpToolService,
    create_server,
    delete_server,
    get_server,
    list_servers,
    save_discovered_tools,
    update_server,
)
from app.tools.models import McpServer

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/workspaces/{workspace_id}/projects/{project_id}",
    tags=["mcp-servers"],
)

McpTransport = Literal["http", "stdio"]
McpNetworkMode = Literal["none", "egress_proxy"]

# Лимиты схемы запроса: размер значений секретов и число аргументов ограничены (D8).
MCP_HEADERS_MAX_COUNT = 32
MCP_ENV_MAX_COUNT = 32
MCP_SECRET_VALUE_MAX_LENGTH = 4096
MCP_ARGS_MAX_COUNT = 64
MCP_ARG_MAX_LENGTH = 1024

# Имя переменной окружения: буквы, цифры и подчёркивание. Имя попадает в файл
# переменных окружения, который источник читает перед запуском сервера (D8).
McpEnvName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]
McpSecretValue = Annotated[str, StringConstraints(max_length=MCP_SECRET_VALUE_MAX_LENGTH)]
McpArg = Annotated[str, StringConstraints(max_length=MCP_ARG_MAX_LENGTH)]


class McpServerItem(BaseModel):
    """MCP-сервер проекта: значения заголовков и переменных не возвращаются."""

    id: uuid.UUID
    name: str
    transport: str
    url: str | None = None
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    image: str | None = None
    network_mode: str = "none"
    allowed_domains: list[str] = Field(default_factory=list)
    header_names: list[str] = Field(default_factory=list)
    env_names: list[str] = Field(default_factory=list)
    enabled: bool
    requires_approval: bool
    timeout_seconds: int | None = None
    created_at: datetime
    updated_at: datetime


class McpServerListResponse(BaseModel):
    servers: list[McpServerItem] = Field(default_factory=list)


class McpServerCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    transport: McpTransport
    url: str | None = Field(default=None, max_length=512)
    command: str | None = Field(default=None, max_length=512)
    args: list[McpArg] = Field(default_factory=list, max_length=MCP_ARGS_MAX_COUNT)
    image: str | None = Field(default=None, max_length=256)
    network_mode: McpNetworkMode = "none"
    allowed_domains: list[str] = Field(default_factory=list, max_length=64)
    headers: dict[str, McpSecretValue] = Field(
        default_factory=dict, max_length=MCP_HEADERS_MAX_COUNT
    )
    env: dict[McpEnvName, McpSecretValue] = Field(
        default_factory=dict, max_length=MCP_ENV_MAX_COUNT
    )
    enabled: bool = True
    requires_approval: bool = True
    timeout_seconds: int | None = Field(default=None, ge=1, le=3600)


class McpServerUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    transport: McpTransport | None = None
    url: str | None = Field(default=None, max_length=512)
    command: str | None = Field(default=None, max_length=512)
    args: list[McpArg] | None = Field(default=None, max_length=MCP_ARGS_MAX_COUNT)
    image: str | None = Field(default=None, max_length=256)
    network_mode: McpNetworkMode | None = None
    allowed_domains: list[str] | None = Field(default=None, max_length=64)
    headers: dict[str, McpSecretValue] | None = Field(
        default=None, max_length=MCP_HEADERS_MAX_COUNT
    )
    env: dict[McpEnvName, McpSecretValue] | None = Field(default=None, max_length=MCP_ENV_MAX_COUNT)
    enabled: bool | None = None
    requires_approval: bool | None = None
    timeout_seconds: int | None = Field(default=None, ge=1, le=3600)


class McpServerTool(BaseModel):
    name: str
    description: str = ""


class McpServerCheckResponse(BaseModel):
    ok: bool
    tools: list[McpServerTool] = Field(default_factory=list)
    error_code: str | None = None
    message: str | None = None


def build_mcp_service(*, project_id: uuid.UUID) -> McpToolService:
    """Сервис MCP для проверки подключения.

    Отдельная функция, а не вызов класса в обработчике: тесты подменяют её, чтобы
    направить обращение к серверу в фиктивный MCP-сервер.
    """

    return McpToolService(project_id=project_id)


def _server_response(server: McpServer) -> McpServerItem:
    """Ответ API по серверу: только имена секретов, без значений."""

    return McpServerItem(
        id=server.id,
        name=server.name,
        transport=server.transport,
        url=server.url,
        command=server.command,
        args=list(server.args),
        image=server.image,
        network_mode=server.network_mode,
        allowed_domains=list(server.allowed_domains),
        header_names=list(server.header_names),
        env_names=list(server.env_names),
        enabled=server.enabled,
        requires_approval=server.requires_approval,
        timeout_seconds=server.timeout_seconds,
        created_at=server.created_at,
        updated_at=server.updated_at,
    )


@router.get("/mcp-servers", response_model=McpServerListResponse)
async def list_mcp_servers_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> McpServerListResponse:
    """MCP-серверы проекта: только имена секретов."""

    await authorize(
        session, actor, Action.MCP_READ, workspace_id=workspace_id, project_id=project_id
    )
    servers = await list_servers(session, project_id=project_id)
    return McpServerListResponse(servers=[_server_response(server) for server in servers])


@router.post("/mcp-servers", status_code=201, response_model=McpServerItem)
async def create_mcp_server_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    payload: McpServerCreateRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> McpServerItem:
    """Новый MCP-сервер проекта."""

    await authorize(
        session, actor, Action.MCP_MANAGE, workspace_id=workspace_id, project_id=project_id
    )
    server = await create_server(
        session,
        project_id=project_id,
        name=payload.name,
        transport=payload.transport,
        url=payload.url,
        command=payload.command,
        args=payload.args,
        image=payload.image,
        network_mode=payload.network_mode,
        allowed_domains=payload.allowed_domains,
        headers=payload.headers,
        env=payload.env,
        enabled=payload.enabled,
        requires_approval=payload.requires_approval,
        timeout_seconds=payload.timeout_seconds,
    )
    await publish(
        session,
        event_type=MCP_SERVER_CREATED,
        payload={
            "entity_id": str(server.id),
            "project_id": str(project_id),
            "name": server.name,
            "transport": server.transport,
            "enabled": server.enabled,
            "requires_approval": server.requires_approval,
            "timeout_seconds": server.timeout_seconds,
        },
        idempotency_key=f"mcp_server:{server.id}:created",
        workspace_id=workspace_id,
        actor=actor.as_actor(),
    )
    return _server_response(server)


@router.patch("/mcp-servers/{id}", response_model=McpServerItem)
async def update_mcp_server_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    payload: McpServerUpdateRequest,
    server_id: uuid.UUID = Path(alias="id"),
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> McpServerItem:
    """Изменение MCP-сервера: секреты заменяют набор целиком."""

    await authorize(
        session, actor, Action.MCP_MANAGE, workspace_id=workspace_id, project_id=project_id
    )
    server = await get_server(session, project_id=project_id, server_id=server_id)
    changed = await update_server(
        session,
        server=server,
        name=payload.name,
        transport=payload.transport,
        url=payload.url,
        command=payload.command,
        args=payload.args,
        image=payload.image,
        network_mode=payload.network_mode,
        allowed_domains=payload.allowed_domains,
        headers=payload.headers,
        env=payload.env,
        enabled=payload.enabled,
        requires_approval=payload.requires_approval,
        timeout_seconds=payload.timeout_seconds,
    )
    if changed:
        await publish(
            session,
            event_type=MCP_SERVER_UPDATED,
            payload={
                "entity_id": str(server.id),
                "project_id": str(project_id),
                "name": server.name,
                "transport": server.transport,
                "enabled": server.enabled,
                "requires_approval": server.requires_approval,
                "timeout_seconds": server.timeout_seconds,
                "changed_fields": changed,
            },
            idempotency_key=f"mcp_server:{server.id}:updated:{uuid.uuid4()}",
            workspace_id=workspace_id,
            actor=actor.as_actor(),
        )
    return _server_response(server)


@router.delete("/mcp-servers/{id}", status_code=204)
async def delete_mcp_server_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    server_id: uuid.UUID = Path(alias="id"),
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> None:
    """Удаление MCP-сервера проекта."""

    await authorize(
        session, actor, Action.MCP_MANAGE, workspace_id=workspace_id, project_id=project_id
    )
    server = await get_server(session, project_id=project_id, server_id=server_id)
    await publish(
        session,
        event_type=MCP_SERVER_DELETED,
        payload={
            "entity_id": str(server.id),
            "project_id": str(project_id),
            "name": server.name,
        },
        idempotency_key=f"mcp_server:{server.id}:deleted",
        workspace_id=workspace_id,
        actor=actor.as_actor(),
    )
    await delete_server(session, server=server)


@router.post("/mcp-servers/{id}/check", response_model=McpServerCheckResponse)
async def check_mcp_server_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    server_id: uuid.UUID = Path(alias="id"),
    actor: ActorContext = Depends(get_actor_short_lived),
    _: None = Depends(require_csrf_short_lived),
) -> McpServerCheckResponse:
    """Проверка подключения к MCP-серверу вне транзакции БД (D11)."""

    async with session_scope() as session:
        await authorize(
            session, actor, Action.MCP_MANAGE, workspace_id=workspace_id, project_id=project_id
        )
        server = await get_server(session, project_id=project_id, server_id=server_id)
        session.expunge(server)
    service = build_mcp_service(project_id=project_id)
    try:
        result = await service.check_server(server)
    finally:
        await service.aclose()
    if result.ok:
        async with session_scope() as session:
            await save_discovered_tools(
                session,
                server_id=server_id,
                tools=result.discovered_descriptors,
            )
    tools = [
        McpServerTool(name=name, description=description) for name, description in result.tools
    ]
    return McpServerCheckResponse(
        ok=result.ok,
        tools=tools,
        error_code=result.error_code,
        message=result.message,
    )
