"""Генерация и хеширование секретов: токены сессий, приглашений и personal access tokens."""

from __future__ import annotations

import hashlib
import hmac
import secrets

TOKEN_BYTES = 32


def generate_token(prefix: str = "") -> str:
    """Возвращает криптостойкий токен; в хранилище попадает только его хеш."""

    return f"{prefix}{secrets.token_urlsafe(TOKEN_BYTES)}"


def hash_token(token: str) -> str:
    """SHA-256 хеш токена: в БД токен в открытом виде не хранится."""

    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def tokens_equal(left: str, right: str) -> bool:
    """Сравнение за постоянное время."""

    return hmac.compare_digest(left, right)
