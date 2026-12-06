"""Git-тулзы: состояние, diff, журнал, коммит, публикация и PR (D3, D6, D7).

Тулзы работают через сервис git (app.tools.git.service): он выполняет операции
хоста над рабочей копией песочницы и открывает pull request через провайдера.
Без сервиса git тулзы отвечают repository_not_configured.

Спецификации тулзов объявлены в каталоге (app.tools.catalog): имена аргументов
в реализации и в схеме параметров совпадают (D3).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from app.tools.catalog import (
    GIT_COMMIT_SPEC,
    GIT_DIFF_SPEC,
    GIT_LOG_SPEC,
    GIT_OPEN_PR_SPEC,
    GIT_PUSH_SPEC,
    GIT_STATUS_SPEC,
)
from app.tools.contracts import (
    ApprovalExpired,
    GitService,
    ToolCancelled,
    ToolResult,
    ToolRunContext,
    ToolsError,
)

# Код ошибки недоступного сервиса git: репозиторий проекта не настроен.
ERROR_REPOSITORY_NOT_CONFIGURED = "repository_not_configured"

# Число коммитов по умолчанию в журнале.
DEFAULT_LOG_LIMIT = 20


async def call_git(
    ctx: ToolRunContext,
    operation: Callable[[GitService], Awaitable[ToolResult]],
) -> ToolResult:
    """Вызывает операцию сервиса git и переводит ошибки слоя в результат тулза.

    Ошибка тулза не роняет ход: модель получает результат с кодом ошибки (D3).
    """

    service = ctx.services.git
    if service is None:
        return ToolResult(
            content="Репозиторий проекта не настроен",
            is_error=True,
            error_code=ERROR_REPOSITORY_NOT_CONFIGURED,
        )
    try:
        return await operation(service)
    except (ToolCancelled, ApprovalExpired):
        raise
    except ToolsError as exc:
        return ToolResult(content=exc.message, is_error=True, error_code=exc.code)


class GitStatusTool:
    """Состояние рабочей копии: изменённые и новые файлы."""

    name = GIT_STATUS_SPEC.name
    spec = GIT_STATUS_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Возвращает состояние рабочей копии песочницы."""

        return await call_git(ctx, lambda service: service.status(ctx))


class GitDiffTool:
    """Изменения рабочей копии: аргументы path и cached."""

    name = GIT_DIFF_SPEC.name
    spec = GIT_DIFF_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Возвращает изменения рабочей копии песочницы."""

        path = arguments.get("path")
        cached = bool(arguments.get("cached", False))
        return await call_git(ctx, lambda service: service.diff(ctx, path=path, cached=cached))


class GitLogTool:
    """Журнал коммитов ветки песочницы: аргумент limit."""

    name = GIT_LOG_SPEC.name
    spec = GIT_LOG_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Возвращает последние коммиты ветки песочницы."""

        limit = int(arguments.get("limit", DEFAULT_LOG_LIMIT))
        return await call_git(ctx, lambda service: service.log(ctx, limit=limit))


class GitCommitTool:
    """Коммит всех изменений ветки песочницы: аргумент message."""

    name = GIT_COMMIT_SPEC.name
    spec = GIT_COMMIT_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Фиксирует изменения рабочей копии одним коммитом."""

        message = str(arguments.get("message", "")).strip()
        if not message:
            return ToolResult(
                content="Текст коммита не указан",
                is_error=True,
                error_code="invalid_arguments",
            )
        return await call_git(ctx, lambda service: service.commit(ctx, message=message))


class GitPushTool:
    """Публикация ветки песочницы в удалённый репозиторий."""

    name = GIT_PUSH_SPEC.name
    spec = GIT_PUSH_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Публикует ветку песочницы."""

        return await call_git(ctx, lambda service: service.push(ctx))


class GitOpenPrTool:
    """Публикация ветки и открытие pull request."""

    name = GIT_OPEN_PR_SPEC.name
    spec = GIT_OPEN_PR_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Публикует ветку песочницы и открывает pull request."""

        title = str(arguments.get("title", "")).strip()
        if not title:
            return ToolResult(
                content="Заголовок pull request не указан",
                is_error=True,
                error_code="invalid_arguments",
            )
        body = str(arguments.get("body", ""))
        base = arguments.get("base")
        return await call_git(
            ctx,
            lambda service: service.open_pr(
                ctx, title=title, body=body, base=str(base) if base else None
            ),
        )
