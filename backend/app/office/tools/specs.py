"""Спецификации тулзов слоя офиса (v2, D7).

Спецификации живут рядом с реализациями офиса и подключаются к общему каталогу
через `OfficeToolProvider` в `app/bootstrap.py`, исключая импорты `app.office`
из `app.tools`.
"""

from __future__ import annotations

from app.office.contracts import ARTIFACT_KINDS
from app.office.surfaces import SETTINGS_SECTIONS
from app.tools.contracts import (
    TOOL_KIND_BUILTIN,
    TOOL_MODE_ALLOWED,
    ToolSpec,
)

TASK_CREATE_SPEC = ToolSpec(
    name="task_create",
    description="Создать задачу проекта (опционально сразу запустить плейбук).",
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
            "playbook_slug": {
                "type": "string",
                "description": (
                    "Необязательный slug плейбука (например, `quick_fix`, `feature_delivery`, "
                    "`parallel_fullstack`, `code_review`) для немедленного запуска DAG-прогона."
                ),
            },
        },
        "required": ["title"],
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=False,
    read_only=False,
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
    read_only=False,
)

HANDOFF_SPEC = ToolSpec(
    name="handoff",
    description=(
        "Передать результат работы дальше по графу прогона или запустить задачу "
        "по плейбуку/профилю из основной сессии."
    ),
    parameters={
        "type": "object",
        "properties": {
            "outcome": {
                "type": "string",
                "enum": ["success", "rework", "failure"],
                "description": "Исход работы узла: в прогоне выбирается из исходящих рёбер узла.",
            },
            "summary": {
                "type": "string",
                "description": "Краткое описание выполненной работы и передачи.",
            },
            "artifacts": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Идентификаторы созданных или обновлённых артефактов задачи.",
            },
            "git_ref": {
                "type": "string",
                "description": "Имя ветки или SHA коммита с внесёнными изменениями.",
            },
            "details": {
                "type": "object",
                "description": (
                    "Структурированные детали результата (проверяются по output_schema узла)."
                ),
            },
            "to_role": {
                "type": "string",
                "description": (
                    "Необязательный ключ профиля-получателя (вне прогона — для запуска "
                    "одноузлового прогона из Coordinator; в прогоне не требуется)."
                ),
            },
            "playbook_slug": {
                "type": "string",
                "description": "Необязательный slug плейбука для запуска задачи вне прогона.",
            },
            "payload": {
                "type": "object",
                "description": "Совместимое поле данных передачи (дополняет `details`).",
            },
            "task_id": {
                "type": "string",
                "description": (
                    "Идентификатор задачи; в ходе узла берётся автоматически, в основной "
                    "сессии проекта обязателен."
                ),
            },
        },
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=False,
    read_only=False,
)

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
    read_only=False,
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
    read_only=False,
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
    read_only=False,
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
    read_only=True,
)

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
                    "section": {
                        "type": "string",
                        "enum": list(SETTINGS_SECTIONS),
                        "description": (
                            "Необязательный раздел поверхности `settings` "
                            "(например, `tools`, `profiles`, `playbooks`, `environment`)."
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
    read_only=False,
)

OFFICE_TOOL_SPECS: tuple[ToolSpec, ...] = (
    TASK_CREATE_SPEC,
    TASK_COMMENT_SPEC,
    HANDOFF_SPEC,
    ASK_HUMAN_SPEC,
    REQUEST_ACCEPTANCE_SPEC,
    ARTIFACT_CREATE_SPEC,
    ARTIFACT_LIST_SPEC,
    OPEN_SURFACE_SPEC,
)
