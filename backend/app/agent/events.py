"""Типы событий реестра провайдеров моделей и agent runtime.

События провайдеров и назначений относятся к классу аудита, события рантайма — к классу
`default`. Payload не содержит значение ключа провайдера и текст сообщений: ключ — секрет
(D8), текст — состояние в `agent_messages`, а не запись журнала (D10). Вместо текста
публикуется его длина, вместо названия сессии — длина названия: оба поля задаёт
пользователь, поэтому в журнал попадают только идентификаторы, статус, модель, токены,
стоимость, код причины и длины.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from app.events.registry import EventDefinition, register

PROVIDER_CREATED = "provider.created"
PROVIDER_UPDATED = "provider.updated"
PROVIDER_DELETED = "provider.deleted"
PROVIDER_MODEL_CREATED = "provider.model_created"
PROVIDER_MODEL_UPDATED = "provider.model_updated"
PROVIDER_MODEL_DELETED = "provider.model_deleted"
MODEL_ASSIGNMENT_UPDATED = "model.assignment_updated"

AGENT_SESSION_CREATED = "agent.session_created"
AGENT_SESSION_ARCHIVED = "agent.session_archived"
AGENT_MESSAGE_ADDED = "agent.message_added"
AGENT_TURN_STARTED = "agent.turn_started"
AGENT_TURN_WAITING_HUMAN = "agent.turn_waiting_human"
AGENT_TURN_COMPLETED = "agent.turn_completed"
AGENT_TURN_FAILED = "agent.turn_failed"
AGENT_TURN_CANCELLED = "agent.turn_cancelled"
AGENT_CONTEXT_COMPACTED = "agent.context_compacted"
AGENT_USAGE_RECORDED = "agent.usage_recorded"


class ProviderCreatedPayload(BaseModel):
    entity_type: str = "provider"
    entity_id: str
    name: str
    type: str
    base_url: str
    enabled: bool
    has_proxy: bool = False


class ProviderUpdatedPayload(BaseModel):
    entity_type: str = "provider"
    entity_id: str
    name: str
    type: str
    base_url: str
    enabled: bool
    has_proxy: bool = False
    changed_fields: list[str] = Field(default_factory=list)


class ProviderDeletedPayload(BaseModel):
    entity_type: str = "provider"
    entity_id: str
    name: str


class ProviderModelCreatedPayload(BaseModel):
    entity_type: str = "provider_model"
    entity_id: str
    provider_id: str
    model_id: str
    display_name: str
    supports_streaming: bool
    supports_tools: bool
    supports_images: bool
    supports_prompt_caching: bool
    context_window: int
    max_output_tokens: int
    currency: str = "USD"
    enabled: bool


class ProviderModelUpdatedPayload(BaseModel):
    entity_type: str = "provider_model"
    entity_id: str
    provider_id: str
    model_id: str
    enabled: bool
    changed_fields: list[str] = Field(default_factory=list)


class ProviderModelDeletedPayload(BaseModel):
    entity_type: str = "provider_model"
    entity_id: str
    provider_id: str
    model_id: str


class ModelAssignmentUpdatedPayload(BaseModel):
    entity_type: str = "model_assignment"
    entity_id: str
    scope: str
    project_id: str | None = None
    # Ключ роли у назначения с областью `role`: идентификатор, а не секрет (D8).
    role_key: str | None = None
    previous_model_ids: list[str] = Field(default_factory=list)
    new_model_ids: list[str] = Field(default_factory=list)


class AgentSessionCreatedPayload(BaseModel):
    entity_type: str = "agent_session"
    entity_id: str
    project_id: str
    title_length: int = Field(ge=0)


class AgentSessionArchivedPayload(BaseModel):
    entity_type: str = "agent_session"
    entity_id: str
    project_id: str


class AgentMessageAddedPayload(BaseModel):
    entity_type: str = "agent_message"
    entity_id: str
    session_id: str
    turn_id: str | None = None
    role: str
    seq: int = Field(ge=1)
    content_length: int = Field(ge=0)


class AgentTurnStartedPayload(BaseModel):
    entity_type: str = "agent_turn"
    entity_id: str
    session_id: str
    job_id: str | None = None
    model_id: str | None = None


class AgentTurnWaitingHumanPayload(BaseModel):
    entity_type: str = "agent_turn"
    entity_id: str
    session_id: str
    current_iteration: int = Field(default=0, ge=0)
    active_elapsed_ms: int = Field(default=0, ge=0)
    approval_id: str | None = None
    tool_call_id: str | None = None


class AgentTurnCompletedPayload(BaseModel):
    entity_type: str = "agent_turn"
    entity_id: str
    session_id: str
    model_id: str | None = None
    # Модель, которую провайдер обслужил на самом деле (D15).
    served_model: str | None = None
    message_id: str | None = None
    attempts: int = Field(default=1, ge=1)
    content_length: int = Field(default=0, ge=0)
    duration_ms: int | None = Field(default=None, ge=0)


class AgentTurnFailedPayload(BaseModel):
    entity_type: str = "agent_turn"
    entity_id: str
    session_id: str
    model_id: str | None = None
    served_model: str | None = None
    error_code: str
    attempts: int = Field(default=1, ge=1)
    content_length: int = Field(default=0, ge=0)
    duration_ms: int | None = Field(default=None, ge=0)


class AgentTurnCancelledPayload(BaseModel):
    entity_type: str = "agent_turn"
    entity_id: str
    session_id: str
    model_id: str | None = None
    served_model: str | None = None
    message_id: str | None = None
    content_length: int = Field(default=0, ge=0)
    duration_ms: int | None = Field(default=None, ge=0)


class AgentContextCompactedPayload(BaseModel):
    entity_type: str = "agent_message"
    entity_id: str
    session_id: str
    turn_id: str | None = None
    model_id: str | None = None
    covers_through_seq: int = Field(ge=0)
    kept_messages: int = Field(ge=0)
    summary_length: int = Field(ge=0)


class AgentUsageRecordedPayload(BaseModel):
    entity_type: str = "agent_usage"
    entity_id: str
    session_id: str
    turn_id: str | None = None
    model_id: str | None = None
    provider_type: str
    model_identifier: str
    # Модель, которую провайдер обслужил на самом деле (D15).
    served_model_identifier: str | None = None
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    cached_tokens: int = Field(default=0, ge=0)
    cache_creation_tokens: int = Field(default=0, ge=0)
    reasoning_tokens: int = Field(default=0, ge=0)
    # Стоимость — точная десятичная строка: float потерял бы разряды цены за токен.
    cost: str | None = None
    currency: str | None = None
    purpose: str


PROVIDER_DEFINITIONS: tuple[EventDefinition, ...] = (
    EventDefinition(
        type=PROVIDER_CREATED,
        payload_model=ProviderCreatedPayload,
        retention_class="audit",
        description="Создание провайдера моделей",
    ),
    EventDefinition(
        type=PROVIDER_UPDATED,
        payload_model=ProviderUpdatedPayload,
        retention_class="audit",
        description="Изменение провайдера моделей",
    ),
    EventDefinition(
        type=PROVIDER_DELETED,
        payload_model=ProviderDeletedPayload,
        retention_class="audit",
        description="Удаление провайдера моделей",
    ),
    EventDefinition(
        type=PROVIDER_MODEL_CREATED,
        payload_model=ProviderModelCreatedPayload,
        retention_class="audit",
        description="Добавление модели провайдера",
    ),
    EventDefinition(
        type=PROVIDER_MODEL_UPDATED,
        payload_model=ProviderModelUpdatedPayload,
        retention_class="audit",
        description="Изменение модели провайдера",
    ),
    EventDefinition(
        type=PROVIDER_MODEL_DELETED,
        payload_model=ProviderModelDeletedPayload,
        retention_class="audit",
        description="Удаление модели провайдера",
    ),
    EventDefinition(
        type=MODEL_ASSIGNMENT_UPDATED,
        payload_model=ModelAssignmentUpdatedPayload,
        retention_class="audit",
        description="Изменение назначения моделей",
    ),
)

RUNTIME_DEFINITIONS: tuple[EventDefinition, ...] = (
    EventDefinition(
        type=AGENT_SESSION_CREATED,
        payload_model=AgentSessionCreatedPayload,
        description="Создание сессии агента",
    ),
    EventDefinition(
        type=AGENT_SESSION_ARCHIVED,
        payload_model=AgentSessionArchivedPayload,
        description="Архивирование сессии агента",
    ),
    EventDefinition(
        type=AGENT_MESSAGE_ADDED,
        payload_model=AgentMessageAddedPayload,
        description="Добавление сообщения в сессию агента",
    ),
    EventDefinition(
        type=AGENT_TURN_STARTED,
        payload_model=AgentTurnStartedPayload,
        description="Начало хода агента",
    ),
    EventDefinition(
        type=AGENT_TURN_WAITING_HUMAN,
        payload_model=AgentTurnWaitingHumanPayload,
        description="Приостановка хода агента на ожидании решения человека",
    ),
    EventDefinition(
        type=AGENT_TURN_COMPLETED,
        payload_model=AgentTurnCompletedPayload,
        description="Успешное завершение хода агента",
    ),
    EventDefinition(
        type=AGENT_TURN_FAILED,
        payload_model=AgentTurnFailedPayload,
        description="Отказ хода агента",
    ),
    EventDefinition(
        type=AGENT_TURN_CANCELLED,
        payload_model=AgentTurnCancelledPayload,
        description="Отмена хода агента",
    ),
    EventDefinition(
        type=AGENT_CONTEXT_COMPACTED,
        payload_model=AgentContextCompactedPayload,
        description="Сжатие истории сессии в summary",
    ),
    EventDefinition(
        type=AGENT_USAGE_RECORDED,
        payload_model=AgentUsageRecordedPayload,
        retention_class="metrics",
        description="Учёт токенов и стоимости вызова модели",
    ),
)

DEFINITIONS: tuple[EventDefinition, ...] = (*PROVIDER_DEFINITIONS, *RUNTIME_DEFINITIONS)


def register_agent_events() -> None:
    """Регистрирует типы событий провайдеров моделей и agent runtime."""

    for definition in DEFINITIONS:
        try:
            register(definition)
        except ValueError:
            # Повторный импорт модуля не должен ломать регистрацию.
            continue
