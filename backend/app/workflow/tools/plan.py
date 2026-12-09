"""Тулз планирования: сохранение версии плана задачи ролью с правом планирования (D2, D7).

Тулз живёт в шаге задачи: план сохраняется для задачи шага, а вне шага вызов
возвращает модели ошибку `invalid_arguments`. Невалидный план версии не создаёт: модель
получает ошибку `invalid_plan` со списком проблем.

Версия без активного прогона становится `active` сразу; версия во время прогона ждёт
подтверждения человека (вид `plan_change`). Первая версия плана запускает прогон:
движок создаёт первую попытку, когда шаг планирования завершён. Модель получает номер
версии, её статус, ключ стартовой ноды и идентификатор прогона: содержимое плана в
результат не попадает, только идентификаторы и статус (D14).

Спека тулза живёт здесь: слой тулзов подключает её к каталогу (D1).
"""

from __future__ import annotations

import json
from typing import Any

from app.office.profiles import known_profile_keys
from app.office.tasks import OfficeError, OfficeValidationError
from app.office.tools.base import (
    ERROR_INVALID_ARGUMENTS,
    load_step_context,
    office_session,
    tool_failure,
    tool_success,
)
from app.tools.contracts import (
    TOOL_KIND_BUILTIN,
    TOOL_MODE_ALLOWED,
    ToolResult,
    ToolRunContext,
    ToolSpec,
)
from app.workflow.catalog import plan_json_schema
from app.workflow.contracts import ERROR_INVALID_PLAN
from app.workflow.plans import InvalidPlanError, save_version
from app.workflow.runs import start_run_for_version

WORKFLOW_PLAN_TOOL_NAME = "workflow_plan"

# Схема плана из каталога нод: её получает модель роли планирования (D3).
# Определения (`$defs`) переносятся в корень схемы тулза: ссылки `$ref` в JSON Schema
# разрешаются от корня документа.
_PLAN_SCHEMA = plan_json_schema()
_PLAN_DEFINITIONS = _PLAN_SCHEMA.pop("$defs", {})

WORKFLOW_PLAN_SPEC = ToolSpec(
    name=WORKFLOW_PLAN_TOOL_NAME,
    description="Сохранить новую версию плана задачи: стартовая нода, ноды, рёбра и лимиты.",
    parameters={
        "type": "object",
        "properties": {
            "plan": {
                **_PLAN_SCHEMA,
                "description": ("План задачи: стартовая нода, ноды, рёбра с условиями и лимиты."),
            },
            "summary": {
                "type": "string",
                "description": (
                    "Описание изменений плана: попадает в подтверждение человека, "
                    "но не в журнал событий."
                ),
            },
        },
        "required": ["plan"],
        "additionalProperties": False,
        "$defs": _PLAN_DEFINITIONS,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    approval_mandatory=False,
    requires_sandbox=False,
)


class WorkflowPlanTool:
    """Планирование: сохраняет новую версию плана задачи (D2, D7)."""

    name = WORKFLOW_PLAN_SPEC.name
    spec = WORKFLOW_PLAN_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Сохраняет версию плана и отдаёт модели её номер, статус и стартовую ноду.

        Первая версия плана запускает прогон задачи. Невалидный план возвращает модели
        ошибку `invalid_plan` со списком проблем: версия при этом не создаётся.
        """

        try:
            definition = _plan_argument(arguments)
            summary = _summary_argument(arguments)
            async with office_session() as session:
                step_context = await load_step_context(session, ctx)
                task = step_context.task
                if task is None:
                    raise OfficeValidationError(
                        "Планирование доступно только из шага задачи",
                        office_code=ERROR_INVALID_ARGUMENTS,
                    )
                known_roles = await known_profile_keys(
                    session, workspace_id=ctx.workspace_id, project_id=ctx.project_id
                )
                version = await save_version(
                    session,
                    workspace_id=ctx.workspace_id,
                    task_id=task.id,
                    definition=definition,
                    known_roles=known_roles,
                    created_by_step_id=step_context.step.id if step_context.step else None,
                    created_by_execution_id=step_context.node_execution_id,
                    summary=summary,
                )
                run = await start_run_for_version(
                    session,
                    workspace_id=ctx.workspace_id,
                    task_id=task.id,
                    version=version,
                )
                return tool_success(
                    {
                        "plan_id": str(version.plan_id),
                        "version_id": str(version.id),
                        "version": version.version,
                        "status": version.status,
                        "start_node_key": str(version.definition.get("start", "")),
                        "approval_id": str(version.approval_id) if version.approval_id else None,
                        "run_id": str(run.id) if run is not None else None,
                    }
                )
        except InvalidPlanError as exc:
            return _invalid_plan_result(exc)
        except OfficeError as exc:
            return tool_failure(exc)


def _plan_argument(arguments: dict[str, Any]) -> dict[str, Any]:
    """План из аргументов вызова: объект с нодами, рёбрами и лимитами."""

    plan = arguments.get("plan")
    if not isinstance(plan, dict):
        raise OfficeValidationError(
            "План должен быть объектом",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    return plan


def _summary_argument(arguments: dict[str, Any]) -> str | None:
    """Описание изменений плана: необязательная строка."""

    value = arguments.get("summary")
    if value is None:
        return None
    if not isinstance(value, str):
        raise OfficeValidationError(
            "Описание изменений должно быть строкой",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    text = value.strip()
    return text or None


def _invalid_plan_result(error: InvalidPlanError) -> ToolResult:
    """Результат с ошибкой `invalid_plan`: список проблем для модели."""

    problems = error.details.get("problems", [])
    return ToolResult(
        content=json.dumps(
            {"error": ERROR_INVALID_PLAN, "problems": problems},
            ensure_ascii=False,
            default=str,
        ),
        is_error=True,
        error_code=ERROR_INVALID_PLAN,
    )
