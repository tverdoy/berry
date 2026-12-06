"""Каталог встроенных тулзов: имена, описания, схемы параметров и режимы (D3).

Каталог задаётся кодом и в рантайме не меняется: политика проекта переопределяет
только режим, но не состав, не описания и не схемы параметров.

Каталог описывает все встроенные тулзы, включая команды и git, чьи реализации
лежат в `app.tools.builtin.shell` и `app.tools.builtin.git`: описание тулза не
должно зависеть от порядка сборки модулей. Спека `subagent_spawn` переиспользуется
из `app.tools.builtin.subagent` — она там и живёт (D9).

Во всех схемах параметров `additionalProperties` выключен: лишний аргумент не
проходит схему и даёт модели ошибку `invalid_arguments` (D3).
"""

from __future__ import annotations

from app.tools.builtin.subagent import SUBAGENT_SPEC
from app.tools.contracts import (
    TOOL_KIND_BUILTIN,
    TOOL_MODE_ALLOWED,
    TOOL_MODE_APPROVAL_REQUIRED,
    ToolSpec,
)

# Файловые тулзы работают с рабочей копией песочницы: она берётся из менеджера
# песочницы, поэтому песочница им нужна (D5).
FS_READ_SPEC = ToolSpec(
    name="fs_read",
    description="Прочитать файл рабочей копии песочницы.",
    parameters={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Путь к файлу относительно корня рабочей копии.",
            },
        },
        "required": ["path"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=True,
)

FS_LIST_SPEC = ToolSpec(
    name="fs_list",
    description="Перечислить содержимое каталога рабочей копии песочницы.",
    parameters={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Каталог относительно корня рабочей копии.",
                "default": ".",
            },
        },
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=True,
)

FS_SEARCH_SPEC = ToolSpec(
    name="fs_search",
    description=(
        "Найти в текстовых файлах рабочей копии песочницы совпадения с регулярным выражением."
    ),
    parameters={
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "description": "Регулярное выражение для поиска.",
            },
            "path": {
                "type": "string",
                "description": "Каталог для поиска относительно корня рабочей копии.",
                "default": ".",
            },
            "max_results": {
                "type": "integer",
                "description": "Максимум совпадений в ответе.",
                "default": 100,
            },
        },
        "required": ["pattern"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=True,
)

FS_WRITE_SPEC = ToolSpec(
    name="fs_write",
    description="Создать или перезаписать файл рабочей копии песочницы.",
    parameters={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Путь к файлу относительно корня рабочей копии.",
            },
            "content": {
                "type": "string",
                "description": "Содержимое файла.",
            },
        },
        "required": ["path", "content"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=True,
)

# Команда исполняется в контейнере песочницы и всегда требует человека (D3, D5).
SHELL_EXEC_SPEC = ToolSpec(
    name="shell_exec",
    description="Выполнить команду в контейнере песочницы, в рабочем каталоге.",
    parameters={
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "Команда для выполнения в рабочем каталоге песочницы.",
            },
            "timeout_seconds": {
                "type": "integer",
                "description": (
                    "Предел времени команды; по умолчанию BERRY_SANDBOX_EXEC_TIMEOUT_SECONDS."
                ),
            },
        },
        "required": ["command"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_APPROVAL_REQUIRED,
    approval_mandatory=True,
    requires_sandbox=True,
)

GIT_STATUS_SPEC = ToolSpec(
    name="git_status",
    description="Показать состояние рабочей копии: изменённые и новые файлы.",
    parameters={
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=True,
)

GIT_DIFF_SPEC = ToolSpec(
    name="git_diff",
    description="Показать изменения рабочей копии.",
    parameters={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Ограничить diff указанным путём.",
            },
            "cached": {
                "type": "boolean",
                "description": "Показать staged-изменения вместо рабочих.",
                "default": False,
            },
        },
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=True,
)

GIT_LOG_SPEC = ToolSpec(
    name="git_log",
    description="Показать последние коммиты ветки песочницы.",
    parameters={
        "type": "object",
        "properties": {
            "limit": {
                "type": "integer",
                "description": "Сколько коммитов показать.",
                "default": 20,
            },
        },
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=True,
)

GIT_COMMIT_SPEC = ToolSpec(
    name="git_commit",
    description="Зафиксировать все изменения ветки песочницы одним коммитом.",
    parameters={
        "type": "object",
        "properties": {
            "message": {
                "type": "string",
                "description": "Текст коммита.",
            },
        },
        "required": ["message"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=True,
)

# Публикация ветки уходит наружу: человек подтверждает всегда (D3, D6).
GIT_PUSH_SPEC = ToolSpec(
    name="git_push",
    description="Опубликовать ветку песочницы в удалённый репозиторий.",
    parameters={
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_APPROVAL_REQUIRED,
    approval_mandatory=True,
    requires_sandbox=True,
)

GIT_OPEN_PR_SPEC = ToolSpec(
    name="git_open_pr",
    description="Опубликовать ветку песочницы и открыть pull request.",
    parameters={
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "description": "Заголовок pull request.",
            },
            "body": {
                "type": "string",
                "description": "Описание pull request.",
            },
            "base": {
                "type": "string",
                "description": (
                    "Ветка-приёмник; по умолчанию ветка из настроек репозитория проекта."
                ),
            },
        },
        "required": ["title"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_APPROVAL_REQUIRED,
    approval_mandatory=True,
    requires_sandbox=True,
)

# Все встроенные тулзы каталога: файловые, команда, git и порождение саб-агента.
# Тулзы MCP-серверов в каталоге нет: их описания приходят от серверов (D8).
BUILTIN_SPECS: tuple[ToolSpec, ...] = (
    FS_READ_SPEC,
    FS_LIST_SPEC,
    FS_SEARCH_SPEC,
    FS_WRITE_SPEC,
    SHELL_EXEC_SPEC,
    GIT_STATUS_SPEC,
    GIT_DIFF_SPEC,
    GIT_LOG_SPEC,
    GIT_COMMIT_SPEC,
    GIT_PUSH_SPEC,
    GIT_OPEN_PR_SPEC,
    SUBAGENT_SPEC,
)
