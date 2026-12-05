"""Нормализованные ошибки обращения к провайдеру модели."""

from __future__ import annotations

from enum import StrEnum


class ProviderErrorCode(StrEnum):
    """Код причины отказа: одинаков для адаптеров, проверки подключения и хода."""

    AUTH = "provider_auth"
    RATE_LIMITED = "provider_rate_limited"
    TIMEOUT = "provider_timeout"
    UNAVAILABLE = "provider_unavailable"
    BAD_REQUEST = "provider_bad_request"
    CONTEXT_TOO_LARGE = "context_too_large"
    PROTOCOL = "provider_protocol"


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
    ) -> None:
        self.code = code
        self.message = message or code.value
        self.status_code = status_code
        super().__init__(self.message)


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
