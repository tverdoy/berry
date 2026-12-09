"""Нормализованные ошибки обращения к провайдеру модели."""

from __future__ import annotations

from enum import StrEnum

from app.core.errors import ConflictError


class ProviderErrorCode(StrEnum):
    """Код причины отказа: одинаков для адаптеров, проверки подключения и хода."""

    AUTH = "provider_auth"
    RATE_LIMITED = "provider_rate_limited"
    TIMEOUT = "provider_timeout"
    UNAVAILABLE = "provider_unavailable"
    BAD_REQUEST = "provider_bad_request"
    CONTEXT_TOO_LARGE = "context_too_large"
    PROTOCOL = "provider_protocol"
    INCOMPLETE_STREAM = "incomplete_stream"


class ProviderError(Exception):
    """Отказ провайдера, приведённый к коду.

    Текст ошибки не содержит ни ключа, ни тела запроса: в логи, события и ответ API
    попадает только код и, при наличии, HTTP-статус.
    """

    def __init__(
        self,
        code: ProviderErrorCode,
        *,
        message: str = "",
        status_code: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        self.code = code
        self.message = message or code.value
        self.status_code = status_code
        self.retry_after = retry_after
        super().__init__(self.message)


class TurnActiveError(ConflictError):
    """В сессии уже есть ход в состоянии queued или running (D3)."""

    code = "turn_active"


class SessionArchivedError(ConflictError):
    """Сессия архивирована: новые сообщения в неё не принимаются."""

    code = "session_archived"


class ModelNotConfiguredError(ConflictError):
    """Для проекта и workspace не назначена ни одна включённая модель (D6)."""

    code = "model_not_configured"


class StreamCursorExpiredError(ConflictError):
    """События потока до курсора клиента уже удалены по сроку хранения (D2)."""

    code = "stream_cursor_expired"


def error_code_for_status(status_code: int) -> ProviderErrorCode:
    """Приводит HTTP-статус ответа провайдера к коду причины отказа."""

    if status_code in (401, 403):
        return ProviderErrorCode.AUTH
    if status_code == 429:
        return ProviderErrorCode.RATE_LIMITED
    if 400 <= status_code < 500:
        return ProviderErrorCode.BAD_REQUEST
    if status_code >= 500:
        return ProviderErrorCode.UNAVAILABLE
    return ProviderErrorCode.PROTOCOL
