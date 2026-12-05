"""Диагностика по correlation_id: логи, трейсы и события одного запроса."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.core.errors import PermissionDeniedError
from app.core.logging import log_records
from app.events.reader import EventScope, find_by_correlation_id
from app.identity.models import Membership
from app.identity.policy import ActorContext
from app.observability.diagnostics import span_records, trace_ids_for

router = APIRouter(
    route_class=TransactionalRoute,
    prefix="/diagnostics",
    tags=["observability"],
)


class DiagnosticsResponse(BaseModel):
    correlation_id: str
    trace_ids: list[str]
    logs: list[dict[str, Any]]
    spans: list[dict[str, Any]]
    events: list[dict[str, Any]]


@router.get("/{correlation_id}", response_model=DiagnosticsResponse)
async def diagnostics(
    correlation_id: str,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> DiagnosticsResponse:
    """Возвращает логи, спаны и события одного запроса.

    Доступно владельцам установки: логи и события могут относиться к разным workspace.
    """

    if not actor.is_installation_owner:
        raise PermissionDeniedError("Диагностика доступна владельцам установки")

    workspace_ids = frozenset(
        (
            await session.execute(
                select(Membership.workspace_id).where(Membership.user_id == actor.user_id)
            )
        )
        .scalars()
        .all()
    )
    scope = EventScope(workspace_ids=workspace_ids, include_all_global=True)
    events = await find_by_correlation_id(session, scope=scope, correlation_id=correlation_id)

    trace_ids = trace_ids_for(correlation_id)
    return DiagnosticsResponse(
        correlation_id=correlation_id,
        trace_ids=trace_ids,
        logs=log_records(correlation_id),
        spans=span_records(trace_ids),
        events=[
            {
                "id": str(event.id),
                "seq": event.seq,
                "occurred_at": event.occurred_at.isoformat(),
                "workspace_id": str(event.workspace_id) if event.workspace_id else None,
                "actor_type": event.actor_type,
                "actor_id": event.actor_id,
                "type": event.type,
                "schema_version": event.schema_version,
                "correlation_id": event.correlation_id,
                "payload": dict(event.payload),
            }
            for event in events
        ],
    )
