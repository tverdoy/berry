"""Маршруты каталога тулзов и политики тулзов проекта v2 (D7, D14).

Загрузка политик выполняется пакетно за 1 SQL-запрос (`effective_policies`) без N+1;
выдача включает встроенные тулзы всех зарегистрированных `ToolProvider` и обнаруженные
MCP-тулзы проекта (`mcp_servers.discovered_tools`) без внешнего I/O в транзакции БД.
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor, require_csrf
from app.api.transactions import TransactionalRoute
from app.bootstrap import ensure_bootstrapped
from app.core.db import get_db_session
from app.core.errors import ValidationError
from app.identity.policy import Action, ActorContext, authorize
from app.tools.contracts import TOOL_MODES, ToolSpec
from app.tools.executor import catalog_specs
from app.tools.policy import (
    effective_policies,
    ensure_mode_allowed,
    project_mcp_tool_specs,
    set_tool_mode,
)

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/workspaces/{workspace_id}/projects/{project_id}",
    tags=["tools"],
)

ToolMode = Literal["disabled", "allowed", "approval_required"]


class CommandRulesPayload(BaseModel):
    """Опциональные regex-шаблоны для командных тулзов (`shell_exec`)."""

    allow_patterns: list[str] = Field(default_factory=list)
    approval_patterns: list[str] = Field(default_factory=list)
    deny_patterns: list[str] = Field(default_factory=list)


class ToolItem(BaseModel):
    """Тулз каталога или обнаруженный MCP-тулз с эффективной политикой."""

    name: str
    description: str
    kind: str
    default_mode: str
    mode: str
    approval_mandatory: bool
    requires_sandbox: bool
    read_only: bool = False
    parameters: dict[str, Any] = Field(default_factory=lambda: {"type": "object"})
    command_rules: dict[str, list[str]] | None = None


class ToolCatalogResponse(BaseModel):
    tools: list[ToolItem]


class ToolPolicyUpdateRequest(BaseModel):
    mode: ToolMode
    command_rules: CommandRulesPayload | None = None


class ToolPolicyResponse(BaseModel):
    name: str
    mode: str
    command_rules: dict[str, list[str]] | None = None


async def _project_tool_specs(session: AsyncSession, *, project_id: uuid.UUID) -> list[ToolSpec]:
    """Объединяет спецификации встроенных провайдеров и обнаруженные MCP-тулзы проекта."""

    ensure_bootstrapped()
    builtin = list(catalog_specs())
    seen = {spec.name for spec in builtin}
    mcp_specs = await project_mcp_tool_specs(session, project_id=project_id)
    for spec in mcp_specs:
        if spec.name not in seen:
            builtin.append(spec)
            seen.add(spec.name)
    return builtin


async def _find_spec(
    session: AsyncSession, *, project_id: uuid.UUID, tool_name: str
) -> ToolSpec | None:
    """Ищет спецификацию среди встроенных тулзов и обнаруженных MCP-тулзов проекта."""

    for spec in await _project_tool_specs(session, project_id=project_id):
        if spec.name == tool_name:
            return spec
    return None


@router.get("/tools", response_model=ToolCatalogResponse)
async def list_tools_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> ToolCatalogResponse:
    """Каталог встроенных и MCP-тулзов проекта с пакетным расчётом политик без N+1."""

    await authorize(
        session, actor, Action.TOOL_READ, workspace_id=workspace_id, project_id=project_id
    )
    specs = await _project_tool_specs(session, project_id=project_id)
    decisions = await effective_policies(session, project_id=project_id, specs=specs)
    tools: list[ToolItem] = []
    for spec in specs:
        decision = decisions[spec.name]
        tools.append(
            ToolItem(
                name=spec.name,
                description=spec.description,
                kind=spec.kind,
                default_mode=spec.default_mode,
                mode=decision.mode,
                approval_mandatory=spec.approval_mandatory,
                requires_sandbox=spec.requires_sandbox,
                read_only=spec.read_only,
                parameters=spec.parameters,
                command_rules=(
                    decision.command_rules.to_dict() if decision.command_rules is not None else None
                ),
            )
        )
    return ToolCatalogResponse(tools=tools)


@router.put("/tools/{tool_name}", response_model=ToolPolicyResponse)
async def update_tool_policy_endpoint(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tool_name: str,
    payload: ToolPolicyUpdateRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> ToolPolicyResponse:
    """Меняет режим (и опционально правила команд) встроенного или MCP-тулза проекта."""

    await authorize(
        session, actor, Action.TOOL_MANAGE, workspace_id=workspace_id, project_id=project_id
    )
    spec = await _find_spec(session, project_id=project_id, tool_name=tool_name)
    if spec is None:
        raise ValidationError(f"Неизвестный тулз: {tool_name}")
    if payload.mode not in TOOL_MODES:
        raise ValidationError(f"Недопустимый режим тулза: {payload.mode}")
    ensure_mode_allowed(spec, payload.mode)
    rules_dict = payload.command_rules.model_dump() if payload.command_rules is not None else None
    stored = await set_tool_mode(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        spec=spec,
        mode=payload.mode,
        command_rules=rules_dict,
    )
    return ToolPolicyResponse(
        name=spec.name,
        mode=stored.mode,
        command_rules=stored.command_rules,
    )
