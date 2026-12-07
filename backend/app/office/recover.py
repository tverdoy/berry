"""Периодическое восстановление шагов: ход завершён или потерял исполнителя (D15).

Задача `office.recover` раз в минуту закрывает активные шаги, чей ход уже пришёл к итогу
или больше никем не исполняется: ход отказал вместе с задачей в очереди, либо его
исполнитель потерял lease и попытки исчерпаны. Шаг без хода, шаг с живым исполнителем,
шаг в итоговом состоянии и шаг попытки активного прогона не трогаются: шаг попытки
ведёт `workflow.recover` (D1, D11).

Закрытие шага — тот же переход, что и в воркере: итог хода, handoff или принятая приёмка
дают `succeeded`, иначе шаг отказывает с кодом причины хода, а задача переходит в
`blocked` с уведомлением участникам (D3).

Модуль импортирует `app.agent` (переходы хода) и `app.worker.models` (состояние задачи
хода); офис не зависит от `app.identity`, не вызывает модели и не импортирует слой
движка: принадлежность шага попытке активного прогона определяется по таблицам
`node_attempts` и `workflow_runs` (D1).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import bindparam, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import AgentTurn
from app.agent.turns import FINAL_STATUSES, fail_turn
from app.core.logging import get_logger
from app.office.contracts import STEP_ACTIVE_STATUSES
from app.office.models import Task, TaskStep
from app.office.runner import finish_step_turn
from app.office.steps import STEP_FINAL_STATUSES
from app.worker.models import STATUS_DONE, STATUS_FAILED, STATUS_RUNNING, Job

log = get_logger(__name__)

# Тип периодической задачи и интервал её постановки в очередь (D15).
RECOVER_JOB = "office.recover"
RECOVER_INTERVAL_SECONDS = 60

# Код причины хода, потерявшего исполнителя: тот же, что у `app.agent.runtime`
# (`WORKER_INTERRUPTED_CODE`), чтобы причина шага и хода совпадала.
TURN_EXECUTOR_LOST_CODE = "worker_interrupted"

# Попытки незавершённого прогона: их шаги ведёт `workflow.recover`, а не офис (D1, D11).
# Активный прогон — тот, у которого не заполнен `finished_at`; статус прогона офис не
# дублирует, поэтому условие не расходится с контрактом движка.
_ACTIVE_RUN_ATTEMPTS = text(
    "SELECT attempt.id FROM node_attempts AS attempt "
    "JOIN workflow_runs AS workflow_run ON workflow_run.id = attempt.run_id "
    "WHERE attempt.id IN :attempt_ids AND workflow_run.finished_at IS NULL"
).bindparams(bindparam("attempt_ids", expanding=True))


async def recover_steps(session: AsyncSession, *, now: datetime | None = None) -> int:
    """Закрывает активные шаги, чей ход завершён или потерял исполнителя (D15).

    Возвращает число закрытых шагов. Шаг в итоговом состоянии, шаг без хода, шаг с
    живым исполнителем и шаг попытки активного прогона не меняются. Ход, который никто
    не исполнит, переводится в отказ с кодом потери исполнителя, затем шаг закрывается
    по итогу хода.
    """

    moment = now or datetime.now(UTC)
    steps = list(
        (
            await session.execute(
                select(TaskStep).where(
                    TaskStep.status.in_(STEP_ACTIVE_STATUSES),
                    TaskStep.turn_id.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    engine_attempts = await _active_run_attempt_ids(
        session, [step.attempt_id for step in steps if step.attempt_id is not None]
    )
    recovered = 0
    for step in steps:
        if step.attempt_id is not None and step.attempt_id in engine_attempts:
            continue
        turn = await session.get(AgentTurn, step.turn_id)
        if turn is None:
            continue
        if turn.status not in FINAL_STATUSES and not await _executor_lost(
            session, turn=turn, now=moment
        ):
            continue
        if turn.status not in FINAL_STATUSES:
            await fail_turn(
                session,
                turn=turn,
                error_code=TURN_EXECUTOR_LOST_CODE,
                error_message="Исполнитель хода потерян: задача хода больше не выполняется",
            )
        task = await session.get(Task, step.task_id)
        if task is None:
            continue
        finished = await finish_step_turn(
            session, workspace_id=task.workspace_id, step=step, turn=turn
        )
        if finished.status not in STEP_FINAL_STATUSES:
            continue
        recovered += 1
        log.info(
            "office.step_recovered",
            step_id=str(finished.id),
            task_id=str(finished.task_id),
            turn_id=str(turn.id),
            status=finished.status,
            error_code=finished.error_code,
        )
    return recovered


async def _active_run_attempt_ids(
    session: AsyncSession, attempt_ids: Sequence[uuid.UUID]
) -> set[uuid.UUID]:
    """Попытки, принадлежащие незавершённому прогону: их шаги ведёт движок."""

    if not attempt_ids:
        return set()
    result = await session.execute(_ACTIVE_RUN_ATTEMPTS, {"attempt_ids": list(attempt_ids)})
    return set(result.scalars().all())


async def _executor_lost(session: AsyncSession, *, turn: AgentTurn, now: datetime) -> bool:
    """Ход, который никто не исполнит: задача хода отказала, завершена без итога или потеряна.

    Задача в очереди `queued` или `running` с живым lease означает, что исполнитель есть или
    его подхватит другой воркер: такой ход не трогается.
    """

    if turn.job_id is None:
        return True
    job = await session.get(Job, turn.job_id)
    if job is None:
        return True
    if job.status in (STATUS_FAILED, STATUS_DONE):
        return True
    return (
        job.status == STATUS_RUNNING
        and job.lease_expires_at is not None
        and job.lease_expires_at < now
        and job.attempts >= job.max_attempts
    )
