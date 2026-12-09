"""Типы событий event log для вызовов тулзов, политики, песочницы, git, MCP и саб-агентов.

Подтверждения вызовов и приёмки задач живут в app/office/events.py: у офиса единая
сущность подтверждений и одна семья событий approval.* (D6).

Payload — только идентификаторы, имена, статусы, длительности, длины и коды причин.
Аргументы и результаты вызовов, текст задания саб-агента, значения токенов и другие
секреты в журнал не попадают: они лежат в таблицах состояния (D10).
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from app.events.registry import EventDefinition, register

TOOL_CALL_STARTED = "tool.call_started"
TOOL_CALL_COMPLETED = "tool.call_completed"
TOOL_POLICY_UPDATED = "tool.policy_updated"
SANDBOX_RUN_STARTED = "sandbox.run_started"
SANDBOX_RUN_STOPPED = "sandbox.run_stopped"
SANDBOX_RUN_FAILED = "sandbox.run_failed"
REPOSITORY_CONFIGURED = "repository.configured"
REPOSITORY_UPDATED = "repository.updated"
REPOSITORY_REMOVED = "repository.removed"
GIT_PULL_REQUEST_OPENED = "git.pull_request_opened"
GIT_PULL_REQUEST_UPDATED = "git.pull_request_updated"
ENVIRONMENT_CONFIGURED = "environment.configured"
ENVIRONMENT_BUILT = "environment.built"
MCP_SERVER_CREATED = "mcp.server_created"
MCP_SERVER_UPDATED = "mcp.server_updated"
MCP_SERVER_DELETED = "mcp.server_deleted"
SUBAGENT_STARTED = "subagent.started"
SUBAGENT_COMPLETED = "subagent.completed"


class ToolCallStartedPayload(BaseModel):
    entity_type: str = "tool_call"
    entity_id: str
    session_id: str
    turn_id: str
    name: str
    kind: str
    iteration: int = Field(default=1, ge=1)
    position: int = Field(default=1, ge=1)


class ToolCallCompletedPayload(BaseModel):
    entity_type: str = "tool_call"
    entity_id: str
    session_id: str
    turn_id: str
    name: str
    kind: str
    status: str
    duration_ms: int | None = Field(default=None, ge=0)
    # Длина результата вместо самого результата (D10).
    result_length: int = Field(default=0, ge=0)
    full_result_length: int | None = Field(default=None, ge=0)
    truncated: bool = False
    error_code: str | None = None


class ToolPolicyUpdatedPayload(BaseModel):
    entity_type: str = "project_tool_policy"
    entity_id: str
    project_id: str
    tool_name: str
    mode: str
    previous_mode: str | None = None
    command_rules: dict[str, Any] | None = None


class SandboxRunStartedPayload(BaseModel):
    entity_type: str = "sandbox_run"
    entity_id: str
    session_id: str
    turn_id: str
    image: str
    branch: str | None = None


class SandboxRunStartedPayloadV2(SandboxRunStartedPayload):
    """Версия 2: режим демона, контейнер, сеть и монтирование без путей хоста (D4)."""

    docker_mode: str
    container_id: str | None = None
    network_mode: str = "none"
    mount_mode: str = "volume"


class SandboxRunStoppedPayload(BaseModel):
    entity_type: str = "sandbox_run"
    entity_id: str
    session_id: str
    turn_id: str
    status: str
    duration_ms: int | None = Field(default=None, ge=0)
    reason: str | None = None


class SandboxRunFailedPayload(BaseModel):
    entity_type: str = "sandbox_run"
    entity_id: str
    session_id: str
    turn_id: str
    error_code: str


class RepositoryConfiguredPayload(BaseModel):
    entity_type: str = "project_repository"
    entity_id: str
    project_id: str
    provider: str
    url: str
    default_branch: str


class RepositoryUpdatedPayload(BaseModel):
    entity_type: str = "project_repository"
    entity_id: str
    project_id: str
    provider: str
    url: str
    default_branch: str
    changed_fields: list[str] = Field(default_factory=list)


class RepositoryRemovedPayload(BaseModel):
    entity_type: str = "project_repository"
    entity_id: str
    project_id: str


class GitPullRequestOpenedPayload(BaseModel):
    entity_type: str = "pull_request"
    entity_id: str
    project_id: str
    session_id: str | None = None
    turn_id: str | None = None
    provider: str
    repository: str
    number: int | None = Field(default=None, ge=1)
    url: str | None = None
    # Длина заголовка PR вместо самого заголовка (D10).
    title_length: int = Field(default=0, ge=0)
    head_branch: str
    base_branch: str


class GitPullRequestUpdatedPayload(BaseModel):
    entity_type: str = "pull_request"
    entity_id: str
    project_id: str
    provider: str
    repository: str
    number: int | None = Field(default=None, ge=1)
    url: str | None = None
    head_branch: str
    base_branch: str
    status: str = "open"
    ci_status: str | None = None


class EnvironmentConfiguredPayload(BaseModel):
    entity_type: str = "project_environment"
    entity_id: str
    project_id: str
    base_image: str
    sidecars_count: int = Field(default=0, ge=0)


class EnvironmentBuiltPayload(BaseModel):
    entity_type: str = "project_environment"
    entity_id: str
    project_id: str
    build_status: str
    built_image_tag: str | None = None
    built_commit_sha: str | None = None


class McpServerCreatedPayload(BaseModel):
    entity_type: str = "mcp_server"
    entity_id: str
    project_id: str
    name: str
    transport: str
    enabled: bool
    requires_approval: bool
    timeout_seconds: int = Field(default=0, ge=0)


class McpServerUpdatedPayload(BaseModel):
    entity_type: str = "mcp_server"
    entity_id: str
    project_id: str
    name: str
    transport: str
    enabled: bool
    requires_approval: bool
    timeout_seconds: int = Field(default=0, ge=0)
    changed_fields: list[str] = Field(default_factory=list)


class McpServerDeletedPayload(BaseModel):
    entity_type: str = "mcp_server"
    entity_id: str
    project_id: str
    name: str


class SubagentStartedPayload(BaseModel):
    entity_type: str = "agent_session"
    entity_id: str
    session_id: str
    turn_id: str
    # Длина задания вместо текста задания (D9, D10).
    task_length: int = Field(default=0, ge=0)


class SubagentCompletedPayload(BaseModel):
    entity_type: str = "agent_session"
    entity_id: str
    session_id: str
    turn_id: str
    status: str
    duration_ms: int | None = Field(default=None, ge=0)
    result_length: int = Field(default=0, ge=0)
    error_code: str | None = None


DEFINITIONS: tuple[EventDefinition, ...] = (
    EventDefinition(
        type=TOOL_CALL_STARTED,
        payload_model=ToolCallStartedPayload,
        description="Начало вызова тулза",
    ),
    EventDefinition(
        type=TOOL_CALL_COMPLETED,
        payload_model=ToolCallCompletedPayload,
        description="Завершение вызова тулза",
    ),
    EventDefinition(
        type=TOOL_POLICY_UPDATED,
        payload_model=ToolPolicyUpdatedPayload,
        retention_class="audit",
        description="Изменение политики тулзов проекта",
    ),
    EventDefinition(
        type=SANDBOX_RUN_STARTED,
        payload_model=SandboxRunStartedPayload,
        description="Запуск песочницы хода",
    ),
    EventDefinition(
        type=SANDBOX_RUN_STARTED,
        payload_model=SandboxRunStartedPayloadV2,
        schema_version=2,
        description="Запуск песочницы хода с режимом демона",
    ),
    EventDefinition(
        type=SANDBOX_RUN_STOPPED,
        payload_model=SandboxRunStoppedPayload,
        description="Остановка песочницы хода",
    ),
    EventDefinition(
        type=SANDBOX_RUN_FAILED,
        payload_model=SandboxRunFailedPayload,
        description="Отказ песочницы хода",
    ),
    EventDefinition(
        type=REPOSITORY_CONFIGURED,
        payload_model=RepositoryConfiguredPayload,
        retention_class="audit",
        description="Настройка репозитория проекта",
    ),
    EventDefinition(
        type=REPOSITORY_UPDATED,
        payload_model=RepositoryUpdatedPayload,
        retention_class="audit",
        description="Изменение репозитория проекта",
    ),
    EventDefinition(
        type=REPOSITORY_REMOVED,
        payload_model=RepositoryRemovedPayload,
        retention_class="audit",
        description="Удаление репозитория проекта",
    ),
    EventDefinition(
        type=GIT_PULL_REQUEST_OPENED,
        payload_model=GitPullRequestOpenedPayload,
        retention_class="audit",
        description="Открытие pull request",
    ),
    EventDefinition(
        type=GIT_PULL_REQUEST_UPDATED,
        payload_model=GitPullRequestUpdatedPayload,
        retention_class="audit",
        description="Обновление pull request или статуса CI/ревью",
    ),
    EventDefinition(
        type=ENVIRONMENT_CONFIGURED,
        payload_model=EnvironmentConfiguredPayload,
        retention_class="audit",
        description="Изменение конфигурации среды выполнения проекта",
    ),
    EventDefinition(
        type=ENVIRONMENT_BUILT,
        payload_model=EnvironmentBuiltPayload,
        retention_class="audit",
        description="Сборка образа среды выполнения проекта",
    ),
    EventDefinition(
        type=MCP_SERVER_CREATED,
        payload_model=McpServerCreatedPayload,
        retention_class="audit",
        description="Создание MCP-сервера проекта",
    ),
    EventDefinition(
        type=MCP_SERVER_UPDATED,
        payload_model=McpServerUpdatedPayload,
        retention_class="audit",
        description="Изменение MCP-сервера проекта",
    ),
    EventDefinition(
        type=MCP_SERVER_DELETED,
        payload_model=McpServerDeletedPayload,
        retention_class="audit",
        description="Удаление MCP-сервера проекта",
    ),
    EventDefinition(
        type=SUBAGENT_STARTED,
        payload_model=SubagentStartedPayload,
        description="Запуск саб-агента",
    ),
    EventDefinition(
        type=SUBAGENT_COMPLETED,
        payload_model=SubagentCompletedPayload,
        description="Завершение саб-агента",
    ),
)


def register_tool_events() -> None:
    """Регистрирует типы событий слоя тулзов."""

    for definition in DEFINITIONS:
        try:
            register(definition)
        except ValueError:
            # Повторный импорт модуля не должен ломать регистрацию.
            continue
