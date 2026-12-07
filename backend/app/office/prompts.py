"""Сборка системного промпта роли офиса: инструкция, задача, handoff, артефакты (D4).

Промпт собирается из данных задачи, которые лежат в базе: инструкции роли, названия и
описания задачи, входного handoff, артефактов задачи и ответов на её вопросы. Роли не видят
переписку друг друга, поэтому в промпт попадает только то, что относится к шагу (D4).

Секреты проекта в промпт не попадают: значения, похожие на секреты, маскируются, а поля
payload handoff с секретами заменяются маской (D11).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from app.core.redaction import MASK, SENSITIVE_VALUE_PATTERNS, is_sensitive_key
from app.office.roles import RoleDefinition, get_role

TASK_HEADING = "Задача"
DESCRIPTION_LABEL = "Описание"
HANDOFF_HEADING = "Входной handoff"
ARTIFACTS_HEADING = "Артефакты задачи"
ANSWERS_HEADING = "Ответы на вопросы по задаче"
ROLE_LABEL = "Роль"


@dataclass(frozen=True, slots=True)
class HandoffInput:
    """Вход шага: отправитель, получатель, сводка и payload handoff."""

    from_role: str
    to_role: str
    summary: str = ""
    payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ArtifactContext:
    """Артефакт задачи: вид, название и содержимое или ссылка."""

    kind: str
    title: str
    content: str | None = None
    url: str | None = None


@dataclass(frozen=True, slots=True)
class QuestionAnswer:
    """Вопрос по задаче и ответ человека на него."""

    question: str
    answer: str


def build_role_system_prompt(
    *,
    role: RoleDefinition | str,
    task_title: str | None,
    task_description: str = "",
    handoff: HandoffInput | None = None,
    artifacts: Sequence[ArtifactContext] = (),
    question_answers: Sequence[QuestionAnswer] = (),
) -> str:
    """Системный промпт хода роли: инструкция роли и контекст шага задачи (D4).

    Пустые разделы в промпт не попадают: ход без handoff, артефактов и ответов получает
    только инструкцию роли и название задачи.

    `task_title` None — блока задачи в промпте нет: у хода задачи нет. Так собирается
    промпт основной сессии ассистента, у которого задачи ещё нет (D4).
    """

    definition = _resolve_role(role)
    blocks: list[str] = [
        f"{ROLE_LABEL}: {definition.name}.",
        definition.instructions.strip(),
    ]

    task_block = _task_block(task_title=task_title, task_description=task_description)
    if task_block:
        blocks.append(task_block)
    if handoff is not None:
        blocks.append(_handoff_block(handoff))
    if artifacts:
        blocks.append(_artifacts_block(artifacts))
    if question_answers:
        blocks.append(_answers_block(question_answers))

    return "\n\n".join(block for block in blocks if block)


def _resolve_role(role: RoleDefinition | str) -> RoleDefinition:
    """Роль по ключу или готовое описание роли."""

    if isinstance(role, RoleDefinition):
        return role
    definition = get_role(role)
    if definition is None:
        raise ValueError(f"Неизвестная роль офиса: {role}")
    return definition


def _task_block(*, task_title: str | None, task_description: str) -> str:
    """Название и описание задачи: без описания остаётся только название.

    Пустое название — блока задачи нет: у хода задачи нет.
    """

    if task_title is None:
        return ""
    title = _mask_text(task_title.strip())
    if not title:
        return ""
    description = _mask_text(task_description.strip())
    lines = [f"{TASK_HEADING}: {title}"]
    if description:
        lines.append(f"{DESCRIPTION_LABEL}: {description}")
    return "\n".join(lines)


def _handoff_block(handoff: HandoffInput) -> str:
    """Входной handoff: отправитель, получатель, сводка и payload."""

    lines = [f"{HANDOFF_HEADING}:"]
    if handoff.from_role:
        lines.append(f"От роли: {handoff.from_role}")
    lines.append(f"Получатель: {handoff.to_role}")
    summary = _mask_text(handoff.summary.strip())
    if summary:
        lines.append(f"Сводка: {summary}")
    payload = _mask_mapping(handoff.payload)
    if payload:
        lines.append("Payload:")
        lines.append(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    return "\n".join(lines)


def _artifacts_block(artifacts: Sequence[ArtifactContext]) -> str:
    """Артефакты задачи: вид, название и содержимое или ссылка."""

    lines = [f"{ARTIFACTS_HEADING}:"]
    for artifact in artifacts:
        lines.append(f"- {artifact.kind}: {_mask_text(artifact.title.strip())}")
        content = _mask_text((artifact.content or "").strip())
        if content:
            lines.append(f"  Содержимое: {content}")
        url = _mask_text((artifact.url or "").strip())
        if url:
            lines.append(f"  Ссылка: {url}")
    return "\n".join(lines)


def _answers_block(answers: Sequence[QuestionAnswer]) -> str:
    """Ответы человека на вопросы по задаче."""

    lines = [f"{ANSWERS_HEADING}:"]
    for item in answers:
        lines.append(f"- Вопрос: {_mask_text(item.question.strip())}")
        lines.append(f"  Ответ: {_mask_text(item.answer.strip())}")
    return "\n".join(lines)


def _unanchored_source(pattern: re.Pattern[str]) -> str:
    """Источник шаблона без якорей: секрет ищется внутри текста, а не во всём тексте."""

    source = pattern.pattern
    if source.startswith("^"):
        source = source[1:]
    if source.endswith("$"):
        source = source[:-1]
    return source


# Шаблоны секретов берутся из слоя core: офис не заводит свой список форм (D11).
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(_unanchored_source(pattern), pattern.flags) for pattern in SENSITIVE_VALUE_PATTERNS
)


def _mask_text(text: str) -> str:
    """Маскирует значения, похожие на секреты, в свободном тексте."""

    masked = text
    for pattern in _SECRET_PATTERNS:
        masked = pattern.sub(MASK, masked)
    return masked


def _mask_mapping(payload: Mapping[Any, Any]) -> dict[str, Any]:
    """Payload без секретов: поля-секреты и значения-токены заменяются маской."""

    result: dict[str, Any] = {}
    for key, value in payload.items():
        name = key if isinstance(key, str) else str(key)
        if is_sensitive_key(name):
            result[name] = MASK
        else:
            result[name] = _mask_value(value)
    return result


def _mask_value(value: Any) -> Any:
    """Маскирует секреты в значении payload любой вложенности."""

    if isinstance(value, str):
        return _mask_text(value)
    if isinstance(value, Mapping):
        return _mask_mapping(value)
    if isinstance(value, (list, tuple)):
        return [_mask_value(item) for item in value]
    return value
