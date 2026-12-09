"""Исполнитель вызовов тулзов хода: политика, подтверждение, запись и события (D2, D3).

Исполнитель собирается на ход: он держит реестр хода и сервисы (песочница, git, MCP,
саб-агенты), поэтому подтверждение и ограничения одинаковы для всех вызовов хода (D1).

Порядок вызова: режим тулза, проверка аргументов, запись вызова, при необходимости
подтверждение человека, исполнение, редакция и обрезка результата, запись итога и
события. Аргументы и результат не попадают в журнал событий: там только
идентификаторы, имя тулза, статус, длительность и длина результата (D10, D11).
"""

from __future__ import annotations

import re
import time
import uuid
from datetime import UTC, datetime
from importlib import import_module
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.messages import next_session_seq
from app.agent.models import (
    STREAM_TOOL_CALL_COMPLETED,
    STREAM_TOOL_CALL_STARTED,
    AgentTurn,
    ModelProvider,
)
from app.agent.providers import provider_api_key
from app.agent.stream import append_event, tool_call_completed_data, tool_call_started_data
from app.core.config import Settings, get_settings
from app.core.db import session_scope
from app.core.errors import ServiceUnavailableError
from app.core.logging import get_logger
from app.core.redaction import MASK, redact
from app.events.publisher import publish
from app.observability.metrics import record_tool_call, tool_metric_label
from app.observability.tracing import start_span
from app.office.approvals import (
    cancel_pending_approvals,
    create_approval,
    wait_for_decision,
)
from app.tools import policy
from app.tools.contracts import (
    APPROVAL_DENIED,
    TOOL_CALL_CANCELLED,
    TOOL_CALL_DENIED,
    TOOL_CALL_FAILED,
    TOOL_CALL_PENDING_APPROVAL,
    TOOL_CALL_RUNNING,
    TOOL_CALL_SUCCEEDED,
    TOOL_KIND_BUILTIN,
    TOOL_MODE_APPROVAL_REQUIRED,
    TOOL_MODE_DISABLED,
    ApprovalExpired,
    ToolBinding,
    ToolCallRequest,
    ToolCancelled,
    ToolOutcome,
    ToolResult,
    ToolRunContext,
    ToolServices,
    ToolSpec,
    TurnFatalToolError,
    TurnToolScope,
)
from app.tools.events import TOOL_CALL_COMPLETED, TOOL_CALL_STARTED
from app.tools.models import AgentToolCall, ProjectRepository

log = get_logger(__name__)

# Коды ошибок вызова тулза: модель получает их в результате (D3).
ERROR_TOOL_NOT_FOUND = "tool_not_found"
ERROR_TOOL_DISABLED = "tool_disabled"
ERROR_INVALID_ARGUMENTS = "invalid_arguments"
ERROR_APPROVAL_DENIED = "approval_denied"
ERROR_APPROVAL_TIMEOUT = "approval_timeout"
ERROR_TOOL_FAILED = "tool_failed"

# Имена, под которыми каталог слоя может отдавать список спецификаций (D3).
_CATALOG_ATTRIBUTES = ("BUILTIN_SPECS", "BUILTIN_TOOL_SPECS", "SPECS")
_CATALOG_FUNCTIONS = ("builtin_specs", "catalog_specs", "all_specs")

# Минимальная длина секрета, который маскируется в результате: короткие значения
# совпадают с обычными словами и испортили бы текст.
_MIN_SECRET_LENGTH = 4


class TurnToolExecutor:
    """Исполнитель вызовов тулзов одного хода.

    Записи вызовов, запросы подтверждения и события пишутся в отдельных транзакциях:
    ход исполняется вне транзакции запроса, а каждое изменение состояния публикует
    событие в той же транзакции, что и запись (D2, D10).
    """

    def __init__(
        self,
        *,
        scope: TurnToolScope,
        services: ToolServices | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._scope = scope
        self._services = services if services is not None else ToolServices()
        self._settings = settings if settings is not None else get_settings()
        self._secrets: tuple[str, ...] | None = None
        self._closed = False

    @property
    def scope(self) -> TurnToolScope:
        """Область хода: проект, сессия, ход, реестр и дедлайн."""

        return self._scope

    async def execute(self, request: ToolCallRequest) -> ToolOutcome:
        """Исполняет вызов тулза и возвращает его итог (D2, D3).

        Ошибка тулза — не отказ хода: модель получает результат с ошибкой, а ход
        продолжается. Отказ хода означают только истечение срока подтверждения и
        отмена хода.
        """

        binding = self._scope.registry.get(request.name)
        if binding is None:
            return await self._record_rejected(
                request,
                kind=TOOL_KIND_BUILTIN,
                error_code=ERROR_TOOL_NOT_FOUND,
                message=f"Тулз {request.name} не найден в реестре хода",
            )
        mode = await self._effective_mode(binding.spec)
        if mode == TOOL_MODE_DISABLED:
            return await self._record_rejected(
                request,
                kind=binding.kind,
                error_code=ERROR_TOOL_DISABLED,
                message=f"Тулз {request.name} отключён в проекте",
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
        call_id = await self._start_call(
            request=request,
            binding=binding,
            approval_required=mode == TOOL_MODE_APPROVAL_REQUIRED,
        )
        if mode == TOOL_MODE_APPROVAL_REQUIRED:
            rejected = await self._await_approval(request=request, binding=binding, call_id=call_id)
            if rejected is not None:
                return rejected
        return await self._invoke(request=request, binding=binding, call_id=call_id)

    async def aclose(self) -> None:
        """Освобождает ресурсы хода: открытые вызовы и запросы отменяются (D1, D4)."""

        if self._closed:
            return
        self._closed = True
        async with session_scope() as session:
            await cancel_pending_approvals(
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

    async def _effective_mode(self, spec: ToolSpec) -> str:
        """Эффективный режим тулза для проекта: переопределение или режим каталога (D3)."""

        async with session_scope() as session:
            return await policy.effective_mode(
                session, project_id=self._scope.project_id, spec=spec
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
        """Записывает вызов, который не был исполнен: тулз неизвестен, отключён или
        аргументы не проходят схему (D3)."""

        call_id = await self._create_call(
            request=request, kind=kind, status=TOOL_CALL_RUNNING, mcp_server_id=mcp_server_id
        )
        content = await self._sanitize(message)
        await self._finish_call(
            call_id=call_id,
            request=request,
            kind=kind,
            status=TOOL_CALL_FAILED,
            content=content,
            is_error=True,
            error_code=error_code,
            duration_ms=0,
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
        )

    async def _create_call(
        self,
        *,
        request: ToolCallRequest,
        kind: str,
        status: str,
        mcp_server_id: uuid.UUID | None = None,
    ) -> uuid.UUID:
        """Создаёт запись вызова и публикует событие начала (D2, D10).

        Связь вызова с MCP-сервером нужна ответу API о вызовах сессии (D14).
        """

        async with session_scope() as session:
            redacted_args = redact(request.arguments)
            call = AgentToolCall(
                session_id=self._scope.session_id,
                turn_id=self._scope.turn_id,
                seq=await next_session_seq(session, session_id=self._scope.session_id),
                iteration=request.iteration,
                position=request.position,
                name=request.name,
                kind=kind,
                arguments=request.arguments,
                arguments_redacted=redacted_args if isinstance(redacted_args, dict) else {},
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
        """Записывает начало вызова тулза (D2)."""

        status = TOOL_CALL_PENDING_APPROVAL if approval_required else TOOL_CALL_RUNNING
        return await self._create_call(
            request=request,
            kind=binding.kind,
            status=status,
            mcp_server_id=binding.mcp_server_id,
        )

    async def _await_approval(
        self, *, request: ToolCallRequest, binding: ToolBinding, call_id: uuid.UUID
    ) -> ToolOutcome | None:
        """Создаёт запрос подтверждения и ждёт решения человека (D4).

        None — решение подтверждающее, вызов исполняется. Отказ возвращается
        результатом с ошибкой `approval_denied`, истечение срока и отмена хода
        поднимают исключение: ход отказывает или отменяется.
        """

        async with session_scope() as session:
            approval = await create_approval(
                session,
                workspace_id=self._scope.workspace_id,
                session_id=self._scope.session_id,
                turn_id=self._scope.turn_id,
                tool_call_id=call_id,
                tool_name=request.name,
                arguments=request.arguments,
                deadline=self._scope.deadline,
            )
            call = await session.get(AgentToolCall, call_id)
            if call is not None:
                call.approval_id = approval.id
                await session.flush()
        try:
            decision = await wait_for_decision(
                approval_id=approval.id,
                turn_id=self._scope.turn_id,
                workspace_id=self._scope.workspace_id,
                poll_seconds=self._settings.agent_approval_poll_seconds,
            )
        except ApprovalExpired:
            await self._finish_call(
                call_id=call_id,
                request=request,
                kind=binding.kind,
                status=TOOL_CALL_FAILED,
                content="Срок ожидания подтверждения истёк",
                is_error=True,
                error_code=ERROR_APPROVAL_TIMEOUT,
                duration_ms=0,
            )
            raise
        except ToolCancelled:
            await self._finish_call(
                call_id=call_id,
                request=request,
                kind=binding.kind,
                status=TOOL_CALL_CANCELLED,
                content="Вызов отменён вместе с ходом",
                is_error=True,
                error_code=None,
                duration_ms=0,
            )
            raise
        if decision.status == APPROVAL_DENIED:
            comment = decision.comment or "Вызов отклонён человеком"
            content = await self._sanitize(comment)
            await self._finish_call(
                call_id=call_id,
                request=request,
                kind=binding.kind,
                status=TOOL_CALL_DENIED,
                content=content,
                is_error=True,
                error_code=ERROR_APPROVAL_DENIED,
                duration_ms=0,
            )
            record_tool_call(
                tool=request.name,
                kind=binding.kind,
                result=TOOL_CALL_DENIED,
                duration=0.0,
            )
            return ToolOutcome(
                tool_call_id=call_id,
                name=request.name,
                status=TOOL_CALL_DENIED,
                content=content,
                is_error=True,
                error_code=ERROR_APPROVAL_DENIED,
                duration_ms=0,
                approval_id=approval.id,
                mcp_server_id=binding.mcp_server_id,
            )
        return None

    async def _invoke(
        self, *, request: ToolCallRequest, binding: ToolBinding, call_id: uuid.UUID
    ) -> ToolOutcome:
        """Исполняет тулз и записывает результат (D2, D3)."""

        ctx = ToolRunContext(
            workspace_id=self._scope.workspace_id,
            project_id=self._scope.project_id,
            session_id=self._scope.session_id,
            turn_id=self._scope.turn_id,
            tool_call_id=call_id,
            services=self._services,
            deadline=self._scope.deadline,
        )
        started = time.monotonic()
        try:
            # Спан вызова: служебное имя тулза и вид, без аргументов и
            # результата; имена MCP-серверов и их тулзов не раскрываются (D12).
            with start_span(
                "tool.call",
                attributes={
                    "tool": tool_metric_label(tool=request.name, kind=binding.kind),
                    "kind": binding.kind,
                },
            ):
                result = await self._call_tool(binding, request.arguments, ctx)
        except ToolCancelled:
            # Отмена хода — не ошибка тулза: запись вызова получает статус
            # `cancelled`, а отмена поднимается дальше (D2).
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
            # Срок ожидания человека истёк: вызов записан как неуспешный, а ход отказывает
            # с кодом причины ошибки (D4, D5).
            duration_ms = int((time.monotonic() - started) * 1000)
            await self._finish_call(
                call_id=call_id,
                request=request,
                kind=binding.kind,
                status=TOOL_CALL_FAILED,
                content=await self._sanitize(exc.message),
                is_error=True,
                error_code=exc.call_error_code,
                duration_ms=duration_ms,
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
        content = await self._sanitize(result.content)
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
        )

    async def _call_tool(
        self, binding: ToolBinding, arguments: dict[str, Any], ctx: ToolRunContext
    ) -> ToolResult:
        """Вызывает встроенный тулз или тулз MCP-сервера (D3, D8)."""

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
    ) -> None:
        """Записывает итог вызова и публикует событие завершения (D2, D10)."""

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
                    "result_length": len(call.result or ""),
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
                        result_length=len(call.result or ""),
                        error_code=call.error_code,
                    )
                ),
            )

    async def _sanitize(self, content: str) -> str:
        """Редакция секретов и обрезка результата до лимита (D2, D10)."""

        masked = mask_secrets(content, await self._project_secrets())
        return truncate_result(masked, self._settings.tool_result_max_bytes)

    async def _project_secrets(self) -> tuple[str, ...]:
        """Секреты проекта: токен репозитория, значения MCP и ключи провайдеров."""

        if self._secrets is None:
            async with session_scope() as session:
                self._secrets = await collect_project_secrets(
                    session,
                    workspace_id=self._scope.workspace_id,
                    project_id=self._scope.project_id,
                )
        return self._secrets


def catalog_specs() -> tuple[ToolSpec, ...]:
    """Спецификации встроенных тулзов из каталога слоя (D3).

    Каталог задаётся кодом и живёт в `app.tools.catalog`: список спецификаций
    импортируется оттуда, чтобы маршруты и исполнитель видели один набор тулзов.
    """

    try:
        module = import_module("app.tools.catalog")
    except ModuleNotFoundError as exc:
        raise ServiceUnavailableError(
            "Каталог тулзов недоступен: модуль app.tools.catalog не собран"
        ) from exc
    for name in _CATALOG_ATTRIBUTES:
        value = getattr(module, name, None)
        if isinstance(value, (tuple, list)):
            return tuple(value)
        if isinstance(value, dict):
            return tuple(value.values())
    for name in _CATALOG_FUNCTIONS:
        function = getattr(module, name, None)
        if callable(function):
            return tuple(function())
    raise ServiceUnavailableError("Каталог тулзов недоступен: не найден список спецификаций")


async def cancel_open_tool_calls(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    turn_id: uuid.UUID,
    session_id: uuid.UUID | None = None,
    now: datetime | None = None,
) -> int:
    """Переводит открытые вызовы хода в `cancelled` (D2, D17).

    Вызов в статусе `pending_approval` или `running` при завершении хода не может
    остаться открытым: он получает событие завершения и терминальный статус.

    Отбор идёт по ходу и сессии: дочерний ход саб-агента делит идентификатор хода
    с родителем, и отмена по одному ходу не должна трогать вызовы другой сессии.
    Сессия хода известна из строки хода, если не задана явно.
    """

    owner = session_id
    if owner is None:
        owner = await session.scalar(select(AgentTurn.session_id).where(AgentTurn.id == turn_id))
    conditions = [
        AgentToolCall.turn_id == turn_id,
        AgentToolCall.status.in_((TOOL_CALL_PENDING_APPROVAL, TOOL_CALL_RUNNING)),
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
                    error_code=call.error_code,
                )
            ),
        )
    return len(calls)


async def collect_project_secrets(
    session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> tuple[str, ...]:
    """Открытые значения секретов проекта и workspace (D8, D10).

    Значения нужны только для маскирования результата тулза: расшифровка секретов
    происходит по требованию и не переживает запрос.
    """

    from app.tools.mcp.service import list_servers, server_env, server_headers
    from app.tools.sandbox.git import repository_aad

    values: list[str] = []
    repository = (
        await session.execute(
            select(ProjectRepository).where(ProjectRepository.project_id == project_id)
        )
    ).scalar_one_or_none()
    if repository is not None and repository.encrypted_token:
        values.append(_decrypt(repository.encrypted_token, repository_aad(repository.id)))
    for server in await list_servers(session, project_id=project_id):
        values.extend(server_headers(server).values())
        values.extend(server_env(server).values())
    providers = (
        (
            await session.execute(
                select(ModelProvider).where(ModelProvider.workspace_id == workspace_id)
            )
        )
        .scalars()
        .all()
    )
    for provider in providers:
        try:
            values.append(provider_api_key(provider))
        except Exception as exc:  # ключ не расшифрован: маскировать нечего
            log.warning(
                "tool.provider_secret_unavailable",
                provider_id=str(provider.id),
                error=type(exc).__name__,
            )
    return tuple(value for value in values if value)


def _decrypt(envelope: str, aad: str) -> str:
    """Расшифровывает секрет; при неудаче значение неизвестно и не маскируется."""

    from app.core.crypto import decrypt_secret

    try:
        return decrypt_secret(envelope, aad=aad)
    except Exception as exc:  # неверный мастер-ключ не должен ронять вызов
        log.warning("tool.secret_unavailable", error=type(exc).__name__)
        return ""


def mask_secrets(content: str, secrets: tuple[str, ...]) -> str:
    """Маскирует значения секретов в тексте результата (D2, D10)."""

    masked = content
    for secret in secrets:
        if len(secret) >= _MIN_SECRET_LENGTH:
            masked = masked.replace(secret, MASK)
    return masked


def truncate_result(content: str, max_bytes: int) -> str:
    """Обрезает результат до лимита размера (D2)."""

    data = content.encode("utf-8")
    if len(data) <= max_bytes:
        return content
    return data[:max_bytes].decode("utf-8", errors="ignore")


def validate_arguments(arguments: dict[str, Any], schema: dict[str, Any]) -> str | None:
    """Проверяет аргументы по схеме параметров тулза (D3).

    Возвращает описание первой проблемы или None, если аргументы подходят.
    Поддерживается подмножество JSON Schema, достаточное для встроенных тулзов:
    тип, обязательные свойства, дополнительные свойства, enum, границы, длины и
    списки.
    """

    problem = _check(arguments, schema, path="")
    return problem


def _check(value: Any, schema: dict[str, Any], *, path: str) -> str | None:
    expected = schema.get("type")
    if isinstance(expected, str) and not _matches_type(value, expected):
        return f"{_label(path)} ожидается тип {expected}"
    if isinstance(expected, list):
        if not any(_matches_type(value, str(item)) for item in expected):
            return f"{_label(path)} ожидается один из типов {', '.join(str(i) for i in expected)}"
    if "enum" in schema and value not in schema["enum"]:
        return f"{_label(path)} ожидается одно из значений {schema['enum']}"
    if isinstance(value, dict):
        problem = _check_object(value, schema, path=path)
        if problem is not None:
            return problem
    if isinstance(value, list):
        problem = _check_array(value, schema, path=path)
        if problem is not None:
            return problem
    if isinstance(value, str):
        problem = _check_string(value, schema, path=path)
        if problem is not None:
            return problem
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        problem = _check_number(value, schema, path=path)
        if problem is not None:
            return problem
    return None


def _check_object(value: dict[str, Any], schema: dict[str, Any], *, path: str) -> str | None:
    properties = schema.get("properties")
    required = schema.get("required")
    if isinstance(required, list):
        for name in required:
            if name not in value:
                return f"{_label(path)} отсутствует обязательный параметр {name}"
    if isinstance(properties, dict):
        for name, sub_schema in properties.items():
            if name in value and isinstance(sub_schema, dict):
                problem = _check(value[name], sub_schema, path=f"{path}.{name}")
                if problem is not None:
                    return problem
    if schema.get("additionalProperties") is False and isinstance(properties, dict):
        for name in value:
            if name not in properties:
                return f"{_label(path)} недопустимый параметр {name}"
    return None


def _check_array(value: list[Any], schema: dict[str, Any], *, path: str) -> str | None:
    minimum = schema.get("minItems")
    maximum = schema.get("maxItems")
    if isinstance(minimum, int) and len(value) < minimum:
        return f"{_label(path)} ожидается не меньше {minimum} элементов"
    if isinstance(maximum, int) and len(value) > maximum:
        return f"{_label(path)} ожидается не больше {maximum} элементов"
    items = schema.get("items")
    if isinstance(items, dict):
        for index, item in enumerate(value):
            problem = _check(item, items, path=f"{path}[{index}]")
            if problem is not None:
                return problem
    return None


def _check_string(value: str, schema: dict[str, Any], *, path: str) -> str | None:
    minimum = schema.get("minLength")
    maximum = schema.get("maxLength")
    if isinstance(minimum, int) and len(value) < minimum:
        return f"{_label(path)} ожидается не меньше {minimum} символов"
    if isinstance(maximum, int) and len(value) > maximum:
        return f"{_label(path)} ожидается не больше {maximum} символов"
    pattern = schema.get("pattern")
    if isinstance(pattern, str) and re.search(pattern, value) is None:
        return f"{_label(path)} не соответствует шаблону"
    return None


def _check_number(value: float, schema: dict[str, Any], *, path: str) -> str | None:
    minimum = schema.get("minimum")
    maximum = schema.get("maximum")
    if isinstance(minimum, (int, float)) and value < minimum:
        return f"{_label(path)} ожидается не меньше {minimum}"
    if isinstance(maximum, (int, float)) and value > maximum:
        return f"{_label(path)} ожидается не больше {maximum}"
    return None


def _matches_type(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return True


def _label(path: str) -> str:
    return f"Параметр {path.lstrip('.')}" if path else "Аргументы вызова"
