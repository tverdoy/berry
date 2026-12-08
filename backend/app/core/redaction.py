"""Редакция чувствительных данных.

Маскирование выполняется на уровне логгера и сериализаторов, а не в местах вызова:
пароли, токены, ключи провайдеров, секреты MCP-серверов и приватные ключи не должны
попадать в логи, трейсы, метрики и события event log.
"""

from __future__ import annotations

import re
from typing import Any

MASK = "[REDACTED]"
MAX_DEPTH = 12

SENSITIVE_KEY_PATTERN = re.compile(
    r"(pass(word|wd|phrase)?|secret|token|api[_-]?key|apikey|authorization|auth[_-]?header"
    r"|cookie|credential|private[_-]?key|session[_-]?key|client[_-]?secret)",
    re.IGNORECASE,
)

# Счётчики токенов моделей — метрики, а не секреты: без исключения шаблон `token`
# маскировал бы `input_tokens` и `output_tokens` в событии `agent.usage_recorded`,
# логах и метриках (D10, D12). Список явный: числовой одноразовый код под именем
# `token` по-прежнему маскируется.
# `tokens` и `spent_tokens` — лимит и накопленный расход прогона workflow в событиях
# `workflow.run_finished`, `workflow.budget_changed` и `workflow.budget_exhausted`:
# без них сумма и порог теряются (D12, D14). Значение по шаблонам секретов всё равно
# маскируется, а имена `token`, `access_token` и `refresh_token` остаются секретами.
TOKEN_COUNTER_KEYS = frozenset(
    {
        "input_tokens",
        "output_tokens",
        "cached_tokens",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "reasoning_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "tokens",
        "spent_tokens",
    }
)

# Значения, которые выглядят как секрет, даже если имя поля не совпало с шаблоном.
SENSITIVE_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(Bearer|Basic)s+S{8,}", re.IGNORECASE),
    re.compile(r"^sk-[A-Za-z0-9_\-]{12,}$"),
    re.compile(r"^ber_(pat|sess)_[A-Za-z0-9_\-]{12,}$"),
    re.compile(r"^gh[pousr]_[A-Za-z0-9]{16,}$"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)


def is_sensitive_key(key: str) -> bool:
    if key.lower() in TOKEN_COUNTER_KEYS:
        return False
    return SENSITIVE_KEY_PATTERN.search(key) is not None


def is_sensitive_value(value: str) -> bool:
    return any(pattern.search(value) for pattern in SENSITIVE_VALUE_PATTERNS)


# Сегменты пути, похожие на секреты: токены приглашений, сессий и ключи в URL.
_UUID_SEGMENT = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_TOKEN_SEGMENT = re.compile(r"^[A-Za-z0-9_\-=]{20,}$")


def redact_value(value: str) -> str:
    return MASK


def redact_path(path: str) -> str:
    """Маскирует сегменты пути, похожие на секреты.

    Токены приглашений передаются в пути (`/api/auth/invites/<token>`), поэтому сырой путь
    нельзя писать в логи и диагностику. Идентификаторы (UUID) остаются видимыми: они не
    секрет и нужны для расследования инцидентов.
    """

    return "/".join(
        MASK
        if segment and not _UUID_SEGMENT.match(segment) and _TOKEN_SEGMENT.match(segment)
        else segment
        for segment in path.split("/")
    )


def redact(data: Any, *, _depth: int = 0) -> Any:
    """Возвращает копию структуры, в которой секреты замаскированы."""

    if _depth > MAX_DEPTH:
        return "[TRUNCATED]"
    if isinstance(data, dict):
        result: dict[Any, Any] = {}
        for key, value in data.items():
            if isinstance(key, str) and is_sensitive_key(key):
                result[key] = MASK
            else:
                result[key] = redact(value, _depth=_depth + 1)
        return result
    if isinstance(data, (list, tuple, set, frozenset)):
        redacted = [redact(item, _depth=_depth + 1) for item in data]
        if isinstance(data, tuple):
            return tuple(redacted)
        if isinstance(data, (set, frozenset)):
            return type(data)(redacted)
        return redacted
    if isinstance(data, str) and is_sensitive_value(data):
        return MASK
    return data
