"""Триаж предложений улучшения: решение человека, превращение в задачу и чтение (D8, D9, D15).

Решение принимает участник с правом `imp.triage`: `accepted` или `rejected` с необязательным
комментарием. Решение идемпотентно: повторное решение отвечает 409, а первое остаётся в
журнале. Срок ожидания триажа не отклоняет предложение автоматически: по его истечении
следующий анализ фиксирует находку `imp_triage_stalled`, а IMP остаётся в статусе `proposed`.

Принятый IMP превращается в обычную задачу доски: в `tasks.imp_id` пишется идентификатор
IMP, в IMP — `result_task_id`, а события `imp.converted` и `task.created` публикуются в одной
транзакции.

Тексты предложения и комментарий решения живут в состоянии: в журнал уходят только
идентификаторы, статусы и длины (D16).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.coo.contracts import (
    DECISIONS,
    ERROR_IMP_ALREADY_CONVERTED,
    ERROR_IMP_ALREADY_DECIDED,
    ERROR_IMP_NOT_ACCEPTED,
    IMP_ACCEPTED,
    IMP_CONVERTED,
    IMP_PROPOSED,
)
from app.coo.events import IMP_CONVERTED as EVENT_IMP_CONVERTED
from app.coo.events import IMP_DECIDED as EVENT_IMP_DECIDED
from app.coo.improvements import CooConflictError, CooValidationError
from app.coo.models import CooFinding, Improvement
from app.core.errors import NotFoundError
from app.events.publisher import publish
from app.observability.metrics import record_coo_improvement, record_coo_improvement_decision
from app.office.models import Task
from app.office.tasks import create_task

# Предел страницы списка предложений: один ответ не раздувается без границ.
MAX_IMPROVEMENTS_LIMIT = 100
DEFAULT_IMPROVEMENTS_LIMIT = 50


async def get_improvement(session: AsyncSession, *, imp_id: uuid.UUID) -> Improvement:
    """Предложение по идентификатору; его workspace нужен policy-слою."""

    improvement = (
        await session.execute(select(Improvement).where(Improvement.id == imp_id))
    ).scalar_one_or_none()
    if improvement is None:
        raise NotFoundError("Предложение улучшения не найдено")
    return improvement


async def load_improvement_findings(
    session: AsyncSession, *, improvement: Improvement
) -> list[CooFinding]:
    """Находки предложения: только идентификаторы из `finding_ids`, без текстов (D7)."""

    ids: list[uuid.UUID] = []
    for raw in improvement.finding_ids or ():
        try:
            ids.append(uuid.UUID(str(raw)))
        except (TypeError, ValueError):
            # Идентификатор не разобрался: находка не показывается, карточка не падает.
            continue
    if not ids:
        return []
    rows = list(
        (await session.execute(select(CooFinding).where(CooFinding.id.in_(ids)))).scalars().all()
    )
    return sorted(rows, key=lambda row: str(row.id))


async def decide_improvement(
    session: AsyncSession,
    *,
    improvement: Improvement,
    decision: str,
    comment: str | None,
    actor_id: uuid.UUID | None,
    now: datetime | None = None,
) -> Improvement:
    """Решение человека по предложению: `accepted` или `rejected` (D8).

    Повторное решение отвечает 409 с кодом `imp_already_decided`: первое решение остаётся
    в журнале. Событие `imp.decided` класса `audit` публикуется в той же транзакции.
    """

    if decision not in DECISIONS:
        raise CooValidationError(f"Решение должно быть одним из: {', '.join(DECISIONS)}")
    if improvement.status != IMP_PROPOSED:
        raise CooConflictError(
            "Решение по предложению уже принято",
            coo_code=ERROR_IMP_ALREADY_DECIDED,
        )
    moment = now or datetime.now(UTC)
    clean_comment = (comment or "").strip() or None
    improvement.status = decision
    improvement.decided_by = actor_id
    improvement.decided_at = moment
    improvement.decision_comment = clean_comment
    improvement.updated_at = moment
    await publish(
        session,
        event_type=EVENT_IMP_DECIDED,
        payload={
            "entity_id": str(improvement.id),
            "workspace_id": str(improvement.workspace_id),
            "project_id": str(improvement.project_id),
            "status": decision,
            "decision": decision,
            "decided_by": str(actor_id) if actor_id is not None else None,
            "comment_length": len(clean_comment or ""),
        },
        idempotency_key=f"imp:{improvement.id}:decided",
        workspace_id=improvement.workspace_id,
    )
    record_coo_improvement(status=decision)
    if improvement.created_at is not None:
        waited = max((moment - improvement.created_at).total_seconds(), 0.0)
        record_coo_improvement_decision(seconds=waited)
    return improvement


async def convert_improvement(
    session: AsyncSession,
    *,
    improvement: Improvement,
    actor_id: uuid.UUID | None,
    now: datetime | None = None,
) -> Task:
    """Превращает принятое предложение в задачу доски (D9).

    Задача создаётся сервисом офиса, поэтому событие `task.created` публикуется им же;
    `imp.converted` публикуется здесь — обе записи попадают в одну транзакцию маршрута.
    """

    if improvement.status == IMP_CONVERTED:
        raise CooConflictError(
            "Предложение уже превращено в задачу",
            coo_code=ERROR_IMP_ALREADY_CONVERTED,
        )
    if improvement.status != IMP_ACCEPTED:
        raise CooConflictError(
            "Превратить в задачу можно только принятое предложение",
            coo_code=ERROR_IMP_NOT_ACCEPTED,
        )
    moment = now or datetime.now(UTC)
    task = await create_task(
        session,
        workspace_id=improvement.workspace_id,
        project_id=improvement.project_id,
        title=improvement.title,
        description=f"Предложение улучшения {improvement.id}\n\n{improvement.summary}",
        created_by=actor_id,
    )
    task.imp_id = improvement.id
    improvement.result_task_id = task.id
    improvement.status = IMP_CONVERTED
    improvement.updated_at = moment
    await publish(
        session,
        event_type=EVENT_IMP_CONVERTED,
        payload={
            "entity_id": str(improvement.id),
            "workspace_id": str(improvement.workspace_id),
            "project_id": str(improvement.project_id),
            "status": IMP_CONVERTED,
            "result_task_id": str(task.id),
        },
        idempotency_key=f"imp:{improvement.id}:converted",
        workspace_id=improvement.workspace_id,
    )
    record_coo_improvement(status=IMP_CONVERTED)
    return task


async def list_improvements(
    session: AsyncSession,
    *,
    workspace_ids: Sequence[uuid.UUID],
    project_id: uuid.UUID | None = None,
    project_ids: Sequence[uuid.UUID] | None = None,
    status: str | None = None,
    limit: int = DEFAULT_IMPROVEMENTS_LIMIT,
    offset: int = 0,
) -> list[Improvement]:
    """Предложения workspace от новых к старым с фильтрами по проекту и статусу (D15).

    Список без фильтра по проекту ограничивается видимыми участнику проектами:
    предложения закрытого проекта в общий список не попадают.
    """

    stmt = select(Improvement).where(Improvement.workspace_id.in_(list(workspace_ids)))
    if project_id is not None:
        stmt = stmt.where(Improvement.project_id == project_id)
    elif project_ids is not None:
        stmt = stmt.where(Improvement.project_id.in_(list(project_ids)))
    if status is not None:
        stmt = stmt.where(Improvement.status == status)
    stmt = stmt.order_by(Improvement.created_at.desc(), Improvement.id.desc())
    stmt = stmt.limit(limit).offset(offset)
    return list((await session.execute(stmt)).scalars().all())


async def list_task_improvements(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task_id: uuid.UUID,
) -> list[Improvement]:
    """Предложения задачи: исходное и созданное из него (D9, D15)."""

    stmt = (
        select(Improvement)
        .where(
            Improvement.workspace_id == workspace_id,
            or_(Improvement.task_id == task_id, Improvement.result_task_id == task_id),
        )
        .order_by(Improvement.created_at.desc(), Improvement.id.desc())
    )
    return list((await session.execute(stmt)).scalars().all())
