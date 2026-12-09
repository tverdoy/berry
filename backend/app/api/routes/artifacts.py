"""Маршруты артефактов офиса: список артефактов задачи и чтение одного артефакта (D13).

Маршруты `GET /tasks/{task_id}/artifacts` и `GET /artifacts/{artifact_id}` отдают
артефакты задачи в порядке появления и один артефакт по идентификатору.

Чтение одного артефакта ограничено настройкой `BERRY_SURFACE_ARTIFACT_MAX_BYTES`:
содержимое обрезается до предела, а ответ содержит полный размер и признак усечения.
Для просмотра ответ дополняется метаданными: для diff — число добавленных и удалённых
строк, для pull request — провайдер, репозиторий, номер, адрес и ветки (D6).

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

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_actor, require_csrf
from app.api.transactions import TransactionalRoute
from app.core.config import get_settings
from app.core.db import get_db_session
from app.core.errors import NotFoundError
from app.identity.policy import Action, ActorContext, authorize
from app.office.artifacts import (
    get_artifact,
    list_artifact_revisions,
    list_task_artifacts,
    update_artifact,
)
from app.office.contracts import ARTIFACT_DIFF, ARTIFACT_PULL_REQUEST
from app.office.models import Artifact, ArtifactRevision, Task

router = APIRouter(route_class=TransactionalRoute, tags=["office"])

# Поля pull request в ответе: провайдер, репозиторий, номер, адрес и ветки (D6).
PULL_REQUEST_KEYS = ("provider", "repository", "number", "url", "head_branch", "base_branch")


class ArtifactItem(BaseModel):
    """Артефакт: вид, название, содержимое или адрес, версия, метаданные и время."""

    id: uuid.UUID
    kind: str
    title: str
    content: str | None
    url: str | None
    version: int = 1
    metadata: dict[str, Any]
    created_at: datetime
    updated_at: datetime | None = None


class ArtifactUpdateRequest(BaseModel):
    """Запрос редактирования `spec`-артефакта человеком."""

    content: str = Field(max_length=1_048_576)
    title: str | None = Field(default=None, max_length=256)


class ArtifactRevisionItem(BaseModel):
    """Ревизия артефакта: номер версии, содержимое (с усечением), автор правки и время."""

    id: uuid.UUID
    artifact_id: uuid.UUID
    version: int
    content: str
    content_bytes: int = 0
    truncated: bool = False
    edited_by: uuid.UUID | None
    created_at: datetime


class ArtifactRevisionListResponse(BaseModel):
    """История ревизий артефакта."""

    revisions: list[ArtifactRevisionItem]


class ArtifactListResponse(BaseModel):
    """Список артефактов задачи в порядке появления."""

    artifacts: list[ArtifactItem]


class ArtifactDetail(ArtifactItem):
    """Артефакт с размером содержимого и признаком усечения (D6).

    `size` — полный размер содержимого в байтах, `size_bytes` — то же значение под
    именем из контракта `design.md`: поверхность читает оба поля.
    """

    size: int | None
    size_bytes: int | None
    truncated: bool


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
    """Артефакт в ответе API: вид, название, содержимое или адрес, версия и метаданные."""

    return ArtifactItem(
        id=artifact.id,
        kind=artifact.kind,
        title=artifact.title,
        content=artifact.content,
        url=artifact.url,
        version=int(artifact.version),
        metadata=dict(artifact.metadata_),
        created_at=artifact.created_at,
        updated_at=artifact.updated_at,
    )


def _revision_item(revision: ArtifactRevision) -> ArtifactRevisionItem:
    limit = max(1, get_settings().surface_artifact_max_bytes)
    content, content_bytes, truncated = _truncated_content(revision.content, limit=limit)
    return ArtifactRevisionItem(
        id=revision.id,
        artifact_id=revision.artifact_id,
        version=int(revision.version),
        content=content or "",
        content_bytes=content_bytes,
        truncated=truncated,
        edited_by=revision.edited_by,
        created_at=revision.created_at,
    )


def _detail_item(artifact: Artifact) -> ArtifactDetail:
    """Артефакт с обрезанным содержимым, размером и метаданными просмотра (D6)."""

    limit = max(1, get_settings().surface_artifact_max_bytes)
    content, size, truncated = _truncated_content(artifact.content, limit=limit)
    data = _item(artifact).model_dump()
    data["content"] = content
    data["metadata"] = _view_metadata(artifact)
    return ArtifactDetail(
        **data,
        size=size,
        size_bytes=size,
        truncated=truncated,
    )


def _truncated_content(content: str | None, *, limit: int) -> tuple[str | None, int, bool]:
    """Обрезает содержимое артефакта до предела байтов (D6).

    Предел считается в байтах UTF-8, а не в символах: многоязычный текст иначе
    превысил бы лимит ответа. Неполный многобайтовый символ на границе отбрасывается,
    поэтому содержимое остаётся текстом.
    """

    if content is None:
        return None, 0, False
    encoded = content.encode("utf-8")
    size = len(encoded)
    if size <= limit:
        return content, size, False
    return encoded[:limit].decode("utf-8", errors="ignore"), size, True


def _view_metadata(artifact: Artifact) -> dict[str, Any]:
    """Метаданные артефакта для просмотра: счётчики diff и поля pull request (D6).

    Метаданные артефактов других видов отдаются как есть: дополнять их нечем.
    """

    metadata = dict(artifact.metadata_)
    if artifact.kind == ARTIFACT_DIFF:
        return _diff_metadata(metadata, content=artifact.content)
    if artifact.kind == ARTIFACT_PULL_REQUEST:
        return _pull_request_metadata(metadata, url=artifact.url)
    return metadata


def _diff_metadata(metadata: dict[str, Any], *, content: str | None) -> dict[str, Any]:
    """Метаданные diff: число добавленных и удалённых строк (D6)."""

    result = dict(metadata)
    added, removed = _diff_line_counts(content)
    result.setdefault("added_lines", added)
    result.setdefault("removed_lines", removed)
    return result


def _pull_request_metadata(metadata: dict[str, Any], *, url: str | None) -> dict[str, Any]:
    """Метаданные pull request: провайдер, репозиторий, номер, адрес и ветки (D6).

    Адрес берётся и из метаданных, и из поля артефакта: git-сервис кладёт его в
    адрес артефакта, а тулз — в метаданные.
    """

    result = dict(metadata)
    if result.get("url") is None and url:
        result["url"] = url
    for key in PULL_REQUEST_KEYS:
        result.setdefault(key, None)
    return result


def _diff_line_counts(content: str | None) -> tuple[int, int]:
    """Число добавленных и удалённых строк diff (D6).

    Разбор построчный и без зависимостей: строка с `+` — добавленная, с `-` —
    удалённая, служебные заголовки (`--- `, `+++ `, `@@`) правками не считаются.
    """

    if not content:
        return 0, 0
    added = 0
    removed = 0
    for raw in content.split("\n"):
        if raw.startswith(("diff --git", "index ", "--- ", "+++ ", "@@")):
            continue
        if raw.startswith("+"):
            added += 1
        elif raw.startswith("-"):
            removed += 1
    return added, removed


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


@router.get("/artifacts/{artifact_id}", response_model=ArtifactDetail)
async def get_artifact_endpoint(
    artifact_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> ArtifactDetail:
    """Один артефакт: содержимое, адрес, метаданные, размер и признак усечения.

    Содержимое длиннее `BERRY_SURFACE_ARTIFACT_MAX_BYTES` обрезается, а ответ
    содержит полный размер содержимого и признак усечения (D6).
    """

    workspace_id, project_id = await _artifact_scope(session, artifact_id=artifact_id)
    await authorize(
        session,
        actor,
        Action.ARTIFACT_READ,
        workspace_id=workspace_id,
        project_id=project_id,
    )
    artifact = await get_artifact(session, workspace_id=workspace_id, artifact_id=artifact_id)
    return _detail_item(artifact)


@router.patch("/artifacts/{artifact_id}", response_model=ArtifactDetail)
async def update_artifact_endpoint(
    artifact_id: uuid.UUID,
    payload: ArtifactUpdateRequest,
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
    _: None = Depends(require_csrf),
) -> ArtifactDetail:
    """Редактирует `spec`-артефакт человеком: сохраняет ревизию и публикует `artifact.updated`."""

    workspace_id, project_id = await _artifact_scope(session, artifact_id=artifact_id)
    await authorize(
        session,
        actor,
        Action.ARTIFACT_WRITE,
        workspace_id=workspace_id,
        project_id=project_id,
    )
    updated = await update_artifact(
        session,
        workspace_id=workspace_id,
        artifact_id=artifact_id,
        content=payload.content,
        title=payload.title,
        edited_by=actor.user_id,
    )
    return _detail_item(updated)


@router.get("/artifacts/{artifact_id}/revisions", response_model=ArtifactRevisionListResponse)
async def list_artifact_revisions_endpoint(
    artifact_id: uuid.UUID,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    actor: ActorContext = Depends(get_actor),
    session: AsyncSession = Depends(get_db_session),
) -> ArtifactRevisionListResponse:
    """История ревизий редактируемого артефакта с пагинацией и усечением."""

    workspace_id, project_id = await _artifact_scope(session, artifact_id=artifact_id)
    await authorize(
        session,
        actor,
        Action.ARTIFACT_READ,
        workspace_id=workspace_id,
        project_id=project_id,
    )
    revisions = await list_artifact_revisions(
        session,
        workspace_id=workspace_id,
        artifact_id=artifact_id,
        limit=limit,
        offset=offset,
    )
    return ArtifactRevisionListResponse(revisions=[_revision_item(item) for item in revisions])
