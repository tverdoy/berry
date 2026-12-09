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

from app.core.redaction import MASK, SENSITIVE_VALUE_PATTERNS, is_sensitive_key, redact_text
from app.office.roles import RoleDefinition, get_role

TASK_HEADING = "Задача"
DESCRIPTION_LABEL = "Описание"
SKILLS_HEADING = "Навыки профиля"
REPO_RULES_HEADING = "Правила репозитория"
GRAPH_HEADING = "Контекст графа выполнения"
AVAILABLE_TOOLS_HEADING = "Доступные тулзы"
HANDOFF_HEADING = "Входной handoff"
ARTIFACTS_HEADING = "Артефакты задачи"
ANSWERS_HEADING = "Ответы на вопросы по задаче"
ROLE_LABEL = "Роль"


@dataclass(frozen=True, slots=True)
class SkillContext:
    """Навык профиля агента: название и инструкция."""

    name: str
    content: str


@dataclass(frozen=True, slots=True)
class GraphNodeContext:
    """Контекст текущего узла DAG: ключ узла, допустимые исходы и опциональная output_schema."""

    node_key: str
    allowed_outcomes: tuple[str, ...] = ()
    output_schema: Mapping[str, Any] | None = None
    node_instructions: str | None = None
    git_branch: str | None = None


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
    skills: Sequence[SkillContext] = (),
    repo_rules: str | None = None,
    graph_context: GraphNodeContext | None = None,
    available_tools: Sequence[str] = (),
    secrets: Sequence[str] = (),
) -> str:
    """Системный промпт хода роли: инструкция, навыки, правила репо, задача, граф и артефакты.

    Пустые разделы в промпт не попадают. Многострочная редакция применяется ко всем
    текстовым разделам с учётом секретов проекта (v2, D1, D11).
    """

    definition = _resolve_role(role)
    blocks: list[str] = [
        f"{ROLE_LABEL}: {definition.name}.",
        _mask_text(definition.instructions.strip(), secrets=secrets),
    ]

    if available_tools:
        sorted_tools = ", ".join(sorted(set(available_tools)))
        blocks.append(f"{AVAILABLE_TOOLS_HEADING}: {sorted_tools}.")
    if skills:
        blocks.append(_skills_block(skills, secrets=secrets))
    if repo_rules and repo_rules.strip():
        blocks.append(f"{REPO_RULES_HEADING}:\n{_mask_text(repo_rules.strip(), secrets=secrets)}")
    task_block = _task_block(
        task_title=task_title, task_description=task_description, secrets=secrets
    )
    if task_block:
        blocks.append(task_block)
    if graph_context is not None:
        blocks.append(_graph_block(graph_context, secrets=secrets))
    if handoff is not None:
        blocks.append(_handoff_block(handoff, secrets=secrets))
    if artifacts:
        blocks.append(_artifacts_block(artifacts, secrets=secrets))
    if question_answers:
        blocks.append(_answers_block(question_answers, secrets=secrets))

    return "\n\n".join(block for block in blocks if block)


def _resolve_role(role: RoleDefinition | str) -> RoleDefinition:
    """Роль по ключу или готовое описание роли."""

    if isinstance(role, RoleDefinition):
        return role
    definition = get_role(role)
    if definition is None:
        raise ValueError(f"Неизвестная роль офиса: {role}")
    return definition


def _skills_block(skills: Sequence[SkillContext], *, secrets: Sequence[str] = ()) -> str:
    """Навыки профиля агента."""

    lines = [f"{SKILLS_HEADING}:"]
    for item in skills:
        lines.append(f"## {_mask_text(item.name.strip(), secrets=secrets)}")
        lines.append(_mask_text(item.content.strip(), secrets=secrets))
    return "\n".join(lines)


def _graph_block(ctx: GraphNodeContext, *, secrets: Sequence[str] = ()) -> str:
    """Контекст узла DAG: ключ узла, ветка, допустимые исходы и схема выхода."""

    lines = [f"{GRAPH_HEADING}:", f"Текущий узел: {ctx.node_key}"]
    if ctx.git_branch:
        lines.append(f"Рабочая ветка git: {ctx.git_branch}")
    if ctx.allowed_outcomes:
        lines.append("Допустимые исходы handoff: " + ", ".join(ctx.allowed_outcomes))
    else:
        lines.append("Узел терминальный: вызови handoff с исходом success или failure.")
    if ctx.node_instructions:
        lines.append(
            "Инструкция узла: " + _mask_text(ctx.node_instructions.strip(), secrets=secrets)
        )
    if ctx.output_schema:
        lines.append("Обязательная JSON Schema для поля details в handoff:")
        lines.append(json.dumps(dict(ctx.output_schema), ensure_ascii=False, indent=2))
    return "\n".join(lines)


def _task_block(
    *, task_title: str | None, task_description: str, secrets: Sequence[str] = ()
) -> str:
    """Название и описание задачи: без описания остаётся только название."""

    if task_title is None:
        return ""
    title = _mask_text(task_title.strip(), secrets=secrets)
    if not title:
        return ""
    description = _mask_text(task_description.strip(), secrets=secrets)
    lines = [f"{TASK_HEADING}: {title}"]
    if description:
        lines.append(f"{DESCRIPTION_LABEL}: {description}")
    return "\n".join(lines)


def _handoff_block(handoff: HandoffInput, *, secrets: Sequence[str] = ()) -> str:
    """Входной handoff: отправитель, получатель, сводка и payload."""

    lines = [f"{HANDOFF_HEADING}:"]
    if handoff.from_role:
        lines.append(f"От роли: {handoff.from_role}")
    lines.append(f"Получатель: {handoff.to_role}")
    summary = _mask_text(handoff.summary.strip(), secrets=secrets)
    if summary:
        lines.append(f"Сводка: {summary}")
    payload = _mask_mapping(handoff.payload, secrets=secrets)
    if payload:
        comment = payload.get("comment")
        if isinstance(comment, str) and comment.strip():
            lines.append(f"Комментарий человека при доработке: {comment.strip()}")
        lines.append("Payload:")
        lines.append(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    return "\n".join(lines)


def _artifacts_block(artifacts: Sequence[ArtifactContext], *, secrets: Sequence[str] = ()) -> str:
    """Артефакты задачи: вид, название и содержимое или ссылка."""

    lines = [f"{ARTIFACTS_HEADING}:"]
    for artifact in artifacts:
        lines.append(f"- {artifact.kind}: {_mask_text(artifact.title.strip(), secrets=secrets)}")
        content = _mask_text((artifact.content or "").strip(), secrets=secrets)
        if content:
            lines.append(f"  Содержимое: {content}")
        url = _mask_text((artifact.url or "").strip(), secrets=secrets)
        if url:
            lines.append(f"  Ссылка: {url}")
    return "\n".join(lines)


def _answers_block(answers: Sequence[QuestionAnswer], *, secrets: Sequence[str] = ()) -> str:
    """Ответы человека на вопросы по задаче."""

    lines = [f"{ANSWERS_HEADING}:"]
    for item in answers:
        lines.append(f"- Вопрос: {_mask_text(item.question.strip(), secrets=secrets)}")
        lines.append(f"  Ответ: {_mask_text(item.answer.strip(), secrets=secrets)}")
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


def _mask_text(text: str, *, secrets: Sequence[str] = ()) -> str:
    """Маскирует значения секретов проекта и токены в многострочном тексте."""

    masked = redact_text(text, secrets=secrets)
    for pattern in _SECRET_PATTERNS:
        masked = pattern.sub(MASK, masked)
    return masked


def _mask_mapping(payload: Mapping[Any, Any], *, secrets: Sequence[str] = ()) -> dict[str, Any]:
    """Payload без секретов: поля-секреты и значения-токены заменяются маской."""

    result: dict[str, Any] = {}
    for key, value in payload.items():
        name = key if isinstance(key, str) else str(key)
        if is_sensitive_key(name):
            result[name] = MASK
        else:
            result[name] = _mask_value(value, secrets=secrets)
    return result


def _mask_value(value: Any, *, secrets: Sequence[str] = ()) -> Any:
    """Маскирует секреты в значении payload любой вложенности."""

    if isinstance(value, str):
        return _mask_text(value, secrets=secrets)
    if isinstance(value, Mapping):
        return _mask_mapping(value, secrets=secrets)
    if isinstance(value, (list, tuple)):
        return [_mask_value(item, secrets=secrets) for item in value]
    return value
