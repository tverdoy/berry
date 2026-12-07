"""Отмена хода шага: запрос отмены хода и отмена того, что ход оставил ожидающим (D3, D5).

Модуль склеивает отмену хода с отменой ожидающих вопросов и подтверждений этого хода:
шаг отменён — ход должен остановиться, а человек не должен ждать ответа, которого уже
не будет (D5, D6).

Песочницу хода останавливает воркер, когда отменённый ход завершается: запрос отмены
переводит ход в `cancelled`, а контекст сборки хода закрывает песочницу в любом исходе
(D1, D5). Слой офиса не импортирует слой тулзов и контейнер не останавливает сам —
границы слоёв из D1.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import AgentTurn
from app.agent.turns import FINAL_STATUSES, request_cancel
from app.office.approvals import cancel_pending_approvals
from app.office.models import TaskStep
from app.office.questions import cancel_pending_questions


@dataclass(frozen=True, slots=True)
class TurnCancelResult:
    """Итог отмены хода шага: что сделано по ходу.

    `cancel_requested` — ход получил запрос отмены; `questions_cancelled` и
    `approvals_cancelled` — сколько ожидающих вопросов и подтверждений хода переведено
    в `cancelled`.
    """

    turn_id: uuid.UUID | None = None
    cancel_requested: bool = False
    questions_cancelled: int = 0
    approvals_cancelled: int = 0


async def cancel_step_turn(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    step: TaskStep,
    now: datetime | None = None,
) -> TurnCancelResult:
    """Просит отменить ход шага и отменяет его ожидающие вопросы и подтверждения.

    Шаг без хода отменять нечего: возвращается пустой итог. Завершённый ход не
    отменяется — он уже не идёт, но его ожидающие вопросы и подтверждения отменяются:
    отвечать на них больше некому.
    """

    turn_id = step.turn_id
    if turn_id is None:
        return TurnCancelResult()

    turn = await session.get(AgentTurn, turn_id)
    if turn is None:
        return TurnCancelResult(turn_id=turn_id)

    requested = False
    if turn.status not in FINAL_STATUSES:
        # Запрос отмены: ход в очереди отменяется сразу, идущий помечается флагом,
        # который проверяет воркер (D3).
        await request_cancel(session, turn=turn)
        requested = True

    questions = await cancel_pending_questions(session, turn_id=turn_id)
    approvals = await cancel_pending_approvals(
        session,
        workspace_id=workspace_id,
        turn_id=turn_id,
        now=now,
    )
    return TurnCancelResult(
        turn_id=turn_id,
        cancel_requested=requested,
        questions_cancelled=questions,
        approvals_cancelled=approvals,
    )
