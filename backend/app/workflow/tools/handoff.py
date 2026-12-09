"""Граф-осознанный `handoff` узла DAG: динамический enum, `output_schema` и защита (v2, D1, D3).

Ключевые свойства v2:
- Схема тулза строится динамически из активного `WorkflowVersion` текущего узла:
  `outcome.enum` содержит только допустимые исходы данного узла, а при наличии
  `node.output_schema` схема поля `details` инъектируется напрямую в `ToolSpec`.
- Универсальный конверт (`outcome`, `summary`, `artifacts`, `git_ref`, `details`) без
  обязательного `to_role` (работает для всех типов целевых узлов, включая безролевые
  `command_gate`, `human_approval`, `question`, `join`, `merge` и терминальные узлы).
- Строка `NodeExecution` блокируется `FOR UPDATE`: повторный вызов в одном узле
  возвращает `handoff_already_done`, не перезаписывая ранее зафиксированный исход.
- Ошибки валидации `output_schema` через `Draft202012Validator` возвращают точные
  пути (`loc`) каждого невалидного поля с кодом `invalid_handoff_payload`.
- Событие `handoff.created` публикуется в той же транзакции без значений payload.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import AgentSession
from app.core.db import session_scope
from app.events.publisher import publish
from app.office.contracts import (
    ERROR_HANDOFF_ALREADY_DONE,
    ERROR_HANDOFF_NOT_ALLOWED,
    ERROR_INVALID_HANDOFF_PAYLOAD,
)
from app.office.events import HANDOFF_CREATED
from app.office.roles import canonical_role_key
from app.tools.contracts import (
    TOOL_KIND_BUILTIN,
    TOOL_MODE_ALLOWED,
    ToolResult,
    ToolRunContext,
    ToolSpec,
)
from app.workflow.catalog import (
    AgentNode,
    PlanDefinition,
)
from app.workflow.contracts import (
    ATTEMPT_ACTIVE_STATUSES,
    ERROR_OUTCOME_REQUIRED,
    OUTCOME_FAILURE,
    OUTCOME_REWORK,
    OUTCOME_SUCCESS,
)
from app.workflow.models import ExecutionRun, NodeExecution, WorkflowVersion

DEFAULT_HANDOFF_OUTCOMES: tuple[str, ...] = (OUTCOME_SUCCESS, OUTCOME_REWORK, OUTCOME_FAILURE)


def build_workflow_handoff_spec(
    *,
    allowed_outcomes: Sequence[str] = (),
    output_schema: dict[str, Any] | None = None,
) -> ToolSpec:
    """Строит динамический `ToolSpec` для `handoff` по исходящим рёбрам и `output_schema` узла."""

    outcomes = list(dict.fromkeys(allowed_outcomes)) or list(DEFAULT_HANDOFF_OUTCOMES)
    details_schema: dict[str, Any] = (
        dict(output_schema)
        if isinstance(output_schema, dict) and output_schema
        else {
            "type": "object",
            "description": "Структурированные детали результата работы узла.",
        }
    )
    properties: dict[str, Any] = {
        "outcome": {
            "type": "string",
            "enum": outcomes,
            "description": (
                f"Исход работы текущего узла. Допустимые значения: {', '.join(outcomes)}."
            ),
        },
        "summary": {
            "type": "string",
            "description": "Краткое описание выполненной работы и передачи.",
        },
        "artifacts": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Список идентификаторов созданных или обновлённых артефактов.",
        },
        "git_ref": {
            "type": "string",
            "description": "Ветка или SHA коммита с внесёнными изменениями.",
        },
        "details": details_schema,
        "to_role": {
            "type": "string",
            "description": "Необязательный ключ роли получателя (не требуется для графа).",
        },
        "payload": {
            "type": "object",
            "description": "Дополнительный совместимый объект данных (объединяется с `details`).",
        },
    }
    required = ["outcome"]
    if isinstance(output_schema, dict) and output_schema.get("required"):
        required.append("details")
    return ToolSpec(
        name="handoff",
        description=(
            "Завершить работу текущего узла и передать структурированный результат дальше по графу."
        ),
        parameters={
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
        kind=TOOL_KIND_BUILTIN,
        default_mode=TOOL_MODE_ALLOWED,
        approval_mandatory=False,
        requires_sandbox=False,
        read_only=False,
    )


class WorkflowHandoffTool:
    """Граф-осознанный `handoff` внутри активного `NodeExecution` (v2, D1, D3)."""

    name = "handoff"

    def __init__(
        self,
        *,
        allowed_outcomes: Sequence[str] = (),
        output_schema: dict[str, Any] | None = None,
    ) -> None:
        self.spec: ToolSpec = build_workflow_handoff_spec(
            allowed_outcomes=allowed_outcomes,
            output_schema=output_schema,
        )

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Фиксирует исход и конверт в `NodeExecution` и публикует `handoff.created`."""

        async with session_scope() as session:
            context = await _lock_execution_context(session, ctx=ctx)
            if context is None:
                return _failure(
                    ERROR_HANDOFF_NOT_ALLOWED,
                    "Графовый handoff доступен только внутри активного узла прогона",
                )
            execution, run, definition = context
            if execution.outcome is not None:
                return _failure(
                    ERROR_HANDOFF_ALREADY_DONE,
                    (
                        f"Handoff для узла {execution.node_key} уже зафиксирован "
                        f"с исходом {execution.outcome}; повторный вызов запрещён."
                    ),
                )

            node = definition.node(execution.node_key)
            allowed = definition.allowed_agent_outcomes(execution.node_key)
            outcome = str(arguments.get("outcome") or "").strip()
            if not outcome:
                return _failure(
                    ERROR_OUTCOME_REQUIRED,
                    f"Укажите исход работы (`outcome`). Допустимые значения: {', '.join(allowed)}",
                )
            if outcome not in allowed:
                return _failure(
                    ERROR_HANDOFF_NOT_ALLOWED,
                    (
                        f"Исход `{outcome}` недопустим для узла `{execution.node_key}`. "
                        f"Допустимые исходы: {', '.join(allowed)}"
                    ),
                )

            edge = definition.edge_for(execution.node_key, outcome)
            next_node = definition.node(edge.to_key) if edge is not None else None
            if edge is not None and next_node is None:
                return _failure(
                    ERROR_HANDOFF_NOT_ALLOWED,
                    f"В плане отсутствует целевой узел `{edge.to_key}`",
                )

            raw_to_role = str(arguments.get("to_role") or "").strip()
            if raw_to_role and isinstance(next_node, AgentNode):
                if canonical_role_key(raw_to_role) != canonical_role_key(next_node.role):
                    return _failure(
                        ERROR_HANDOFF_NOT_ALLOWED,
                        (
                            f"Ребро плана по исходу `{outcome}` ведёт в узел `{next_node.key}` "
                            f"с профилем `{next_node.role}`, а не `{raw_to_role}`"
                        ),
                    )

            envelope, problems = _validate_envelope(
                arguments=arguments,
                outcome=outcome,
                output_schema=node.output_schema if isinstance(node, AgentNode) else None,
            )
            if problems:
                return ToolResult(
                    content=json.dumps(
                        {"error": ERROR_INVALID_HANDOFF_PAYLOAD, "problems": problems},
                        ensure_ascii=False,
                        default=str,
                    ),
                    is_error=True,
                    error_code=ERROR_INVALID_HANDOFF_PAYLOAD,
                )

            execution.outcome = outcome
            execution.output_payload = envelope
            if envelope.get("git_ref") and not execution.head_commit_sha:
                execution.head_commit_sha = str(envelope["git_ref"])[:64]
            await session.flush()

            payload_size = len(
                json.dumps(envelope, ensure_ascii=False, default=str).encode("utf-8")
            )
            next_role = next_node.role if isinstance(next_node, AgentNode) else None
            await publish(
                session,
                event_type=HANDOFF_CREATED,
                payload={
                    "entity_id": str(execution.id),
                    "workspace_id": str(run.workspace_id),
                    "project_id": str(run.project_id),
                    "task_id": str(run.task_id),
                    "run_id": str(run.id),
                    "from_node_execution_id": str(execution.id),
                    "from_node_key": execution.node_key,
                    "to_node_key": next_node.key if next_node is not None else None,
                    "from_role": execution.role_key,
                    "to_role": next_role,
                    "outcome": outcome,
                    "payload_size": payload_size,
                },
                idempotency_key=f"handoff:{execution.id}:created",
                workspace_id=run.workspace_id,
            )
            return _success(
                {
                    "node_execution_id": str(execution.id),
                    "next_node_key": next_node.key if next_node is not None else None,
                    "outcome": outcome,
                    "to_role": next_role,
                    "terminal": next_node is None,
                }
            )


def _validate_envelope(
    *,
    arguments: dict[str, Any],
    outcome: str,
    output_schema: dict[str, Any] | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Проверяет универсальный конверт handoff и опциональную `output_schema` узла."""

    problems: list[dict[str, Any]] = []
    raw_summary = arguments.get("summary")
    if raw_summary is not None and not isinstance(raw_summary, str):
        problems.append({"loc": ["summary"], "message": "Поле summary должно быть строкой"})
    summary = raw_summary.strip() if isinstance(raw_summary, str) else ""

    raw_artifacts = arguments.get("artifacts")
    artifacts: list[str] = []
    if raw_artifacts is not None:
        if not isinstance(raw_artifacts, list) or not all(
            isinstance(item, str) for item in raw_artifacts
        ):
            problems.append(
                {"loc": ["artifacts"], "message": "Поле artifacts должно быть списком строк"}
            )
        else:
            artifacts = [item.strip() for item in raw_artifacts if item.strip()]

    raw_git_ref = arguments.get("git_ref")
    if raw_git_ref is not None and not isinstance(raw_git_ref, str):
        problems.append({"loc": ["git_ref"], "message": "Поле git_ref должно быть строкой"})
    git_ref = raw_git_ref.strip() if isinstance(raw_git_ref, str) and raw_git_ref.strip() else None

    raw_details = arguments.get("details")
    raw_payload = arguments.get("payload")
    details: dict[str, Any] = {}
    if raw_payload is not None:
        if not isinstance(raw_payload, dict):
            problems.append({"loc": ["payload"], "message": "Поле payload должно быть объектом"})
        else:
            details.update(raw_payload)
    if raw_details is not None:
        if not isinstance(raw_details, dict):
            problems.append({"loc": ["details"], "message": "Поле details должно быть объектом"})
        else:
            details.update(raw_details)

    if isinstance(output_schema, dict) and output_schema:
        validator = Draft202012Validator(output_schema, format_checker=FormatChecker())
        schema_errors = sorted(
            validator.iter_errors(details),
            key=lambda err: ([str(part) for part in err.absolute_path], err.message),
        )
        for err in schema_errors:
            loc = ["details", *[str(part) for part in err.absolute_path]]
            problems.append({"loc": loc, "message": err.message})

    envelope: dict[str, Any] = {
        "outcome": outcome,
        "summary": summary,
        "artifacts": artifacts,
        "git_ref": git_ref,
        "details": details,
    }
    return envelope, problems


async def _lock_execution_context(
    session: AsyncSession, *, ctx: ToolRunContext
) -> tuple[NodeExecution, ExecutionRun, PlanDefinition] | None:
    """Блокирует активный `NodeExecution` (`FOR UPDATE`) и загружает актуальный план."""

    agent_session = await session.get(AgentSession, ctx.session_id)
    if agent_session is None:
        return None
    execution: NodeExecution | None = None
    if agent_session.node_execution_id is not None:
        execution = (
            await session.execute(
                select(NodeExecution)
                .where(NodeExecution.id == agent_session.node_execution_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
    if execution is None:
        execution = (
            await session.execute(
                select(NodeExecution)
                .where(
                    NodeExecution.turn_id == ctx.turn_id,
                    NodeExecution.status.in_(ATTEMPT_ACTIVE_STATUSES),
                )
                .with_for_update()
                .limit(1)
            )
        ).scalar_one_or_none()
    if execution is None or execution.status not in ATTEMPT_ACTIVE_STATUSES:
        return None
    run = await session.get(ExecutionRun, execution.run_id)
    if run is None:
        return None
    version_id: uuid.UUID = execution.plan_version_id or run.version_id
    version = await session.get(WorkflowVersion, version_id)
    if version is None:
        return None
    return execution, run, PlanDefinition.model_validate(version.definition)


def _success(payload: dict[str, Any]) -> ToolResult:
    """Результат вызова: ключ следующей ноды и исход без значений payload."""

    return ToolResult(content=json.dumps(payload, ensure_ascii=False, default=str))


def _failure(code: str, message: str) -> ToolResult:
    """Результат с ошибкой: доменный код попадает и в ответ модели, и в запись вызова."""

    return ToolResult(content=message, is_error=True, error_code=code)
