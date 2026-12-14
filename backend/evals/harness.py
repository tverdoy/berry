"""Данные eval-прогона: workspace, проект, цепочки моделей, чтение результата и очистка."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal

import app.worker.handlers  # noqa: F401 - импорт регистрирует обработчики задач
from app.agent.assignments import replace_chain
from app.agent.messages import add_message
from app.agent.models import (
    AgentMessage,
    AgentSession,
    AgentStreamEvent,
    AgentTurn,
    AgentUsage,
    ModelAssignment,
    ModelAssignmentTarget,
    ModelProvider,
    ProviderModel,
)
from app.agent.providers import create_model, create_provider
from app.agent.sessions import create_role_session, create_session
from app.agent.turns import send_message
from app.coo.models import Improvement
from app.core.db import session_scope
from app.events.models import Event, WorkspaceActivity
from app.identity.models import Project, User, Workspace
from app.office.approvals import decide_approval
from app.office.contracts import QUESTION_PENDING, STEP_RUNNING
from app.office.models import Approval, Question, Task, TaskStep
from app.office.questions import answer_question
from app.office.steps import start_human_step
from app.office.tasks import create_task
from app.tools.contracts import (
    APPROVAL_PENDING,
    MCP_TRANSPORT_HTTP,
    ExecResult,
    SandboxProcess,
    SandboxSpec,
)
from app.tools.mcp.service import create_server
from app.tools.models import AgentToolCall, ProjectToolPolicy, SandboxRun
from app.worker.models import Job
from app.worker.queue import AGENT_QUEUE, WORKFLOW_QUEUE, claim, run_claimed_job
from app.workflow.models import ExecutionRun, NodeExecution, WorkflowPlan, WorkflowVersion
from sqlalchemy import delete, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

# Секрет фиктивного MCP-сервера прогона: проверяется, что он не попадает в события.
EVAL_MCP_TOKEN = "eval-mcp-token"  # noqa: S105 - фиктивный секрет фикстуры, не настоящий
# Сколько раз решение человека ждёт появления запроса подтверждения.
DECISION_ATTEMPTS = 400
# Идентификатор воркера прогона: им исполняются задачи движка workflow в eval.
EVAL_WORKER_ID = "eval-workflow"


@dataclass(frozen=True, slots=True)
class ProviderProfile:
    """Провайдер прогона: фиктивный сервер или реальный API по ключам из окружения."""

    base_url: str
    api_key: str
    provider_type: str = "openai_compatible"
    model_id: str = "fake-gpt"
    fallback_model_id: str | None = None
    fake: bool = True
    # Адрес фиктивного MCP-сервера прогона: без него сценарии MCP пропускаются.
    mcp_url: str | None = None


@dataclass(frozen=True, slots=True)
class EvalModel:
    """Модель прогона: идентификатор у провайдера, флаги и цены."""

    model_id: str
    supports_streaming: bool = True
    supports_tools: bool = False
    context_window: int = 100_000
    max_output_tokens: int = 4096
    input_price: Decimal | None = None
    output_price: Decimal | None = None
    cached_price: Decimal | None = None


@dataclass(frozen=True, slots=True)
class EvalTurn:
    """Подготовленный ход: сессия, ход и задача очереди `agent`."""

    session_id: uuid.UUID
    turn_id: uuid.UUID
    job_id: uuid.UUID


class EvalSandboxDriver:
    """Драйвер песочницы прогона: контейнер не создаётся, вызовы фиксируются (D5)."""

    def __init__(self) -> None:
        self.started: list[SandboxSpec] = []
        self.stopped: list[str] = []
        self.commands: list[str] = []
        self.containers: list[str] = []

    async def start(self, spec: SandboxSpec) -> str:
        self.started.append(spec)
        name = f"berry-sandbox-{spec.run_id}"
        self.containers.append(name)
        return name

    async def exec(
        self,
        container_name: str,
        command: str,
        *,
        timeout_seconds: float,
        user: str | None = None,
        stdin: bytes | None = None,
    ) -> ExecResult:
        self.commands.append(command)
        return ExecResult(exit_code=0, stdout=f"вывод: {command}\n", duration_ms=1)

    async def spawn(
        self, container_name: str, command: str, *, user: str | None = None
    ) -> SandboxProcess:
        return SandboxProcess(
            container_name=container_name,
            command=command,
            started_at=datetime.now(UTC),
            pid=1,
        )

    async def stop(self, container_name: str) -> None:
        self.stopped.append(container_name)
        if container_name in self.containers:
            self.containers.remove(container_name)

    async def is_running(self, container_name: str) -> bool:
        return container_name in self.containers

    async def list_sandbox_containers(self) -> list[str]:
        return list(self.containers)


@dataclass(slots=True)
class Harness:
    """Создаёт данные прогона, читает результат хода и убирает за собой."""

    profile: ProviderProfile
    workspace_id: uuid.UUID | None = None
    project_id: uuid.UUID | None = None
    owner_id: uuid.UUID | None = None
    job_ids: list[uuid.UUID] = field(default_factory=list)

    def priced_model(self, model_id: str | None = None) -> EvalModel:
        """Модель с ценами: по ним проверяется расчёт стоимости."""

        return EvalModel(
            model_id=model_id or self.profile.model_id,
            input_price=Decimal("3"),
            output_price=Decimal("15"),
            cached_price=Decimal("0.3"),
        )

    async def setup(self) -> None:
        """Создаёт владельца, workspace и проект прогона."""

        async with session_scope() as session:
            owner = User(
                username=f"eval-{uuid.uuid4().hex[:8]}",
                password_hash="eval",  # noqa: S106 - фиктивный хеш владельца прогона
            )
            session.add(owner)
            await session.flush()
            workspace = Workspace(
                name="Eval",
                slug=f"eval-{uuid.uuid4().hex[:8]}",
                created_by=owner.id,
            )
            session.add(workspace)
            await session.flush()
            project = Project(workspace_id=workspace.id, name="Eval", visibility="workspace")
            session.add(project)
            await session.flush()
            self.workspace_id = workspace.id
            self.project_id = project.id
            self.owner_id = owner.id

    async def add_mcp_server(
        self,
        *,
        url: str,
        name: str,
        headers: Mapping[str, str] | None = None,
    ) -> uuid.UUID:
        """Регистрирует HTTP-сервер MCP проекта: секреты сохраняются в шифрованном виде (D8)."""

        if self.project_id is None:
            raise RuntimeError("Harness.setup() не вызван")
        async with session_scope() as session:
            server = await create_server(
                session,
                project_id=self.project_id,
                name=name,
                transport=MCP_TRANSPORT_HTTP,
                url=url,
                headers=headers,
            )
            return server.id

    async def tool_calls(self, session_id: uuid.UUID) -> list[AgentToolCall]:
        """Вызовы тулзов сессии по порядку."""

        async with session_scope() as session:
            result = await session.execute(
                select(AgentToolCall)
                .where(AgentToolCall.session_id == session_id)
                .order_by(AgentToolCall.seq)
            )
            return list(result.scalars().all())

    async def approvals(self, turn_id: uuid.UUID) -> list[Approval]:
        """Запросы подтверждения хода."""

        async with session_scope() as session:
            result = await session.execute(
                select(Approval).where(Approval.turn_id == turn_id).order_by(Approval.requested_at)
            )
            return list(result.scalars().all())

    async def sandbox_runs(self) -> list[SandboxRun]:
        """Песочницы сессий workspace прогона."""

        if self.workspace_id is None:
            raise RuntimeError("Harness.setup() не вызван")
        sessions = select(AgentSession.id).where(AgentSession.workspace_id == self.workspace_id)
        async with session_scope() as session:
            result = await session.execute(
                select(SandboxRun)
                .where(SandboxRun.session_id.in_(sessions))
                .order_by(SandboxRun.created_at)
            )
            return list(result.scalars().all())

    async def decide_pending(self, turn_id: uuid.UUID, decision: str) -> int:
        """Решение человека по ожидающему запросу хода: ждёт появления запроса (D4)."""

        if self.workspace_id is None or self.owner_id is None:
            raise RuntimeError("Harness.setup() не вызван")
        for _ in range(DECISION_ATTEMPTS):
            async with session_scope() as session:
                rows = list(
                    (
                        await session.execute(
                            select(Approval).where(
                                Approval.turn_id == turn_id,
                                Approval.status == APPROVAL_PENDING,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                for approval in rows:
                    await decide_approval(
                        session,
                        workspace_id=self.workspace_id,
                        approval=approval,
                        decision=decision,
                        decided_by=self.owner_id,
                    )
            if rows:
                return len(rows)
            await asyncio.sleep(0.05)
        raise AssertionError("Запрос подтверждения не появился")

    async def _create_models(
        self, session: AsyncSession, models: Sequence[EvalModel]
    ) -> list[uuid.UUID]:
        """Создаёт провайдеров и модели прогона и возвращает их идентификаторы."""

        if self.workspace_id is None:
            raise RuntimeError("Harness.setup() не вызван")
        model_ids: list[uuid.UUID] = []
        for spec in models:
            provider = await create_provider(
                session,
                workspace_id=self.workspace_id,
                name=f"Eval {uuid.uuid4().hex[:8]}",
                provider_type=self.profile.provider_type,
                base_url=self.profile.base_url,
                api_key=self.profile.api_key,
            )
            model = await create_model(
                session,
                provider=provider,
                model_id=spec.model_id,
                display_name=spec.model_id,
                context_window=spec.context_window,
                max_output_tokens=spec.max_output_tokens,
                supports_streaming=spec.supports_streaming,
                supports_tools=spec.supports_tools,
                input_price_per_million=spec.input_price,
                output_price_per_million=spec.output_price,
                cached_price_per_million=spec.cached_price,
            )
            model_ids.append(model.id)
        return model_ids

    async def _assign_models(self, session: AsyncSession, models: Sequence[EvalModel]) -> None:
        """Создаёт провайдеров и модели прогона и назначает цепочку workspace (D8)."""

        if self.workspace_id is None:
            raise RuntimeError("Harness.setup() не вызван")
        model_ids = await self._create_models(session, models)
        await replace_chain(
            session,
            workspace_id=self.workspace_id,
            project_id=None,
            model_ids=model_ids,
        )

    async def assign_models(self, models: Sequence[EvalModel]) -> None:
        """Назначает цепочку моделей workspace: без неё ход не создаётся.

        Сценарий, который готовит ход сам (например, анализ COO), назначает модели
        без готового хода ассистента.
        """

        if self.workspace_id is None:
            raise RuntimeError("Harness.setup() не вызван")
        async with session_scope() as session:
            await self._assign_models(session, models)

    async def assign_role_models(self, *, role_key: str, models: Sequence[EvalModel]) -> None:
        """Назначает цепочку моделей роли проекта: назначение роли важнее workspace (D8).

        У роли своя цепочка: сценарий хода ноды задаёт модель, назначенную роли.
        """

        if self.workspace_id is None or self.project_id is None:
            raise RuntimeError("Harness.setup() не вызван")
        async with session_scope() as session:
            model_ids = await self._create_models(session, models)
            await replace_chain(
                session,
                workspace_id=self.workspace_id,
                project_id=self.project_id,
                model_ids=model_ids,
                role_key=role_key,
            )

    async def prepare_turn(
        self,
        *,
        models: Sequence[EvalModel],
        content: str,
        history: Sequence[tuple[str, str]] = (),
        role_key: str | None = None,
    ) -> EvalTurn:
        """Создаёт провайдеров, модели, назначение, сессию и ход в очереди `agent`.

        `role_key` — роль офиса: ход идёт в сессии роли и получает набор тулзов роли.
        Без роли ход идёт в основной сессии ассистента с набором `ceo` (D4).
        """

        if self.workspace_id is None or self.project_id is None:
            raise RuntimeError("Harness.setup() не вызван")
        async with session_scope() as session:
            await self._assign_models(session, models)
            if role_key is None:
                agent_session = await create_session(
                    session,
                    workspace_id=self.workspace_id,
                    project_id=self.project_id,
                    created_by=None,
                )
            else:
                task = Task(
                    workspace_id=self.workspace_id,
                    project_id=self.project_id,
                    title="Задача прогона",
                    description="Задача сценария eval-прогона.",
                )
                session.add(task)
                await session.flush()
                agent_session = await create_role_session(
                    session,
                    workspace_id=self.workspace_id,
                    project_id=self.project_id,
                    role_key=role_key,
                    task_id=task.id,
                )
            for role, text in history:
                await add_message(session, agent_session=agent_session, role=role, content=text)
            result = await send_message(session, agent_session=agent_session, content=content)
            turn = result.turn
            if turn.job_id is None:
                raise RuntimeError("Ход создан без задачи в очереди")
            self.job_ids.append(turn.job_id)
            return EvalTurn(
                session_id=agent_session.id,
                turn_id=turn.id,
                job_id=turn.job_id,
            )

    async def prepare_step_turn(
        self,
        *,
        models: Sequence[EvalModel],
        role_key: str,
        content: str,
        title: str = "Задача прогона",
        description: str = "Задача сценария eval-прогона.",
    ) -> EvalTurn:
        """Готовит ход шага задачи в сессии роли: задача, шаг человека и запуск (D3, D4).

        Шаг создаётся и запускается сервисами офиса (`start_human_step` и `start_step`),
        поэтому у сессии роли есть задача и шаг, а сообщение-контекст собирает офис.
        `content` добавляется вторым сообщением пользователя: фиктивный провайдер берёт
        сценарий вызовов из последнего сообщения пользователя.
        """

        if self.workspace_id is None or self.project_id is None:
            raise RuntimeError("Harness.setup() не вызван")
        async with session_scope() as session:
            await self._assign_models(session, models)
            task = await create_task(
                session,
                workspace_id=self.workspace_id,
                project_id=self.project_id,
                title=title,
                description=description,
            )
            step = await start_human_step(
                session,
                workspace_id=self.workspace_id,
                task=task,
                role_key=role_key,
            )
            agent_session = await create_role_session(
                session,
                workspace_id=self.workspace_id,
                project_id=self.project_id,
                role_key=role_key,
                task_id=task.id,
                step_id=step.id,
            )
            send_result = await send_message(
                session,
                agent_session=agent_session,
                content=content,
            )
            step.session_id = agent_session.id
            step.turn_id = send_result.turn.id
            step.status = STEP_RUNNING
            step.started_at = datetime.now(UTC)
            await session.flush()
            if send_result.turn.job_id is None:
                raise RuntimeError("Ход создан без задачи в очереди")
            self.job_ids.append(send_result.turn.job_id)
            return EvalTurn(
                session_id=agent_session.id,
                turn_id=send_result.turn.id,
                job_id=send_result.turn.job_id,
            )

    async def send_turn(self, *, session_id: uuid.UUID, content: str) -> EvalTurn:
        """Ещё один ход в той же сессии: сообщение пользователя и задача в очереди `agent`."""

        async with session_scope() as session:
            agent_session = await session.get(AgentSession, session_id)
            if agent_session is None:
                raise RuntimeError(f"Сессия {session_id} не найдена")
            result = await send_message(session, agent_session=agent_session, content=content)
            turn = result.turn
            if turn.job_id is None:
                raise RuntimeError("Ход создан без задачи в очереди")
            self.job_ids.append(turn.job_id)
            return EvalTurn(
                session_id=agent_session.id,
                turn_id=turn.id,
                job_id=turn.job_id,
            )

    async def answer_pending(self, turn_id: uuid.UUID, answer: str) -> int:
        """Ответ человека на ожидающий вопрос хода: ждёт появления вопроса (D5)."""

        if self.workspace_id is None or self.owner_id is None:
            raise RuntimeError("Harness.setup() не вызван")
        for _ in range(DECISION_ATTEMPTS):
            async with session_scope() as session:
                rows = list(
                    (
                        await session.execute(
                            select(Question).where(
                                Question.turn_id == turn_id,
                                Question.status == QUESTION_PENDING,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                for question in rows:
                    await answer_question(
                        session,
                        question=question,
                        answer=answer,
                        answered_by=self.owner_id,
                    )
            if rows:
                return len(rows)
            await asyncio.sleep(0.05)
        raise AssertionError("Вопрос не появился")

    async def run_workflow_jobs(self, *, limit: int = 64) -> int:
        """Исполняет задачи движка workflow: в eval-прогоне нет воркера (D16).

        Задача workflow.advance продвигает прогон, а workflow.node исполняет ход
        ноды. Каждая задача доводит прогон до следующего ожидания человека.
        """

        processed = 0
        for _ in range(limit):
            job_id = await self._next_workflow_job()
            if job_id is None:
                break
            await run_claimed_job(job_id, worker_id=EVAL_WORKER_ID)
            processed += 1
        return processed

    async def _next_workflow_job(self) -> uuid.UUID | None:
        """Следующая задача движка workflow/агента в очереди (через штатный `claim` с lease)."""

        async with session_scope() as session:
            job = await claim(
                session,
                worker_id=EVAL_WORKER_ID,
                queues=(WORKFLOW_QUEUE, AGENT_QUEUE),
            )
            return job.id if job is not None else None

    async def tasks(self) -> list[Task]:
        """Задачи проекта прогона по порядку создания."""

        if self.project_id is None:
            raise RuntimeError("Harness.setup() не вызван")
        async with session_scope() as session:
            result = await session.execute(
                select(Task).where(Task.project_id == self.project_id).order_by(Task.created_at)
            )
            return list(result.scalars().all())

    async def steps(self, task_id: uuid.UUID) -> list[TaskStep]:
        """Шаги задачи по порядковому номеру."""

        async with session_scope() as session:
            result = await session.execute(
                select(TaskStep).where(TaskStep.task_id == task_id).order_by(TaskStep.seq)
            )
            return list(result.scalars().all())

    async def questions(self, turn_id: uuid.UUID) -> list[Question]:
        """Вопросы хода по порядку появления."""

        async with session_scope() as session:
            result = await session.execute(
                select(Question).where(Question.turn_id == turn_id).order_by(Question.asked_at)
            )
            return list(result.scalars().all())

    async def improvements(self) -> list[Improvement]:
        """Предложения улучшения проекта прогона по порядку создания."""

        if self.project_id is None:
            raise RuntimeError("Harness.setup() не вызван")
        async with session_scope() as session:
            result = await session.execute(
                select(Improvement)
                .where(Improvement.project_id == self.project_id)
                .order_by(Improvement.created_at)
            )
            return list(result.scalars().all())

    async def set_tool_policy(self, tool_name: str, mode: str) -> None:
        """Задаёт политику встроенного тулза для проекта прогона."""

        if self.project_id is None:
            raise RuntimeError("Harness.setup() не вызван")
        async with session_scope() as session:
            existing = (
                await session.execute(
                    select(ProjectToolPolicy).where(
                        ProjectToolPolicy.project_id == self.project_id,
                        ProjectToolPolicy.tool_name == tool_name,
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                existing.mode = mode
            else:
                session.add(
                    ProjectToolPolicy(
                        project_id=self.project_id,
                        tool_name=tool_name,
                        mode=mode,
                    )
                )

    async def workflow_runs(self, task_id: uuid.UUID) -> list[ExecutionRun]:
        """Прогоны задачи (`ExecutionRun`) по порядку создания."""

        async with session_scope() as session:
            result = await session.execute(
                select(ExecutionRun)
                .where(ExecutionRun.task_id == task_id)
                .order_by(ExecutionRun.created_at)
            )
            return list(result.scalars().all())

    async def node_attempts(self, run_id: uuid.UUID) -> list[NodeExecution]:
        """Попытки узлов прогона (`NodeExecution`) по порядку создания."""

        async with session_scope() as session:
            result = await session.execute(
                select(NodeExecution)
                .where(NodeExecution.run_id == run_id)
                .order_by(NodeExecution.created_at, NodeExecution.attempt)
            )
            return list(result.scalars().all())

    async def plan_versions(self, task_id: uuid.UUID) -> list[WorkflowVersion]:
        """Версии плана задачи: план и версия связаны через таблицу планов."""

        async with session_scope() as session:
            result = await session.execute(
                select(WorkflowVersion)
                .join(WorkflowPlan, WorkflowPlan.id == WorkflowVersion.plan_id)
                .where(WorkflowPlan.task_id == task_id)
                .order_by(WorkflowVersion.version)
            )
            return list(result.scalars().all())

    async def run_approvals(self, run_id: uuid.UUID) -> list[Approval]:
        """Запросы подтверждения прогона по порядку появления."""

        async with session_scope() as session:
            result = await session.execute(
                select(Approval)
                .where(or_(Approval.execution_run_id == run_id, Approval.run_id == run_id))
                .order_by(Approval.requested_at)
            )
            return list(result.scalars().all())

    async def decide_approval_by_id(self, approval_id: uuid.UUID, decision: str) -> None:
        """Принимает решение по подтверждению (в т.ч. безмодельному `human_approval`)."""

        if self.workspace_id is None or self.owner_id is None:
            raise RuntimeError("Harness.setup() не вызван")
        async with session_scope() as session:
            approval = await session.get(Approval, approval_id)
            if approval is None:
                raise AssertionError(f"Подтверждение {approval_id} не найдено")
            await decide_approval(
                session,
                workspace_id=self.workspace_id,
                approval=approval,
                decision=decision,
                decided_by=self.owner_id,
            )

    async def turn(self, turn_id: uuid.UUID) -> AgentTurn:
        async with session_scope() as session:
            turn = await session.get(AgentTurn, turn_id)
            if turn is None:
                raise RuntimeError(f"Ход {turn_id} не найден")
            return turn

    async def messages(self, session_id: uuid.UUID) -> list[AgentMessage]:
        async with session_scope() as session:
            result = await session.execute(
                select(AgentMessage)
                .where(AgentMessage.session_id == session_id)
                .order_by(AgentMessage.seq)
            )
            return list(result.scalars().all())

    async def stream_events(self, session_id: uuid.UUID) -> list[AgentStreamEvent]:
        async with session_scope() as session:
            result = await session.execute(
                select(AgentStreamEvent)
                .where(AgentStreamEvent.session_id == session_id)
                .order_by(AgentStreamEvent.seq)
            )
            return list(result.scalars().all())

    async def usage(self, session_id: uuid.UUID) -> list[AgentUsage]:
        async with session_scope() as session:
            result = await session.execute(
                select(AgentUsage)
                .where(AgentUsage.session_id == session_id)
                .order_by(AgentUsage.created_at)
            )
            return list(result.scalars().all())

    async def providers(self) -> list[ModelProvider]:
        if self.workspace_id is None:
            raise RuntimeError("Harness.setup() не вызван")
        async with session_scope() as session:
            result = await session.execute(
                select(ModelProvider).where(ModelProvider.workspace_id == self.workspace_id)
            )
            return list(result.scalars().all())

    async def events(self) -> list[Event]:
        """События event log этого workspace."""

        if self.workspace_id is None:
            raise RuntimeError("Harness.setup() не вызван")
        async with session_scope() as session:
            result = await session.execute(
                select(Event).where(Event.workspace_id == self.workspace_id).order_by(Event.seq)
            )
            return list(result.scalars().all())

    async def cleanup(self) -> None:
        """Удаляет данные прогона: сессии, провайдеров, задачи, события и workspace."""

        if self.workspace_id is None:
            return
        workspace_id = self.workspace_id
        owner_id = self.owner_id
        async with session_scope() as session:
            session_ids = select(AgentSession.id).where(AgentSession.workspace_id == workspace_id)
            turn_ids = select(AgentTurn.id).where(AgentTurn.session_id.in_(session_ids))
            await session.execute(delete(AgentUsage).where(AgentUsage.session_id.in_(session_ids)))
            await session.execute(
                delete(AgentStreamEvent).where(AgentStreamEvent.session_id.in_(session_ids))
            )
            await session.execute(
                delete(AgentMessage).where(AgentMessage.session_id.in_(session_ids))
            )
            await session.execute(delete(AgentTurn).where(AgentTurn.id.in_(turn_ids)))
            await session.execute(
                delete(AgentSession).where(AgentSession.workspace_id == workspace_id)
            )
            assignment_ids = select(ModelAssignment.id).where(
                ModelAssignment.workspace_id == workspace_id
            )
            await session.execute(
                delete(ModelAssignmentTarget).where(
                    ModelAssignmentTarget.assignment_id.in_(assignment_ids)
                )
            )
            await session.execute(
                delete(ModelAssignment).where(ModelAssignment.workspace_id == workspace_id)
            )
            provider_ids = select(ModelProvider.id).where(
                ModelProvider.workspace_id == workspace_id
            )
            await session.execute(
                delete(ProviderModel).where(ProviderModel.provider_id.in_(provider_ids))
            )
            await session.execute(
                delete(ModelProvider).where(ModelProvider.workspace_id == workspace_id)
            )
            await session.execute(delete(Project).where(Project.workspace_id == workspace_id))
            await session.execute(delete(Job).where(Job.workspace_id == workspace_id))
            if self.job_ids:
                await session.execute(delete(Job).where(Job.id.in_(self.job_ids)))
            await session.execute(
                delete(WorkspaceActivity).where(
                    WorkspaceActivity.workspace_key == str(workspace_id)
                )
            )
            await session.execute(text("SET LOCAL berry.retention = 'on'"))
            await session.execute(delete(Event).where(Event.workspace_id == workspace_id))
            await session.execute(delete(Workspace).where(Workspace.id == workspace_id))
            if owner_id is not None:
                await session.execute(delete(User).where(User.id == owner_id))
        # Данные сценария удалены: harness готов к следующему прогону.
        self.workspace_id = None
        self.project_id = None
        self.owner_id = None
        self.job_ids.clear()
