"""Редакция чувствительных данных.

Маскирование выполняется на уровне логгера, сериализаторов и API-представлений:
пароли, токены, ключи провайдеров, секреты MCP-серверов, приватные ключи, креды URL
и чувствительные query-параметры не должны попадать в логи, трейсы, метрики,
события event log и выдачу аргументов вызовов тулзов.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

MASK = "[REDACTED]"
MAX_DEPTH = 12

SENSITIVE_KEY_PATTERN = re.compile(
    r"(pass(word|wd|phrase)?|secret|token|api[_-]?key|apikey|authorization|auth[_-]?header"
    r"|cookie|credential|private[_-]?key|session[_-]?key|client[_-]?secret)",
    re.IGNORECASE,
)

# Счётчики токенов моделей и лимиты расхода — метрики, а не секреты.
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
        "cache_creation_tokens",
        "tokens",
        "spent_tokens",
    }
)

# Многострочные шаблоны секретов в произвольных текстах (логи, трейсбеки, вывод тулзов).
# Порядок важен: PEM-блок и URL-креды обрабатываются до коротких токенов.
_PEM_BLOCK_PATTERN = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_URL_CREDENTIALS_PATTERN = re.compile(
    r"\b((?:https?|socks5h?|postgres(?:ql)?|rediss?|amqps?|mysql|ftp|ssh)://)[^:/@\s]+:[^@\s]+@",
    re.IGNORECASE,
)
_QUERY_SECRET_PATTERN = re.compile(
    r"([?&](?:token|access[_-]?token|refresh[_-]?token|api[_-]?key|apikey|secret|password|passwd|auth|key)=)[^&\s#\"']+",
    re.IGNORECASE,
)

SENSITIVE_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    _PEM_BLOCK_PATTERN,
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
    re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_\-]{12,}"),
    re.compile(r"\bber_(?:pat|sess)_[A-Za-z0-9_\-]{12,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}"),
    re.compile(r"\bglpat-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{28,}"),
    re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{10,}"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"),
)


def is_sensitive_key(key: str) -> bool:
    if key.lower() in TOKEN_COUNTER_KEYS:
        return False
    return SENSITIVE_KEY_PATTERN.search(key) is not None


def is_sensitive_value(value: str) -> bool:
    if _URL_CREDENTIALS_PATTERN.search(value) is not None:
        return True
    if _QUERY_SECRET_PATTERN.search(value) is not None:
        return True
    return any(pattern.search(value) for pattern in SENSITIVE_VALUE_PATTERNS)


def redact_text(value: str, *, secrets: Sequence[str] = ()) -> str:
    """Маскирует все секретные вхождения и точные секреты внутри текста."""

    if not value:
        return value
    cleaned = value
    for secret in secrets:
        if secret and len(secret) >= 4:
            cleaned = cleaned.replace(secret, MASK)
    cleaned = _URL_CREDENTIALS_PATTERN.sub(rf"\1{MASK}@", cleaned)
    cleaned = _QUERY_SECRET_PATTERN.sub(rf"\1{MASK}", cleaned)
    for pattern in SENSITIVE_VALUE_PATTERNS:
        cleaned = pattern.sub(MASK, cleaned)
    return cleaned


# Сегменты пути, похожие на секреты: токены приглашений, сессий и ключи в URL.
_UUID_SEGMENT = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_TOKEN_SEGMENT = re.compile(r"^[A-Za-z0-9_\-=]{20,}$")


def redact_value(value: str) -> str:
    return MASK


def redact_path(path: str) -> str:
    """Маскирует сегменты пути и query-параметры, похожие на секреты."""

    base, sep, query = path.partition("?")
    redacted_base = "/".join(
        MASK
        if segment and not _UUID_SEGMENT.match(segment) and _TOKEN_SEGMENT.match(segment)
        else segment
        for segment in base.split("/")
    )
    if not sep:
        return redacted_base
    redacted_query = redact_text(f"?{query}")[1:]
    return f"{redacted_base}?{redacted_query}"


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
    if isinstance(data, str):
        return redact_text(data)
    return data
