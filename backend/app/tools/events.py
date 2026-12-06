"""Типы событий event log для вызовов тулзов, approval, песощницы, git, MCP и саб-агентов.

Payload — только идентификаторы, имена, статусы, длительности, длины и коды причин.
Аргументы и результаты вызовов, текст задания саб-агента, значения токенов и другие
секреты в журнал не попадают: они лежат в таблицах состояния (D10).
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from app.events.registry import EventDefinition, register

TOOL_CALL_STARTED = "tool.call_started"
TOOL_CALL_COMPLETED = "tool.call_completed"
TOOL_APPROVAL_REQUESTED = "tool.approval_requested"
TOOL_APPROVAL_APPROVED = "tool.approval_approved"
TOOL_APPROVAL_DENIED = "tool.approval_denied"
TOOL_APPROVAL_EXPIRED = "tool.approval_expired"
TOOL_APPROVAL_CANCELLED = "tool.approval_cancelled"
TOOL_POLICY_UPDATED = "tool.policy_updated"
SANDBOX_RUN_STARTED = "sandbox.run_started"
SANDBOX_RUN_STOPPED = "sandbox.run_stopped"
SANDBOX_RUN_FAILED = "sandbox.run_failed"
REPOSITORY_CONFIGURED = "repository.configured"
REPOSITORY_UPDATED = "repository.updated"
REPOSITORY_REMOVED = "repository.removed"
GIT_PULL_REQUEST_OPENED = "git.pull_request_opened"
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
    error_code: str | None = None


class ToolApprovalRequestedPayload(BaseModel):
    entity_type: str = "tool_approval"
    entity_id: str
    session_id: str
    turn_id: str
    tool_call_id: str
    tool_name: str
    status: str
    expires_at: str


class ToolApprovalResolvedPayload(BaseModel):
    entity_type: str = "tool_approval"
    entity_id: str
    session_id: str
    turn_id: str
    tool_call_id: str
    tool_name: str
    status: str
    decided_by: str | None = None
    # Длина комментария человека вместо самого комментария (D10).
    comment_length: int = Field(default=0, ge=0)


class ToolPolicyUpdatedPayload(BaseModel):
    entity_type: str = "project_tool_policy"
    entity_id: str
    project_id: str
    tool_name: str
    mode: str
    previous_mode: str | None = None


class SandboxRunStartedPayload(BaseModel):
    entity_type: str = "sandbox_run"
    entity_id: str
    session_id: str
    turn_id: str
    image: str
    branch: str | None = None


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
        type=TOOL_APPROVAL_REQUESTED,
        payload_model=ToolApprovalRequestedPayload,
        retention_class="audit",
        description="Запрос подтверждения вызова тулза",
    ),
    EventDefinition(
        type=TOOL_APPROVAL_APPROVED,
        payload_model=ToolApprovalResolvedPayload,
        retention_class="audit",
        description="Подтверждение вызова тулза",
    ),
    EventDefinition(
        type=TOOL_APPROVAL_DENIED,
        payload_model=ToolApprovalResolvedPayload,
        retention_class="audit",
        description="Отклонение вызова тулза",
    ),
    EventDefinition(
        type=TOOL_APPROVAL_EXPIRED,
        payload_model=ToolApprovalResolvedPayload,
        retention_class="audit",
        description="Истечение срока ожидания подтверждения",
    ),
    EventDefinition(
        type=TOOL_APPROVAL_CANCELLED,
        payload_model=ToolApprovalResolvedPayload,
        retention_class="audit",
        description="Отмена запроса подтверждения",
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
