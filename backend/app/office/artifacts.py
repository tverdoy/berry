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
from app.office.contracts import ARTIFACT_KINDS
from app.office.events import ARTIFACT_CREATED
from app.office.models import Artifact, Task, TaskStep
from app.office.tasks import OfficeValidationError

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
    kind: str,
    title: str,
    content: str | None = None,
    url: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> Artifact:
    """Создаёт артефакт задачи и публикует `artifact.created` (D9, D11).

    Вид артефакта — из `ARTIFACT_KINDS`, название непустое, а содержимое или адрес
    обязательны: без них артефакт не создаётся, модель получает ошибку
    `invalid_arguments`. Шаг указывает, в каком шаге задачи появился артефакт;
    шаг другой задачи не принимается.

    Событие публикуется в той же транзакции, что и запись артефакта, и содержит вид,
    идентификаторы задачи, шага и артефакта и длину содержимого — само содержимое
    в журнал не попадает (D11).
    """

    clean_kind = _validate_kind(kind)
    clean_title = _validate_title(title)
    clean_content, clean_url = _validate_content_and_url(content, url)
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

    artifact = Artifact(
        workspace_id=workspace_id,
        task_id=task.id,
        step_id=step.id if step is not None else None,
        kind=clean_kind,
        title=clean_title,
        content=clean_content,
        url=clean_url,
        metadata_=_clean_metadata(metadata),
        created_at=await _next_created_at(session, task_id=task.id, now=now),
    )
    session.add(artifact)
    await session.flush()
    await publish(
        session,
        event_type=ARTIFACT_CREATED,
        payload={
            "entity_id": str(artifact.id),
            "workspace_id": str(workspace_id),
            "task_id": str(task.id),
            "step_id": str(step.id) if step is not None else None,
            "kind": clean_kind,
            "content_length": artifact_content_length(artifact),
        },
        idempotency_key=f"artifact:{artifact.id}:created",
        workspace_id=workspace_id,
    )
    record_office_artifact(kind=clean_kind)
    return artifact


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
    return clean_content, clean_url


def _clean_metadata(metadata: Mapping[str, Any] | None) -> dict[str, Any]:
    """Метаданные артефакта: объект, который сохраняется как есть."""

    if metadata is None:
        return {}
    if not isinstance(metadata, Mapping):
        raise OfficeValidationError(
            "Метаданные артефакта должны быть объектом с JSON-значениями",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    cleaned = dict(metadata)
    try:
        json.dumps(cleaned)
    except (TypeError, ValueError) as exc:
        raise OfficeValidationError(
            "Метаданные артефакта должны быть объектом с JSON-значениями",
            office_code=ERROR_INVALID_ARGUMENTS,
        ) from exc
    return cleaned
