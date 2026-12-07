"""Реестр типов событий: контракт payload, правила workspace и класс хранения.

Тип события называется `<domain>.<action>`. Payload валидируется при публикации, поэтому
в журнал не попадает запись с невалидными данными: невалидная публикация отклоняется целиком.
"""

from __future__ import annotations

import builtins
import uuid
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError

from app.core.errors import ValidationError

WorkspaceScope = Literal["required", "optional"]
RetentionClass = Literal["default", "audit", "metrics"]


class EventValidationError(ValidationError):
    """Событие не прошло валидацию: публикация отклоняется целиком."""


@dataclass(frozen=True, slots=True)
class EventDefinition:
    type: str
    # builtins.type: поле type затеняет встроенный type внутри тела класса.
    payload_model: builtins.type[BaseModel]
    schema_version: int = 1
    workspace_scope: WorkspaceScope = "required"
    retention_class: RetentionClass = "default"
    description: str = ""


_DEFINITIONS: dict[str, dict[int, EventDefinition]] = {}


def register(definition: EventDefinition) -> None:
    """Регистрирует тип и версию схемы события."""

    versions = _DEFINITIONS.setdefault(definition.type, {})
    if definition.schema_version in versions:
        raise ValueError(
            f"Тип события уже зарегистрирован: {definition.type} v{definition.schema_version}"
        )
    versions[definition.schema_version] = definition


def unregister(event_type: str, version: int | None = None) -> None:
    """Убирает тип (или одну его версию) из реестра. Используется в тестах."""

    if version is None:
        _DEFINITIONS.pop(event_type, None)
        return
    versions = _DEFINITIONS.get(event_type)
    if versions is not None:
        versions.pop(version, None)
        if not versions:
            _DEFINITIONS.pop(event_type, None)


def get_definition(event_type: str, version: int) -> EventDefinition | None:
    return _DEFINITIONS.get(event_type, {}).get(version)


def get_latest_definition(event_type: str) -> EventDefinition | None:
    versions = _DEFINITIONS.get(event_type)
    if not versions:
        return None
    return versions[max(versions)]


def registered_types() -> list[str]:
    return sorted(_DEFINITIONS)


def global_types() -> frozenset[str]:
    """Типы, которые могут публиковаться без workspace."""

    return frozenset(
        event_type
        for event_type, versions in _DEFINITIONS.items()
        if any(v.workspace_scope == "optional" for v in versions.values())
    )


def is_global_type(event_type: str) -> bool:
    return event_type in global_types()


def validate_event(
    *,
    event_type: str,
    payload: dict[str, Any],
    schema_version: int | None = None,
    workspace_id: uuid.UUID | None = None,
) -> tuple[EventDefinition, dict[str, Any]]:
    """Проверяет тип, версию, payload и правила workspace.

    Возвращает определение и нормализованный payload; при любой ошибке бросает
    `EventValidationError`, и запись в журнал не создаётся.
    """

    versions = _DEFINITIONS.get(event_type)
    if not versions:
        raise EventValidationError(f"Неизвестный тип события: {event_type}")

    version = schema_version if schema_version is not None else max(versions)
    definition = versions.get(version)
    if definition is None:
        raise EventValidationError(f"Неизвестная версия схемы {version} для типа {event_type}")

    if definition.workspace_scope == "required" and workspace_id is None:
        raise EventValidationError(f"Для типа {event_type} обязателен workspace_id")

    try:
        model = definition.payload_model.model_validate(payload)
    except PydanticValidationError as exc:
        raise EventValidationError(
            f"Payload не соответствует схеме {event_type} v{version}",
            details={"errors": exc.errors(include_url=False)},
        ) from exc

    return definition, model.model_dump(mode="json")
