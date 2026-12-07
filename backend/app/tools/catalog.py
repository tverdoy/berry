"""Каталог встроенных тулзов: имена, описания, схемы параметров и режимы (D3).

Каталог задаётся кодом и в рантайме не меняется: политика проекта переопределяет
только режим, но не состав, не описания и не схемы параметров.

Каталог описывает все встроенные тулзы, включая команды и git, чьи реализации
лежат в `app.tools.builtin.shell` и `app.tools.builtin.git`: описание тулза не
должно зависеть от порядка сборки модулей. Спека `subagent_spawn` переиспользуется
из `app.tools.builtin.subagent` — она там и живёт (D9).

Каталог включает тулзы офиса: задачи, handoff, вопросы, приёмку, артефакты и
поверхности (D7). Они работают с состоянием проекта, а не с рабочей копией, поэтому
песочница им не нужна, режим по умолчанию — `allowed`, а человек подтверждает
результат отдельно — решениями офиса.

Каталог включает и тулз планирования движка `workflow_plan`: его спека живёт в
`app.workflow.tools.plan`, слой тулзов подключает её к каталогу (D1).
Каталог включает и тулз COO `imp_create`: он тоже работает с состоянием проекта, поэтому
песочница ему не нужна, а режим по умолчанию — `allowed` (D13).

Во всех схемах параметров `additionalProperties` выключен: лишний аргумент не
проходит схему и даёт модели ошибку `invalid_arguments` (D3).
"""

from __future__ import annotations

from app.office.contracts import ARTIFACT_KINDS
from app.tools.builtin.subagent import SUBAGENT_SPEC
from app.tools.contracts import (
    TOOL_KIND_BUILTIN,
    TOOL_MODE_ALLOWED,
    TOOL_MODE_APPROVAL_REQUIRED,
    ToolSpec,
)
from app.workflow.tools.plan import WORKFLOW_PLAN_SPEC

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

# Тулзы офиса: задачи, комментарии, handoff, вопросы, приёмка, артефакты и
# поверхности (D7). Они работают с состоянием проекта, а не с рабочей копией:
# песочница им не нужна, режим по умолчанию — `allowed`.
TASK_CREATE_SPEC = ToolSpec(
    name="task_create",
    description="Создать задачу проекта.",
    parameters={
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "description": "Название задачи; не может быть пустым.",
            },
            "description": {
                "type": "string",
                "description": "Описание задачи: что нужно сделать.",
            },
        },
        "required": ["title"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=False,
)

TASK_COMMENT_SPEC = ToolSpec(
    name="task_comment",
    description="Добавить комментарий к задаче.",
    parameters={
        "type": "object",
        "properties": {
            "task_id": {
                "type": "string",
                "description": (
                    "Идентификатор задачи; в ходе шага берётся из шага, вне шага"
                    " аргумент обязателен."
                ),
            },
            "content": {
                "type": "string",
                "description": "Текст комментария.",
            },
        },
        "required": ["content"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=False,
)

# Handoff передаёт задачу другой роли: один handoff на шаг, payload проверяется
# по контракту роли-получателя (D7).
HANDOFF_SPEC = ToolSpec(
    name="handoff",
    description="Передать задачу другой роли офиса.",
    parameters={
        "type": "object",
        "properties": {
            "to_role": {
                "type": "string",
                "description": "Ключ роли-получателя: например, `team_lead`.",
            },
            "payload": {
                "type": "object",
                "description": ("Данные для роли-получателя; проверяются по контракту роли."),
            },
            "summary": {
                "type": "string",
                "description": "Краткое описание передачи.",
            },
            "outcome": {
                "type": "string",
                "enum": ["success", "rework", "failure"],
                "description": (
                    "Исход работы роли: в прогоне обязателен, вне прогона не учитывается."
                ),
            },
            "task_id": {
                "type": "string",
                "description": (
                    "Идентификатор задачи; в ходе шага берётся из шага, в основной"
                    " сессии проекта аргумент обязателен."
                ),
            },
        },
        "required": ["to_role"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=False,
)

# Вопрос и приёмка ждут человека внутри хода: ход не продолжается до ответа
# (D5, D7).
ASK_HUMAN_SPEC = ToolSpec(
    name="ask_human",
    description="Задать вопрос человеку и дождаться ответа.",
    parameters={
        "type": "object",
        "properties": {
            "question": {
                "type": "string",
                "description": "Текст вопроса; не может быть пустым.",
            },
            "context": {
                "type": "string",
                "description": "Контекст вопроса: что сделано и что нужно решить.",
            },
        },
        "required": ["question"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=False,
)

REQUEST_ACCEPTANCE_SPEC = ToolSpec(
    name="request_acceptance",
    description="Запросить у человека приёмку результата задачи.",
    parameters={
        "type": "object",
        "properties": {
            "summary": {
                "type": "string",
                "description": "Описание результата, который предлагается принять.",
            },
        },
        "required": ["summary"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=False,
)

ARTIFACT_CREATE_SPEC = ToolSpec(
    name="artifact_create",
    description="Создать артефакт задачи: спецификацию, отчёт, diff или ссылку.",
    parameters={
        "type": "object",
        "properties": {
            "kind": {
                "type": "string",
                "enum": list(ARTIFACT_KINDS),
                "description": "Вид артефакта.",
            },
            "title": {
                "type": "string",
                "description": "Название артефакта.",
            },
            "content": {
                "type": "string",
                "description": "Содержимое артефакта.",
            },
            "url": {
                "type": "string",
                "description": "Адрес артефакта.",
            },
            "metadata": {
                "type": "object",
                "description": "Метаданные артефакта.",
            },
            "task_id": {
                "type": "string",
                "description": (
                    "Идентификатор задачи; в ходе шага берётся из шага, вне шага"
                    " аргумент обязателен."
                ),
            },
        },
        "required": ["kind", "title"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=False,
)

ARTIFACT_LIST_SPEC = ToolSpec(
    name="artifact_list",
    description="Перечислить артефакты задачи.",
    parameters={
        "type": "object",
        "properties": {
            "task_id": {
                "type": "string",
                "description": (
                    "Идентификатор задачи; в ходе шага берётся из шага, вне шага"
                    " аргумент обязателен."
                ),
            },
        },
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=False,
)

# Поверхность открывается без перезагрузки страницы: событие потока несёт
# deep-link. Неизвестная поверхность — ошибка `invalid_surface`, поэтому вид
# поверхности не ограничен перечислением в схеме (D14).
OPEN_SURFACE_SPEC = ToolSpec(
    name="open_surface",
    description="Открыть поверхность проекта в правой панели.",
    parameters={
        "type": "object",
        "properties": {
            "surface": {
                "type": "string",
                "description": (
                    "Вид поверхности: `board`, `task`, `workflow`, `artifact`, "
                    "`questions`, `approvals`, `settings`, `coo`, `improvements` "
                    "или `improvement`."
                ),
            },
            "params": {
                "type": "object",
                "description": "Параметры поверхности.",
                "properties": {
                    "task_id": {
                        "type": "string",
                        "description": (
                            "Идентификатор задачи для поверхностей `task`, `workflow` и `artifact`."
                        ),
                    },
                    "artifact_id": {
                        "type": "string",
                        "description": "Идентификатор артефакта для поверхности `artifact`.",
                    },
                    "imp_id": {
                        "type": "string",
                        "description": (
                            "Идентификатор предложения улучшения для поверхности `improvement`."
                        ),
                    },
                },
                "additionalProperties": False,
            },
        },
        "required": ["surface"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=False,
)

# Тулз слоя COO: предложение улучшения по находкам анализа. Он работает с
# состоянием проекта, а не с рабочей копией, поэтому песочница ему не нужна, а режим
# по умолчанию — `allowed` (D13).
IMP_CREATE_SPEC = ToolSpec(
    name="imp_create",
    description="Создать предложение улучшения по находкам анализа.",
    parameters={
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "description": "Название предложения: тема, по которой оно открыто.",
            },
            "summary": {
                "type": "string",
                "description": "Сводка предложения: что предлагается изменить.",
            },
            "problem": {
                "type": "string",
                "description": "Описание проблемы: в чём она и почему важна.",
            },
            "finding_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": ("Идентификаторы находок анализа; доказательства собирает система."),
            },
        },
        "required": ["title", "summary", "problem", "finding_ids"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=False,
)

# Все встроенные тулзы каталога: файловые, команда, git, порождение саб-агента,
# тулзы офиса и тулз COO.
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
    TASK_CREATE_SPEC,
    TASK_COMMENT_SPEC,
    HANDOFF_SPEC,
    ASK_HUMAN_SPEC,
    REQUEST_ACCEPTANCE_SPEC,
    ARTIFACT_CREATE_SPEC,
    ARTIFACT_LIST_SPEC,
    OPEN_SURFACE_SPEC,
    # Тулз планирования движка: он живёт в слое workflow, спека — вместе с ним (D1).
    WORKFLOW_PLAN_SPEC,
    IMP_CREATE_SPEC,
)
