"""Тулзы артефактов задачи: создание и список (D7, D9).

Тулзы офиса меняют состояние проекта, а не рабочую копию: песочница им не нужна, а
каждое изменение состояния публикует событие в той же транзакции (D7, D11). Общая
основа — в `app/office/tools/base.py`: транзакция вызова, контекст шага, разбор
аргументов и перевод ошибок офиса в результат вызова.

Модель получает от тулзов только идентификаторы, вид, название и размер содержимого:
само содержимое артефакта в результат вызова не попадает (D9, D11).
"""

from __future__ import annotations

from typing import Any

from app.office.artifacts import (
    ERROR_INVALID_ARGUMENTS,
    artifact_content_length,
    create_artifact,
    list_task_artifacts,
)
from app.office.tasks import OfficeError, OfficeValidationError
from app.office.tools.base import (
    load_step_context,
    office_session,
    resolve_task,
    tool_failure,
    tool_success,
)
from app.office.tools.specs import ARTIFACT_CREATE_SPEC, ARTIFACT_LIST_SPEC
from app.tools.contracts import ToolResult, ToolRunContext


class ArtifactCreateTool:
    """Создание артефакта задачи: вид, название и содержимое или адрес (D9)."""

    name = ARTIFACT_CREATE_SPEC.name
    spec = ARTIFACT_CREATE_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Создаёт артефакт и возвращает модели его идентификатор.

        Задача берётся из шага сессии хода, а вне шага — из аргумента `task_id`.
        Артефакт без содержимого и без адреса отклоняется с `invalid_arguments`.
        """

        try:
            async with office_session() as session:
                step_context = await load_step_context(session, ctx)
                task = await resolve_task(
                    session,
                    ctx=ctx,
                    step_context=step_context,
                    task_id=arguments.get("task_id"),
                )
                artifact = await create_artifact(
                    session,
                    workspace_id=ctx.workspace_id,
                    task=task,
                    step=step_context.step,
                    node_execution_id=step_context.node_execution_id,
                    kind=_text_argument(arguments, "kind"),
                    title=_text_argument(arguments, "title"),
                    content=_optional_text_argument(arguments, "content"),
                    url=_optional_text_argument(arguments, "url"),
                    metadata=_metadata_argument(arguments),
                )
                payload = {
                    "artifact_id": str(artifact.id),
                    "kind": artifact.kind,
                    "task_id": str(task.id),
                    "content_length": artifact_content_length(artifact),
                }
        except OfficeError as exc:
            return tool_failure(exc)
        return tool_success(payload)


class ArtifactListTool:
    """Список артефактов задачи: вид, название и размер содержимого (D9)."""

    name = ARTIFACT_LIST_SPEC.name
    spec = ARTIFACT_LIST_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Возвращает артефакты задачи в порядке появления.

        Полное содержимое артефактов модели не отдаётся: только вид, название и
        размер содержимого (D9, D11).
        """

        try:
            async with office_session() as session:
                step_context = await load_step_context(session, ctx)
                task = await resolve_task(
                    session,
                    ctx=ctx,
                    step_context=step_context,
                    task_id=arguments.get("task_id"),
                )
                artifacts = await list_task_artifacts(
                    session,
                    workspace_id=ctx.workspace_id,
                    task_id=task.id,
                )
                payload = {
                    "task_id": str(task.id),
                    "artifacts": [
                        {
                            "artifact_id": str(artifact.id),
                            "kind": artifact.kind,
                            "title": artifact.title,
                            "content_length": artifact_content_length(artifact),
                        }
                        for artifact in artifacts
                    ],
                }
        except OfficeError as exc:
            return tool_failure(exc)
        return tool_success(payload)


def _text_argument(arguments: dict[str, Any], name: str) -> str:
    """Обязательный строковый аргумент вызова."""

    value = arguments.get(name)
    if not isinstance(value, str) or not value.strip():
        raise OfficeValidationError(
            f"Аргумент {name} должен быть непустой строкой",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    return value


def _optional_text_argument(arguments: dict[str, Any], name: str) -> str | None:
    """Необязательный строковый аргумент вызова."""

    value = arguments.get(name)
    if value is None:
        return None
    if not isinstance(value, str):
        raise OfficeValidationError(
            f"Аргумент {name} должен быть строкой",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    return value


def _metadata_argument(arguments: dict[str, Any]) -> dict[str, Any] | None:
    """Метаданные артефакта: объект с JSON-значениями."""

    value = arguments.get("metadata")
    if value is None:
        return None
    if not isinstance(value, dict):
        raise OfficeValidationError(
            "Аргумент metadata должен быть объектом",
            office_code=ERROR_INVALID_ARGUMENTS,
        )
    return value
