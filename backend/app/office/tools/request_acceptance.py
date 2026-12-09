"""Тулз приёмки задачи: durable suspend (`waiting_human`) вместо polling (v2, D5, D6).

В прогонах DAG приёмка выполняется безмодельным узлом `human_approval` (тулз
`request_acceptance` исключён из реестра хода внутри прогона). Вне прогона тулз
проверяет контекст задачи и описание результата, после чего поднимает
`TurnSuspendRequested(wait_kind="task_acceptance")`. Рантайм выполняет двухфазный
suspend, создаёт `Approval(kind="task_acceptance")` и переводит задачу в
`awaiting_acceptance`; при решении человека `agent.resume_turn` финализирует статус
задачи и возвращает итог модели.
"""

from __future__ import annotations

from typing import Any

from app.office.tasks import OfficeError, OfficeValidationError
from app.office.tools.base import (
    ERROR_INVALID_ARGUMENTS,
    load_step_context,
    office_session,
    tool_failure,
)
from app.office.tools.specs import REQUEST_ACCEPTANCE_SPEC
from app.tools.contracts import ToolResult, ToolRunContext, TurnSuspendRequested


class RequestAcceptanceTool:
    """Приёмка задачи: инициирует durable `waiting_human` и отдаёт решение модели на resume."""

    name = REQUEST_ACCEPTANCE_SPEC.name
    spec = REQUEST_ACCEPTANCE_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Проверяет контекст задачи и описание результата, затем приостанавливает ход."""

        try:
            summary = _summary(arguments.get("summary"))
            async with office_session() as session:
                step_context = await load_step_context(session, ctx)
                if step_context.task is None or not step_context.in_step:
                    raise OfficeValidationError(
                        "Приёмка запрашивается только из узла или шага задачи",
                        office_code=ERROR_INVALID_ARGUMENTS,
                    )
        except OfficeError as exc:
            return tool_failure(exc)

        raise TurnSuspendRequested(
            call_id=ctx.tool_call_id,
            provider_call_id=str(ctx.tool_call_id),
            tool_name=self.name,
            arguments=arguments,
            kind=self.spec.kind,
            wait_kind="task_acceptance",
            extra={"summary": summary},
        )


def _summary(value: Any) -> str:
    """Описание результата для приёмки: непустое. Пустое — `invalid_arguments`."""

    if not isinstance(value, str):
        raise OfficeValidationError(
            "Описание результата должно быть строкой",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    text = value.strip()
    if not text:
        raise OfficeValidationError(
            "Описание результата не может быть пустым",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    return text
