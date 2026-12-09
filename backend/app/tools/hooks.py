"""Реестр провайдеров тулзов и доменных хуков слоя `app.tools` (v2, D7).

Слой `app.tools` не импортирует `app.office`, `app.workflow` и `app.coo`.
Композиционный корень `app.bootstrap` регистрирует сюда провайдеров тулзов
(`ToolProvider`) и реализации хуков (`ApprovalBackend`, `TaskGitHook`,
`TurnContextResolver`), инвертируя направление зависимостей.
"""

from __future__ import annotations

from collections.abc import Sequence

from app.tools.contracts import (
    ApprovalBackend,
    TaskGitHook,
    ToolProvider,
    ToolSpec,
    TurnContextResolver,
)

_PROVIDERS: dict[str, ToolProvider] = {}
_APPROVAL_BACKEND: ApprovalBackend | None = None
_TASK_GIT_HOOK: TaskGitHook | None = None
_TURN_CONTEXT_RESOLVER: TurnContextResolver | None = None


def register_tool_provider(provider: ToolProvider) -> None:
    """Идемпотентно регистрирует провайдер тулзов по уникальному имени."""

    _PROVIDERS[provider.name] = provider


def unregister_tool_provider(name: str) -> None:
    """Удаляет провайдер тулзов по имени (используется в тестах)."""

    _PROVIDERS.pop(name, None)


def registered_providers() -> tuple[ToolProvider, ...]:
    """Зарегистрированные провайдеры тулзов в порядке подключения."""

    return tuple(_PROVIDERS.values())


def registered_tool_specs() -> tuple[ToolSpec, ...]:
    """Сводный список спецификаций всех зарегистрированных провайдеров без дублей."""

    seen: dict[str, ToolSpec] = {}
    for provider in _PROVIDERS.values():
        for spec in provider.specs():
            seen[spec.name] = spec
    return tuple(seen.values())


def set_approval_backend(backend: ApprovalBackend | None) -> None:
    """Устанавливает реализацию бэкенда подтверждений для исполнителя тулзов."""

    global _APPROVAL_BACKEND
    _APPROVAL_BACKEND = backend


def get_approval_backend() -> ApprovalBackend | None:
    """Текущий бэкенд подтверждений; None, если композиция ещё не выполнена."""

    return _APPROVAL_BACKEND


def set_task_git_hook(hook: TaskGitHook | None) -> None:
    """Устанавливает хук связи песочницы/git с задачами и артефактами."""

    global _TASK_GIT_HOOK
    _TASK_GIT_HOOK = hook


def get_task_git_hook() -> TaskGitHook | None:
    """Текущий хук связи песочницы/git с задачами."""

    return _TASK_GIT_HOOK


def set_turn_context_resolver(resolver: TurnContextResolver | None) -> None:
    """Устанавливает резолвер роли, системного промпта и состояния прогона хода."""

    global _TURN_CONTEXT_RESOLVER
    _TURN_CONTEXT_RESOLVER = resolver


def get_turn_context_resolver() -> TurnContextResolver | None:
    """Текущий резолвер доменного контекста хода."""

    return _TURN_CONTEXT_RESOLVER


def ordered_specs(extra: Sequence[ToolSpec] = ()) -> tuple[ToolSpec, ...]:
    """Объединяет спецификации провайдеров и дополнительные спецификации без дублей."""

    seen: dict[str, ToolSpec] = {spec.name: spec for spec in registered_tool_specs()}
    for spec in extra:
        seen[spec.name] = spec
    return tuple(seen.values())
