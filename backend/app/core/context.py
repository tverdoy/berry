"""Единый контекст выполнения: correlation_id, workspace_id и субъект действия.

Контекст живёт в contextvars, поэтому один и тот же набор полей попадает в логи, трейсы
и публикуемые события event log независимо от того, обрабатывается HTTP-запрос,
фоновая задача или доменная операция.
"""

from __future__ import annotations

import contextvars
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any

ACTOR_USER = "user"
ACTOR_AGENT = "agent"
ACTOR_SYSTEM = "system"


@dataclass(frozen=True, slots=True)
class Actor:
    """Субъект действия: пользователь, агент или система."""

    type: str
    id: str | None = None

    def as_dict(self) -> dict[str, str | None]:
        return {"type": self.type, "id": self.id}


@dataclass(frozen=True, slots=True)
class RequestContext:
    correlation_id: str
    workspace_id: str | None = None
    actor: Actor | None = None
    trace_id: str | None = None

    def as_log_fields(self) -> dict[str, Any]:
        fields: dict[str, Any] = {"correlation_id": self.correlation_id}
        if self.workspace_id is not None:
            fields["workspace_id"] = self.workspace_id
        if self.actor is not None:
            fields["actor_type"] = self.actor.type
            fields["actor_id"] = self.actor.id
        if self.trace_id is not None:
            fields["trace_id"] = self.trace_id
        return fields


_context: contextvars.ContextVar[RequestContext | None] = contextvars.ContextVar(
    "berry_request_context", default=None
)


def new_correlation_id() -> str:
    return str(uuid.uuid4())


def get_context() -> RequestContext | None:
    return _context.get()


def require_context() -> RequestContext:
    context = _context.get()
    if context is None:
        raise RuntimeError("Контекст выполнения не установлен")
    return context


def get_correlation_id() -> str | None:
    context = _context.get()
    return None if context is None else context.correlation_id


def get_workspace_id() -> str | None:
    context = _context.get()
    return None if context is None else context.workspace_id


def get_actor() -> Actor | None:
    context = _context.get()
    return None if context is None else context.actor


def bind_workspace(workspace_id: str | uuid.UUID | None) -> None:
    """Фиксирует workspace в контексте выполнения.

    Вызывается policy-слоем при работе с workspace: после этого логи, трейсы и события
    запроса получают `workspace_id`.
    """

    context = _context.get()
    if context is None or workspace_id is None:
        return
    _context.set(replace(context, workspace_id=str(workspace_id)))


def set_context(context: RequestContext) -> contextvars.Token[RequestContext | None]:
    return _context.set(context)


def reset_context(token: contextvars.Token[RequestContext | None]) -> None:
    _context.reset(token)


@contextmanager
def context_scope(
    *,
    correlation_id: str | None = None,
    workspace_id: str | None = None,
    actor: Actor | None = None,
    trace_id: str | None = None,
    **overrides: Any,
) -> Iterator[RequestContext]:
    """Устанавливает контекст на время блока, восстанавливая прежний при выходе."""

    base = _context.get() or RequestContext(correlation_id=correlation_id or new_correlation_id())
    updated = replace(
        base,
        correlation_id=correlation_id or base.correlation_id,
        workspace_id=workspace_id if workspace_id is not None else base.workspace_id,
        actor=actor if actor is not None else base.actor,
        trace_id=trace_id if trace_id is not None else base.trace_id,
    )
    if overrides:
        updated = replace(updated, **overrides)
    token = _context.set(updated)
    try:
        yield updated
    finally:
        _context.reset(token)
