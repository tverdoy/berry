"""Типы событий реестра провайдеров моделей и agent runtime.

События провайдеров и назначений относятся к классу аудита. Payload не содержит значение
ключа провайдера и текст сообщений: ключ — секрет (D8), текст — состояние в `agent_messages`,
а не запись журнала (D10).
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


class ProviderCreatedPayload(BaseModel):
    entity_type: str = "provider"
    entity_id: str
    name: str
    type: str
    base_url: str
    enabled: bool


class ProviderUpdatedPayload(BaseModel):
    entity_type: str = "provider"
    entity_id: str
    name: str
    type: str
    base_url: str
    enabled: bool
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
    previous_model_ids: list[str] = Field(default_factory=list)
    new_model_ids: list[str] = Field(default_factory=list)


DEFINITIONS: tuple[EventDefinition, ...] = (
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


def register_agent_events() -> None:
    """Регистрирует типы событий провайдеров моделей и agent runtime."""

    for definition in DEFINITIONS:
        try:
            register(definition)
        except ValueError:
            # Повторный импорт модуля не должен ломать регистрацию.
            continue
