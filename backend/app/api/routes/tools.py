"""Маршруты каталога тулзов и политики тулзов проекта (D3, D14).

Обработчики тонкие: право проверяется через policy-слой, режимы вычисляет слой
тулзов, а ответ собирается из спецификаций каталога. Вызовы тулзов сессии и
песочница отдаются маршрутами сессий агентов: `GET …/agent-sessions/{id}/tool-calls`
и `GET …/agent-sessions/{id}/sandbox`.
"""

from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor, require_csrf
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.core.errors import ValidationError
from app.identity.policy import Action, ActorContext, authorize
from app.tools.contracts import TOOL_MODE_ALLOWED, TOOL_MODES, ToolSpec
from app.tools.executor import catalog_specs, effective_mode, set_tool_mode

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/workspaces/{workspace_id}/projects/{project_id}",
    tags=["tools"],
)

ToolMode = Literal["disabled", "allowed", "approval_required"]


class ToolItem(BaseModel):
    """Тулз каталога с эффективным режимом."""

    name: str
    description: str
    kind: str
    default_mode: str
    mode: str
    approval_mandatory: bool
    requires_sandbox: bool


class ToolCatalogResponse(BaseModel):
    tools: list[ToolItem]


class ToolPolicyUpdateRequest(BaseModel):
    mode: ToolMode


class ToolPolicyResponse(BaseModel):
    name: str
    mode: str


def _find_spec(tool_name: str) -> ToolSpec | None:
    """Спецификация тулза каталога по имени; None — такого тулза нет."""

    for spec in catalog_specs():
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
    """Каталог тулзов проекта с эффективным режимом."""

    await authorize(
        session, actor, Action.TOOL_READ, workspace_id=workspace_id, project_id=project_id
    )
    tools: list[ToolItem] = []
    for spec in catalog_specs():
        mode = await effective_mode(session, project_id=project_id, spec=spec)
        tools.append(
            ToolItem(
                name=spec.name,
                description=spec.description,
                kind=spec.kind,
                default_mode=spec.default_mode,
                mode=mode,
                approval_mandatory=spec.approval_mandatory,
                requires_sandbox=spec.requires_sandbox,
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
    """Режим тулза в проекте: disabled, allowed или approval_required."""

    await authorize(
        session, actor, Action.TOOL_MANAGE, workspace_id=workspace_id, project_id=project_id
    )
    spec = _find_spec(tool_name)
    if spec is None:
        raise ValidationError(f"Неизвестный тулз: {tool_name}")
    if payload.mode not in TOOL_MODES:
        raise ValidationError(f"Недопустимый режим тулза: {payload.mode}")
    if payload.mode == TOOL_MODE_ALLOWED and spec.approval_mandatory:
        raise ValidationError("Тулз с обязательным подтверждением нельзя разрешить без него")
    await set_tool_mode(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        spec=spec,
        mode=payload.mode,
    )
    return ToolPolicyResponse(name=spec.name, mode=payload.mode)
