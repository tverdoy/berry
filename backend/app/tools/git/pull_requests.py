"""Pull request'ы проекта v2: идемпотентный upsert, задача и синхронизация CI/ревью (D5)."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.context import Actor
from app.core.logging import get_logger
from app.events.publisher import publish
from app.tools.events import GIT_PULL_REQUEST_OPENED, GIT_PULL_REQUEST_UPDATED
from app.tools.models import PullRequest

log = get_logger(__name__)

PULL_REQUEST_OPEN = "open"


async def find_open_pull_request(
    session: AsyncSession,
    *,
    project_id: uuid.UUID,
    head_branch: str,
    base_branch: str | None = None,
) -> PullRequest | None:
    """Ищет открытый PR проекта по ветке `head_branch` (и опционально `base_branch`)."""

    stmt = select(PullRequest).where(
        PullRequest.project_id == project_id,
        PullRequest.head_branch == head_branch,
        PullRequest.status == PULL_REQUEST_OPEN,
    )
    if base_branch is not None:
        stmt = stmt.where(PullRequest.base_branch == base_branch)
    stmt = stmt.order_by(PullRequest.created_at.desc()).limit(1)
    return (await session.execute(stmt)).scalar_one_or_none()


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
    task_id: uuid.UUID | None = None,
    workspace_id: uuid.UUID | None = None,
    status: str = PULL_REQUEST_OPEN,
    ci_status: str | None = None,
    review_summary: dict[str, Any] | None = None,
) -> PullRequest:
    """Идемпотентно создаёт или обновляет открытый pull request и публикует событие аудита (D5)."""

    resolved_task_id = task_id
    if resolved_task_id is None and session_id is not None:
        from app.agent.models import AgentSession

        agent_session = await session.get(AgentSession, session_id)
        if agent_session is not None:
            resolved_task_id = agent_session.task_id

    existing = await find_open_pull_request(
        session, project_id=project_id, head_branch=head_branch, base_branch=base_branch
    )
    if existing is not None:
        existing.provider = provider
        existing.repository = repository
        if number is not None:
            existing.number = number
        if url is not None:
            existing.url = url
        if title:
            existing.title = title
        existing.status = status
        if ci_status is not None:
            existing.ci_status = ci_status
        if review_summary is not None:
            existing.review_summary = review_summary
        if resolved_task_id is not None and existing.task_id is None:
            existing.task_id = resolved_task_id
        if turn_id is not None:
            existing.turn_id = turn_id
        await session.flush()
        await publish(
            session,
            event_type=GIT_PULL_REQUEST_UPDATED,
            payload={
                "entity_id": str(existing.id),
                "project_id": str(project_id),
                "provider": existing.provider,
                "repository": existing.repository,
                "number": existing.number,
                "url": existing.url,
                "head_branch": existing.head_branch,
                "base_branch": existing.base_branch,
                "status": existing.status,
                "ci_status": existing.ci_status,
            },
            idempotency_key=f"pull_request:{existing.id}:updated:{uuid.uuid4()}",
            workspace_id=workspace_id,
        )
        log.info(
            "git.pull_request_updated",
            project_id=str(project_id),
            provider=provider,
            repository=repository,
            number=existing.number,
        )
        return existing

    row = PullRequest(
        project_id=project_id,
        session_id=session_id,
        turn_id=turn_id,
        task_id=resolved_task_id,
        provider=provider,
        repository=repository,
        number=number,
        url=url,
        title=title,
        head_branch=head_branch,
        base_branch=base_branch,
        status=status,
        ci_status=ci_status,
        review_summary=review_summary,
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


async def update_pull_request_sync(
    session: AsyncSession,
    *,
    row: PullRequest,
    workspace_id: uuid.UUID | None,
    status: str | None = None,
    ci_status: str | None = None,
    review_summary: dict[str, Any] | None = None,
    actor: Actor | None = None,
) -> bool:
    """Обновляет статус PR / CI / ревью из вебхука или периодического синка и публикует событие."""

    changed = False
    if status is not None and row.status != status:
        row.status = status
        changed = True
    if ci_status is not None and row.ci_status != ci_status:
        row.ci_status = ci_status
        changed = True
    if review_summary is not None and row.review_summary != review_summary:
        row.review_summary = review_summary
        changed = True
    if not changed:
        return False
    await session.flush()
    await publish(
        session,
        event_type=GIT_PULL_REQUEST_UPDATED,
        payload={
            "entity_id": str(row.id),
            "project_id": str(row.project_id),
            "provider": row.provider,
            "repository": row.repository,
            "number": row.number,
            "url": row.url,
            "head_branch": row.head_branch,
            "base_branch": row.base_branch,
            "status": row.status,
            "ci_status": row.ci_status,
        },
        idempotency_key=f"pull_request:{row.id}:sync:{uuid.uuid4()}",
        workspace_id=workspace_id,
        actor=actor,
    )
    return True


async def _create_step_artifact(session: AsyncSession, *, row: PullRequest) -> None:
    """Артефакт вида `pull_request` у задачи шага, которому принадлежит ход (D9)."""

    if row.session_id is None:
        return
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
    title = (row.title or "").strip()
    if not title:
        title = f"Pull request #{row.number}" if row.number is not None else "Pull request"
    return title[:limit]


def _artifact_location(row: PullRequest) -> str:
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
