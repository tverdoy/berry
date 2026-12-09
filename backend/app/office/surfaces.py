"""Реестр поверхностей интерфейса: ключ, область, маршрут, право и параметры (D11).

Реестр — единственный список поверхностей для backend и frontend: тулз `open_surface`
проверяет по нему вид и параметры поверхности, а маршрут `GET /projects/{pid}/surfaces`
отдаёт его интерфейсу. Клиентский реестр `frontend/src/surfaces/registry.ts` повторяет
те же ключи, маршруты и права, поэтому список нельзя разводить.

Модуль не импортирует `app.identity`: право на чтение хранится именем действия
policy-слоя — так же, как имена действий в `app/office/notifications.py` (D1).
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass

# Область данных поверхности: проект или workspace.
SURFACE_SCOPE_PROJECT = "project"
SURFACE_SCOPE_WORKSPACE = "workspace"

# Право на чтение поверхности — имя действия policy-слоя `app/identity/policy.py`.
# Граф воркфлоу читается по `workflow.read` (D14): действие появится вместе с
# движком workflow, а реестр поверхностей от него не зависит.
ACTION_TASK_READ = "task.read"
ACTION_WORKFLOW_READ = "workflow.read"
ACTION_ARTIFACT_READ = "artifact.read"
ACTION_QUESTION_READ = "question.read"
ACTION_APPROVAL_READ = "approval.read"
ACTION_TOOL_READ = "tool.read"
# Phase 7: метрики и находки COO, предложения улучшения (D14).
ACTION_COO_READ = "coo.read"
ACTION_IMP_READ = "imp.read"

# Право на реестр поверхностей проекта: им проверяется доступ к поверхностям (D14).
ACTION_SURFACE_READ = "surface.read"

# Плейсхолдеры маршрута: имена совпадают с маршрутами frontend-роутера.
PLACEHOLDER_WORKSPACE = "workspaceId"
PLACEHOLDER_PROJECT = "projectId"
PLACEHOLDER_TASK = "taskId"
PLACEHOLDER_ARTIFACT = "artifactId"
PLACEHOLDER_IMP = "impId"

# Имя параметра реестра -> плейсхолдер маршрута.
PARAM_PLACEHOLDERS: dict[str, str] = {
    "task_id": PLACEHOLDER_TASK,
    "artifact_id": PLACEHOLDER_ARTIFACT,
    "imp_id": PLACEHOLDER_IMP,
}

# Допустимые разделы поверхности `settings` (`?section=...`, v2, D11).
SETTINGS_SECTIONS: tuple[str, ...] = (
    "general",
    "tools",
    "roles",
    "playbooks",
    "environment",
    "repository",
    "mcp",
    "providers",
)

_PLACEHOLDER_PATTERN = re.compile(r"\{(\w+)\}")


@dataclass(frozen=True, slots=True)
class SurfaceDefinition:
    """Описание одной поверхности интерфейса."""

    key: str
    title: str
    scope: str
    route: str
    shell_path: str
    read_permission: str
    params: tuple[str, ...]
    optional_params: tuple[str, ...] = ()


SURFACE_DEFINITIONS: tuple[SurfaceDefinition, ...] = (
    SurfaceDefinition(
        key="board",
        title="Доска задач",
        scope=SURFACE_SCOPE_PROJECT,
        route="/workspaces/{workspaceId}/projects/{projectId}/board",
        shell_path="board",
        read_permission=ACTION_TASK_READ,
        params=(),
    ),
    SurfaceDefinition(
        key="task",
        title="Задача",
        scope=SURFACE_SCOPE_PROJECT,
        route="/workspaces/{workspaceId}/projects/{projectId}/tasks/{taskId}",
        shell_path="tasks/{taskId}",
        read_permission=ACTION_TASK_READ,
        params=("task_id",),
    ),
    SurfaceDefinition(
        key="workflow",
        title="Граф воркфлоу",
        scope=SURFACE_SCOPE_PROJECT,
        route="/workspaces/{workspaceId}/projects/{projectId}/tasks/{taskId}/workflow",
        shell_path="tasks/{taskId}/workflow",
        read_permission=ACTION_WORKFLOW_READ,
        params=("task_id",),
    ),
    SurfaceDefinition(
        key="artifact",
        title="Артефакт",
        scope=SURFACE_SCOPE_PROJECT,
        route="/workspaces/{workspaceId}/projects/{projectId}/tasks/{taskId}/artifacts/{artifactId}",
        shell_path="tasks/{taskId}/artifacts/{artifactId}",
        read_permission=ACTION_ARTIFACT_READ,
        params=("task_id", "artifact_id"),
    ),
    SurfaceDefinition(
        key="questions",
        title="Очередь вопросов",
        scope=SURFACE_SCOPE_WORKSPACE,
        route="/workspaces/{workspaceId}/projects/{projectId}/queues/questions",
        shell_path="queues/questions",
        read_permission=ACTION_QUESTION_READ,
        params=(),
    ),
    SurfaceDefinition(
        key="approvals",
        title="Очередь подтверждений",
        scope=SURFACE_SCOPE_WORKSPACE,
        route="/workspaces/{workspaceId}/projects/{projectId}/queues/approvals",
        shell_path="queues/approvals",
        read_permission=ACTION_APPROVAL_READ,
        params=(),
    ),
    SurfaceDefinition(
        key="settings",
        title="Настройки проекта",
        scope=SURFACE_SCOPE_PROJECT,
        route="/workspaces/{workspaceId}/projects/{projectId}/settings",
        shell_path="settings",
        read_permission=ACTION_TOOL_READ,
        params=(),
        optional_params=("section",),
    ),
    SurfaceDefinition(
        key="coo",
        title="Метрики и находки",
        scope=SURFACE_SCOPE_PROJECT,
        route="/workspaces/{workspaceId}/projects/{projectId}/coo",
        shell_path="coo",
        read_permission=ACTION_COO_READ,
        params=(),
    ),
    SurfaceDefinition(
        key="improvements",
        title="Предложения улучшения",
        scope=SURFACE_SCOPE_PROJECT,
        route="/workspaces/{workspaceId}/projects/{projectId}/improvements",
        shell_path="improvements",
        read_permission=ACTION_IMP_READ,
        params=(),
    ),
    SurfaceDefinition(
        key="improvement",
        title="Предложение улучшения",
        scope=SURFACE_SCOPE_PROJECT,
        route="/workspaces/{workspaceId}/projects/{projectId}/improvements/{impId}",
        shell_path="improvements/{impId}",
        read_permission=ACTION_IMP_READ,
        params=("imp_id",),
    ),
)

SURFACE_KEYS: tuple[str, ...] = tuple(definition.key for definition in SURFACE_DEFINITIONS)

_DEFINITIONS_BY_KEY: dict[str, SurfaceDefinition] = {
    definition.key: definition for definition in SURFACE_DEFINITIONS
}


def surface_definition(key: str) -> SurfaceDefinition | None:
    """Описание поверхности по ключу; неизвестный ключ — `None`."""

    return _DEFINITIONS_BY_KEY.get(key)


def is_surface_key(value: str) -> bool:
    """Известен ли ключ поверхности."""

    return value in _DEFINITIONS_BY_KEY


def surface_route(definition: SurfaceDefinition, values: Mapping[str, str]) -> str:
    """Подставляет значения в шаблон маршрута поверхности.

    Незаполненный плейсхолдер даёт пустой сегмент: такой адрес не открывается,
    поэтому вызывающий код проверяет параметры до построения адреса.
    """

    return _PLACEHOLDER_PATTERN.sub(lambda match: values.get(match.group(1), ""), definition.route)


def surface_path(
    key: str,
    *,
    workspace_id: uuid.UUID | str,
    project_id: uuid.UUID | str,
    task_id: str | None = None,
    artifact_id: str | None = None,
    imp_id: str | None = None,
    section: str | None = None,
) -> str | None:
    """Адрес поверхности по значениям параметров; неизвестная поверхность — `None`."""

    definition = surface_definition(key)
    if definition is None:
        return None
    values: dict[str, str] = {
        PLACEHOLDER_WORKSPACE: str(workspace_id),
        PLACEHOLDER_PROJECT: str(project_id),
    }
    if task_id is not None:
        values[PLACEHOLDER_TASK] = task_id
    if artifact_id is not None:
        values[PLACEHOLDER_ARTIFACT] = artifact_id
    if imp_id is not None:
        values[PLACEHOLDER_IMP] = imp_id
    path = surface_route(definition, values)
    if key == "settings" and section:
        path = f"{path}?section={section}"
    return path
