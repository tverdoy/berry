"""Артефакты задачи: создание, список и чтение (D9, D11).

Артефакт — результат работы роли: спецификация, отчёт, diff, pull request, ссылка или
файл. Артефакт принадлежит задаче и, если создан в ходе шага, — шагу: связь с шагом
показывает, какая роль и в каком шаге подготовили результат (D9).

Содержимое артефакта живёт в таблице `artifacts` и не попадает в журнал событий,
метрики, логи и спаны: событие `artifact.created` несёт вид, идентификаторы и длину
содержимого вместо самого содержимого (D11).

Слой офиса не импортирует `app.identity` и не вызывает модели: права проверяет
policy-слой, а субъект действия приходит из контекста выполнения (D1).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError
from app.events.publisher import publish
from app.observability.metrics import record_office_artifact
from app.office.contracts import ARTIFACT_KINDS, ARTIFACT_SPEC
from app.office.events import ARTIFACT_CREATED, ARTIFACT_UPDATED
from app.office.models import Artifact, ArtifactRevision, Task, TaskStep
from app.office.tasks import OfficeConflictError, OfficeValidationError

# Код ошибки офиса для некорректных аргументов артефакта: модель получает его в
# результате тулза (D11). Значение совпадает с кодом `app/office/tools/base.py`:
# доменная проверка артефакта и разбор аргументов тулза дают модели один и тот же
# код. Константа живёт в слое офиса, а не в слое тулзов: сервис артефактов не
# зависит от адаптера тулзов.
ERROR_INVALID_ARGUMENTS = "invalid_arguments"

# Границы колонок таблицы `artifacts`: название и адрес не длиннее колонки.
MAX_TITLE_LENGTH = 500
MAX_URL_LENGTH = 2048


async def create_artifact(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task: Task,
    step: TaskStep | None = None,
    node_execution_id: uuid.UUID | None = None,
    kind: str,
    title: str,
    content: str | None = None,
    url: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> Artifact:
    """Создаёт артефакт задачи и публикует `artifact.created` с `project_id` (D9, D11, v2)."""

    clean_kind = _validate_kind(kind)
    clean_title = _validate_title(title)
    clean_content, clean_url = _validate_content_and_url(content, url)
    clean_meta = _clean_metadata(metadata)
    if task.workspace_id != workspace_id:
        raise OfficeValidationError(
            "Задача принадлежит другому workspace",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    if step is not None and step.task_id != task.id:
        raise OfficeValidationError(
            "Шаг принадлежит другой задаче",
            office_code=ERROR_INVALID_ARGUMENTS,
        )

    created_at = await _next_created_at(session, task_id=task.id, now=now)
    artifact = Artifact(
        workspace_id=workspace_id,
        task_id=task.id,
        step_id=step.id if step is not None else None,
        node_execution_id=node_execution_id,
        kind=clean_kind,
        title=clean_title,
        content=clean_content,
        url=clean_url,
        version=1,
        metadata_=clean_meta,
        created_at=created_at,
        updated_at=created_at,
    )
    session.add(artifact)
    await session.flush()
    if clean_kind == ARTIFACT_SPEC and clean_content is not None:
        session.add(
            ArtifactRevision(
                artifact_id=artifact.id,
                version=1,
                content=clean_content,
                edited_by=None,
                created_at=created_at,
            )
        )
        await session.flush()
    await publish(
        session,
        event_type=ARTIFACT_CREATED,
        payload={
            "entity_id": str(artifact.id),
            "workspace_id": str(workspace_id),
            "project_id": str(task.project_id),
            "task_id": str(task.id),
            "step_id": str(step.id) if step is not None else None,
            "node_execution_id": str(node_execution_id) if node_execution_id is not None else None,
            "kind": clean_kind,
            "content_length": artifact_content_length(artifact),
        },
        idempotency_key=f"artifact:{artifact.id}:created",
        workspace_id=workspace_id,
    )
    record_office_artifact(kind=clean_kind)
    return artifact


MAX_ARTIFACT_CONTENT_BYTES = 1_048_576


async def update_artifact(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    artifact_id: uuid.UUID,
    content: str,
    title: str | None = None,
    edited_by: uuid.UUID | None = None,
    now: datetime | None = None,
) -> Artifact:
    """Редактирует `spec`-артефакт человеком: сохраняет ревизию и публикует `artifact.updated`."""

    artifact = (
        await session.execute(
            select(Artifact)
            .where(Artifact.id == artifact_id, Artifact.workspace_id == workspace_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if artifact is None:
        raise NotFoundError("Артефакт не найден")
    if artifact.kind != ARTIFACT_SPEC:
        raise OfficeConflictError("Редактирование поддерживается только для артефактов вида spec")
    clean_content = content if content and content.strip() else None
    if clean_content is None:
        raise OfficeValidationError(
            "Содержимое артефакта не может быть пустым",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    if len(clean_content.encode("utf-8")) > MAX_ARTIFACT_CONTENT_BYTES:
        raise OfficeValidationError(
            f"Содержимое артефакта превышает предел {MAX_ARTIFACT_CONTENT_BYTES} байт",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    if title is not None:
        artifact.title = _validate_title(title)

    # Страхуем наличие ревизии v1, если артефакт создан до миграции ревизий.
    existing_v1 = (
        await session.execute(
            select(ArtifactRevision.id).where(
                ArtifactRevision.artifact_id == artifact.id,
                ArtifactRevision.version == artifact.version,
            )
        )
    ).scalar_one_or_none()
    if existing_v1 is None and artifact.content is not None:
        session.add(
            ArtifactRevision(
                artifact_id=artifact.id,
                version=artifact.version,
                content=artifact.content,
                edited_by=None,
                created_at=artifact.updated_at,
            )
        )
        await session.flush()

    moment = now or datetime.now(UTC)
    new_version = int(artifact.version) + 1
    artifact.content = clean_content
    artifact.version = new_version
    artifact.updated_at = moment
    session.add(
        ArtifactRevision(
            artifact_id=artifact.id,
            version=new_version,
            content=clean_content,
            edited_by=edited_by,
            created_at=moment,
        )
    )
    await session.flush()

    task = await session.get(Task, artifact.task_id)
    await publish(
        session,
        event_type=ARTIFACT_UPDATED,
        payload={
            "entity_id": str(artifact.id),
            "workspace_id": str(workspace_id),
            "project_id": str(task.project_id) if task is not None else None,
            "task_id": str(artifact.task_id),
            "kind": artifact.kind,
            "version": new_version,
            "edited_by": str(edited_by) if edited_by is not None else None,
            "content_length": len(clean_content),
        },
        idempotency_key=f"artifact:{artifact.id}:updated:v{new_version}",
        workspace_id=workspace_id,
    )
    return artifact


async def list_artifact_revisions(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    artifact_id: uuid.UUID,
    limit: int = 50,
    offset: int = 0,
) -> list[ArtifactRevision]:
    """История ревизий артефакта в порядке возрастания версий с пагинацией."""

    await get_artifact(session, workspace_id=workspace_id, artifact_id=artifact_id)
    result = await session.execute(
        select(ArtifactRevision)
        .where(ArtifactRevision.artifact_id == artifact_id)
        .order_by(ArtifactRevision.version)
        .limit(limit)
        .offset(offset)
    )
    return list(result.scalars().all())


async def list_task_artifacts(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task_id: uuid.UUID,
) -> list[Artifact]:
    """Артефакты задачи в порядке появления.

    Артефакты чужого workspace в выдачу не попадают: поиск идёт по workspace и
    задаче, поэтому чужая задача даёт пустой список, а не чужие артефакты.
    """

    result = await session.execute(
        select(Artifact)
        .where(
            Artifact.task_id == task_id,
            Artifact.workspace_id == workspace_id,
        )
        .order_by(Artifact.created_at, Artifact.id)
    )
    return list(result.scalars().all())


async def get_artifact(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    artifact_id: uuid.UUID,
) -> Artifact:
    """Артефакт workspace; чужой артефакт не раскрывается (404)."""

    result = await session.execute(
        select(Artifact).where(
            Artifact.id == artifact_id,
            Artifact.workspace_id == workspace_id,
        )
    )
    artifact = result.scalar_one_or_none()
    if artifact is None:
        raise NotFoundError("Артефакт не найден")
    return artifact


def artifact_content_length(artifact: Artifact) -> int:
    """Длина содержимого артефакта: модель видит размер, но не само содержимое."""

    return len(artifact.content) if artifact.content is not None else 0


async def _next_created_at(
    session: AsyncSession,
    *,
    task_id: uuid.UUID,
    now: datetime | None,
) -> datetime:
    """Время появления артефакта: строго позже предыдущего артефакта задачи.

    Порядок появления — часть контракта: список артефактов идёт по времени
    создания. Серверное время по умолчанию у всех строк одной транзакции совпадает,
    поэтому время задаётся явно и не совпадает с предыдущим артефактом задачи.

    Явный `now` уважается как есть: он нужен вызывающему, который знает момент
    появления артефакта (например, pull request в той же транзакции).
    """

    if now is not None:
        return now.replace(tzinfo=UTC) if now.tzinfo is None else now
    result = await session.execute(
        select(func.max(Artifact.created_at)).where(Artifact.task_id == task_id)
    )
    latest = result.scalar_one_or_none()
    moment = datetime.now(UTC)
    if latest is None:
        return moment
    return max(moment, latest + timedelta(microseconds=1))


def _validate_kind(kind: str) -> str:
    """Вид артефакта: только из контракта офиса."""

    if kind not in ARTIFACT_KINDS:
        raise OfficeValidationError(
            f"Неизвестный вид артефакта: {kind}",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    return kind


def _validate_title(title: str) -> str:
    """Название артефакта: непустое и не длиннее колонки в базе."""

    cleaned = title.strip()
    if not cleaned:
        raise OfficeValidationError(
            "Название артефакта не может быть пустым",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    if len(cleaned) > MAX_TITLE_LENGTH:
        raise OfficeValidationError(
            f"Название артефакта длиннее {MAX_TITLE_LENGTH} символов",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    return cleaned


def _validate_content_and_url(
    content: str | None,
    url: str | None,
) -> tuple[str | None, str | None]:
    """Содержимое или адрес: артефакт без обоих не создаётся (D9).

    Пустая строка содержимого или адреса считается отсутствием: артефакт без
    содержимого и без адреса — ошибка `invalid_arguments`.
    """

    clean_content = content if content is not None and content.strip() else None
    clean_url = url.strip() if url is not None and url.strip() else None
    if clean_content is None and clean_url is None:
        raise OfficeValidationError(
            "Артефакт должен содержать содержимое или адрес",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    if clean_url is not None:
        _validate_external_url(clean_url)
    return clean_content, clean_url


def _validate_external_url(raw_url: str) -> str:
    """Проверяет внешний URL: строго схемы `http:`/`https:` и валидный хост (v2)."""

    clean_url = raw_url.strip()
    if len(clean_url) > MAX_URL_LENGTH:
        raise OfficeValidationError(
            f"Адрес артефакта длиннее {MAX_URL_LENGTH} символов",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    if any(ord(ch) < 0x20 or ch == "\x7f" for ch in clean_url):
        raise OfficeValidationError(
            "Адрес артефакта содержит недопустимые управляющие символы",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    parsed = urlsplit(clean_url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise OfficeValidationError(
            "Адрес артефакта должен использовать схему http или https и содержать имя хоста",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    return clean_url


def _clean_metadata(metadata: Mapping[str, Any] | None) -> dict[str, Any]:
    """Метаданные артефакта: JSON-объект с проверкой внешнего `metadata.url`."""

    if metadata is None:
        return {}
    if not isinstance(metadata, Mapping):
        raise OfficeValidationError(
            "Метаданные артефакта должны быть объектом с JSON-значениями",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    cleaned = dict(metadata)
    meta_url = cleaned.get("url")
    if meta_url is not None:
        if not isinstance(meta_url, str):
            raise OfficeValidationError(
                "Поле metadata.url должно быть строкой с адресом http или https",
                office_code=ERROR_INVALID_ARGUMENTS,
            )
        cleaned["url"] = _validate_external_url(meta_url)
    try:
        json.dumps(cleaned)
    except (TypeError, ValueError) as exc:
        raise OfficeValidationError(
            "Метаданные артефакта должны быть объектом с JSON-значениями",
            office_code=ERROR_INVALID_ARGUMENTS,
        ) from exc
    return cleaned
