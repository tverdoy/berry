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
    log.info(
        "git.pull_request_opened",
        project_id=str(project_id),
        provider=provider,
        repository=repository,
        number=number,
    )
    return row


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
