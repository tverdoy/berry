"""Доменные ошибки и единый формат ответа об ошибке."""

from __future__ import annotations

from typing import Any


class AppError(Exception):
    status_code = 500
    code = "internal_error"
    message = "Внутренняя ошибка"

    def __init__(
        self,
        message: str | None = None,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.message = message or self.message
        self.details = details or {}
        super().__init__(self.message)


class ValidationError(AppError):
    status_code = 400
    code = "validation_error"
    message = "Некорректные данные"


class AuthenticationError(AppError):
    status_code = 401
    code = "authentication_error"
    message = "Требуется аутентификация"


class PermissionDeniedError(AppError):
    status_code = 403
    code = "permission_denied"
    message = "Недостаточно прав"


class NotFoundError(AppError):
    status_code = 404
    code = "not_found"
    message = "Не найдено"


class ConflictError(AppError):
    status_code = 409
    code = "conflict"
    message = "Конфликт состояния"


class RateLimitedError(AppError):
    status_code = 429
    code = "rate_limited"
    message = "Слишком много попыток"


class ServiceUnavailableError(AppError):
    status_code = 503
    code = "service_unavailable"
    message = "Сервис недоступен"
