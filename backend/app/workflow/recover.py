"""Единый цикл восстановления `execution.recover`: узлы, ожидания, планы и тики (v2, D1, D11).

Заменяет два конкурирующих цикла (`office.recover` + `workflow.recover`).
Задача `execution.recover` раз в 30 секунд:
- закрывает `NodeExecution` с завершённым ходом, истёкшим lease или таймаутом (`node_timeout`);
- истекает просроченные `Question` и `Approval` (`task_acceptance`, `plan_change` -> `expired`,
  `tool_call` -> `agent.resume_turn`);
- ставит `execution.tick` для активных `ExecutionRun`, потерявших сигнал продвижения.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import TURN_WAITING_HUMAN, AgentTurn
from app.agent.turns import FINAL_STATUSES as TURN_FINAL_STATUSES
from app.agent.turns import enqueue_resume_turn
from app.core.logging import get_logger
from app.office.approvals import expire_approval
from app.office.contracts import (
    APPROVAL_EXPIRED,
    APPROVAL_KIND_PLAN_CHANGE,
    APPROVAL_KIND_TASK_ACCEPTANCE,
    APPROVAL_KIND_TOOL_CALL,
    APPROVAL_PENDING,
    QUESTION_EXPIRED,
    QUESTION_PENDING,
)
from app.office.models import Approval, Question
from app.office.questions import expire_question
from app.worker.models import STATUS_QUEUED, STATUS_RUNNING, Job
from app.worker.queue import register_handler
from app.workflow.attempts import expire_attempt, lose_executor
from app.workflow.contracts import (
    ATTEMPT_ACTIVE_STATUSES,
    ATTEMPT_FINAL_STATUSES,
    ATTEMPT_QUEUED,
    ATTEMPT_RUNNING,
    RUN_ACTIVE_STATUSES,
    RUN_RUNNING,
)
from app.workflow.engine import (
    EXECUTION_TICK_JOB,
    LEGACY_WORKFLOW_ADVANCE_JOB,
    enqueue_tick,
    finish_attempt_by_turn,
)
from app.workflow.models import ExecutionRun, NodeExecution, WorkflowVersion
from app.workflow.plans import expire_version

log = get_logger(__name__)

RECOVER_JOB = "execution.recover"
LEGACY_RECOVER_JOB = "workflow.recover"
RECOVER_INTERVAL_SECONDS = 30


@dataclass(slots=True)
class RecoveryReport:
    """Итог цикла восстановления `execution.recover`."""

    attempts_lost: int = 0
    attempts_expired: int = 0
    attempts_finished: int = 0
    runs_advanced: int = 0
    questions_expired: int = 0
    approvals_expired: int = 0
    versions_expired: int = 0


async def recover_runs(session: AsyncSession, *, now: datetime | None = None) -> RecoveryReport:
    """Восстанавливает активные прогоны, узлы и просроченные ожидания."""

    moment = now or datetime.now(UTC)
    report = RecoveryReport()
    await _recover_executions(session, now=moment, report=report)
    await _recover_waits(session, now=moment, report=report)
    await _recover_signals(session, report=report)
    return report


async def execution_recover_handler(session: AsyncSession, _: Job) -> None:
    report = await recover_runs(session)
    await session.commit()
    log.info(
        "execution.recover_job",
        attempts_lost=report.attempts_lost,
        attempts_expired=report.attempts_expired,
        attempts_finished=report.attempts_finished,
        runs_advanced=report.runs_advanced,
        questions_expired=report.questions_expired,
        approvals_expired=report.approvals_expired,
        versions_expired=report.versions_expired,
    )


workflow_recover_handler = execution_recover_handler


async def _recover_executions(
    session: AsyncSession, *, now: datetime, report: RecoveryReport
) -> None:
    executions = list(
        (
            await session.execute(
                select(NodeExecution).where(NodeExecution.status == ATTEMPT_RUNNING)
            )
        )
        .scalars()
        .all()
    )
    for item in executions:
        run = await session.get(ExecutionRun, item.run_id)
        if run is None:
            continue
        turn = await session.get(AgentTurn, item.turn_id) if item.turn_id is not None else None
        if turn is not None and turn.status in TURN_FINAL_STATUSES:
            finished = await finish_attempt_by_turn(session, run=run, attempt=item)
            if finished.status not in ATTEMPT_FINAL_STATUSES:
                continue
            report.attempts_finished += 1
            await _advance_run(session, run=run, report=report)
            continue
        if item.lease_expires_at is not None and item.lease_expires_at < now:
            await lose_executor(session, attempt=item)
            report.attempts_lost += 1
            await _advance_run(session, run=run, report=report)
            continue
        if item.deadline_at is not None and item.deadline_at < now:
            await expire_attempt(session, attempt=item)
            report.attempts_expired += 1
            await _advance_run(session, run=run, report=report)


async def _recover_waits(session: AsyncSession, *, now: datetime, report: RecoveryReport) -> None:
    # 1. Просроченные вопросы (безмодельных узлов и durable-приостановленных ходов).
    questions = list(
        (
            await session.execute(
                select(Question).where(
                    Question.status == QUESTION_PENDING,
                    Question.expires_at <= now,
                )
            )
        )
        .scalars()
        .all()
    )
    for question in questions:
        stored = await expire_question(session, question=question)
        if stored.status != QUESTION_EXPIRED:
            continue
        report.questions_expired += 1
        if stored.turn_id is not None:
            turn = await session.get(AgentTurn, stored.turn_id)
            if turn is not None and turn.status == TURN_WAITING_HUMAN:
                await enqueue_resume_turn(session, turn=turn)
        if stored.node_execution_id is not None:
            node_exec = await session.get(NodeExecution, stored.node_execution_id)
            if node_exec is not None:
                run = await session.get(ExecutionRun, node_exec.run_id)
                if run is not None:
                    await _advance_run(session, run=run, report=report)

    # 2. Просроченные подтверждения (`task_acceptance`, `plan_change`, `tool_call`).
    approvals = list(
        (
            await session.execute(
                select(Approval).where(
                    Approval.status == APPROVAL_PENDING,
                    Approval.expires_at <= now,
                )
            )
        )
        .scalars()
        .all()
    )
    for approval in approvals:
        run_id = approval.execution_run_id or approval.run_id
        run = await session.get(ExecutionRun, run_id) if run_id is not None else None
        workspace_id = (
            run.workspace_id
            if run is not None
            else await _approval_workspace(session, approval=approval)
        )
        if workspace_id is None:
            continue
        await expire_approval(session, workspace_id=workspace_id, approval=approval, now=now)
        if approval.status != APPROVAL_EXPIRED:
            continue
        report.approvals_expired += 1
        if approval.kind == APPROVAL_KIND_PLAN_CHANGE and approval.plan_version_id is not None:
            version = await session.get(WorkflowVersion, approval.plan_version_id)
            if version is not None:
                await expire_version(session, workspace_id=workspace_id, version=version, now=now)
                report.versions_expired += 1
        if (
            approval.kind in (APPROVAL_KIND_TASK_ACCEPTANCE, APPROVAL_KIND_TOOL_CALL)
            and run is not None
        ):
            await _advance_run(session, run=run, report=report)


async def _approval_workspace(session: AsyncSession, *, approval: Approval) -> uuid.UUID | None:
    from app.agent.models import AgentSession
    from app.office.models import Task

    if approval.session_id is not None:
        sess = await session.get(AgentSession, approval.session_id)
        if sess is not None:
            return sess.workspace_id
    if approval.task_id is not None:
        task = await session.get(Task, approval.task_id)
        if task is not None:
            return task.workspace_id
    return None


async def _recover_signals(session: AsyncSession, *, report: RecoveryReport) -> None:
    runs = list(
        (await session.execute(select(ExecutionRun).where(ExecutionRun.status == RUN_RUNNING)))
        .scalars()
        .all()
    )
    for run in runs:
        if not await _needs_tick(session, run=run):
            continue
        if await _has_pending_tick(session, run=run):
            continue
        await enqueue_tick(session, run=run, task_id=run.task_id)
        report.runs_advanced += 1


async def _needs_tick(session: AsyncSession, *, run: ExecutionRun) -> bool:
    active = list(
        (
            await session.execute(
                select(NodeExecution).where(
                    NodeExecution.run_id == run.id,
                    NodeExecution.status.in_(ATTEMPT_ACTIVE_STATUSES),
                )
            )
        )
        .scalars()
        .all()
    )
    if not active:
        return True
    for item in active:
        if item.status == ATTEMPT_QUEUED and item.turn_id is None and item.started_at is None:
            return True
    return False


async def _has_pending_tick(session: AsyncSession, *, run: ExecutionRun) -> bool:
    stmt = select(Job.id).where(
        Job.type.in_((EXECUTION_TICK_JOB, LEGACY_WORKFLOW_ADVANCE_JOB)),
        Job.status.in_((STATUS_QUEUED, STATUS_RUNNING)),
        Job.payload["run_id"].as_string() == str(run.id),
    )
    return (await session.execute(stmt.limit(1))).scalar_one_or_none() is not None


async def _advance_run(session: AsyncSession, *, run: ExecutionRun, report: RecoveryReport) -> None:
    if run.status not in RUN_ACTIVE_STATUSES:
        return
    if await _has_pending_tick(session, run=run):
        return
    await enqueue_tick(session, run=run, task_id=run.task_id)
    report.runs_advanced += 1


register_handler(RECOVER_JOB, execution_recover_handler)
register_handler(LEGACY_RECOVER_JOB, execution_recover_handler)
