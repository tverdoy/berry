"""Тулз вопроса человеку: создание вопроса и ожидание ответа внутри хода (D5, D7).

Тулз живёт в шаге задачи: вне шага вопрос задавать нечем — вызов возвращает модели
ошибку `invalid_arguments`. Вопрос создаётся в транзакции вызова (события журнала
и потока публикуются вместе с ним), а ответ ждётся отдельными опросами: ход
останавливается на ожидании человека, и ответ продолжает его.

Истечение срока и отмена хода сервис ожидания поднимает сам (`QuestionExpired` и
`ToolCancelled`): исполнитель записывает вызов как неуспешный и переводит ход в
отказ с кодом причины `question_timeout` или в отмену. Тулз эти ошибки не
перехватывает (D5).
"""

from __future__ import annotations

from typing import Any

from app.office.questions import create_question, wait_for_answer
from app.office.tasks import OfficeError, OfficeValidationError
from app.office.tools.base import (
    ERROR_INVALID_ARGUMENTS,
    load_step_context,
    office_session,
    tool_failure,
    tool_success,
)
from app.office.tools.specs import ASK_HUMAN_SPEC
from app.tools.contracts import ToolResult, ToolRunContext


class AskHumanTool:
    """Вопрос человеку: ждёт ответа в ходе и возвращает его модели (D5)."""

    name = ASK_HUMAN_SPEC.name
    spec = ASK_HUMAN_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Создаёт вопрос, ждёт ответа и отдаёт его модели.

        Ошибки офиса возвращаются моделью результатом с доменным кодом; истечение
        срока и отмена хода поднимаются сервисом ожидания и не перехватываются.
        """

        try:
            async with office_session() as session:
                step_context = await load_step_context(session, ctx)
                task = step_context.task
                step = step_context.step
                if task is None or step is None:
                    raise OfficeValidationError(
                        "Вопрос задаётся только из шага задачи",
                        office_code=ERROR_INVALID_ARGUMENTS,
                    )
                question = await create_question(
                    session,
                    workspace_id=ctx.workspace_id,
                    task=task,
                    step=step,
                    session_id=ctx.session_id,
                    turn_id=ctx.turn_id,
                    question=arguments.get("question", ""),
                    context=arguments.get("context"),
                    deadline=ctx.deadline,
                )
        except OfficeError as exc:
            return tool_failure(exc)

        answered = await wait_for_answer(
            question_id=question.id,
            turn_id=ctx.turn_id,
            workspace_id=ctx.workspace_id,
        )
        return tool_success(
            {
                "question_id": str(question.id),
                "answer": answered.answer or "",
                "answered_by": str(answered.answered_by) if answered.answered_by else None,
            }
        )
