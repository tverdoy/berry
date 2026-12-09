"""Handoff по плану: выбор ребра, запись исхода и payload в попытку (D5).

В прогоне handoff не создаёт шаг: план — единственный источник переходов, поэтому
handoff проверяет ребро по исходу и роли получателя, записывает исход и payload в
текущую попытку ноды и возвращает модели ключ следующей ноды. Шаг следующей ноды
создаёт движок (D5).

Роль получателя проверяется только у ноды `agent`: у нод без модели (`human_approval`,
`gate`, `question`) роли нет, поэтому переход определяет ребро плана, а payload
сохраняется как переданный объект. Так нода агента передаёт задачу на приёмку (D6).

Вне прогона поведение Phase 4 не меняется: там handoff создаёт шаг задачи, и его
реализация живёт в `app.office.tools.tasks` (D5).

Значения payload в журнал, метрики и спаны не попадают: в записи вызова тулза и в
попытке хранится payload, а событие публикует только его размер (D11, D14).
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import AgentSession
from app.core.db import session_scope
from app.office.contracts import ERROR_HANDOFF_NOT_ALLOWED, ERROR_INVALID_HANDOFF_PAYLOAD
from app.office.models import TaskStep
from app.office.roles import handoff_contract
from app.office.tools.specs import HANDOFF_SPEC
from app.tools.contracts import ToolResult, ToolRunContext, ToolSpec
from app.workflow.catalog import AgentNode, PlanDefinition
from app.workflow.contracts import (
    ATTEMPT_ACTIVE_STATUSES,
    ERROR_HANDOFF_NOT_IN_PLAN,
    ERROR_OUTCOME_REQUIRED,
    OUTCOME_FAILURE,
    OUTCOME_REWORK,
    OUTCOME_SUCCESS,
)
from app.workflow.models import NodeAttempt, WorkflowRun, WorkflowVersion

# Исходы, которые модель может объявить в прогоне: `human_reject` решает человек.
HANDOFF_OUTCOMES = (OUTCOME_SUCCESS, OUTCOME_REWORK, OUTCOME_FAILURE)


class WorkflowHandoffTool:
    """Handoff по плану: исход и payload попытки, ключ следующей ноды (D5)."""

    name = "handoff"
    spec: ToolSpec = HANDOFF_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Записывает исход и payload в попытку и возвращает ключ следующей ноды (D5).

        Ошибки возвращаются модели результатом с доменным кодом: `outcome_required`
        без исхода, `handoff_not_in_plan` без ребра в плане или при чужой роли ноды
        агента, `invalid_handoff_payload` и `handoff_not_allowed` по контракту получателя.
        Код ошибки сохраняется в записи вызова тулза (D11).
        """

        async with session_scope() as session:
            context = await _attempt_context(session, ctx=ctx)
            if context is None:
                return _failure(
                    ERROR_HANDOFF_NOT_ALLOWED,
                    "Handoff по плану доступен только в шаге попытки прогона",
                )
            attempt, definition = context
            outcome = str(arguments.get("outcome") or "").strip()
            if outcome not in HANDOFF_OUTCOMES:
                return _failure(
                    ERROR_OUTCOME_REQUIRED,
                    "Укажи исход работы: success, rework или failure",
                )
            to_role = str(arguments.get("to_role") or "").strip()
            edge = definition.edge_for(attempt.node_key, outcome)
            if edge is None:
                return _failure(
                    ERROR_HANDOFF_NOT_IN_PLAN,
                    f"В плане нет ребра из ноды {attempt.node_key} по исходу {outcome}",
                )
            next_node = definition.node(edge.to_key)
            if next_node is None:
                return _failure(
                    ERROR_HANDOFF_NOT_IN_PLAN,
                    f"В плане нет ноды {edge.to_key}",
                )
            payload = arguments.get("payload") or {}
            if not isinstance(payload, dict):
                return _failure(
                    ERROR_INVALID_HANDOFF_PAYLOAD,
                    "Payload handoff должен быть объектом",
                )
            if isinstance(next_node, AgentNode):
                if next_node.role != to_role:
                    return _failure(
                        ERROR_HANDOFF_NOT_IN_PLAN,
                        "Ребро плана не ведёт в ноду с указанной ролью",
                    )
                contract = handoff_contract(attempt.role_key or "", to_role)
                if contract is None:
                    return _failure(
                        ERROR_HANDOFF_NOT_ALLOWED,
                        f"Передача от роли {attempt.role_key} к роли {to_role} не разрешена",
                    )
                try:
                    normalized = contract.validate(payload).model_dump()
                except PydanticValidationError:
                    return _failure(
                        ERROR_INVALID_HANDOFF_PAYLOAD,
                        "Payload handoff не соответствует контракту получателя",
                    )
                except (TypeError, ValueError):
                    return _failure(
                        ERROR_INVALID_HANDOFF_PAYLOAD,
                        "Payload handoff должен быть объектом с полями контракта",
                    )
            else:
                # У ноды без модели роли нет: переход определяет ребро плана, а payload
                # сохраняется как переданный объект — его читает нода приёмки (D5, D6).
                normalized = dict(payload)
            attempt.outcome = outcome
            attempt.output_payload = normalized
            await session.flush()
            return _success(
                {
                    "next_node_key": next_node.key,
                    "outcome": outcome,
                    "to_role": to_role,
                }
            )


async def _attempt_context(
    session: AsyncSession, *, ctx: ToolRunContext
) -> tuple[NodeAttempt, PlanDefinition] | None:
    """Попытка ноды и план прогона по сессии хода; None — ход вне прогона (D5)."""

    agent_session = await session.get(AgentSession, ctx.session_id)
    if agent_session is None or agent_session.step_id is None:
        return None
    step = await session.get(TaskStep, agent_session.step_id)
    if step is None or step.attempt_id is None:
        return None
    attempt = await session.get(NodeAttempt, step.attempt_id)
    if attempt is None or attempt.status not in ATTEMPT_ACTIVE_STATUSES:
        return None
    run = await session.get(WorkflowRun, attempt.run_id)
    if run is None:
        return None
    version = await session.get(WorkflowVersion, run.version_id)
    if version is None:
        return None
    return attempt, PlanDefinition.model_validate(version.definition)


def _success(payload: dict[str, Any]) -> ToolResult:
    """Результат вызова: ключ следующей ноды и исход без значений payload (D11)."""

    return ToolResult(content=json.dumps(payload, ensure_ascii=False, default=str))


def _failure(code: str, message: str) -> ToolResult:
    """Результат с ошибкой: доменный код попадает и в ответ модели, и в запись вызова."""

    return ToolResult(content=message, is_error=True, error_code=code)
