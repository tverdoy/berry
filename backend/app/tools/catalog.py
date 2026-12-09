"""Каталог базовых тулзов `app.tools`: кодирование, fs, shell, git и саб-агенты (v2, D7).

Модуль не импортирует `app.office`, `app.workflow` и `app.coo`: спецификации
доменных слоёв подключаются через протокол `ToolProvider` в `app/bootstrap.py`.

Во всех схемах параметров `additionalProperties` выключен: лишний аргумент не
проходит JSON Schema (`Draft202012Validator`) и даёт модели ошибку `invalid_arguments`.
"""

from __future__ import annotations

from app.tools.builtin.subagent import SUBAGENT_SPEC
from app.tools.contracts import (
    TOOL_KIND_BUILTIN,
    TOOL_MODE_ALLOWED,
    TOOL_MODE_APPROVAL_REQUIRED,
    ToolSpec,
)

# ---------------------------------------------------------------------------
# Современный инструментарий кодирования (v2, D7)
# ---------------------------------------------------------------------------

READ_FILE_SPEC = ToolSpec(
    name="read_file",
    description=(
        "Прочитать файл рабочей копии с нумерацией строк и поддержкой диапазона "
        "`offset_line`/`limit_lines` без молчаливого усечения больших файлов."
    ),
    parameters={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "minLength": 1,
                "description": "Путь к файлу относительно корня рабочей копии.",
            },
            "offset_line": {
                "type": "integer",
                "minimum": 1,
                "default": 1,
                "description": "Начальный номер строки (1-based).",
            },
            "limit_lines": {
                "type": "integer",
                "minimum": 1,
                "maximum": 2000,
                "default": 200,
                "description": "Максимальное число строк в ответе.",
            },
        },
        "required": ["path"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=True,
    read_only=True,
)

EDIT_FILE_SPEC = ToolSpec(
    name="edit_file",
    description=(
        "Точечно заменить точное вхождение `old_string` на `new_string` в файле "
        "рабочей копии без перезаписи всего файла."
    ),
    parameters={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "minLength": 1,
                "description": "Путь к файлу относительно корня рабочей копии.",
            },
            "old_string": {
                "type": "string",
                "minLength": 1,
                "description": "Точный фрагмент текста для замены.",
            },
            "new_string": {
                "type": "string",
                "description": "Новый текст вместо `old_string`.",
            },
            "replace_all": {
                "type": "boolean",
                "default": False,
                "description": "Заменить все вхождения вместо одного уникального.",
            },
        },
        "required": ["path", "old_string", "new_string"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=True,
    read_only=False,
)

APPLY_PATCH_SPEC = ToolSpec(
    name="apply_patch",
    description="Применить unified diff к одному или нескольким файлам рабочей копии.",
    parameters={
        "type": "object",
        "properties": {
            "diff": {
                "type": "string",
                "minLength": 1,
                "description": "Текст патча в формате unified diff.",
            },
        },
        "required": ["diff"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=True,
    read_only=False,
)

WRITE_FILE_SPEC = ToolSpec(
    name="write_file",
    description="Создать новый или полностью перезаписать файл рабочей копии.",
    parameters={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "minLength": 1,
                "description": "Путь к файлу относительно корня рабочей копии.",
            },
            "content": {
                "type": "string",
                "description": "Полное содержимое файла.",
            },
        },
        "required": ["path", "content"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=True,
    read_only=False,
)

DELETE_FILE_SPEC = ToolSpec(
    name="delete_file",
    description="Удалить регулярный файл рабочей копии.",
    parameters={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "minLength": 1,
                "description": "Путь к удаляемому файлу относительно корня рабочей копии.",
            },
        },
        "required": ["path"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=True,
    read_only=False,
)

MOVE_FILE_SPEC = ToolSpec(
    name="move_file",
    description="Переместить или переименовать файл внутри рабочей копии.",
    parameters={
        "type": "object",
        "properties": {
            "src": {
                "type": "string",
                "minLength": 1,
                "description": "Исходный путь относительно корня рабочей копии.",
            },
            "dst": {
                "type": "string",
                "minLength": 1,
                "description": "Целевой путь относительно корня рабочей копии.",
            },
        },
        "required": ["src", "dst"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=True,
    read_only=False,
)

GLOB_FILES_SPEC = ToolSpec(
    name="glob_files",
    description="Найти файлы по glob-шаблону с учётом `.gitignore` и пропуском `.git`.",
    parameters={
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "minLength": 1,
                "description": "Glob-шаблон поиска (например, `**/*.py`).",
            },
            "path": {
                "type": "string",
                "default": ".",
                "description": "Каталог поиска относительно корня рабочей копии.",
            },
            "max_results": {
                "type": "integer",
                "minimum": 1,
                "maximum": 1000,
                "default": 200,
                "description": "Максимум найденных путей.",
            },
        },
        "required": ["pattern"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=True,
    read_only=True,
)

GREP_SEARCH_SPEC = ToolSpec(
    name="grep_search",
    description=(
        "Найти совпадения по регулярному выражению в текстовых файлах рабочей копии "
        "с учётом `.gitignore` и защитой от ReDoS."
    ),
    parameters={
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "minLength": 1,
                "description": "Регулярное выражение для поиска.",
            },
            "path": {
                "type": "string",
                "default": ".",
                "description": "Каталог или файл поиска относительно корня рабочей копии.",
            },
            "glob": {
                "type": "string",
                "description": "Опциональный glob-фильтр имён файлов (например, `*.py`).",
            },
            "case_insensitive": {
                "type": "boolean",
                "default": False,
                "description": "Искать без учёта регистра.",
            },
            "max_results": {
                "type": "integer",
                "minimum": 1,
                "maximum": 500,
                "default": 100,
                "description": "Максимум совпадений в ответе.",
            },
        },
        "required": ["pattern"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=True,
    read_only=True,
)

# ---------------------------------------------------------------------------
# Совместимые файловые псевдонимы v1 (D5)
# ---------------------------------------------------------------------------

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
    read_only=True,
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
    read_only=True,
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
    read_only=True,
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
    read_only=False,
)

# ---------------------------------------------------------------------------
# Команда в изолированной песочнице (v2, D7: по умолчанию allowed с правилами)
# ---------------------------------------------------------------------------

SHELL_EXEC_SPEC = ToolSpec(
    name="shell_exec",
    description=(
        "Выполнить команду в изолированном контейнере песочницы с раздельными "
        "`stdout`/`stderr`, потоковым выводом и таймаутом 1..600 секунд."
    ),
    parameters={
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "minLength": 1,
                "description": "Команда для выполнения в контейнере песочницы.",
            },
            "cwd": {
                "type": "string",
                "description": "Рабочий каталог относительно корня рабочей копии.",
            },
            "timeout_seconds": {
                "type": "integer",
                "minimum": 1,
                "maximum": 600,
                "description": (
                    "Предел времени команды (1..600с); по умолчанию "
                    "BERRY_SANDBOX_EXEC_TIMEOUT_SECONDS."
                ),
            },
        },
        "required": ["command"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=True,
    read_only=False,
)

# ---------------------------------------------------------------------------
# Git-тулзы (v2, D5, D7)
# ---------------------------------------------------------------------------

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
    read_only=True,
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
    read_only=True,
)

GIT_LOG_SPEC = ToolSpec(
    name="git_log",
    description="Показать последние коммиты ветки песочницы.",
    parameters={
        "type": "object",
        "properties": {
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 200,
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
    read_only=True,
)

GIT_COMMIT_SPEC = ToolSpec(
    name="git_commit",
    description=(
        "Зафиксировать изменения ветки песочницы коммитом: выборочно по `paths` "
        "или все изменения рабочей копии, если `paths` не указан."
    ),
    parameters={
        "type": "object",
        "properties": {
            "message": {
                "type": "string",
                "minLength": 1,
                "description": "Текст коммита.",
            },
            "paths": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "description": "Список путей для выборочного коммита (опционально).",
            },
        },
        "required": ["message"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=True,
    read_only=False,
)

# Публикация ветки `berry/*` по умолчанию требует approval, но администратор проекта
# может перевести её в `allowed`; защищённые ветки заблокированы системно (v2, D7).
GIT_PUSH_SPEC = ToolSpec(
    name="git_push",
    description="Опубликовать ветку агента (`berry/*`) в удалённый репозиторий.",
    parameters={
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_APPROVAL_REQUIRED,
    approval_mandatory=False,
    requires_sandbox=True,
    read_only=False,
)

GIT_OPEN_PR_SPEC = ToolSpec(
    name="git_open_pr",
    description="Опубликовать ветку агента и открыть или обновить pull request.",
    parameters={
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "minLength": 1,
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
            "draft": {
                "type": "boolean",
                "default": False,
                "description": "Открыть pull request в статусе черновика.",
            },
        },
        "required": ["title"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_APPROVAL_REQUIRED,
    approval_mandatory=False,
    requires_sandbox=True,
    read_only=False,
)

# Базовые встроенные спецификации слоя `app.tools` (без доменных слоёв).
CORE_BUILTIN_SPECS: tuple[ToolSpec, ...] = (
    READ_FILE_SPEC,
    EDIT_FILE_SPEC,
    APPLY_PATCH_SPEC,
    WRITE_FILE_SPEC,
    DELETE_FILE_SPEC,
    MOVE_FILE_SPEC,
    GLOB_FILES_SPEC,
    GREP_SEARCH_SPEC,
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

# Для совместимости: полный список спецификаций провайдеров собирается через
# `app.tools.hooks.registered_tool_specs()` / `app.bootstrap.all_tool_specs()`.
BUILTIN_SPECS: tuple[ToolSpec, ...] = CORE_BUILTIN_SPECS
