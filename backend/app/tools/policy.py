"""Политика тулзов проекта: режимы, правила команд и MCP-тулзы (v2, D7).

Слой — единственное место, где решается эффективный режим тулза проекта:
- `shell_exec` по умолчанию работает в `allowed` внутри изолированного контейнера
  (с опциональными regex-правилами `allow_patterns`/`approval_patterns`/`deny_patterns`
  и возможностью перевести в `approval_required` или `disabled`);
- `git_push` (в ветки `berry/*`), `git_open_pr` и обнаруженные MCP-тулзы по умолчанию
  требуют подтверждения (`approval_required`), но администратор (`tool.manage`) может
  явно перевести их в `allowed`;
- операции с `approval_mandatory=True` (системная защита) в `allowed` не переводятся.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ValidationError
from app.events.publisher import publish
from app.tools.contracts import (
    TOOL_KIND_MCP,
    TOOL_MODE_ALLOWED,
    TOOL_MODE_APPROVAL_REQUIRED,
    TOOL_MODE_DISABLED,
    TOOL_MODES,
    ToolSpec,
)
from app.tools.events import TOOL_POLICY_UPDATED
from app.tools.models import McpServer, ProjectToolPolicy

# Ограничения на пользовательские regex-правила команд (защита от ReDoS и раздувания).
MAX_COMMAND_PATTERNS_PER_BUCKET = 32
MAX_COMMAND_PATTERN_LENGTH = 256
_ALLOWED_RULE_KEYS = frozenset({"allow_patterns", "approval_patterns", "deny_patterns"})
_REDOS_NESTED_QUANTIFIER = re.compile(r"\([^)]*[+*][^)]*\)[+*?{]")


@dataclass(frozen=True, slots=True)
class CommandRuleSet:
    """Набор regex-шаблонов команд для `shell_exec` (v2, D7)."""

    allow_patterns: tuple[str, ...] = ()
    approval_patterns: tuple[str, ...] = ()
    deny_patterns: tuple[str, ...] = ()

    def is_empty(self) -> bool:
        return not (self.allow_patterns or self.approval_patterns or self.deny_patterns)

    def to_dict(self) -> dict[str, list[str]]:
        return {
            "allow_patterns": list(self.allow_patterns),
            "approval_patterns": list(self.approval_patterns),
            "deny_patterns": list(self.deny_patterns),
        }


@dataclass(frozen=True, slots=True)
class ToolPolicyDecision:
    """Эффективная политика тулза: режим и опциональные правила команд."""

    mode: str
    command_rules: CommandRuleSet | None = None


def validate_command_rules(raw: Mapping[str, Any] | None) -> dict[str, list[str]] | None:
    """Проверяет структуру и regex-паттерны `command_rules`; невалидные отклоняются с 400."""

    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValidationError("command_rules должен быть JSON-объектом")
    unknown = set(raw.keys()) - _ALLOWED_RULE_KEYS
    if unknown:
        raise ValidationError(f"Неизвестные ключи в command_rules: {', '.join(sorted(unknown))}")

    normalized: dict[str, list[str]] = {}
    for key in ("allow_patterns", "approval_patterns", "deny_patterns"):
        value = raw.get(key, [])
        if value is None:
            value = []
        if not isinstance(value, list):
            raise ValidationError(f"Поле command_rules.{key} должно быть списком строк")
        if len(value) > MAX_COMMAND_PATTERNS_PER_BUCKET:
            raise ValidationError(
                f"Слишком много шаблонов в command_rules.{key} "
                f"(максимум {MAX_COMMAND_PATTERNS_PER_BUCKET})"
            )
        cleaned: list[str] = []
        for idx, item in enumerate(value):
            if not isinstance(item, str) or not item.strip():
                raise ValidationError(f"command_rules.{key}[{idx}] должна быть непустой строкой")
            pattern = item.strip()
            if len(pattern) > MAX_COMMAND_PATTERN_LENGTH:
                raise ValidationError(
                    f"Шаблон command_rules.{key}[{idx}] длиннее "
                    f"{MAX_COMMAND_PATTERN_LENGTH} символов"
                )
            if _REDOS_NESTED_QUANTIFIER.search(pattern):
                raise ValidationError(
                    f"Шаблон command_rules.{key}[{idx}] отклонён защитой от ReDoS"
                )
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValidationError(
                    f"Некорректное регулярное выражение в command_rules.{key}[{idx}]: {exc}"
                ) from exc
            cleaned.append(pattern)
        normalized[key] = cleaned
    if not any(normalized.values()):
        return None
    return normalized


def parse_command_rules(raw: Mapping[str, Any] | None) -> CommandRuleSet | None:
    """Преобразует сохранённый JSONB `command_rules` в `CommandRuleSet`."""

    if not raw or not isinstance(raw, Mapping):
        return None
    rules = CommandRuleSet(
        allow_patterns=tuple(str(p) for p in (raw.get("allow_patterns") or []) if p),
        approval_patterns=tuple(str(p) for p in (raw.get("approval_patterns") or []) if p),
        deny_patterns=tuple(str(p) for p in (raw.get("deny_patterns") or []) if p),
    )
    return None if rules.is_empty() else rules


def evaluate_command_mode(base_mode: str, command: str, rules: CommandRuleSet | None) -> str:
    """Вычисляет режим конкретной команды с учётом regex-правил проекта (v2, D7).

    Приоритет:
    1. `disabled` (тулз выключен) -> `disabled`.
    2. Совпадение с `deny_patterns` -> `disabled`.
    3. Совпадение с `approval_patterns` -> `approval_required`.
    4. Совпадение с `allow_patterns` -> `allowed`.
    5. Иначе действует `base_mode`.
    """

    if base_mode == TOOL_MODE_DISABLED or rules is None:
        return base_mode
    for pattern in rules.deny_patterns:
        if _safe_search(pattern, command):
            return TOOL_MODE_DISABLED
    for pattern in rules.approval_patterns:
        if _safe_search(pattern, command):
            return TOOL_MODE_APPROVAL_REQUIRED
    for pattern in rules.allow_patterns:
        if _safe_search(pattern, command):
            return TOOL_MODE_ALLOWED
    return base_mode


def _safe_search(pattern: str, text: str) -> bool:
    try:
        return re.search(pattern, text) is not None
    except re.error:
        return False


async def effective_mode(session: AsyncSession, *, project_id: uuid.UUID, spec: ToolSpec) -> str:
    """Эффективный режим одного тулза для проекта (D3, D7)."""

    override = await _load_override(session, project_id=project_id, tool_name=spec.name)
    return _resolve_mode(spec, override.mode if override is not None else None)


async def effective_modes(
    session: AsyncSession,
    *,
    project_id: uuid.UUID,
    specs: Sequence[ToolSpec],
) -> dict[str, str]:
    """Эффективные режимы нескольких тулзов проекта за один запрос (D3, D7)."""

    decisions = await effective_policies(session, project_id=project_id, specs=specs)
    return {name: decision.mode for name, decision in decisions.items()}


async def effective_policies(
    session: AsyncSession,
    *,
    project_id: uuid.UUID,
    specs: Sequence[ToolSpec],
) -> dict[str, ToolPolicyDecision]:
    """Пакетный расчёт режимов и правил команд всех тулзов проекта за 1 SQL-запрос (D7)."""

    overrides = await _load_overrides(
        session, project_id=project_id, tool_names=[spec.name for spec in specs]
    )
    decisions: dict[str, ToolPolicyDecision] = {}
    for spec in specs:
        row = overrides.get(spec.name)
        mode = _resolve_mode(spec, row.mode if row is not None else None)
        rules = parse_command_rules(row.command_rules) if row is not None else None
        decisions[spec.name] = ToolPolicyDecision(mode=mode, command_rules=rules)
    return decisions


async def load_project_policies(
    session: AsyncSession, *, project_id: uuid.UUID
) -> dict[str, ProjectToolPolicy]:
    """Загружает все переопределения политики проекта за один SQL-запрос (кэш на ход)."""

    result = await session.execute(
        select(ProjectToolPolicy).where(ProjectToolPolicy.project_id == project_id)
    )
    return {row.tool_name: row for row in result.scalars().all()}


def resolve_policy_from_cache(
    spec: ToolSpec, cached: Mapping[str, ProjectToolPolicy]
) -> ToolPolicyDecision:
    """Вычисляет политику тулза из уже загруженного кэша проекта без запроса в БД."""

    row = cached.get(spec.name)
    mode = _resolve_mode(spec, row.mode if row is not None else None)
    rules = parse_command_rules(row.command_rules) if row is not None else None
    return ToolPolicyDecision(mode=mode, command_rules=rules)


async def project_mcp_tool_specs(session: AsyncSession, *, project_id: uuid.UUID) -> list[ToolSpec]:
    """Спецификации обнаруженных MCP-тулзов проекта из БД без внешнего I/O (v2, D7)."""

    result = await session.execute(
        select(McpServer).where(McpServer.project_id == project_id).order_by(McpServer.name)
    )
    specs: list[ToolSpec] = []
    seen: set[str] = set()
    for server in result.scalars().all():
        raw_tools: list[Any] = list(server.discovered_tools or [])
        for entry in raw_tools:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "").strip()
            if not name or name in seen:
                continue
            seen.add(name)
            description = str(entry.get("description") or f"Тулз MCP-сервера {server.name}")
            parameters = entry.get("parameters")
            if not isinstance(parameters, dict):
                parameters = {"type": "object"}
            specs.append(
                ToolSpec(
                    name=name,
                    description=description,
                    parameters=parameters,
                    kind=TOOL_KIND_MCP,
                    default_mode=TOOL_MODE_APPROVAL_REQUIRED,
                    approval_mandatory=False,
                    requires_sandbox=False,
                    read_only=False,
                )
            )
    return specs


async def set_tool_mode(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    spec: ToolSpec,
    mode: str,
    command_rules: Mapping[str, Any] | None = None,
) -> ProjectToolPolicy:
    """Меняет режим (и опционально правила команд) тулза в проекте и пишет событие аудита."""

    if mode not in TOOL_MODES:
        raise ValidationError(f"Недопустимый режим тулза: {mode}")
    ensure_mode_allowed(spec, mode)
    validated_rules = validate_command_rules(command_rules)
    result = await session.execute(
        select(ProjectToolPolicy).where(
            ProjectToolPolicy.project_id == project_id,
            ProjectToolPolicy.tool_name == spec.name,
        )
    )
    policy = result.scalar_one_or_none()
    previous_mode = policy.mode if policy is not None else spec.default_mode
    if policy is None:
        policy = ProjectToolPolicy(
            project_id=project_id,
            tool_name=spec.name,
            mode=mode,
            command_rules=validated_rules,
        )
        session.add(policy)
    else:
        policy.mode = mode
        if command_rules is not None:
            policy.command_rules = validated_rules
    await session.flush()
    change_id = uuid.uuid4()
    await publish(
        session,
        event_type=TOOL_POLICY_UPDATED,
        payload={
            "entity_id": str(policy.id),
            "project_id": str(project_id),
            "tool_name": spec.name,
            "mode": mode,
            "previous_mode": previous_mode,
            "command_rules": policy.command_rules,
        },
        idempotency_key=f"tool_policy:{policy.id}:updated:{change_id}",
        workspace_id=workspace_id,
    )
    return policy


def ensure_mode_allowed(spec: ToolSpec, mode: str) -> None:
    """Проверяет, что режим допустим для тулза (системная защита `approval_mandatory`)."""

    if spec.approval_mandatory and mode == TOOL_MODE_ALLOWED:
        raise ValidationError("Тулз с обязательным подтверждением нельзя разрешить без него")


def _resolve_mode(spec: ToolSpec, override: str | None) -> str:
    """Эффективный режим: переопределение проекта или режим каталога."""

    mode = override if override is not None else spec.default_mode
    if spec.approval_mandatory and mode == TOOL_MODE_ALLOWED:
        return TOOL_MODE_APPROVAL_REQUIRED
    return mode


async def _load_override(
    session: AsyncSession, *, project_id: uuid.UUID, tool_name: str
) -> ProjectToolPolicy | None:
    result = await session.execute(
        select(ProjectToolPolicy).where(
            ProjectToolPolicy.project_id == project_id,
            ProjectToolPolicy.tool_name == tool_name,
        )
    )
    return result.scalar_one_or_none()


async def _load_overrides(
    session: AsyncSession, *, project_id: uuid.UUID, tool_names: Sequence[str]
) -> dict[str, ProjectToolPolicy]:
    if not tool_names:
        return {}
    result = await session.execute(
        select(ProjectToolPolicy).where(
            ProjectToolPolicy.project_id == project_id,
            ProjectToolPolicy.tool_name.in_(list(tool_names)),
        )
    )
    return {policy.tool_name: policy for policy in result.scalars().all()}
