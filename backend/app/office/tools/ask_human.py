"""Тулз вопроса человеку: durable suspend (`waiting_human`) вместо polling (v2, D2, D5).

Тулз проверяет наличие контекста задачи и непустой текст вопроса, после чего поднимает
`TurnSuspendRequested(wait_kind="question")`. Рантайм хода выполняет двухфазную
приостановку (WIP-снимок + остановка песочницы -> атомарное создание `Question` +
перевод `AgentTurn` и `NodeExecution` в `waiting_human`). При ответе человека
ставится `agent.resume_turn` и вызов возобновляется без повторения прошлых тулзов.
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
from app.office.tools.specs import ASK_HUMAN_SPEC
from app.tools.contracts import ToolResult, ToolRunContext, TurnSuspendRequested


class AskHumanTool:
    """Вопрос человеку: переводит ход в durable `waiting_human` и возвращает ответ на resume."""

    name = ASK_HUMAN_SPEC.name
    spec = ASK_HUMAN_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Проверяет контекст задачи и аргументы, затем инициирует двухфазную приостановку."""

        try:
            raw_question = arguments.get("question")
            if not isinstance(raw_question, str) or not raw_question.strip():
                raise OfficeValidationError(
                    "Текст вопроса не может быть пустым",
                    office_code=ERROR_INVALID_ARGUMENTS,
                )
            question_text = raw_question.strip()
            raw_context = arguments.get("context")
            if raw_context is not None and not isinstance(raw_context, str):
                raise OfficeValidationError(
                    "Контекст вопроса должен быть строкой",
                    office_code=ERROR_INVALID_ARGUMENTS,
                )
            context_text = (
                raw_context.strip()
                if isinstance(raw_context, str) and raw_context.strip()
                else None
            )

            async with office_session() as session:
                step_context = await load_step_context(session, ctx)
                if step_context.task is None or not step_context.in_step:
                    raise OfficeValidationError(
                        "Вопрос задаётся только из узла или шага задачи",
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
            wait_kind="question",
            extra={"question": question_text, "context": context_text},
        )
