//! Структурированные ошибки и единый HTTP-конверт ошибок API.

use http::StatusCode;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};
use thiserror::Error;

use crate::context::current_context;

/// Результат операций ядра и доменных сервисов `berry`.
pub type Result<T> = std::result::Result<T, AppError>;

/// Тело ошибки внутри JSON-конверта `{"error": ...}`.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ErrorBody {
    pub code: String,
    pub message: String,
    pub details: Value,
    pub correlation_id: Option<String>,
}

/// Единый JSON-конверт ответа об ошибке API.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ErrorEnvelope {
    pub error: ErrorBody,
}

/// Единая доменная и инфраструктурная ошибка `berry`.
#[derive(Debug, Error)]
#[error("{code}: {message}")]
pub struct AppError {
    pub status: StatusCode,
    pub code: String,
    pub message: String,
    pub details: Value,
}

impl AppError {
    /// Создаёт ошибку с заданным HTTP-статусом, кодом и сообщением.
    pub fn new(status: StatusCode, code: impl Into<String>, message: impl Into<String>) -> Self {
        Self {
            status,
            code: code.into(),
            message: message.into(),
            details: Value::Object(Map::new()),
        }
    }

    /// Прикрепляет объект `details` к ошибке.
    pub fn with_details(mut self, details: Value) -> Self {
        self.details = details;
        self
    }

    /// Ошибка валидации запроса (HTTP 400).
    pub fn validation(message: impl Into<String>) -> Self {
        Self::new(StatusCode::BAD_REQUEST, "validation_error", message)
    }

    /// Ошибка валидации с кастомным кодом (HTTP 400).
    pub fn validation_code(code: impl Into<String>, message: impl Into<String>) -> Self {
        Self::new(StatusCode::BAD_REQUEST, code, message)
    }

    /// Неаутентифицированный запрос (HTTP 401).
    pub fn unauthorized(message: impl Into<String>) -> Self {
        Self::new(StatusCode::UNAUTHORIZED, "authentication_error", message)
    }

    /// Недостаточно прав или невалидный CSRF (HTTP 403).
    pub fn forbidden(message: impl Into<String>) -> Self {
        Self::new(StatusCode::FORBIDDEN, "permission_denied", message)
    }

    /// Ресурс не найден или скрыт политикой нераскрытия (HTTP 404).
    pub fn not_found(message: impl Into<String>) -> Self {
        Self::new(StatusCode::NOT_FOUND, "not_found", message)
    }

    /// Конфликт состояния ресурса (HTTP 409).
    pub fn conflict(message: impl Into<String>) -> Self {
        Self::new(StatusCode::CONFLICT, "conflict", message)
    }

    /// Конфликт состояния с доменным кодом (HTTP 409).
    pub fn conflict_code(code: impl Into<String>, message: impl Into<String>) -> Self {
        Self::new(StatusCode::CONFLICT, code, message)
    }

    /// Превышен лимит попыток (HTTP 429).
    pub fn rate_limited(message: impl Into<String>, retry_after_seconds: Option<u64>) -> Self {
        let mut err = Self::new(StatusCode::TOO_MANY_REQUESTS, "rate_limited", message);
        if let Some(secs) = retry_after_seconds {
            err.details = json!({ "retry_after_seconds": secs });
        }
        err
    }

    /// Ошибка расшифровки секрета (HTTP 500, без утечки данных).
    pub fn secret_decryption_failed(message: impl Into<String>) -> Self {
        Self::new(
            StatusCode::INTERNAL_SERVER_ERROR,
            "secret_decryption_failed",
            message,
        )
    }

    /// Внешняя зависимость недоступна (HTTP 503).
    pub fn service_unavailable(code: impl Into<String>, message: impl Into<String>) -> Self {
        Self::new(StatusCode::SERVICE_UNAVAILABLE, code, message)
    }

    /// Внутренняя ошибка сервера (HTTP 500).
    pub fn internal(message: impl Into<String>) -> Self {
        Self::new(StatusCode::INTERNAL_SERVER_ERROR, "internal_error", message)
    }

    /// Преобразует ошибку в JSON-конверт с `correlation_id`.
    pub fn to_envelope(&self, correlation_id: Option<String>) -> ErrorEnvelope {
        let corr = correlation_id.or_else(|| current_context().map(|c| c.correlation_id));
        ErrorEnvelope {
            error: ErrorBody {
                code: self.code.clone(),
                message: self.message.clone(),
                details: self.details.clone(),
                correlation_id: corr,
            },
        }
    }
}

impl From<sqlx::Error> for AppError {
    fn from(err: sqlx::Error) -> Self {
        match &err {
            sqlx::Error::RowNotFound => Self::not_found("Ресурс не найден"),
            sqlx::Error::Database(db_err) => {
                if let Some(code) = db_err.code() {
                    match code.as_ref() {
                        "23505" => {
                            return Self::conflict("Запись с такими параметрами уже существует");
                        }
                        "23503" => {
                            return Self::validation("Нарушение ссылочной целостности данных");
                        }
                        "23514" => return Self::validation("Нарушение ограничения данных"),
                        "57014" => {
                            return Self::service_unavailable(
                                "database_timeout",
                                "Превышен таймаут запроса к базе данных",
                            );
                        }
                        _ => {}
                    }
                }
                tracing::error!(error = %err, "Ошибка базы данных PostgreSQL");
                Self::internal("Ошибка базы данных")
            }
            sqlx::Error::PoolTimedOut => Self::service_unavailable(
                "database_unavailable",
                "Пул подключений базы данных исчерпан",
            ),
            _ => {
                tracing::error!(error = %err, "Внутренняя ошибка sqlx");
                Self::internal("Внутренняя ошибка базы данных")
            }
        }
    }
}

impl From<serde_json::Error> for AppError {
    fn from(err: serde_json::Error) -> Self {
        Self::validation(format!("Некорректный JSON: {err}"))
    }
}
