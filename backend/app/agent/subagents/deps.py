"""Зависимости порождения саб-агента: область родителя и фабрики.

Модуль живёт отдельно от рантайма хода и от исполнителя саб-агентов: оба импортируют
его, но не друг друга, поэтому цикла импортов не возникает. Рантайм хода публикует
зависимости на время исполнения, а тулз `subagent_spawn` находит их по контексту
выполнения.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from app.agent.loop import AdapterFactory
from app.tools.contracts import ToolExecutorFactory, TurnToolScope


@dataclass(frozen=True, slots=True)
class SubagentDeps:
    """Область родительского хода и фабрики, из которых собирается саб-агент.

    `scope` — область родителя: из неё берётся реестр тулзов для дочернего хода.
    `executor_factory` — фабрика исполнителя: она же собирает исполнитель саб-агента.
    """

    scope: TurnToolScope | None
    executor_factory: ToolExecutorFactory | None
    adapter_factory: AdapterFactory | None = None


_DEPS: ContextVar[SubagentDeps | None] = ContextVar("berry_subagent_deps", default=None)


def current_subagent_deps() -> SubagentDeps | None:
    """Зависимости текущего хода: None — порождение саб-агента недоступно."""

    return _DEPS.get()


@contextmanager
def subagent_deps(deps: SubagentDeps) -> Iterator[None]:
    """Публикует зависимости порождения на время исполнения хода."""

    token = _DEPS.set(deps)
    try:
        yield
    finally:
        _DEPS.reset(token)
