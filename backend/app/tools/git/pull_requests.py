"""Открытые pull request'ы проекта: запись состояния и событие аудита (D7).

Запись PR хранит номер, адрес и ветки: по проекту видно, что агент публиковал.
Открытие PR публикуется событием git.pull_request_opened в той же транзакции,
что и запись (D3, D10).
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.events.publisher import publish
from app.tools.events import GIT_PULL_REQUEST_OPENED
from app.tools.models import PullRequest

log = get_logger(__name__)

# Статус открытого pull request'а.
PULL_REQUEST_OPEN = "open"


async def record_pull_request(
    session: AsyncSession,
    *,
    project_id: uuid.UUID,
    provider: str,
    repository: str,
    head_branch: str,
    base_branch: str,
    title: str,
    number: int | None = None,
    url: str | None = None,
    session_id: uuid.UUID | None = None,
    turn_id: uuid.UUID | None = None,
    workspace_id: uuid.UUID | None = None,
    status: str = PULL_REQUEST_OPEN,
) -> PullRequest:
    """Сохраняет открытый pull request и публикует событие аудита."""

    row = PullRequest(
        project_id=project_id,
        session_id=session_id,
        turn_id=turn_id,
        provider=provider,
        repository=repository,
        number=number,
        url=url,
        title=title,
        head_branch=head_branch,
        base_branch=base_branch,
        status=status,
    )
    session.add(row)
    await session.flush()
    await publish(
        session,
        event_type=GIT_PULL_REQUEST_OPENED,
        payload={
            "entity_id": str(row.id),
            "project_id": str(project_id),
            "session_id": str(session_id) if session_id is not None else None,
            "turn_id": str(turn_id) if turn_id is not None else None,
            "provider": provider,
            "repository": repository,
            "number": number,
            "url": url,
            "title_length": len(title),
            "head_branch": head_branch,
            "base_branch": base_branch,
        },
        idempotency_key=f"pull_request:{row.id}:opened",
        workspace_id=workspace_id,
    )
    await _create_step_artifact(session, row=row)
    log.info(
        "git.pull_request_opened",
        project_id=str(project_id),
        provider=provider,
        repository=repository,
        number=number,
    )
    return row


async def _create_step_artifact(session: AsyncSession, *, row: PullRequest) -> None:
    """Артефакт вида `pull_request` у задачи шага, которому принадлежит ход (D9).

    Ход вне шага задачи артефакта не создаёт: PR основной сессии и саб-агента к задаче
    не относится. Артефакт создаётся в той же транзакции, что и запись PR: откат
    отменяет и PR, и артефакт.

    Данные провайдера не должны ломать запись PR: название без текста заменяется
    названием по номеру, а название и адрес обрезаются по границам колонок артефакта.
    """

    if row.session_id is None:
        return
    # Локальный импорт: слой тулзов зависит от офиса, а офис — от контрактов тулзов.
    from app.agent.models import AgentSession
    from app.office.artifacts import MAX_TITLE_LENGTH, MAX_URL_LENGTH, create_artifact
    from app.office.contracts import ARTIFACT_PULL_REQUEST
    from app.office.models import Task, TaskStep

    agent_session = await session.get(AgentSession, row.session_id)
    if agent_session is None or agent_session.task_id is None or agent_session.step_id is None:
        return
    task = await session.get(Task, agent_session.task_id)
    step = await session.get(TaskStep, agent_session.step_id)
    if task is None or step is None:
        return

    await create_artifact(
        session,
        workspace_id=task.workspace_id,
        task=task,
        step=step,
        kind=ARTIFACT_PULL_REQUEST,
        title=_artifact_title(row, limit=MAX_TITLE_LENGTH),
        content=None if row.url else _artifact_location(row),
        url=row.url[:MAX_URL_LENGTH] if row.url else None,
        metadata={
            "provider": row.provider,
            "repository": row.repository,
            "number": row.number,
            "head_branch": row.head_branch,
            "base_branch": row.base_branch,
        },
    )


def _artifact_title(row: PullRequest, *, limit: int) -> str:
    """Название артефакта: заголовок PR или его номер, если провайдер не дал заголовка."""

    title = (row.title or "").strip()
    if not title:
        title = f"Pull request #{row.number}" if row.number is not None else "Pull request"
    return title[:limit]


def _artifact_location(row: PullRequest) -> str:
    """Содержимое артефакта без адреса: репозиторий, номер и ветки PR."""

    number = f"#{row.number}" if row.number is not None else ""
    return f"Pull request {number} в {row.repository}: {row.head_branch} -> {row.base_branch}"


async def list_pull_requests(
    session: AsyncSession,
    *,
    project_id: uuid.UUID,
    limit: int = 50,
) -> list[PullRequest]:
    """Список pull request'ов проекта: новые первыми."""

    result = await session.execute(
        select(PullRequest)
        .where(PullRequest.project_id == project_id)
        .order_by(PullRequest.created_at.desc(), PullRequest.id.desc())
        .limit(limit)
    )
    return list(result.scalars().all())
