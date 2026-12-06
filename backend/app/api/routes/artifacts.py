"""Маршруты артефактов офиса: список артефактов задачи и чтение одного артефакта (D13).

Маршруты `GET /tasks/{task_id}/artifacts` и `GET /artifacts/{artifact_id}` отдают
артефакты задачи в порядке появления и один артефакт по идентификатору.

Обработчики тонкие: право `artifact.read` проверяет policy-слой (`authorize`) до
операции, ответ собирается из доменного объекта. Содержимое артефакта — это состояние
задачи, которое читает интерфейс, поэтому в ответе API оно есть; в журнал событий,
метрики, логи и спаны оно не попадает — за это отвечает сервисный слой (D11).

Пути заданы без префикса workspace: workspace задачи берётся из самой задачи,
workspace артефакта — из самого артефакта. Задача и артефакт чужого workspace не
раскрываются: policy-слой отвечает 404, недостаточная роль или область токена — 403
с событием отказа.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor
from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.core.errors import NotFoundError
from app.identity.policy import Action, ActorContext, authorize
from app.office.artifacts import get_artifact, list_task_artifacts
from app.office.models import Artifact, Task

router = APIRouter(route_class=TransactionalRoute, tags=["office"])


class ArtifactItem(BaseModel):
    """Артефакт: вид, название, содержимое или адрес, метаданные и время появления."""

    id: uuid.UUID
    kind: str
    title: str
    content: str | None
    url: str | None
    metadata: dict[str, Any]
    created_at: datetime


class ArtifactListResponse(BaseModel):
    """Список артефактов задачи в порядке появления."""

    artifacts: list[ArtifactItem]


async def _task_scope(session: AsyncSession, *, task_id: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    """Workspace и проект задачи: идентификаторы нужны policy-слою для проверки прав.

    Задача ищется по идентификатору: право на саму задачу ещё не проверено, а
    workspace задачи известен только из неё. Чужая задача не раскрывается —
    policy-слой отвечает 404, когда участник не состоит в workspace задачи.
    """

    task = await session.get(Task, task_id)
    if task is None:
        raise NotFoundError("Задача не найдена")
    return task.workspace_id, task.project_id


async def _artifact_scope(
    session: AsyncSession, *, artifact_id: uuid.UUID
) -> tuple[uuid.UUID, uuid.UUID | None]:
    """Workspace и проект артефакта: идентификаторы нужны policy-слою.

    Артефакт ищется по идентификатору: workspace артефакта известен только из него
    самого, а право на артефакт ещё не проверено. Чужой артефакт не раскрывается —
    policy-слой отвечает 404.
    """

    artifact = await session.get(Artifact, artifact_id)
    if artifact is None:
        raise NotFoundError("Артефакт не найден")
    task = await session.get(Task, artifact.task_id)
    return artifact.workspace_id, task.project_id if task is not None else None


def _item(artifact: Artifact) -> ArtifactItem:
    """Артефакт в ответе API: вид, название, содержимое или адрес и метаданные."""

    return ArtifactItem(
        id=artifact.id,
        kind=artifact.kind,
        title=artifact.title,
        content=artifact.content,
        url=artifact.url,
        metadata=dict(artifact.metadata_),
        created_at=artifact.created_at,
    )


@router.get("/tasks/{task_id}/artifacts", response_model=ArtifactListResponse)
async def list_task_artifacts_endpoint(
    task_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> ArtifactListResponse:
    """Артефакты задачи в порядке появления: вид, название, содержимое и метаданные."""

    workspace_id, project_id = await _task_scope(session, task_id=task_id)
    await authorize(
        session, actor, Action.ARTIFACT_READ, workspace_id=workspace_id, project_id=project_id
    )
    artifacts = await list_task_artifacts(session, workspace_id=workspace_id, task_id=task_id)
    return ArtifactListResponse(artifacts=[_item(artifact) for artifact in artifacts])


@router.get("/artifacts/{artifact_id}", response_model=ArtifactItem)
async def get_artifact_endpoint(
    artifact_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> ArtifactItem:
    """Один артефакт: содержимое, адрес и метаданные."""

    workspace_id, project_id = await _artifact_scope(session, artifact_id=artifact_id)
    await authorize(
        session,
        actor,
        Action.ARTIFACT_READ,
        workspace_id=workspace_id,
        project_id=project_id,
    )
    artifact = await get_artifact(session, workspace_id=workspace_id, artifact_id=artifact_id)
    return _item(artifact)
