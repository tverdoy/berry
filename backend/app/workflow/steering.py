"""Направляющие заметки (`steering`) для активного узла DAG без отмены прогона (v2, D3)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, ValidationError
from app.events.publisher import publish
from app.office.models import Task
from app.workflow.contracts import ATTEMPT_ACTIVE_STATUSES, RUN_ACTIVE_STATUSES
from app.workflow.events import STEERING_SENT
from app.workflow.models import ExecutionRun, NodeExecution, NodeSteeringNote


async def create_steering_note(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task_id: uuid.UUID,
    content: str,
    author_id: uuid.UUID | None = None,
    node_execution_id: uuid.UUID | None = None,
) -> NodeSteeringNote:
    """Сохраняет steering-заметку для активного узла задачи и публикует `workflow.steering_sent`."""

    text_content = (content or "").strip()
    if not text_content:
        raise ValidationError("Текст направляющего сообщения не может быть пустым")

    task = (
        await session.execute(
            select(Task).where(Task.id == task_id, Task.workspace_id == workspace_id)
        )
    ).scalar_one_or_none()
    if task is None:
        raise NotFoundError("Задача не найдена")

    run = (
        await session.execute(
            select(ExecutionRun)
            .where(
                ExecutionRun.task_id == task.id,
                ExecutionRun.status.in_(RUN_ACTIVE_STATUSES),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if run is None:
        raise ConflictError("У задачи нет активного прогона для отправки steering")

    active_nodes = list(
        (
            await session.execute(
                select(NodeExecution)
                .where(
                    NodeExecution.run_id == run.id,
                    NodeExecution.status.in_(ATTEMPT_ACTIVE_STATUSES),
                )
                .order_by(NodeExecution.created_at, NodeExecution.id)
            )
        )
        .scalars()
        .all()
    )
    if not active_nodes:
        raise ConflictError("У прогона нет активного узла для отправки steering")

    target: NodeExecution | None = None
    if node_execution_id is not None:
        target = next((item for item in active_nodes if item.id == node_execution_id), None)
        if target is None:
            raise ConflictError("Указанный узел не активен в текущем прогоне")
    elif len(active_nodes) == 1:
        target = active_nodes[0]
    else:
        raise ConflictError(
            "В прогоне выполняется несколько параллельных узлов: укажите node_execution_id"
        )

    note = NodeSteeringNote(
        workspace_id=workspace_id,
        task_id=task.id,
        run_id=run.id,
        node_execution_id=target.id,
        turn_id=target.turn_id,
        author_id=author_id,
        content=text_content,
    )
    session.add(note)
    await session.flush()

    await publish(
        session,
        event_type=STEERING_SENT,
        payload={
            "entity_id": str(note.id),
            "workspace_id": str(workspace_id),
            "project_id": str(task.project_id),
            "task_id": str(task.id),
            "run_id": str(run.id),
            "node_execution_id": str(target.id),
            "author_id": str(author_id) if author_id is not None else None,
            "content_length": len(text_content),
        },
        idempotency_key=f"node_steering:{note.id}:sent",
        workspace_id=workspace_id,
    )
    return note


async def list_steering_notes(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task_id: uuid.UUID,
) -> list[NodeSteeringNote]:
    """Заметки steering по задаче в порядке создания."""

    result = await session.execute(
        select(NodeSteeringNote)
        .where(
            NodeSteeringNote.workspace_id == workspace_id,
            NodeSteeringNote.task_id == task_id,
        )
        .order_by(NodeSteeringNote.created_at, NodeSteeringNote.id)
    )
    return list(result.scalars().all())


async def pop_pending_steering_notes_for_turn(
    session: AsyncSession, *, turn_id: uuid.UUID
) -> list[str]:
    """Атомарно извлекает недоставленные steering-заметки узла для следующей итерации хода."""

    execution_id = (
        await session.execute(
            select(NodeExecution.id).where(NodeExecution.turn_id == turn_id).limit(1)
        )
    ).scalar_one_or_none()
    cond = NodeSteeringNote.turn_id == turn_id
    if execution_id is not None:
        cond = (NodeSteeringNote.turn_id == turn_id) | (
            NodeSteeringNote.node_execution_id == execution_id
        )
    rows = list(
        (
            await session.execute(
                select(NodeSteeringNote)
                .where(cond, NodeSteeringNote.delivered_at.is_(None))
                .order_by(NodeSteeringNote.created_at, NodeSteeringNote.id)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return []
    moment = datetime.now(UTC)
    contents: list[str] = []
    for row in rows:
        row.delivered_at = moment
        row.turn_id = turn_id
        contents.append(row.content)
    await session.flush()
    return contents
