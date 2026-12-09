"""Исполнитель вызовов тулзов хода v2: политика, Draft202012Validator, редакция, усечение (D7).

Модуль не импортирует `app.office`, `app.workflow` и `app.coo`: подтверждения
делегируются зарегистрированному `ApprovalBackend`, а каталог берётся из
`app.tools.hooks.registered_tool_specs()`.

Ключевые свойства v2:
- валидация аргументов через `jsonschema.Draft202012Validator` с возвратом ВСЕХ ошибок сразу;
- кэширование политик и `command_rules` один раз на ход (без N+1 запросов БД на вызов);
- сбор секретов строго по текущему проекту (без массовой расшифровки `ModelProvider` workspace)
  плюс многострочная шаблонная редакция `redact()`;
- явные маркеры усечения, head+tail для команд и выгрузка больших выводов в spill-файл;
- потоковая доставка отредактированных чанков `shell_exec` через `STREAM_TOOL_OUTPUT_CHUNK`.
"""

from __future__ import annotations

import contextlib
import json
import time
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.messages import next_session_seq
from app.agent.models import (
    STREAM_TOOL_CALL_COMPLETED,
    STREAM_TOOL_CALL_STARTED,
    STREAM_TOOL_OUTPUT_CHUNK,
    AgentTurn,
)
from app.agent.stream import (
    append_event,
    tool_call_completed_data,
    tool_call_started_data,
    tool_output_chunk_data,
)
from app.core.config import Settings, get_settings
from app.core.db import session_scope
from app.core.errors import ServiceUnavailableError
from app.core.logging import get_logger
from app.core.redaction import MASK, redact
from app.events.publisher import publish
from app.observability.metrics import record_tool_call, tool_metric_label
from app.observability.tracing import start_span
from app.tools import policy
from app.tools.contracts import (
    APPROVAL_APPROVED,
    APPROVAL_CANCELLED,
    APPROVAL_DENIED,
    APPROVAL_EXPIRED,
    APPROVAL_PENDING,
    TOOL_CALL_CANCELLED,
    TOOL_CALL_DENIED,
    TOOL_CALL_FAILED,
    TOOL_CALL_PENDING_APPROVAL,
    TOOL_CALL_QUEUED,
    TOOL_CALL_RUNNING,
    TOOL_CALL_SUCCEEDED,
    TOOL_KIND_BUILTIN,
    TOOL_MODE_ALLOWED,
    TOOL_MODE_APPROVAL_REQUIRED,
    TOOL_MODE_DISABLED,
    ApprovalBackend,
    ApprovalExpired,
    PreparedToolCall,
    QuestionExpired,
    ToolBinding,
    ToolCallRequest,
    ToolCancelled,
    ToolOutcome,
    ToolResult,
    ToolRunContext,
    ToolServices,
    ToolSpec,
    TurnFatalToolError,
    TurnSuspendRequested,
    TurnToolScope,
)
from app.tools.events import TOOL_CALL_COMPLETED, TOOL_CALL_STARTED
from app.tools.hooks import get_approval_backend, registered_tool_specs
from app.tools.models import AgentToolCall, ProjectRepository, ProjectToolPolicy
from app.tools.sandbox.agent_client import truncate_head_tail

log = get_logger(__name__)

# Коды ошибок вызова тулза: модель получает их в результате (D3, D7).
ERROR_TOOL_NOT_FOUND = "tool_not_found"
ERROR_TOOL_DISABLED = "tool_disabled"
ERROR_INVALID_ARGUMENTS = "invalid_arguments"
ERROR_INVALID_JSON_ARGUMENTS = "invalid_json_arguments"
ERROR_APPROVAL_DENIED = "approval_denied"
ERROR_APPROVAL_TIMEOUT = "approval_timeout"
ERROR_SUBAGENT_APPROVAL_NOT_SUPPORTED = "subagent_approval_not_supported"
ERROR_TOOL_FAILED = "tool_failed"

# Минимальная длина секрета для точного маскирования.
_MIN_SECRET_LENGTH = 4
# Максимальный размер одного spill-файла с полным выводом тулза (2 МБ).
_MAX_SPILL_BYTES = 2 * 1024 * 1024
# Ограничение размера одного потокового чанка вывода команды.
_MAX_STREAM_CHUNK_CHARS = 8192


class TurnToolExecutor:
    """Исполнитель вызовов тулзов одного хода с кэшированием политик и секретов проекта."""

    def __init__(
        self,
        *,
        scope: TurnToolScope,
        services: ToolServices | None = None,
        settings: Settings | None = None,
        approval_backend: ApprovalBackend | None = None,
    ) -> None:
        self._scope = scope
        self._services = services if services is not None else ToolServices()
        self._settings = settings if settings is not None else get_settings()
        self._approval_backend = approval_backend
        self._secrets: tuple[str, ...] | None = None
        self._policy_rows: dict[str, ProjectToolPolicy] | None = None
        self._closed = False
        self._suspended = False

    @property
    def scope(self) -> TurnToolScope:
        """Область хода: проект, сессия, ход, реестр и дедлайн."""

        return self._scope

    def mark_suspended(self) -> None:
        """Помечает исполнитель приостановленным: `aclose()` не отменяет батч и approval."""

        self._suspended = True

    async def snapshot_wip(self) -> str | None:
        """Делает WIP-снимок рабочей копии песочницы перед двухфазной приостановкой."""

        sandbox = self._services.sandbox
        if sandbox is None:
            return None
        fn = getattr(sandbox, "snapshot_wip", None)
        if callable(fn):
            result = await fn(self._scope.turn_id)
            return str(result) if isinstance(result, str) else None
        return None

    async def suspend_resources(self) -> None:
        """Останавливает песочницу и MCP для durable suspend без отмены БД-состояния."""

        self.mark_suspended()
        if self._services.mcp is not None:
            with contextlib.suppress(Exception):
                await self._services.mcp.aclose()
        if self._services.sandbox is not None:
            with contextlib.suppress(Exception):
                await self._services.sandbox.stop("waiting_human")

    async def prepare_batch(self, requests: Sequence[ToolCallRequest]) -> list[PreparedToolCall]:
        """Предзаписывает весь батч вызовов итерации в статусе `queued` одной транзакцией (D2)."""

        if not requests:
            return []
        secrets = await self._project_secrets()
        prepared: list[PreparedToolCall] = []
        async with session_scope() as session:
            for req in requests:
                binding = self._scope.registry.get(req.name)
                kind = binding.kind if binding is not None else TOOL_KIND_BUILTIN
                mcp_server_id = binding.mcp_server_id if binding is not None else None
                redacted_args = _redact_arguments(req.arguments, secrets)
                call = AgentToolCall(
                    session_id=self._scope.session_id,
                    turn_id=self._scope.turn_id,
                    seq=await next_session_seq(session, session_id=self._scope.session_id),
                    iteration=req.iteration,
                    position=req.position,
                    provider_call_id=req.call_id,
                    name=req.name,
                    kind=kind,
                    arguments=req.arguments,
                    arguments_redacted=redacted_args,
                    status=TOOL_CALL_QUEUED,
                    mcp_server_id=mcp_server_id,
                )
                session.add(call)
                await session.flush()
                prepared.append(
                    PreparedToolCall(
                        call_id=call.id,
                        provider_call_id=req.call_id,
                        name=req.name,
                        arguments=req.arguments,
                        iteration=req.iteration,
                        position=req.position,
                        arguments_error=req.arguments_error,
                    )
                )
        return prepared

    async def is_parallel_eligible(self, prepared: PreparedToolCall) -> bool:
        """Может ли вызов идти параллельно: `read_only=True`, `allowed`, валидные аргументы."""

        if prepared.arguments_error is not None:
            return False
        binding = self._scope.registry.get(prepared.name)
        if binding is None or not binding.spec.read_only:
            return False
        mode = await self._effective_mode(binding.spec, arguments=prepared.arguments)
        if mode != TOOL_MODE_ALLOWED:
            return False
        return validate_arguments(prepared.arguments, binding.spec.parameters) is None

    async def execute_prepared(
        self, prepared: PreparedToolCall, *, allow_suspend: bool = True
    ) -> ToolOutcome:
        """Исполняет предзаписанный вызов `queued`; на `approval_required` поднимает suspend."""

        request = ToolCallRequest(
            name=prepared.name,
            arguments=prepared.arguments,
            iteration=prepared.iteration,
            position=prepared.position,
            call_id=prepared.provider_call_id,
            arguments_error=prepared.arguments_error,
        )
        binding = self._scope.registry.get(prepared.name)
        kind = binding.kind if binding is not None else TOOL_KIND_BUILTIN
        mcp_server_id = binding.mcp_server_id if binding is not None else None

        if prepared.arguments_error is not None:
            return await self._reject_existing(
                call_id=prepared.call_id,
                request=request,
                kind=kind,
                error_code=ERROR_INVALID_JSON_ARGUMENTS,
                message=(
                    f"Невалидный JSON аргументов вызова {prepared.name}: "
                    f"{prepared.arguments_error}. Исправь JSON и повтори вызов."
                ),
                mcp_server_id=mcp_server_id,
            )
        if binding is None:
            return await self._reject_existing(
                call_id=prepared.call_id,
                request=request,
                kind=TOOL_KIND_BUILTIN,
                error_code=ERROR_TOOL_NOT_FOUND,
                message=f"Тулз {prepared.name} не найден в реестре хода",
            )
        mode = await self._effective_mode(binding.spec, arguments=prepared.arguments)
        if mode == TOOL_MODE_DISABLED:
            return await self._reject_existing(
                call_id=prepared.call_id,
                request=request,
                kind=binding.kind,
                error_code=ERROR_TOOL_DISABLED,
                message=f"Тулз {prepared.name} отключён политикой проекта",
                mcp_server_id=binding.mcp_server_id,
            )
        problem = validate_arguments(prepared.arguments, binding.spec.parameters)
        if problem is not None:
            return await self._reject_existing(
                call_id=prepared.call_id,
                request=request,
                kind=binding.kind,
                error_code=ERROR_INVALID_ARGUMENTS,
                message=problem,
                mcp_server_id=binding.mcp_server_id,
            )
        if mode == TOOL_MODE_APPROVAL_REQUIRED:
            if self._scope.is_subagent:
                return await self._reject_existing(
                    call_id=prepared.call_id,
                    request=request,
                    kind=binding.kind,
                    error_code=ERROR_SUBAGENT_APPROVAL_NOT_SUPPORTED,
                    message=(
                        f"Саб-агент не поддерживает интерактивное подтверждение для "
                        f"{prepared.name}; верни запрос родительскому агенту."
                    ),
                    mcp_server_id=binding.mcp_server_id,
                )
            _ = allow_suspend
            raise TurnSuspendRequested(
                call_id=prepared.call_id,
                provider_call_id=prepared.provider_call_id,
                tool_name=prepared.name,
                arguments=prepared.arguments,
                kind=binding.kind,
                mcp_server_id=binding.mcp_server_id,
                wait_kind="tool_call",
            )

        await self._activate_call(call_id=prepared.call_id, status=TOOL_CALL_RUNNING)
        return await self._invoke(request=request, binding=binding, call_id=prepared.call_id)

    async def resume_suspended_call(self, call: AgentToolCall) -> ToolOutcome | None:
        """Возобновляет `pending_approval` вызов (`tool_call`, `ask_human`, `request_acceptance`).

        Возвращает `None`, если ожидание ещё в `pending` и срок не истёк.
        """

        request = ToolCallRequest(
            name=call.name,
            arguments=dict(call.arguments),
            iteration=call.iteration,
            position=call.position,
            call_id=call.provider_call_id or str(call.id),
        )
        binding = self._scope.registry.get(call.name)
        kind = binding.kind if binding is not None else call.kind
        mcp_server_id = binding.mcp_server_id if binding is not None else call.mcp_server_id
        backend = self._resolve_approval_backend()
        if backend is None:
            raise ServiceUnavailableError("Бэкенд подтверждений недоступен")

        if call.name == "ask_human":
            return await self._resume_question_call(
                call=call, request=request, kind=kind, mcp_server_id=mcp_server_id, backend=backend
            )

        if call.approval_id is None:
            raise ServiceUnavailableError("Запись approval для возобновления вызова не найдена")

        async with session_scope() as session:
            info = await backend.get_approval(session, approval_id=call.approval_id)
            if info is None:
                raise ServiceUnavailableError("Запрос подтверждения не найден")
            now = datetime.now(UTC)
            if (
                info.status == APPROVAL_PENDING
                and info.expires_at is not None
                and now >= info.expires_at
            ):
                expired = await backend.expire_approval(
                    session, workspace_id=self._scope.workspace_id, approval_id=call.approval_id
                )
                if expired is not None:
                    info = expired

        if info.status == APPROVAL_PENDING:
            return None
        if info.status == APPROVAL_EXPIRED:
            await self._finish_call(
                call_id=call.id,
                request=request,
                kind=kind,
                status=TOOL_CALL_FAILED,
                content="Срок ожидания подтверждения истёк",
                is_error=True,
                error_code=ERROR_APPROVAL_TIMEOUT,
                duration_ms=0,
            )
            raise ApprovalExpired("Срок ожидания подтверждения истёк")
        if info.status == APPROVAL_CANCELLED:
            await self._finish_call(
                call_id=call.id,
                request=request,
                kind=kind,
                status=TOOL_CALL_CANCELLED,
                content="Вызов отменён вместе с ходом",
                is_error=True,
                error_code=None,
                duration_ms=0,
            )
            raise ToolCancelled("Запрос подтверждения отменён")

        if call.name == "request_acceptance":
            async with session_scope() as session:
                payload = await backend.finalize_acceptance_decision(
                    session, workspace_id=self._scope.workspace_id, approval_id=call.approval_id
                )
            raw_content = json.dumps(payload, ensure_ascii=False, default=str)
            content, full_len, truncated = await self._sanitize_and_truncate(
                raw_content, call_id=call.id, preserve_tail=False
            )
            is_approved = info.status == APPROVAL_APPROVED
            call_status = TOOL_CALL_SUCCEEDED if is_approved else TOOL_CALL_FAILED
            error_code = None if is_approved else "acceptance_denied"
            await self._finish_call(
                call_id=call.id,
                request=request,
                kind=kind,
                status=call_status,
                content=content,
                is_error=not is_approved,
                error_code=error_code,
                duration_ms=0,
                full_result_length=full_len,
                truncated=truncated,
            )
            record_tool_call(tool=call.name, kind=kind, result=call_status, duration=0.0)
            return ToolOutcome(
                tool_call_id=call.id,
                name=call.name,
                status=call_status,
                content=content,
                is_error=not is_approved,
                error_code=error_code,
                duration_ms=0,
                approval_id=call.approval_id,
                mcp_server_id=mcp_server_id,
                provider_call_id=request.call_id,
            )

        if info.status == APPROVAL_DENIED:
            comment = info.comment or "Вызов отклонён человеком"
            content, full_len, truncated = await self._sanitize_and_truncate(
                comment, call_id=call.id, preserve_tail=False
            )
            await self._finish_call(
                call_id=call.id,
                request=request,
                kind=kind,
                status=TOOL_CALL_DENIED,
                content=content,
                is_error=True,
                error_code=ERROR_APPROVAL_DENIED,
                duration_ms=0,
                full_result_length=full_len,
                truncated=truncated,
            )
            record_tool_call(tool=call.name, kind=kind, result=TOOL_CALL_DENIED, duration=0.0)
            return ToolOutcome(
                tool_call_id=call.id,
                name=call.name,
                status=TOOL_CALL_DENIED,
                content=content,
                is_error=True,
                error_code=ERROR_APPROVAL_DENIED,
                duration_ms=0,
                approval_id=call.approval_id,
                mcp_server_id=mcp_server_id,
                provider_call_id=request.call_id,
            )
        if info.status == APPROVAL_APPROVED:
            if binding is None:
                return await self._reject_existing(
                    call_id=call.id,
                    request=request,
                    kind=kind,
                    error_code=ERROR_TOOL_NOT_FOUND,
                    message=f"Тулз {call.name} не найден в реестре при возобновлении",
                    mcp_server_id=mcp_server_id,
                )
            await self._transition_call_running(call_id=call.id)
            return await self._invoke(request=request, binding=binding, call_id=call.id)
        return None

    async def _resume_question_call(
        self,
        *,
        call: AgentToolCall,
        request: ToolCallRequest,
        kind: str,
        mcp_server_id: uuid.UUID | None,
        backend: ApprovalBackend,
    ) -> ToolOutcome | None:
        """Возобновляет вызов `ask_human` после ответа, истечения срока или отмены вопроса."""

        async with session_scope() as session:
            info = await backend.get_question(session, turn_id=call.turn_id)
            if info is None:
                raise ServiceUnavailableError("Вопрос для возобновления вызова не найден")
            now = datetime.now(UTC)
            if info.status == "pending" and info.expires_at is not None and now >= info.expires_at:
                expired = await backend.expire_question(
                    session, workspace_id=self._scope.workspace_id, question_id=info.id
                )
                if expired is not None:
                    info = expired

        if info.status == "pending":
            return None
        if info.status == "expired":
            await self._finish_call(
                call_id=call.id,
                request=request,
                kind=kind,
                status=TOOL_CALL_FAILED,
                content="Срок ожидания ответа на вопрос истёк",
                is_error=True,
                error_code="question_timeout",
                duration_ms=0,
            )
            raise QuestionExpired("Срок ожидания ответа на вопрос истёк")
        if info.status == "cancelled":
            await self._finish_call(
                call_id=call.id,
                request=request,
                kind=kind,
                status=TOOL_CALL_CANCELLED,
                content="Вызов отменён вместе с ходом",
                is_error=True,
                error_code=None,
                duration_ms=0,
            )
            raise ToolCancelled("Вопрос человеку отменён")

        raw_content = json.dumps(
            {
                "question_id": str(info.id),
                "answer": info.answer or "",
                "answered_by": str(info.answered_by) if info.answered_by else None,
            },
            ensure_ascii=False,
            default=str,
        )
        content, full_len, truncated = await self._sanitize_and_truncate(
            raw_content, call_id=call.id, preserve_tail=False
        )
        await self._finish_call(
            call_id=call.id,
            request=request,
            kind=kind,
            status=TOOL_CALL_SUCCEEDED,
            content=content,
            is_error=False,
            error_code=None,
            duration_ms=0,
            full_result_length=full_len,
            truncated=truncated,
        )
        record_tool_call(tool=call.name, kind=kind, result=TOOL_CALL_SUCCEEDED, duration=0.0)
        return ToolOutcome(
            tool_call_id=call.id,
            name=call.name,
            status=TOOL_CALL_SUCCEEDED,
            content=content,
            is_error=False,
            error_code=None,
            duration_ms=0,
            mcp_server_id=mcp_server_id,
            provider_call_id=request.call_id,
        )

    async def execute(self, request: ToolCallRequest) -> ToolOutcome:
        """Исполняет вызов тулза и возвращает его итог (D2, D3, D7)."""

        if request.arguments_error is not None:
            binding = self._scope.registry.get(request.name)
            return await self._record_rejected(
                request,
                kind=binding.kind if binding is not None else TOOL_KIND_BUILTIN,
                error_code=ERROR_INVALID_JSON_ARGUMENTS,
                message=(
                    f"Невалидный JSON аргументов вызова {request.name}: "
                    f"{request.arguments_error}. Исправь JSON и повтори вызов."
                ),
                mcp_server_id=binding.mcp_server_id if binding is not None else None,
            )
        binding = self._scope.registry.get(request.name)
        if binding is None:
            return await self._record_rejected(
                request,
                kind=TOOL_KIND_BUILTIN,
                error_code=ERROR_TOOL_NOT_FOUND,
                message=f"Тулз {request.name} не найден в реестре хода",
            )
        mode = await self._effective_mode(binding.spec, arguments=request.arguments)
        if mode == TOOL_MODE_DISABLED:
            return await self._record_rejected(
                request,
                kind=binding.kind,
                error_code=ERROR_TOOL_DISABLED,
                message=f"Тулз {request.name} отключён политикой проекта",
                mcp_server_id=binding.mcp_server_id,
            )
        problem = validate_arguments(request.arguments, binding.spec.parameters)
        if problem is not None:
            return await self._record_rejected(
                request,
                kind=binding.kind,
                error_code=ERROR_INVALID_ARGUMENTS,
                message=problem,
                mcp_server_id=binding.mcp_server_id,
            )
        if mode == TOOL_MODE_APPROVAL_REQUIRED and self._scope.is_subagent:
            return await self._record_rejected(
                request,
                kind=binding.kind,
                error_code=ERROR_SUBAGENT_APPROVAL_NOT_SUPPORTED,
                message=(
                    f"Саб-агент не поддерживает интерактивное подтверждение для "
                    f"{request.name}; верни запрос родительскому агенту."
                ),
                mcp_server_id=binding.mcp_server_id,
            )
        call_id = await self._start_call(
            request=request,
            binding=binding,
            approval_required=mode == TOOL_MODE_APPROVAL_REQUIRED,
        )
        if mode == TOOL_MODE_APPROVAL_REQUIRED:
            raise TurnSuspendRequested(
                call_id=call_id,
                provider_call_id=request.call_id,
                tool_name=request.name,
                arguments=request.arguments,
                kind=binding.kind,
                mcp_server_id=binding.mcp_server_id,
                wait_kind="tool_call",
            )
        return await self._invoke(request=request, binding=binding, call_id=call_id)

    async def aclose(self) -> None:
        """Освобождает ресурсы хода: если ход не приостановлен, открытые вызовы отменяются."""

        if self._closed:
            return
        self._closed = True
        if self._suspended:
            return
        backend = self._resolve_approval_backend()
        async with session_scope() as session:
            if backend is not None:
                await backend.cancel_pending_approvals(
                    session,
                    workspace_id=self._scope.workspace_id,
                    turn_id=self._scope.turn_id,
                )
            await cancel_open_tool_calls(
                session,
                workspace_id=self._scope.workspace_id,
                session_id=self._scope.session_id,
                turn_id=self._scope.turn_id,
            )

    def _resolve_approval_backend(self) -> ApprovalBackend | None:
        return self._approval_backend or get_approval_backend()

    async def _effective_mode(
        self, spec: ToolSpec, *, arguments: dict[str, Any] | None = None
    ) -> str:
        """Эффективный режим тулза из кэша хода с учётом regex-правил команд (D7)."""

        decision = await self._policy_decision(spec)
        mode = decision.mode
        if spec.name == "shell_exec" and isinstance(arguments, dict):
            command = str(arguments.get("command") or "")
            if command:
                mode = policy.evaluate_command_mode(mode, command, decision.command_rules)
        return mode

    async def _policy_decision(self, spec: ToolSpec) -> policy.ToolPolicyDecision:
        """Читает политику тулза из реестра или кэшированного снимка `project_tool_policies`."""

        registry_mode_fn = getattr(self._scope.registry, "mode", None)
        registry_rules_fn = getattr(self._scope.registry, "command_rules", None)
        if callable(registry_mode_fn):
            cached_mode = registry_mode_fn(spec.name)
            if isinstance(cached_mode, str):
                rules = registry_rules_fn(spec.name) if callable(registry_rules_fn) else None
                return policy.ToolPolicyDecision(mode=cached_mode, command_rules=rules)

        if self._policy_rows is None:
            async with session_scope() as session:
                self._policy_rows = await policy.load_project_policies(
                    session, project_id=self._scope.project_id
                )
        return policy.resolve_policy_from_cache(spec, self._policy_rows)

    async def _activate_call(self, *, call_id: uuid.UUID, status: str) -> None:
        """Переводит предзаписанный `queued` вызов в `running`/`pending_approval` и шлёт события."""

        async with session_scope() as session:
            call = await session.get(AgentToolCall, call_id)
            if call is None:
                return
            call.status = status
            call.started_at = datetime.now(UTC)
            await session.flush()
            await publish(
                session,
                event_type=TOOL_CALL_STARTED,
                payload={
                    "entity_id": str(call.id),
                    "session_id": str(self._scope.session_id),
                    "turn_id": str(self._scope.turn_id),
                    "name": call.name,
                    "kind": call.kind,
                    "iteration": call.iteration,
                    "position": call.position,
                },
                idempotency_key=f"tool_call:{call.id}:started",
                workspace_id=self._scope.workspace_id,
            )
            await append_event(
                session,
                session_id=self._scope.session_id,
                turn_id=self._scope.turn_id,
                type=STREAM_TOOL_CALL_STARTED,
                data=dict(
                    tool_call_started_data(
                        tool_call_id=call.id,
                        turn_id=self._scope.turn_id,
                        name=call.name,
                        kind=call.kind,
                        iteration=call.iteration,
                        status=call.status,
                    )
                ),
            )

    async def _transition_call_running(self, *, call_id: uuid.UUID) -> None:
        """Переводит подтверждённый вызов из `pending_approval` в `running`."""

        async with session_scope() as session:
            call = await session.get(AgentToolCall, call_id)
            if call is None:
                return
            call.status = TOOL_CALL_RUNNING
            if call.started_at is None:
                call.started_at = datetime.now(UTC)
            await session.flush()

    async def _reject_existing(
        self,
        *,
        call_id: uuid.UUID,
        request: ToolCallRequest,
        kind: str,
        error_code: str,
        message: str,
        mcp_server_id: uuid.UUID | None = None,
    ) -> ToolOutcome:
        """Отклоняет предзаписанный `queued` вызов с кодом ошибки без исполнения."""

        await self._activate_call(call_id=call_id, status=TOOL_CALL_RUNNING)
        content, full_len, truncated = await self._sanitize_and_truncate(
            message, call_id=call_id, preserve_tail=False
        )
        await self._finish_call(
            call_id=call_id,
            request=request,
            kind=kind,
            status=TOOL_CALL_FAILED,
            content=content,
            is_error=True,
            error_code=error_code,
            duration_ms=0,
            full_result_length=full_len,
            truncated=truncated,
        )
        return ToolOutcome(
            tool_call_id=call_id,
            name=request.name,
            status=TOOL_CALL_FAILED,
            content=content,
            is_error=True,
            error_code=error_code,
            duration_ms=0,
            mcp_server_id=mcp_server_id,
            provider_call_id=request.call_id,
        )

    async def _record_rejected(
        self,
        request: ToolCallRequest,
        *,
        kind: str,
        error_code: str,
        message: str,
        mcp_server_id: uuid.UUID | None = None,
    ) -> ToolOutcome:
        """Записывает вызов, который не был исполнен: тулз неизвестен, отключён или невалиден."""

        call_id = await self._create_call(
            request=request, kind=kind, status=TOOL_CALL_RUNNING, mcp_server_id=mcp_server_id
        )
        content, full_len, truncated = await self._sanitize_and_truncate(
            message, call_id=call_id, preserve_tail=False
        )
        await self._finish_call(
            call_id=call_id,
            request=request,
            kind=kind,
            status=TOOL_CALL_FAILED,
            content=content,
            is_error=True,
            error_code=error_code,
            duration_ms=0,
            full_result_length=full_len,
            truncated=truncated,
        )
        return ToolOutcome(
            tool_call_id=call_id,
            name=request.name,
            status=TOOL_CALL_FAILED,
            content=content,
            is_error=True,
            error_code=error_code,
            duration_ms=0,
            mcp_server_id=mcp_server_id,
            provider_call_id=request.call_id,
        )

    async def _create_call(
        self,
        *,
        request: ToolCallRequest,
        kind: str,
        status: str,
        mcp_server_id: uuid.UUID | None = None,
    ) -> uuid.UUID:
        """Создаёт запись вызова с отредактированными аргументами и публикует событие начала."""

        secrets = await self._project_secrets()
        redacted_args = _redact_arguments(request.arguments, secrets)
        async with session_scope() as session:
            call = AgentToolCall(
                session_id=self._scope.session_id,
                turn_id=self._scope.turn_id,
                seq=await next_session_seq(session, session_id=self._scope.session_id),
                iteration=request.iteration,
                position=request.position,
                provider_call_id=request.call_id,
                name=request.name,
                kind=kind,
                arguments=request.arguments,
                arguments_redacted=redacted_args,
                status=status,
                mcp_server_id=mcp_server_id,
                started_at=datetime.now(UTC),
            )
            session.add(call)
            await session.flush()
            await publish(
                session,
                event_type=TOOL_CALL_STARTED,
                payload={
                    "entity_id": str(call.id),
                    "session_id": str(self._scope.session_id),
                    "turn_id": str(self._scope.turn_id),
                    "name": call.name,
                    "kind": call.kind,
                    "iteration": call.iteration,
                    "position": call.position,
                },
                idempotency_key=f"tool_call:{call.id}:started",
                workspace_id=self._scope.workspace_id,
            )
            await append_event(
                session,
                session_id=self._scope.session_id,
                turn_id=self._scope.turn_id,
                type=STREAM_TOOL_CALL_STARTED,
                data=dict(
                    tool_call_started_data(
                        tool_call_id=call.id,
                        turn_id=self._scope.turn_id,
                        name=call.name,
                        kind=call.kind,
                        iteration=call.iteration,
                        status=call.status,
                    )
                ),
            )
            return call.id

    async def _start_call(
        self, *, request: ToolCallRequest, binding: ToolBinding, approval_required: bool
    ) -> uuid.UUID:
        status = TOOL_CALL_PENDING_APPROVAL if approval_required else TOOL_CALL_RUNNING
        return await self._create_call(
            request=request,
            kind=binding.kind,
            status=status,
            mcp_server_id=binding.mcp_server_id,
        )

    async def _invoke(
        self, *, request: ToolCallRequest, binding: ToolBinding, call_id: uuid.UUID
    ) -> ToolOutcome:
        """Исполняет тулз, транслирует потоковые чанки и записывает результат (D2, D7)."""

        async def _emit_chunk(stream_name: str, chunk: str) -> None:
            if not chunk:
                return
            sanitized_chunk = await self._redact_text(chunk)
            if not sanitized_chunk:
                return
            if len(sanitized_chunk) > _MAX_STREAM_CHUNK_CHARS:
                sanitized_chunk = sanitized_chunk[:_MAX_STREAM_CHUNK_CHARS]
            async with session_scope() as session:
                await append_event(
                    session,
                    session_id=self._scope.session_id,
                    turn_id=self._scope.turn_id,
                    type=STREAM_TOOL_OUTPUT_CHUNK,
                    data=dict(
                        tool_output_chunk_data(
                            tool_call_id=call_id,
                            turn_id=self._scope.turn_id,
                            name=request.name,
                            stream=stream_name,
                            chunk=sanitized_chunk,
                        )
                    ),
                )

        ctx = ToolRunContext(
            workspace_id=self._scope.workspace_id,
            project_id=self._scope.project_id,
            session_id=self._scope.session_id,
            turn_id=self._scope.turn_id,
            tool_call_id=call_id,
            services=self._services,
            deadline=self._scope.deadline,
            emit_output_chunk=_emit_chunk if request.name == "shell_exec" else None,
        )
        started = time.monotonic()
        try:
            with start_span(
                "tool.call",
                attributes={
                    "tool": tool_metric_label(tool=request.name, kind=binding.kind),
                    "kind": binding.kind,
                },
            ):
                result = await self._call_tool(binding, request.arguments, ctx)
        except TurnSuspendRequested as suspend_req:
            # HITL-тулзы (`ask_human`, `request_acceptance`) переводят ход в durable suspend.
            if self._scope.is_subagent:
                result = ToolResult(
                    content=(
                        f"Саб-агент не поддерживает интерактивное ожидание человека для "
                        f"{request.name}; верни запрос родительскому агенту."
                    ),
                    is_error=True,
                    error_code=ERROR_SUBAGENT_APPROVAL_NOT_SUPPORTED,
                )
            else:
                raise TurnSuspendRequested(
                    call_id=call_id,
                    provider_call_id=request.call_id,
                    tool_name=request.name,
                    arguments=request.arguments,
                    kind=binding.kind,
                    mcp_server_id=binding.mcp_server_id,
                    wait_kind=suspend_req.wait_kind,
                    extra=suspend_req.extra,
                ) from None
        except ToolCancelled:
            await self._finish_call(
                call_id=call_id,
                request=request,
                kind=binding.kind,
                status=TOOL_CALL_CANCELLED,
                content="Вызов отменён вместе с ходом",
                is_error=True,
                error_code=None,
                duration_ms=int((time.monotonic() - started) * 1000),
            )
            raise
        except TurnFatalToolError as exc:
            duration_ms = int((time.monotonic() - started) * 1000)
            sanitized_msg, full_len, truncated = await self._sanitize_and_truncate(
                exc.message, call_id=call_id, preserve_tail=False
            )
            await self._finish_call(
                call_id=call_id,
                request=request,
                kind=binding.kind,
                status=TOOL_CALL_FAILED,
                content=sanitized_msg,
                is_error=True,
                error_code=exc.call_error_code,
                duration_ms=duration_ms,
                full_result_length=full_len,
                truncated=truncated,
            )
            record_tool_call(
                tool=request.name,
                kind=binding.kind,
                result=TOOL_CALL_FAILED,
                duration=duration_ms / 1000,
            )
            raise
        except Exception as exc:
            log.warning(
                "tool.failed",
                tool=tool_metric_label(tool=request.name, kind=binding.kind),
                tool_call_id=str(call_id),
                error=type(exc).__name__,
            )
            result = ToolResult(
                content=f"Тулз завершился ошибкой: {type(exc).__name__}",
                is_error=True,
                error_code=ERROR_TOOL_FAILED,
            )
        duration_ms = int((time.monotonic() - started) * 1000)
        preserve_tail = result.preserve_tail or request.name == "shell_exec"
        content, full_len, was_truncated = await self._sanitize_and_truncate(
            result.content,
            call_id=call_id,
            preserve_tail=preserve_tail,
        )
        effective_full_len = max(full_len, result.full_length or 0)
        effective_truncated = was_truncated or result.truncated
        status = TOOL_CALL_FAILED if result.is_error else TOOL_CALL_SUCCEEDED
        await self._finish_call(
            call_id=call_id,
            request=request,
            kind=binding.kind,
            status=status,
            content=content,
            is_error=result.is_error,
            error_code=result.error_code,
            duration_ms=duration_ms,
            full_result_length=effective_full_len,
            truncated=effective_truncated,
        )
        record_tool_call(
            tool=request.name,
            kind=binding.kind,
            result=status,
            duration=duration_ms / 1000,
        )
        async with session_scope() as session:
            call = await session.get(AgentToolCall, call_id)
            approval_id = call.approval_id if call is not None else None
            sandbox_run_id = call.sandbox_run_id if call is not None else None
            subagent_session_id = call.subagent_session_id if call is not None else None
        return ToolOutcome(
            tool_call_id=call_id,
            name=request.name,
            status=status,
            content=content,
            is_error=result.is_error,
            error_code=result.error_code,
            duration_ms=duration_ms,
            approval_id=approval_id,
            sandbox_run_id=sandbox_run_id,
            subagent_session_id=subagent_session_id,
            mcp_server_id=binding.mcp_server_id,
            provider_call_id=request.call_id,
        )

    async def _call_tool(
        self, binding: ToolBinding, arguments: dict[str, Any], ctx: ToolRunContext
    ) -> ToolResult:
        if binding.builtin is not None:
            return await binding.builtin.execute(arguments, ctx)
        if binding.mcp_server_id is not None:
            mcp = self._services.mcp
            if mcp is None:
                return ToolResult(
                    content="MCP-сервер недоступен в этом ходе",
                    is_error=True,
                    error_code=ERROR_TOOL_FAILED,
                )
            return await mcp.call(binding, arguments, ctx)
        return ToolResult(
            content=f"У тулза {binding.name} нет способа исполнения",
            is_error=True,
            error_code=ERROR_TOOL_FAILED,
        )

    async def _finish_call(
        self,
        *,
        call_id: uuid.UUID,
        request: ToolCallRequest,
        kind: str,
        status: str,
        content: str,
        is_error: bool,
        error_code: str | None,
        duration_ms: int,
        full_result_length: int | None = None,
        truncated: bool = False,
    ) -> None:
        """Записывает итог вызова и публикует события завершения с полной и усечённой длиной."""

        result_len = len(content)
        full_len = full_result_length if full_result_length is not None else result_len
        async with session_scope() as session:
            call = await session.get(AgentToolCall, call_id)
            if call is None:
                return
            call.status = status
            call.result = content
            call.is_error = is_error
            call.error_code = error_code
            call.duration_ms = duration_ms
            call.finished_at = datetime.now(UTC)
            await session.flush()
            await publish(
                session,
                event_type=TOOL_CALL_COMPLETED,
                payload={
                    "entity_id": str(call.id),
                    "session_id": str(self._scope.session_id),
                    "turn_id": str(self._scope.turn_id),
                    "name": call.name,
                    "kind": call.kind,
                    "status": call.status,
                    "duration_ms": duration_ms,
                    "result_length": result_len,
                    "full_result_length": full_len,
                    "truncated": truncated,
                    "error_code": call.error_code,
                },
                idempotency_key=f"tool_call:{call.id}:completed",
                workspace_id=self._scope.workspace_id,
            )
            await append_event(
                session,
                session_id=self._scope.session_id,
                turn_id=self._scope.turn_id,
                type=STREAM_TOOL_CALL_COMPLETED,
                data=dict(
                    tool_call_completed_data(
                        tool_call_id=call.id,
                        turn_id=self._scope.turn_id,
                        name=call.name,
                        kind=call.kind,
                        status=call.status,
                        duration_ms=duration_ms,
                        result_length=result_len,
                        full_result_length=full_len,
                        truncated=truncated,
                        error_code=call.error_code,
                    )
                ),
            )

    async def _redact_text(self, content: str) -> str:
        """Точное маскирование секретов текущего проекта + многострочная шаблонная редакция."""

        masked = mask_secrets(content, await self._project_secrets())
        return str(redact(masked))

    async def _sanitize_and_truncate(
        self, content: str, *, call_id: uuid.UUID, preserve_tail: bool
    ) -> tuple[str, int, bool]:
        """Редактирует секреты, при превышении лимита выгружает полный вывод и явно усекает."""

        cleaned = await self._redact_text(content)
        full_length = len(cleaned)
        max_bytes = self._settings.tool_result_max_bytes
        if len(cleaned.encode("utf-8")) <= max_bytes:
            return cleaned, full_length, False

        spill_ref = self._spill_output(cleaned, call_id=call_id)
        truncated_text, _was_cut = truncate_result_explicit(
            cleaned,
            max_bytes,
            preserve_tail=preserve_tail,
            spill_ref=spill_ref,
        )
        return truncated_text, full_length, True

    def _spill_output(self, redacted_content: str, *, call_id: uuid.UUID) -> str | None:
        """Сохраняет полный отредактированный вывод в ограниченный spill-файл на диске."""

        try:
            spill_dir = (
                Path(self._settings.sandbox_root).resolve() / "spills" / str(self._scope.turn_id)
            )
            spill_dir.mkdir(parents=True, exist_ok=True)
            target = spill_dir / f"{call_id}.log"
            encoded = redacted_content.encode("utf-8")[:_MAX_SPILL_BYTES]
            target.write_bytes(encoded)
            return f"spill://{self._scope.turn_id}/{call_id}.log"
        except OSError:
            return None

    async def _project_secrets(self) -> tuple[str, ...]:
        """Секреты текущего проекта (кэш на ход; провайдеры workspace не расшифровываются)."""

        if self._secrets is None:
            async with session_scope() as session:
                self._secrets = await collect_project_secrets(
                    session,
                    workspace_id=self._scope.workspace_id,
                    project_id=self._scope.project_id,
                )
        return self._secrets


def catalog_specs() -> tuple[ToolSpec, ...]:
    """Спецификации встроенных тулзов из зарегистрированных `ToolProvider` (v2, D7)."""

    specs = registered_tool_specs()
    if specs:
        return specs
    from app.tools.catalog import CORE_BUILTIN_SPECS

    return CORE_BUILTIN_SPECS


async def cancel_open_tool_calls(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    turn_id: uuid.UUID,
    session_id: uuid.UUID | None = None,
    now: datetime | None = None,
) -> int:
    """Переводит открытые вызовы хода в `cancelled` (D2, D17)."""

    owner = session_id
    if owner is None:
        owner = await session.scalar(select(AgentTurn.session_id).where(AgentTurn.id == turn_id))
    conditions = [
        AgentToolCall.turn_id == turn_id,
        AgentToolCall.status.in_((TOOL_CALL_QUEUED, TOOL_CALL_PENDING_APPROVAL, TOOL_CALL_RUNNING)),
    ]
    if owner is not None:
        conditions.append(AgentToolCall.session_id == owner)
    result = await session.execute(select(AgentToolCall).where(*conditions))
    calls = list(result.scalars().all())
    moment = now or datetime.now(UTC)
    for call in calls:
        call.status = TOOL_CALL_CANCELLED
        call.finished_at = moment
        await session.flush()
        await publish(
            session,
            event_type=TOOL_CALL_COMPLETED,
            payload={
                "entity_id": str(call.id),
                "session_id": str(call.session_id),
                "turn_id": str(call.turn_id),
                "name": call.name,
                "kind": call.kind,
                "status": TOOL_CALL_CANCELLED,
                "duration_ms": call.duration_ms,
                "result_length": len(call.result or ""),
                "full_result_length": len(call.result or ""),
                "truncated": False,
                "error_code": call.error_code,
            },
            idempotency_key=f"tool_call:{call.id}:completed",
            workspace_id=workspace_id,
        )
        await append_event(
            session,
            session_id=call.session_id,
            turn_id=call.turn_id,
            type=STREAM_TOOL_CALL_COMPLETED,
            data=dict(
                tool_call_completed_data(
                    tool_call_id=call.id,
                    turn_id=call.turn_id,
                    name=call.name,
                    kind=call.kind,
                    status=TOOL_CALL_CANCELLED,
                    duration_ms=call.duration_ms,
                    result_length=len(call.result or ""),
                    full_result_length=len(call.result or ""),
                    truncated=False,
                    error_code=call.error_code,
                )
            ),
        )
    return len(calls)


async def collect_project_secrets(
    session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> tuple[str, ...]:
    """Секреты ТОЛЬКО текущего проекта: токен/webhook репозитория и секреты его MCP (v2, D7).

    Ключи всех `ModelProvider` workspace больше не расшифровываются массово на каждом вызове:
    ключи провайдеров, Bearer/Basic/API-токены и PEM-блоки надёжно закрываются многострочной
    редакцией `app.core.redaction.redact()`.
    """

    from app.tools.mcp.service import list_servers, server_env, server_headers
    from app.tools.sandbox.git import repository_aad, webhook_secret_aad

    _ = workspace_id
    values: list[str] = []
    repository = (
        await session.execute(
            select(ProjectRepository).where(ProjectRepository.project_id == project_id)
        )
    ).scalar_one_or_none()
    if repository is not None:
        if repository.encrypted_token:
            values.append(_decrypt(repository.encrypted_token, repository_aad(repository.id)))
        if repository.webhook_secret_encrypted:
            values.append(
                _decrypt(
                    repository.webhook_secret_encrypted,
                    webhook_secret_aad(repository.id),
                )
            )
    for server in await list_servers(session, project_id=project_id):
        with contextlib.suppress(Exception):
            values.extend(server_headers(server).values())
        with contextlib.suppress(Exception):
            values.extend(server_env(server).values())
    return tuple(value for value in values if value and len(value) >= _MIN_SECRET_LENGTH)


def _decrypt(envelope: str, aad: str) -> str:
    """Расшифровывает секрет; при неудаче значение неизвестно и не маскируется."""

    from app.core.crypto import decrypt_secret

    try:
        return decrypt_secret(envelope, aad=aad)
    except Exception as exc:
        log.warning("tool.secret_unavailable", error=type(exc).__name__)
        return ""


def _redact_arguments(arguments: dict[str, Any], secrets: tuple[str, ...]) -> dict[str, Any]:
    """Редактирует секреты проекта и шаблоны секретов в отображаемой копии аргументов."""

    def _walk(value: Any) -> Any:
        if isinstance(value, str):
            return str(redact(mask_secrets(value, secrets)))
        if isinstance(value, dict):
            return {k: _walk(v) for k, v in value.items()}
        if isinstance(value, list):
            return [_walk(item) for item in value]
        return value

    redacted = redact(arguments)
    walked = _walk(redacted)
    return walked if isinstance(walked, dict) else {}


def mask_secrets(content: str, secrets: tuple[str, ...]) -> str:
    """Маскирует точные значения секретов текущего проекта в тексте результата."""

    masked = content
    for secret in secrets:
        if len(secret) >= _MIN_SECRET_LENGTH:
            masked = masked.replace(secret, MASK)
    return masked


def truncate_result(
    content: str,
    max_bytes: int,
    *,
    preserve_tail: bool = False,
    spill_ref: str | None = None,
) -> str:
    """Обрезает результат до лимита размера с явным маркером усечения (v2, D7)."""

    text, _ = truncate_result_explicit(
        content,
        max_bytes,
        preserve_tail=preserve_tail,
        spill_ref=spill_ref,
    )
    return text


def truncate_result_explicit(
    content: str,
    max_bytes: int,
    *,
    preserve_tail: bool = False,
    spill_ref: str | None = None,
) -> tuple[str, bool]:
    """Явно усекает вывод с маркером пропуска (и head+tail для команд) и ссылкой на spill."""

    if max_bytes < 1:
        return "", bool(content)
    data = content.encode("utf-8")
    total_bytes = len(data)
    if total_bytes <= max_bytes:
        return content, False

    ref_suffix = f"; full={spill_ref}" if spill_ref else ""
    if preserve_tail and max_bytes >= 80:
        # Оставляем запас под маркер и режем 40% начала + 60% хвоста с сохранением трейсбеков.
        marker_reserve = min(max_bytes // 2, 96 + len(ref_suffix.encode("utf-8")))
        content_budget = max(16, max_bytes - marker_reserve)
        rendered, _cut, omitted = truncate_head_tail(data, content_budget)
        if spill_ref:
            rendered = rendered.replace(
                f"[... omitted {omitted} bytes ...]",
                f"[... truncated: omitted {omitted} bytes{ref_suffix} ...]",
                1,
            )
        else:
            rendered = rendered.replace(
                f"[... omitted {omitted} bytes ...]",
                f"[... truncated: omitted {omitted} bytes ...]",
                1,
            )
        return rendered, True

    short_marker = f"\n[... truncated: omitted {total_bytes} bytes{ref_suffix} ...]"
    marker_bytes = short_marker.encode("utf-8")
    if len(marker_bytes) >= max_bytes:
        compact = f"[... truncated {total_bytes}B ...]"
        compact_bytes = compact.encode("utf-8")
        if len(compact_bytes) <= max_bytes:
            return compact, True
        return data[:max_bytes].decode("utf-8", errors="ignore"), True

    prefix_budget = max_bytes - len(marker_bytes)
    prefix = data[:prefix_budget].decode("utf-8", errors="ignore")
    omitted = max(0, total_bytes - len(prefix.encode("utf-8")))
    final_marker = f"\n[... truncated: omitted {omitted} bytes{ref_suffix} ...]"
    # Если итоговый маркер на 1-2 байта короче/длиннее, переподгоняем срез.
    overflow = len(prefix.encode("utf-8")) + len(final_marker.encode("utf-8")) - max_bytes
    if overflow > 0:
        prefix = data[: max(0, prefix_budget - overflow)].decode("utf-8", errors="ignore")
    return f"{prefix}{final_marker}", True


def validate_arguments(arguments: Any, schema: dict[str, Any]) -> str | None:
    """Проверяет аргументы тулза через `jsonschema.Draft202012Validator` (v2, D7).

    Возвращает список ВСЕХ ошибок валидации в одном сообщении или None, если аргументы валидны.
    """

    if not isinstance(arguments, dict):
        return "аргументы должны быть JSON-объектом"
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    errors = sorted(
        validator.iter_errors(arguments),
        key=lambda err: ([str(p) for p in err.absolute_path], err.message),
    )
    if not errors:
        return None
    formatted: list[str] = []
    for err in errors:
        path = ".".join(str(part) for part in err.absolute_path)
        if path:
            formatted.append(f"{path}: {err.message}")
        else:
            formatted.append(err.message)
    return "; ".join(formatted)
