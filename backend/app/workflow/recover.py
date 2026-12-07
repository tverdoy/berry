"""Периодическое восстановление прогонов workflow: потерянный исполнитель и сигнал (D11).

Задача `workflow.recover` раз в 30 секунд возвращает прогон к жизни после сбоя
воркера:

- попытка с истёкшим lease переводится в отказ с кодом `executor_lost`, а попытка
  с истёкшим сроком ноды — с кодом `node_timeout`;
- попытка, чей ход уже завершён, закрывается по итогу хода;
- прогон без активной попытки и без задачи продвижения снова получает
  `workflow.advance`: сигнал о завершении был потерян;
- истёкшие вопросы и подтверждения нод без модели закрываются по сроку.

Восстановление не решает, что делать прогону: выбор ребра, ретраи и лимиты остаются
за движком. Периодическая задача только закрывает зависшие записи и доставляет
сигнал, поэтому повторный прогон безопасен (D10, D11).

Модуль импортирует `app.office` (вопросы и подтверждения) и `app.worker` (очередь):
движок знает офис и очередь, офис о движке не знает (D1).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import AgentTurn
from app.agent.turns import FINAL_STATUSES as TURN_FINAL_STATUSES
from app.core.logging import get_logger
from app.office.approvals import expire_approval
from app.office.contracts import (
    APPROVAL_EXPIRED,
    APPROVAL_KIND_TASK_ACCEPTANCE,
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
    ATTEMPT_FINAL_STATUSES,
    ATTEMPT_QUEUED,
    ATTEMPT_RUNNING,
    RUN_ACTIVE_STATUSES,
    RUN_RUNNING,
)
from app.workflow.engine import (
    WORKFLOW_ADVANCE_JOB,
    enqueue_advance,
    finish_attempt_by_turn,
)
from app.workflow.models import NodeAttempt, WorkflowRun

log = get_logger(__name__)

# Тип периодической задачи и интервал её постановки в очередь (D11).
RECOVER_JOB = "workflow.recover"
RECOVER_INTERVAL_SECONDS = 30


@dataclass(slots=True)
class RecoveryReport:
    """Итог восстановления: сколько попыток, ожиданий и прогонов поправлено (D11)."""

    attempts_lost: int = 0
    attempts_expired: int = 0
    attempts_finished: int = 0
    runs_advanced: int = 0
    questions_expired: int = 0
    approvals_expired: int = 0


async def recover_runs(session: AsyncSession, *, now: datetime | None = None) -> RecoveryReport:
    """Восстанавливает прогоны после сбоя воркера (D11).

    Возвращает отчёт о том, что поправлено. Попытка в итоговом состоянии, попытка с
    живым исполнителем и прогон с задачей продвижения в очереди не меняются.
    """

    moment = now or datetime.now(UTC)
    report = RecoveryReport()
    await _recover_attempts(session, now=moment, report=report)
    await _recover_waits(session, now=moment, report=report)
    await _recover_signals(session, report=report)
    return report


async def workflow_recover_handler(session: AsyncSession, _: Job) -> None:
    """Периодическое восстановление прогонов (D11).

    Задача ставится раз в 30 секунд: прогон, оставшийся без движения после падения
    воркера, не должен ждать ручного вмешательства. Транзакцию коммитит обработчик:
    состояние попыток, события и задачи продвижения публикуются вместе.
    """

    report = await recover_runs(session)
    await session.commit()
    log.info(
        "workflow.recover_job",
        attempts_lost=report.attempts_lost,
        attempts_expired=report.attempts_expired,
        attempts_finished=report.attempts_finished,
        runs_advanced=report.runs_advanced,
        questions_expired=report.questions_expired,
        approvals_expired=report.approvals_expired,
    )


async def _recover_attempts(
    session: AsyncSession, *, now: datetime, report: RecoveryReport
) -> None:
    """Попытки, оставшиеся работать без исполнителя: lease, срок и завершённый ход.

    Ход завершённый проверяется первым: его итог важнее потери исполнителя, потому что
    работа уже сделана (D8).
    """

    attempts = list(
        (await session.execute(select(NodeAttempt).where(NodeAttempt.status == ATTEMPT_RUNNING)))
        .scalars()
        .all()
    )
    for attempt in attempts:
        run = await session.get(WorkflowRun, attempt.run_id)
        if run is None:
            continue
        turn = (
            await session.get(AgentTurn, attempt.turn_id) if attempt.turn_id is not None else None
        )
        if turn is not None and turn.status in TURN_FINAL_STATUSES:
            # Ход завершён, а попытка осталась работать: закрываем её по итогу хода.
            finished = await finish_attempt_by_turn(session, run=run, attempt=attempt)
            if finished.status not in ATTEMPT_FINAL_STATUSES:
                continue
            report.attempts_finished += 1
            await _advance_run(session, run=run, report=report)
            continue
        if attempt.lease_expires_at is not None and attempt.lease_expires_at < now:
            # Исполнитель потерян: lease истёк, а попытка продолжает считаться рабочей.
            await lose_executor(session, attempt=attempt)
            report.attempts_lost += 1
            await _advance_run(session, run=run, report=report)
            continue
        if attempt.deadline_at is not None and attempt.deadline_at < now:
            # Срок ноды истёк: работа дольше не должна продолжаться.
            await expire_attempt(session, attempt=attempt)
            report.attempts_expired += 1
            await _advance_run(session, run=run, report=report)


async def _recover_waits(session: AsyncSession, *, now: datetime, report: RecoveryReport) -> None:
    """Истёкшие вопросы и подтверждения нод без модели: ожидание закрывается по сроку.

    Закрытие ожидания переводит попытку в отказ по коду `question_timeout` или
    `approval_timeout` и отдаёт прогон ребру `failure` (D9).
    """

    run_ids = await _active_run_ids(session)
    if not run_ids:
        return
    attempts = list(
        (
            await session.execute(
                select(NodeAttempt).where(
                    NodeAttempt.run_id.in_(run_ids),
                    NodeAttempt.step_id.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    by_step = {attempt.step_id: attempt for attempt in attempts}

    questions = list(
        (
            await session.execute(
                select(Question).where(
                    Question.status == QUESTION_PENDING,
                    Question.expires_at <= now,
                    Question.step_id.in_(list(by_step)),
                )
            )
        )
        .scalars()
        .all()
    )
    for question in questions:
        attempt = by_step.get(question.step_id)
        if attempt is None:
            continue
        stored = await expire_question(session, question=question)
        if stored.status != QUESTION_EXPIRED:
            continue
        report.questions_expired += 1
        run = await session.get(WorkflowRun, attempt.run_id)
        if run is not None:
            await _advance_run(session, run=run, report=report)

    approvals = list(
        (
            await session.execute(
                select(Approval).where(
                    Approval.status == APPROVAL_PENDING,
                    Approval.kind == APPROVAL_KIND_TASK_ACCEPTANCE,
                    Approval.expires_at <= now,
                    Approval.run_id.in_(run_ids),
                )
            )
        )
        .scalars()
        .all()
    )
    for approval in approvals:
        if approval.run_id is None:
            continue
        run = await session.get(WorkflowRun, approval.run_id)
        if run is None:
            continue
        await expire_approval(session, workspace_id=run.workspace_id, approval=approval, now=now)
        if approval.status != APPROVAL_EXPIRED:
            continue
        report.approvals_expired += 1
        await _advance_run(session, run=run, report=report)


async def _recover_signals(session: AsyncSession, *, report: RecoveryReport) -> None:
    """Прогоны без активной попытки и без задачи продвижения: сигнал потерян (D11).

    Повторный сигнал не создаёт вторую попытку: продвижение идемпотентно (D10).
    """

    runs = list(
        (await session.execute(select(WorkflowRun).where(WorkflowRun.status == RUN_RUNNING)))
        .scalars()
        .all()
    )
    for run in runs:
        if not await _needs_advance(session, run=run):
            continue
        if await _has_pending_advance(session, run=run):
            continue
        await enqueue_advance(session, run=run, task_id=run.task_id)
        report.runs_advanced += 1


async def _needs_advance(session: AsyncSession, *, run: WorkflowRun) -> bool:
    """Прогон ждёт продвижения: активной попытки у него нет (D11)."""

    attempt = (
        await session.get(NodeAttempt, run.current_attempt_id)
        if run.current_attempt_id is not None
        else None
    )
    if attempt is None:
        # Попыток нет: первая попытка не создана, сигнал о старте потерян.
        return True
    if attempt.status in ATTEMPT_FINAL_STATUSES:
        # Попытка закрыта: следующая нода не выбрана, сигнал о завершении потерян.
        return True
    if attempt.status == ATTEMPT_QUEUED and attempt.step_id is None and attempt.turn_id is None:
        # Попытка создана, но не подготовлена: постановка в исполнение потеряна.
        return True
    return False


async def _has_pending_advance(session: AsyncSession, *, run: WorkflowRun) -> bool:
    """Есть ли задача продвижения прогона в очереди: сигнал ещё не потерян (D11)."""

    stmt = select(Job.id).where(
        Job.type == WORKFLOW_ADVANCE_JOB,
        Job.status.in_((STATUS_QUEUED, STATUS_RUNNING)),
        Job.payload["run_id"].as_string() == str(run.id),
    )
    return (await session.execute(stmt.limit(1))).scalar_one_or_none() is not None


async def _advance_run(session: AsyncSession, *, run: WorkflowRun, report: RecoveryReport) -> None:
    """Ставит задачу продвижения прогона: сигнал потерян (D11)."""

    if run.status not in RUN_ACTIVE_STATUSES:
        return
    if await _has_pending_advance(session, run=run):
        return
    await enqueue_advance(session, run=run, task_id=run.task_id)
    report.runs_advanced += 1


async def _active_run_ids(session: AsyncSession) -> list[uuid.UUID]:
    """Активные прогоны: только их ожидания восстанавливаются."""

    result = await session.execute(
        select(WorkflowRun.id).where(WorkflowRun.status.in_(RUN_ACTIVE_STATUSES))
    )
    return list(result.scalars().all())


register_handler(RECOVER_JOB, workflow_recover_handler)
