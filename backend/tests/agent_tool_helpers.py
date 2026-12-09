"""Фиктивный исполнитель вызовов тулзов для интеграционных тестов хода и саб-агентов.

Настоящий исполнитель `app/tools/executor.py` и песочница `app/tools/sandbox/`
пишутся параллельно, поэтому тесты хода используют подменённые реализации
протоколов из `app/tools/contracts.py`. Фиктивный исполнитель повторяет
наблюдаемое поведение production-исполнителя: записывает вызов в
`agent_tool_calls`, публикует события потока, ждёт решения человека по
подтверждению, проверяет отмену хода во время исполнения и закрывается вместе
с ходом.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from app.agent.adapters import ToolDefinition
from app.agent.messages import next_session_seq
from app.agent.models import STREAM_TOOL_CALL_COMPLETED, STREAM_TOOL_CALL_STARTED
from app.agent.stream import append_event, tool_call_completed_data, tool_call_started_data
from app.agent.turns import is_turn_cancelled
from app.core.db import session_scope
from app.office.approvals import create_approval
from app.office.models import Approval
from app.tools.contracts import (
    APPROVAL_DENIED,
    TOOL_CALL_CANCELLED,
    TOOL_CALL_FAILED,
    TOOL_CALL_PENDING_APPROVAL,
    TOOL_CALL_RUNNING,
    TOOL_CALL_SUCCEEDED,
    TOOL_KIND_BUILTIN,
    ApprovalExpired,
    BuiltinTool,
    ToolBinding,
    ToolCallRequest,
    ToolCancelled,
    ToolOutcome,
    ToolResult,
    ToolRunContext,
    ToolServices,
    ToolSpec,
    TurnToolScope,
)
from app.tools.models import AgentToolCall
from sqlalchemy import select

ERROR_TOOL_NOT_FOUND = "tool_not_found"
ERROR_APPROVAL_DENIED = "approval_denied"
ERROR_APPROVAL_TIMEOUT = "approval_timeout"
CANCELLED_CONTENT = "Вызов отменён вместе с ходом"


@dataclass(frozen=True, slots=True)
class FakeTool:
    """Фиктивный тулз: результат, задержка и признак обязательного подтверждения.

    `builtin` — встроенная реализация протокола: так в тестах работает настоящий
    тулз порождения саб-агента.
    """

    name: str
    description: str = "Фиктивный тулз для тестов"
    spec: ToolSpec | None = None
    builtin: BuiltinTool | None = None
    result: str = "результат тулза"
    is_error: bool = False
    error_code: str | None = None
    delay: float = 0.0
    requires_approval: bool = False
    kind: str = TOOL_KIND_BUILTIN

    def tool_spec(self) -> ToolSpec:
        """Спецификация тулза: заданная или собранная из имени."""

        if self.spec is not None:
            return self.spec
        return ToolSpec(
            name=self.name,
            description=self.description,
            parameters={"type": "object", "properties": {}},
            kind=self.kind,
        )


class FakeRegistry:
    """Реестр хода из фиктивных тулзов: описания для модели и поиск привязки."""

    def __init__(self, tools: Sequence[FakeTool]) -> None:
        self._tools = {tool.name: tool for tool in tools}

    @property
    def tools(self) -> tuple[FakeTool, ...]:
        return tuple(self._tools.values())

    def definitions(self) -> tuple[ToolDefinition, ...]:
        return tuple(
            ToolDefinition(
                name=tool.name,
                description=tool.description,
                parameters=tool.tool_spec().parameters,
            )
            for tool in self._tools.values()
        )

    def get(self, name: str) -> ToolBinding | None:
        tool = self._tools.get(name)
        if tool is None:
            return None

    async def _poll_test_approval(self, approval_id: uuid.UUID) -> Approval:
        """Тестовый цикл ожидания для фейкового исполнителя (без production polling)."""

        while True:
            async with session_scope() as session:
                if await is_turn_cancelled(session, self.scope.turn_id):
                    raise ToolCancelled("Ход отменён во время ожидания подтверждения")
                row = await session.get(Approval, approval_id)
                if row is None:
                    raise ToolCancelled("Запрос подтверждения удалён")
                if row.status == "expired" or (
                    row.status == "pending" and datetime.now(UTC) >= row.expires_at
                ):
                    raise ApprovalExpired("Срок ожидания подтверждения истёк")
                if row.status == "cancelled":
                    raise ToolCancelled("Запрос подтверждения отменён")
                if row.status in ("approved", "denied"):
                    session.expunge(row)
                    return row
            await asyncio.sleep(max(self.poll_seconds, 0.01))


@dataclass
class FakeSandbox:
    """Фиктивная песочница: общая для хода и его саб-агентов, останавливается с ходом."""

    ensured: int = 0
    stopped: bool = False
    stop_reason: str | None = None

    async def stop(self, reason: str) -> None:
        self.stopped = True
        self.stop_reason = reason


class FakeExecutor:
    """Фиктивный исполнитель вызовов: запись, подтверждение, результат, отмена."""

    def __init__(
        self,
        scope: TurnToolScope,
        *,
        tools: Sequence[FakeTool],
        sandbox: FakeSandbox | None = None,
        approval_timeout: int | None = None,
        poll_seconds: float = 0.05,
    ) -> None:
        self.scope = scope
        self.tools = {tool.name: tool for tool in tools}
        self.sandbox = sandbox
        self.approval_timeout = approval_timeout
        self.poll_seconds = poll_seconds
        self.closed = False

    async def execute(self, request: ToolCallRequest) -> ToolOutcome:
        """Исполняет вызов: неизвестный тулз, подтверждение, отмена и результат."""

        binding = self.scope.registry.get(request.name)
        if binding is None:
            return await self._record_rejected(
                request,
                error_code=ERROR_TOOL_NOT_FOUND,
                message=f"Тулз {request.name} не найден в реестре хода",
            )
        tool = self.tools.get(request.name)
        kind = binding.kind
        call_id = await self._create_call(request, kind=kind)
        if tool is not None and tool.requires_approval:
            rejected = await self._await_approval(request=request, call_id=call_id)
            if rejected is not None:
                return rejected
        started = time.monotonic()
        await self._wait(tool.delay if tool is not None else 0.0)
        if tool is not None and tool.builtin is not None:
            result = await tool.builtin.execute(request.arguments, self._context(call_id))
        elif tool is None:
            result = ToolResult(
                content=f"Тулз {request.name} не реализован",
                is_error=True,
                error_code="tool_failed",
            )
        else:
            result = ToolResult(
                content=tool.result,
                is_error=tool.is_error,
                error_code=tool.error_code,
            )
        duration_ms = int((time.monotonic() - started) * 1000)
        status = TOOL_CALL_FAILED if result.is_error else TOOL_CALL_SUCCEEDED
        await self._finish_call(
            call_id=call_id,
            request=request,
            kind=kind,
            status=status,
            content=result.content,
            is_error=result.is_error,
            error_code=result.error_code,
            duration_ms=duration_ms,
        )
        return ToolOutcome(
            tool_call_id=call_id,
            name=request.name,
            status=status,
            content=result.content,
            is_error=result.is_error,
            error_code=result.error_code,
            duration_ms=duration_ms,
        )

    async def aclose(self) -> None:
        """Закрывает исполнитель: открытые вызовы отменяются, песочница останавливается."""

        if self.closed:
            return
        self.closed = True
        await self._cancel_open_calls()
        if self.sandbox is not None:
            await self.sandbox.stop("turn_completed")

    def _context(self, call_id: uuid.UUID) -> ToolRunContext:
        return ToolRunContext(
            workspace_id=self.scope.workspace_id,
            project_id=self.scope.project_id,
            session_id=self.scope.session_id,
            turn_id=self.scope.turn_id,
            tool_call_id=call_id,
            services=ToolServices(),
            deadline=self.scope.deadline,
        )

    async def _create_call(self, request: ToolCallRequest, *, kind: str) -> uuid.UUID:
        """Записывает начало вызова и публикует событие потока."""

        async with session_scope() as session:
            call = AgentToolCall(
                session_id=self.scope.session_id,
                turn_id=self.scope.turn_id,
                seq=await next_session_seq(session, session_id=self.scope.session_id),
                iteration=request.iteration,
                position=request.position,
                name=request.name,
                kind=kind,
                arguments=request.arguments,
                status=TOOL_CALL_RUNNING,
                started_at=datetime.now(UTC),
            )
            session.add(call)
            await session.flush()
            await append_event(
                session,
                session_id=self.scope.session_id,
                turn_id=self.scope.turn_id,
                type=STREAM_TOOL_CALL_STARTED,
                data=dict(
                    tool_call_started_data(
                        tool_call_id=call.id,
                        turn_id=self.scope.turn_id,
                        name=call.name,
                        kind=call.kind,
                        iteration=call.iteration,
                        status=call.status,
                    )
                ),
            )
            return call.id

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
        """Записывает итог вызова и публикует событие завершения."""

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
            await append_event(
                session,
                session_id=self.scope.session_id,
                turn_id=self.scope.turn_id,
                type=STREAM_TOOL_CALL_COMPLETED,
                data=dict(
                    tool_call_completed_data(
                        tool_call_id=call.id,
                        turn_id=self.scope.turn_id,
                        name=call.name,
                        kind=call.kind,
                        status=call.status,
                        duration_ms=duration_ms,
                        result_length=len(content),
                        error_code=error_code,
                    )
                ),
            )

    async def _record_rejected(
        self, request: ToolCallRequest, *, error_code: str, message: str
    ) -> ToolOutcome:
        """Вызов, который не был исполнен: тулз неизвестен или отключён."""

        call_id = await self._create_call(request, kind=TOOL_KIND_BUILTIN)
        await self._finish_call(
            call_id=call_id,
            request=request,
            kind=TOOL_KIND_BUILTIN,
            status=TOOL_CALL_FAILED,
            content=message,
            is_error=True,
            error_code=error_code,
            duration_ms=0,
        )
        return ToolOutcome(
            tool_call_id=call_id,
            name=request.name,
            status=TOOL_CALL_FAILED,
            content=message,
            is_error=True,
            error_code=error_code,
            duration_ms=0,
        )

    async def _await_approval(
        self, *, request: ToolCallRequest, call_id: uuid.UUID
    ) -> ToolOutcome | None:
        """Ждёт решения человека: отказ возвращается результатом, срок и отмена — исключением."""

        async with session_scope() as session:
            approval = await create_approval(
                session,
                workspace_id=self.scope.workspace_id,
                session_id=self.scope.session_id,
                turn_id=self.scope.turn_id,
                tool_call_id=call_id,
                tool_name=request.name,
                arguments=request.arguments,
                deadline=self.scope.deadline,
                timeout_seconds=self.approval_timeout,
            )
            call = await session.get(AgentToolCall, call_id)
            if call is not None:
                call.approval_id = approval.id
                await session.flush()
        try:
            decision = await self._poll_test_approval(approval.id)
        except ApprovalExpired:
            await self._finish_call(
                call_id=call_id,
                request=request,
                kind=TOOL_KIND_BUILTIN,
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
                kind=TOOL_KIND_BUILTIN,
                status=TOOL_CALL_CANCELLED,
                content=CANCELLED_CONTENT,
                is_error=True,
                error_code=None,
                duration_ms=0,
            )
            raise
        if decision.status == APPROVAL_DENIED:
            content = decision.comment or "Вызов отклонён человеком"
            await self._finish_call(
                call_id=call_id,
                request=request,
                kind=TOOL_KIND_BUILTIN,
                status=TOOL_CALL_FAILED,
                content=content,
                is_error=True,
                error_code=ERROR_APPROVAL_DENIED,
                duration_ms=0,
            )
            return ToolOutcome(
                tool_call_id=call_id,
                name=request.name,
                status=TOOL_CALL_FAILED,
                content=content,
                is_error=True,
                error_code=ERROR_APPROVAL_DENIED,
                duration_ms=0,
                approval_id=approval.id,
            )
        return None

    async def _poll_test_approval(self, approval_id: uuid.UUID) -> Approval:
        """Тестовый цикл ожидания для фейкового исполнителя (без production polling)."""

        while True:
            async with session_scope() as session:
                if await is_turn_cancelled(session, self.scope.turn_id):
                    raise ToolCancelled("Ход отменён во время ожидания подтверждения")
                row = await session.get(Approval, approval_id)
                if row is None:
                    raise ToolCancelled("Запрос подтверждения удалён")
                if row.status == "expired" or (
                    row.status == "pending" and datetime.now(UTC) >= row.expires_at
                ):
                    raise ApprovalExpired("Срок ожидания подтверждения истёк")
                if row.status == "cancelled":
                    raise ToolCancelled("Запрос подтверждения отменён")
                if row.status in ("approved", "denied"):
                    session.expunge(row)
                    return row
            await asyncio.sleep(max(self.poll_seconds, 0.01))

    async def _wait(self, seconds: float) -> None:
        """Ждёт исполнение тулза и проверяет отмену хода во время ожидания."""

        if seconds <= 0:
            await self._check_cancelled()
            return
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            await asyncio.sleep(min(0.05, max(deadline - time.monotonic(), 0.0)))
            await self._check_cancelled()

    async def _check_cancelled(self) -> None:
        """Отмена хода останавливает исполнение вызова."""

        async with session_scope() as session:
            if await is_turn_cancelled(session, self.scope.turn_id):
                raise ToolCancelled("Ход отменён во время исполнения вызова")

    async def _cancel_open_calls(self) -> None:
        """Открытые вызовы хода переводятся в отмену при завершении хода."""

        async with session_scope() as session:
            result = await session.execute(
                select(AgentToolCall).where(
                    AgentToolCall.session_id == self.scope.session_id,
                    AgentToolCall.turn_id == self.scope.turn_id,
                    AgentToolCall.status.in_((TOOL_CALL_PENDING_APPROVAL, TOOL_CALL_RUNNING)),
                )
            )
            calls = list(result.scalars().all())
            for call in calls:
                call.status = TOOL_CALL_CANCELLED
                call.finished_at = datetime.now(UTC)


@dataclass(slots=True)
class FakeExecutorFactory:
    """Фабрика фиктивного исполнителя: набор тулзов общий для хода и его саб-агентов."""

    tools: Sequence[FakeTool]
    sandbox: FakeSandbox | None = None
    approval_timeout: int | None = None
    poll_seconds: float = 0.05
    executors: list[FakeExecutor] = field(default_factory=list)

    def __call__(self, scope: TurnToolScope) -> FakeExecutor:
        executor = FakeExecutor(
            scope,
            tools=self.tools,
            sandbox=self.sandbox,
            approval_timeout=self.approval_timeout,
            poll_seconds=self.poll_seconds,
        )
        self.executors.append(executor)
        return executor

    def registry(self) -> FakeRegistry:
        """Реестр хода по набору тулзов фабрики."""

        return FakeRegistry(self.tools)


__all__ = [
    "CANCELLED_CONTENT",
    "ERROR_APPROVAL_DENIED",
    "ERROR_APPROVAL_TIMEOUT",
    "ERROR_TOOL_NOT_FOUND",
    "FakeExecutor",
    "FakeExecutorFactory",
    "FakeRegistry",
    "FakeSandbox",
    "FakeTool",
]
