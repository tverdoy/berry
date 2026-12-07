"""Движок workflow: задачи `workflow.node` и `workflow.advance` (D8, D9, D10).

Движок исполняет план: он берёт попытку ноды под lease, собирает ход роли и
исполняет его рантаймом агента, а затем продвигает прогон по рёбрам плана. Модель
движок не вызывает: ход попытки исполняется как ход агента, а сборка исполнителя
остаётся в слое тулзов (D1, D8).

Три задачи очереди:

- `workflow.node` — исполнение попытки: lease, сборка `turn_wiring`, `execute_turn`,
  heartbeat и завершение попытки по итогу хода (D8);
- `workflow.advance` — продвижение прогона: завершение попыток с завершённым ходом,
  ретраи, выбор ребра, создание следующей попытки и постановка `workflow.node` (D10);
- `workflow.cancel_run` — отмена прогона по сигналу офиса: попытка, ход, ожидающие
  вопросы и подтверждения (D10).

Продвижение идемпотентно и идёт под блокировкой прогона: два сигнала подряд не
создают две попытки (D10). Ноды без модели (`gate`, `question`, `human_approval`)
не держат слот воркера: gate считается сразу, а `question` и `human_approval` ждут
человека без lease (D9).

Значения payload попыток, содержимое плана и описания изменений в журнал, метрики и
спаны не попадают: только идентификаторы, статусы, коды, счётчики и суммы (D14).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import TURN_CANCELLED, TURN_FAILED, AgentTurn
from app.agent.runtime import execute_turn
from app.agent.turns import FINAL_STATUSES as TURN_FINAL_STATUSES
from app.core.config import get_settings
from app.core.db import get_session_factory
from app.core.errors import AppError, ConflictError, ValidationError
from app.core.logging import get_logger
from app.observability.tracing import start_workflow_node_span
from app.office.approvals import create_approval
from app.office.artifacts import list_task_artifacts
from app.office.contracts import (
    APPROVAL_APPROVED,
    APPROVAL_DENIED,
    APPROVAL_EXPIRED,
    APPROVAL_KIND_TASK_ACCEPTANCE,
    ERROR_STEP_LIMIT_REACHED,
    NOTIFICATION_ACCEPTANCE_REQUESTED,
    QUESTION_ANSWERED,
    QUESTION_EXPIRED,
    STEP_FAILED,
    STEP_SUCCEEDED,
    TASK_FINAL_STATUSES,
    TASK_IN_PROGRESS,
)
from app.office.models import Approval, Artifact, Question, Task, TaskStep
from app.office.notifications import create_notifications, get_recipient_resolver
from app.office.questions import create_question
from app.office.steps import STEP_FINAL_STATUSES, STEP_REASON_ACCEPTANCE, finish_step
from app.office.steps import wait_for_human as wait_step_for_human
from app.office.tasks import change_task_status
from app.tools.wiring import turn_wiring
from app.worker.models import Job
from app.worker.queue import AGENT_QUEUE, enqueue, register_handler
from app.workflow.attempts import (
    AttemptConflictError,
    claim_attempt,
    create_attempt,
    finish_attempt,
    heartbeat_attempt,
    should_retry,
)
from app.workflow.budgets import WorkflowStopError
from app.workflow.catalog import (
    GATE_CHECK_ARTIFACT_COUNT_MIN,
    GATE_CHECK_ARTIFACT_EXISTS,
    AgentNode,
    GateCheck,
    GateNode,
    HumanApprovalNode,
    PlanDefinition,
    PlanNode,
    QuestionNode,
)
from app.workflow.contracts import (
    ATTEMPT_CANCELLED,
    ATTEMPT_FAILED,
    ATTEMPT_FINAL_STATUSES,
    ATTEMPT_QUEUED,
    ATTEMPT_RUNNING,
    ATTEMPT_SUCCEEDED,
    ATTEMPT_WAITING_HUMAN,
    ERROR_APPROVAL_TIMEOUT,
    ERROR_CANCELLED,
    ERROR_NO_HANDOFF,
    ERROR_QUESTION_TIMEOUT,
    ERROR_WORKER_INTERRUPTED,
    NODE_TYPE_HUMAN_APPROVAL,
    NODE_TYPE_QUESTION,
    OUTCOME_FAILURE,
    OUTCOME_HUMAN_REJECT,
    OUTCOME_SUCCESS,
    RUN_ACTIVE_STATUSES,
    RUN_FINAL_STATUSES,
)
from app.workflow.models import NodeAttempt, WorkflowRun, WorkflowVersion
from app.workflow.runs import (
    advance_run,
    cancel_run,
    complete_run,
    fail_run,
    resume_run,
    select_next_node,
)
from app.workflow.runs import wait_for_human as wait_run_for_human
from app.workflow.steps import (
    DEFAULT_NODE_ROLE,
    active_task_step,
    create_attempt_step,
    step_budget_exhausted,
)

log = get_logger(__name__)

# Типы задач очереди движка: `workflow.node` исполняет попытку, `workflow.advance`
# ведёт прогон (D8, D10).
WORKFLOW_NODE_JOB = "workflow.node"
WORKFLOW_ADVANCE_JOB = "workflow.advance"

# Тип задачи отмены прогона: сигнал офиса об отмене задачи с прогоном (D10).
WORKFLOW_CANCEL_JOB = "workflow.cancel_run"

# Код отказа прогона при достижении лимита шагов задачи: код офиса (office-runner).
STEP_LIMIT_ERROR_CODE = ERROR_STEP_LIMIT_REACHED

# Число раундов продвижения в одной задаче: ноды без модели выполняются подряд.
MAX_ADVANCE_ROUNDS = 32


class WorkflowNodeError(AppError):
    """Нода плана не может быть исполнена: прогон останавливается с кодом причины."""

    status_code = 409
    code = "workflow_node_error"
    message = "Нода плана не исполнена"


@dataclass(frozen=True, slots=True)
class HumanDecision:
    """Решение человека по ноде без модели: исход, статус попытки и код причины."""

    outcome: str
    status: str
    error_code: str | None = None
    output_payload: dict[str, Any] | None = None


async def workflow_node_handler(session: AsyncSession, job: Job) -> None:
    """Исполняет попытку ноды: lease, сборка хода и завершение по итогу хода (D8).

    Попытка берётся под lease, ход исполняется рантаймом агента, а lease продлевает
    heartbeat-задача. По итогу хода попытка завершается, её шаг закрывается, а прогон
    продвигается задачей `workflow.advance` (D10).

    Повторный сигнал о той же попытке ничего не меняет: попытка уже взята или
    завершена (D8).
    """

    attempt_id = _uuid_field(job.payload, "attempt_id")
    attempt = await session.get(NodeAttempt, attempt_id)
    if attempt is None:
        log.warning("workflow.attempt_missing", attempt_id=str(attempt_id))
        return
    if attempt.status != ATTEMPT_QUEUED:
        # Попытку уже взяли или она завершена: повторный сигнал ничего не меняет.
        return
    run = await session.get(WorkflowRun, attempt.run_id)
    if run is None or run.status not in RUN_ACTIVE_STATUSES:
        return
    turn_id = attempt.turn_id
    if turn_id is None:
        # Попытку ещё не подготовили: шаг и ход создаёт движок при продвижении.
        return
    turn = await session.get(AgentTurn, turn_id)
    if turn is None:
        log.warning("workflow.turn_missing", attempt_id=str(attempt.id))
        return
    if turn.status in TURN_FINAL_STATUSES:
        # Ход завершён до начала: попытку завершит продвижение прогона.
        await enqueue_advance(session, run=run, task_id=run.task_id)
        return

    owner = f"workflow-node:{job.id}"
    await claim_attempt(session, attempt=attempt, owner=owner)
    await session.commit()

    heartbeat = asyncio.create_task(_heartbeat_loop(attempt_id=attempt.id, owner=owner))
    try:
        # Спан попытки ноды: тип ноды, её ключ и номер попытки, без содержимого (D14).
        with start_workflow_node_span(
            node_type=attempt.node_type,
            node_key=attempt.node_key,
            attempt=attempt.attempt,
        ):
            async with turn_wiring(turn_id=turn_id) as wiring:
                if wiring is None:
                    await execute_turn(turn_id=turn_id, job_id=job.id, attempt=job.attempts)
                else:
                    await execute_turn(
                        turn_id=turn_id,
                        job_id=job.id,
                        attempt=job.attempts,
                        registry=wiring.registry,
                        executor_factory=wiring.executor_factory,
                        system_prompt=wiring.system_prompt,
                    )
    finally:
        heartbeat.cancel()
        with suppress(asyncio.CancelledError):
            await heartbeat

    await session.commit()
    attempt = await session.get(NodeAttempt, attempt.id, populate_existing=True)
    run = await session.get(WorkflowRun, run.id, populate_existing=True)
    if attempt is None or run is None:
        return
    await finish_attempt_by_turn(session, run=run, attempt=attempt)
    await enqueue_advance(session, run=run, task_id=run.task_id)


async def workflow_advance_handler(session: AsyncSession, job: Job) -> None:
    """Продвигает прогон: завершает попытки, применяет ретраи и создаёт следующую (D10).

    Продвижение идёт под блокировкой прогона: два сигнала подряд не создают две
    попытки, а повторный сигнал о той же попытке ничего не меняет (D10).
    """

    run_id = _uuid_field(job.payload, "run_id")
    run = await session.get(WorkflowRun, run_id)
    if run is None:
        return
    task_id = job.payload.get("task_id")
    if task_id is not None and str(task_id) != str(run.task_id):
        return
    if run.status not in RUN_ACTIVE_STATUSES:
        return
    await _lock_run(session, run=run)
    for _ in range(MAX_ADVANCE_ROUNDS):
        current = await session.get(WorkflowRun, run_id, populate_existing=True)
        if current is None or current.status not in RUN_ACTIVE_STATUSES:
            return
        if not await _advance_once(session, run=current):
            return


async def workflow_cancel_handler(session: AsyncSession, job: Job) -> None:
    """Отменяет прогон по сигналу офиса: попытка, ход, вопросы и подтверждения (D10).

    Отменяет прогон сервис `runs.cancel_run`: активная попытка переходит в
    `cancelled`, ход получает запрос отмены, ожидающие вопросы и подтверждения
    отменяются. Повторный сигнал о завершённом прогоне ничего не меняет: прогон уже
    в итоговом статусе, а отменить его нельзя (409 сервиса `runs.cancel_run`).
    """

    run_id = _uuid_field(job.payload, "run_id")
    run = await session.get(WorkflowRun, run_id)
    if run is None:
        return
    task_id = job.payload.get("task_id")
    if task_id is not None and str(task_id) != str(run.task_id):
        return
    if run.status in RUN_FINAL_STATUSES:
        # Прогон уже завершён: повторный сигнал ничего не меняет.
        return
    await cancel_run(session, workspace_id=run.workspace_id, run=run)


async def enqueue_node(session: AsyncSession, *, attempt: NodeAttempt) -> Job:
    """Ставит попытку в исполнение: задача `workflow.node` очереди `agent` (D8)."""

    return await enqueue(
        session,
        type=WORKFLOW_NODE_JOB,
        payload={"attempt_id": str(attempt.id)},
        queue=AGENT_QUEUE,
        max_attempts=1,
    )


async def enqueue_advance(session: AsyncSession, *, run: WorkflowRun, task_id: uuid.UUID) -> Job:
    """Ставит задачу продвижения прогона: сигнал о завершении шага или решения (D10)."""

    return await enqueue(
        session,
        type=WORKFLOW_ADVANCE_JOB,
        payload={"run_id": str(run.id), "task_id": str(task_id)},
        max_attempts=3,
    )


async def _advance_once(session: AsyncSession, *, run: WorkflowRun) -> bool:
    """Один шаг продвижения прогона. True — продвижение нужно продолжить (D10)."""

    attempt = await _current_attempt(session, run=run)
    if attempt is None:
        # У прогона нет попыток: начинаем с первой ноды плана.
        attempt = await start_run_attempt(session, run=run)
        if attempt is None:
            return False
    if attempt.status == ATTEMPT_WAITING_HUMAN:
        decision = await _human_decision(session, run=run, attempt=attempt)
        if decision is None:
            # Человек ещё не ответил: прогон ждёт.
            return False
        await resume_run(session, run=run)
        attempt = await finish_attempt(
            session,
            attempt=attempt,
            status=decision.status,
            outcome=decision.outcome,
            error_code=decision.error_code,
            output_payload=decision.output_payload,
        )
        await _close_attempt_step(session, run=run, attempt=attempt)
        if decision.outcome == OUTCOME_HUMAN_REJECT:
            await _return_task_to_work(session, run=run)
    elif attempt.status in ATTEMPT_FINAL_STATUSES:
        # Шаг закрытой попытки не должен держать задачу: его ведёт движок.
        await _close_attempt_step(session, run=run, attempt=attempt)
    else:
        if attempt.step_id is None and attempt.turn_id is None:
            # Попытка создана, но не подготовлена: готовим её к исполнению.
            await _dispatch_current(session, run=run, attempt=attempt)
            return False
        finished = await finish_attempt_by_turn(session, run=run, attempt=attempt)
        if finished.status not in ATTEMPT_FINAL_STATUSES:
            # Ход попытки ещё идёт: продвижение придёт по его завершении.
            return False
        attempt = finished

    node = await _node_of(session, run=run, attempt=attempt)
    if node is None:
        return False
    if attempt.status == ATTEMPT_FAILED and should_retry(
        attempt=attempt, node=node, error_code=attempt.error_code
    ):
        retry = await _create_retry(session, run=run, node=node, attempt=attempt)
        if retry is None:
            return False
        await _dispatch_current(session, run=run, attempt=retry, from_role=attempt.role_key)
        return False

    outcome = attempt.outcome or OUTCOME_FAILURE
    if isinstance(node, HumanApprovalNode) and outcome == OUTCOME_SUCCESS:
        # Принятая приёмка без исходящих рёбер завершает прогон (workflow-runs).
        edge = await select_next_node(session, run=run, attempt=attempt, outcome=outcome)
        if edge is None:
            await complete_run(session, run=run)
            return False
    if not await _step_budget_allows(session, run=run, attempt=attempt, outcome=outcome):
        return False
    next_attempt = await _advance(session, run=run, attempt=attempt, outcome=outcome)
    if next_attempt is None:
        return False
    return await _dispatch_current(
        session, run=run, attempt=next_attempt, from_role=attempt.role_key
    )


async def _step_budget_allows(
    session: AsyncSession, *, run: WorkflowRun, attempt: NodeAttempt, outcome: str
) -> bool:
    """Можно ли создать следующую попытку: лимит шагов задачи и активный шаг (office-runner).

    Проверка идёт до создания попытки: попытка не появляется там, где её шаг создать
    уже нельзя. При достигнутом лимите прогон останавливается с кодом
    `step_limit_reached`.
    """

    edge = await select_next_node(session, run=run, attempt=attempt, outcome=outcome)
    if edge is None:
        return True
    definition = await _definition_of(session, run=run)
    next_node = definition.node(edge.to_key)
    if next_node is None or isinstance(next_node, GateNode):
        # Нода без шага задачи: лимит шагов её не касается.
        return True
    task = await session.get(Task, run.task_id)
    if task is None:
        return True
    if await step_budget_exhausted(session, task=task):
        await fail_run(session, run=run, error_code=STEP_LIMIT_ERROR_CODE)
        return False
    if await active_task_step(session, task_id=task.id) is not None:
        # У задачи уже есть активный шаг: новая попытка не создаётся (office-runner).
        return False
    return True


async def dispatch_attempt(
    session: AsyncSession,
    *,
    run: WorkflowRun,
    attempt: NodeAttempt,
    node: PlanNode,
    from_role: str | None = None,
) -> bool:
    """Готовит попытку к исполнению: шаг, ход и задача `workflow.node` (D8, D9).

    Нода типа `agent` получает шаг, сессию роли и ход, а её исполнение ставится в
    очередь `agent`. Нода `gate` считается сразу и завершает попытку без lease, а
    ноды `question` и `human_approval` создают запись и ждут человека без lease (D9).

    True — нода отработала сразу и продвижение нужно продолжить.
    """

    if attempt.status in ATTEMPT_FINAL_STATUSES:
        return False
    if attempt.step_id is not None:
        # Попытка уже подготовлена: повторный вызов ничего не создаёт.
        return False
    if isinstance(node, AgentNode):
        await _prepare_agent(session, run=run, attempt=attempt, node=node, from_role=from_role)
        await enqueue_node(session, attempt=attempt)
        return False
    if isinstance(node, GateNode):
        await _run_gate(session, run=run, attempt=attempt, node=node)
        return True
    if isinstance(node, QuestionNode):
        await _run_question(session, run=run, attempt=attempt, node=node)
        return False
    if isinstance(node, HumanApprovalNode):
        await _run_human_approval(session, run=run, attempt=attempt, node=node)
        return False
    raise WorkflowNodeError(f"Неизвестный тип ноды: {node.type}")


async def _dispatch_current(
    session: AsyncSession,
    *,
    run: WorkflowRun,
    attempt: NodeAttempt,
    from_role: str | None = None,
) -> bool:
    """Готовит текущую попытку прогона к исполнению (D8, D9)."""

    node = await _node_of(session, run=run, attempt=attempt)
    if node is None:
        return False
    return await dispatch_attempt(session, run=run, attempt=attempt, node=node, from_role=from_role)


async def _prepare_agent(
    session: AsyncSession,
    *,
    run: WorkflowRun,
    attempt: NodeAttempt,
    node: AgentNode,
    from_role: str | None,
) -> None:
    """Создаёт шаг попытки ноды типа `agent`: роль ноды, сессия и ход (D8)."""

    task = await session.get(Task, run.task_id)
    if task is None:
        raise WorkflowNodeError("Задача прогона не найдена")
    await create_attempt_step(
        session,
        run=run,
        attempt=attempt,
        task=task,
        role_key=node.role,
        from_role=from_role,
        input_payload=attempt.input_payload,
        model_runs=True,
    )


async def _run_gate(
    session: AsyncSession, *, run: WorkflowRun, attempt: NodeAttempt, node: GateNode
) -> None:
    """Считает проверки ноды `gate` и сразу завершает попытку (D9).

    Проверки фиксированного набора: `artifact_exists` и `artifact_count_min`. Все
    проверки прошли — исход `success`, иначе `failure`.
    """

    artifacts = await list_task_artifacts(
        session, workspace_id=run.workspace_id, task_id=run.task_id
    )
    failed = [check for check in node.checks if not _gate_check_passed(check, artifacts)]
    if failed:
        await finish_attempt(
            session, attempt=attempt, status=ATTEMPT_FAILED, outcome=OUTCOME_FAILURE
        )
        return
    await finish_attempt(
        session, attempt=attempt, status=ATTEMPT_SUCCEEDED, outcome=OUTCOME_SUCCESS
    )


def _gate_check_passed(check: GateCheck, artifacts: Sequence[Artifact]) -> bool:
    """Проверка ноды `gate` по артефактам задачи (D9)."""

    selected = [
        item
        for item in artifacts
        if check.artifact_kind is None or item.kind == check.artifact_kind
    ]
    if check.kind == GATE_CHECK_ARTIFACT_EXISTS:
        return bool(selected)
    if check.kind == GATE_CHECK_ARTIFACT_COUNT_MIN:
        return len(selected) >= int(check.min_count)
    return False


async def _run_question(
    session: AsyncSession, *, run: WorkflowRun, attempt: NodeAttempt, node: QuestionNode
) -> None:
    """Создаёт вопрос ноды `question` и ждёт ответа без lease (D9)."""

    task = await session.get(Task, run.task_id)
    if task is None:
        raise WorkflowNodeError("Задача прогона не найдена")
    step = await create_attempt_step(
        session,
        run=run,
        attempt=attempt,
        task=task,
        role_key=await _node_role(session, run=run),
        model_runs=False,
    )
    session_id = step.session_id
    turn_id = step.turn_id
    if session_id is None or turn_id is None:
        raise WorkflowNodeError("Шаг ноды без сессии и хода")
    await create_question(
        session,
        workspace_id=run.workspace_id,
        task=task,
        step=step,
        session_id=session_id,
        turn_id=turn_id,
        question=node.question,
        context=node.context,
    )
    await wait_run_for_human(session, run=run, attempt=attempt, kind=NODE_TYPE_QUESTION)


async def _run_human_approval(
    session: AsyncSession,
    *,
    run: WorkflowRun,
    attempt: NodeAttempt,
    node: HumanApprovalNode,
) -> None:
    """Создаёт подтверждение приёмки ноды `human_approval` и ждёт решения (D6, D9).

    Описание результата собирается из входного payload попытки и артефактов задачи:
    человеку нужно видеть, что именно предлагается принять. Само описание хранится в
    подтверждении и в журнал событий не попадает (D14).
    """

    task = await session.get(Task, run.task_id)
    if task is None:
        raise WorkflowNodeError("Задача прогона не найдена")
    step = await create_attempt_step(
        session,
        run=run,
        attempt=attempt,
        task=task,
        role_key=await _node_role(session, run=run),
        model_runs=False,
    )
    session_id = step.session_id
    turn_id = step.turn_id
    if session_id is None or turn_id is None:
        raise WorkflowNodeError("Шаг ноды без сессии и хода")
    approval = await create_approval(
        session,
        workspace_id=run.workspace_id,
        session_id=session_id,
        turn_id=turn_id,
        kind=APPROVAL_KIND_TASK_ACCEPTANCE,
        task_id=task.id,
        step_id=step.id,
        run_id=run.id,
        summary=await _acceptance_summary(session, run=run, attempt=attempt, task=task),
    )
    await wait_step_for_human(
        session,
        workspace_id=run.workspace_id,
        step=step,
        reason=STEP_REASON_ACCEPTANCE,
    )
    await wait_run_for_human(session, run=run, attempt=attempt, kind=NODE_TYPE_HUMAN_APPROVAL)
    await _notify_deciders(
        session, workspace_id=run.workspace_id, task=task, approval_id=approval.id
    )


async def _acceptance_summary(
    session: AsyncSession, *, run: WorkflowRun, attempt: NodeAttempt, task: Task
) -> str:
    """Описание результата для приёмки: вход попытки и артефакты задачи (D6).

    Описание хранится в подтверждении и в журнал событий не попадает (D14).
    """

    parts: list[str] = []
    if attempt.input_payload:
        parts.append(
            "Вход ноды: " + json.dumps(attempt.input_payload, ensure_ascii=False, default=str)
        )
    artifacts = await list_task_artifacts(session, workspace_id=run.workspace_id, task_id=task.id)
    if artifacts:
        parts.append(
            "Артефакты задачи: " + ", ".join(f"{item.kind}: {item.title}" for item in artifacts)
        )
    if not parts:
        return "Результат без описания: вход ноды пуст, артефактов задачи нет."
    return "\n".join(parts)


async def _notify_deciders(
    session: AsyncSession, *, workspace_id: uuid.UUID, task: Task, approval_id: uuid.UUID
) -> None:
    """Уведомляет участников с правом решения о приёмке ноды (D6, D10).

    Без зарегистрированного резолвера получателей уведомление не создаётся, а запрос
    приёмки остаётся: переход прогона не откатывается из-за отсутствия резолвера.
    """

    if get_recipient_resolver() is None:
        log.warning(
            "workflow.notification_resolver_missing",
            kind=NOTIFICATION_ACCEPTANCE_REQUESTED,
            task_id=str(task.id),
            approval_id=str(approval_id),
            workspace_id=str(workspace_id),
        )
        return
    await create_notifications(
        session,
        workspace_id=workspace_id,
        project_id=task.project_id,
        kind=NOTIFICATION_ACCEPTANCE_REQUESTED,
        task_id=task.id,
        approval_id=approval_id,
    )


async def _human_decision(
    session: AsyncSession, *, run: WorkflowRun, attempt: NodeAttempt
) -> HumanDecision | None:
    """Решение человека по ноде без модели: ответ на вопрос или решение по приёмке.

    None — человек ещё не ответил: прогон продолжает ждать (D9).
    """

    if attempt.step_id is None:
        return None
    step = await session.get(TaskStep, attempt.step_id)
    if step is None:
        return None
    node = await _node_of(session, run=run, attempt=attempt)
    if isinstance(node, QuestionNode):
        question = (
            await session.execute(
                select(Question)
                .where(Question.step_id == step.id)
                .order_by(Question.asked_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if question is None:
            return None
        if question.status == QUESTION_ANSWERED:
            return HumanDecision(
                outcome=OUTCOME_SUCCESS,
                status=ATTEMPT_SUCCEEDED,
                output_payload={"answer": question.answer or ""},
            )
        if question.status == QUESTION_EXPIRED:
            return HumanDecision(
                outcome=OUTCOME_FAILURE,
                status=ATTEMPT_FAILED,
                error_code=ERROR_QUESTION_TIMEOUT,
            )
        return None
    approval = (
        await session.execute(
            select(Approval)
            .where(
                Approval.step_id == step.id,
                Approval.kind == APPROVAL_KIND_TASK_ACCEPTANCE,
            )
            .order_by(Approval.requested_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if approval is None:
        return None
    if approval.status == APPROVAL_APPROVED:
        return HumanDecision(
            outcome=OUTCOME_SUCCESS,
            status=ATTEMPT_SUCCEEDED,
            output_payload={"decision": "approved"},
        )
    if approval.status == APPROVAL_DENIED:
        return HumanDecision(
            outcome=OUTCOME_HUMAN_REJECT,
            status=ATTEMPT_FAILED,
            output_payload={"decision": "denied"},
        )
    if approval.status == APPROVAL_EXPIRED:
        return HumanDecision(
            outcome=OUTCOME_FAILURE,
            status=ATTEMPT_FAILED,
            error_code=ERROR_APPROVAL_TIMEOUT,
        )
    return None


async def _return_task_to_work(session: AsyncSession, *, run: WorkflowRun) -> None:
    """Задача возвращается в работу: человек отклонил приёмку (D4)."""

    task = await session.get(Task, run.task_id)
    if task is None or task.status in TASK_FINAL_STATUSES:
        return
    await change_task_status(
        session,
        workspace_id=run.workspace_id,
        task=task,
        new_status=TASK_IN_PROGRESS,
    )


async def finish_attempt_by_turn(
    session: AsyncSession, *, run: WorkflowRun, attempt: NodeAttempt
) -> NodeAttempt:
    """Завершает попытку по итогу её хода (D4, D8).

    Исход попытки берётся из handoff: успешный ход без handoff даёт `failure` с кодом
    `no_handoff`, отказ хода — код причины хода, отмена хода — отмену попытки (D4).
    Ход, который ещё идёт, попытку не завершает: вернётся та же попытка.
    """

    if attempt.status in ATTEMPT_FINAL_STATUSES:
        return attempt
    # Ход исполняется в своей транзакции: его статус читается заново (D8).
    turn = (
        await session.get(AgentTurn, attempt.turn_id, populate_existing=True)
        if attempt.turn_id is not None
        else None
    )
    if turn is None or turn.status not in TURN_FINAL_STATUSES:
        return attempt
    stored = await session.get(NodeAttempt, attempt.id, populate_existing=True)
    if stored is None:
        return attempt
    if stored.status in ATTEMPT_FINAL_STATUSES:
        return stored
    if turn.status == TURN_CANCELLED:
        finished = await finish_attempt(
            session, attempt=stored, status=ATTEMPT_CANCELLED, error_code=ERROR_CANCELLED
        )
    elif turn.status == TURN_FAILED:
        finished = await finish_attempt(
            session,
            attempt=stored,
            status=ATTEMPT_FAILED,
            outcome=OUTCOME_FAILURE,
            error_code=turn.error_code or ERROR_WORKER_INTERRUPTED,
        )
    elif stored.outcome is None:
        finished = await finish_attempt(
            session,
            attempt=stored,
            status=ATTEMPT_FAILED,
            outcome=OUTCOME_FAILURE,
            error_code=ERROR_NO_HANDOFF,
        )
    elif stored.outcome == OUTCOME_FAILURE:
        finished = await finish_attempt(
            session,
            attempt=stored,
            status=ATTEMPT_FAILED,
            outcome=OUTCOME_FAILURE,
            output_payload=stored.output_payload,
        )
    else:
        finished = await finish_attempt(
            session,
            attempt=stored,
            status=ATTEMPT_SUCCEEDED,
            outcome=stored.outcome,
            output_payload=stored.output_payload,
        )
    await _close_attempt_step(session, run=run, attempt=finished)
    return finished


async def _close_attempt_step(
    session: AsyncSession, *, run: WorkflowRun, attempt: NodeAttempt
) -> None:
    """Закрывает шаг попытки: его ведёт движок, а не офис (office-runner)."""

    if attempt.step_id is None:
        return
    step = await session.get(TaskStep, attempt.step_id)
    if step is None or step.status in STEP_FINAL_STATUSES:
        return
    status = STEP_SUCCEEDED
    if attempt.status == ATTEMPT_FAILED:
        status = STEP_FAILED
    elif attempt.status == ATTEMPT_CANCELLED:
        status = "cancelled"
    await finish_step(
        session,
        workspace_id=run.workspace_id,
        step=step,
        status=status,
        error_code=attempt.error_code,
    )


async def start_run_attempt(session: AsyncSession, *, run: WorkflowRun) -> NodeAttempt | None:
    """Создаёт первую попытку прогона и готовит её к исполнению (D10).

    Попытка не создаётся, если у задачи уже есть активный шаг или исчерпан лимит
    шагов: тогда прогон ждёт сигнала офиса (office-runner).
    """

    if run.status not in RUN_ACTIVE_STATUSES or run.current_attempt_id is not None:
        return None
    if await _attempt_count(session, run=run) > 0:
        return None
    definition = await _definition_of(session, run=run)
    node = definition.node(run.current_node_key or definition.start)
    if node is None:
        raise WorkflowNodeError("Стартовая нода плана не найдена")
    task = await session.get(Task, run.task_id)
    if task is None:
        raise WorkflowNodeError("Задача прогона не найдена")
    if await step_budget_exhausted(session, task=task):
        await fail_run(session, run=run, error_code=STEP_LIMIT_ERROR_CODE)
        return None
    if await active_task_step(session, task_id=task.id) is not None:
        # У задачи уже есть активный шаг: новая попытка не создаётся (office-runner).
        return None
    try:
        attempt = await create_attempt(session, run=run, node=node, input_payload={})
    except WorkflowStopError as exc:
        await fail_run(session, run=run, error_code=exc.code)
        return None
    except AttemptConflictError:
        return None
    await dispatch_attempt(session, run=run, attempt=attempt, node=node)
    return attempt


async def _create_retry(
    session: AsyncSession, *, run: WorkflowRun, node: PlanNode, attempt: NodeAttempt
) -> NodeAttempt | None:
    """Повторяет ноду: следующая попытка с тем же входным payload (D13)."""

    task = await session.get(Task, run.task_id)
    if task is None:
        return None
    if await step_budget_exhausted(session, task=task):
        await fail_run(session, run=run, error_code=STEP_LIMIT_ERROR_CODE)
        return None
    if await active_task_step(session, task_id=task.id) is not None:
        return None
    try:
        return await create_attempt(
            session, run=run, node=node, input_payload=attempt.input_payload
        )
    except WorkflowStopError as exc:
        await fail_run(session, run=run, error_code=exc.code)
        return None
    except AttemptConflictError:
        return None


async def _advance(
    session: AsyncSession, *, run: WorkflowRun, attempt: NodeAttempt, outcome: str
) -> NodeAttempt | None:
    """Выбирает ребро плана и создаёт следующую попытку (D10)."""

    try:
        return await advance_run(session, run=run, attempt=attempt, outcome=outcome)
    except WorkflowStopError as exc:
        await fail_run(session, run=run, error_code=exc.code)
        return None
    except AttemptConflictError:
        return None


async def _current_attempt(session: AsyncSession, *, run: WorkflowRun) -> NodeAttempt | None:
    """Текущая попытка прогона: та, по которой движок принимает решение."""

    if run.current_attempt_id is None:
        return None
    return await session.get(NodeAttempt, run.current_attempt_id)


async def _attempt_count(session: AsyncSession, *, run: WorkflowRun) -> int:
    """Число попыток прогона: ноль — прогона ещё не начинали."""

    result = await session.execute(
        select(func.count()).select_from(NodeAttempt).where(NodeAttempt.run_id == run.id)
    )
    return int(result.scalar_one())


async def _node_of(
    session: AsyncSession, *, run: WorkflowRun, attempt: NodeAttempt
) -> PlanNode | None:
    """Нода плана попытки: по ключу ноды в версии прогона."""

    definition = await _definition_of(session, run=run)
    return definition.node(attempt.node_key)


async def _definition_of(session: AsyncSession, *, run: WorkflowRun) -> PlanDefinition:
    """План версии прогона: ноды, рёбра и лимиты (D2)."""

    version = await session.get(WorkflowVersion, run.version_id)
    if version is None:
        raise WorkflowNodeError("Версия плана прогона не найдена")
    return PlanDefinition.model_validate(version.definition)


async def _node_role(session: AsyncSession, *, run: WorkflowRun) -> str:
    """Роль офиса для ноды без модели: последняя роль-исполнитель прогона."""

    result = await session.execute(
        select(NodeAttempt.role_key)
        .where(NodeAttempt.run_id == run.id, NodeAttempt.role_key.is_not(None))
        .order_by(
            NodeAttempt.created_at.desc(),
            NodeAttempt.attempt.desc(),
            NodeAttempt.node_key.desc(),
        )
        .limit(1)
    )
    role = result.scalar_one_or_none()
    return role if isinstance(role, str) else DEFAULT_NODE_ROLE


async def _lock_run(session: AsyncSession, *, run: WorkflowRun) -> WorkflowRun:
    """Прогон под блокировкой строки: два сигнала не создадут две попытки (D10)."""

    locked = (
        await session.execute(select(WorkflowRun).where(WorkflowRun.id == run.id).with_for_update())
    ).scalar_one_or_none()
    return locked if locked is not None else run


async def _heartbeat_loop(*, attempt_id: uuid.UUID, owner: str) -> None:
    """Продлевает lease попытки, пока исполнитель работает (D8)."""

    settings = get_settings()
    interval = max(settings.workflow_heartbeat_seconds, 1)
    factory = get_session_factory()
    while True:
        await asyncio.sleep(interval)
        async with factory() as session:
            attempt = await session.get(NodeAttempt, attempt_id)
            if attempt is None or attempt.status != ATTEMPT_RUNNING:
                return
            try:
                await heartbeat_attempt(session, attempt=attempt)
                await session.commit()
            except ConflictError:
                log.warning(
                    "workflow.attempt_heartbeat_lost",
                    attempt_id=str(attempt_id),
                    owner=owner,
                )
                return


def _uuid_field(payload: dict[str, Any], name: str) -> uuid.UUID:
    """Идентификатор из payload задачи: мусор — ошибка задачи (400)."""

    raw = payload.get(name)
    if raw is None:
        raise ValidationError(f"В задаче нет поля {name}")
    try:
        return uuid.UUID(str(raw))
    except ValueError as exc:
        raise ValidationError(f"Некорректный идентификатор {name}") from exc


# Обработчик отмены прогона регистрируется в модуле движка: воркер импортирует
# `app.workflow.engine`, поэтому регистрация не зависит от состава
# `app.worker.handlers` (D10).
register_handler(WORKFLOW_CANCEL_JOB, workflow_cancel_handler)
