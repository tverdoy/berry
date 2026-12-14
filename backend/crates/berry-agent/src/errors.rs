//! Нормализованные ошибки провайдеров моделей, компактизации и агентного рантайма.

use std::fmt;
use std::str::FromStr;

use berry_core::AppError;
use serde::{Deserialize, Serialize};

/// Код конфликта: в сессии уже выполняется активный ход (`queued`, `running`, `waiting_human`).
pub const TURN_ACTIVE_CODE: &str = "turn_active";
/// Код конфликта: сессия архивирована и не принимает новые сообщения.
pub const SESSION_ARCHIVED_CODE: &str = "session_archived";
/// Код конфликта: для проекта и workspace не назначена ни одна включённая модель.
pub const MODEL_NOT_CONFIGURED_CODE: &str = "model_not_configured";
/// Код конфликта: события потока до запрошенного курсора уже удалены по ретеншену.
pub const STREAM_CURSOR_EXPIRED_CODE: &str = "stream_cursor_expired";
/// Код отказа хода при сбое компактизации контекста.
pub const COMPACTION_FAILED_CODE: &str = "compaction_failed";
/// Код отказа хода при исчерпании активного бюджета времени.
pub const TURN_TIMEOUT_CODE: &str = "turn_timeout";
/// Код отказа хода при потере lease воркера.
pub const WORKER_INTERRUPTED_CODE: &str = "worker_interrupted";
/// Код отказа хода при неожиданном вызове тулза без исполнителя/реестра.
pub const UNEXPECTED_TOOL_CALL_CODE: &str = "unexpected_tool_call";
/// Код отказа хода при превышении лимита итераций тулзов или зацикливании.
pub const TOOL_ITERATION_LIMIT_CODE: &str = "tool_iteration_limit";
/// Код отказа хода при истечении срока ожидания подтверждения человека.
pub const APPROVAL_TIMEOUT_CODE: &str = "approval_timeout";
/// Код отказа дочернего хода саб-агента по таймауту.
pub const SUBAGENT_TIMEOUT_CODE: &str = "subagent_timeout";

/// Признаки переполнения окна контекста в тексте ответа провайдера.
const CONTEXT_TOO_LARGE_MARKERS: &[&str] = &[
    "context_length_exceeded",
    "maximum context length",
    "prompt is too long",
    "context window",
    "too many tokens",
];

/// HTTP-статусы провайдера, подлежащие повтору до первого чанка.
const RETRYABLE_STATUS_CODES: &[u16] = &[429, 500, 502, 503, 529];

/// Нормализованный код причины отказа при обращении к провайдеру LLM.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ProviderErrorCode {
    /// Неверный ключ или отказ авторизации (`401`/`403`).
    ProviderAuth,
    /// Превышен лимит запросов провайдера (`429`).
    ProviderRateLimited,
    /// Таймаут подключения или чтения ответа провайдера.
    ProviderTimeout,
    /// Провайдер недоступен (`5xx`, `529`, сетевой или прокси-сбой).
    ProviderUnavailable,
    /// Ошибка запроса клиента (`4xx`, кроме `401`/`403`/`429` и переполнения контекста).
    ProviderBadRequest,
    /// Переполнение окна контекста модели.
    ContextTooLarge,
    /// Нарушение протокола ответа/потока или отказ политики контента (`refusal`/`content_filter`).
    ProviderProtocol,
    /// Поток оборвался до завершающего маркера (`[DONE]` или `message_stop`).
    IncompleteStream,
}

impl ProviderErrorCode {
    /// Каноническое строковое представление кода отказа.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::ProviderAuth => "provider_auth",
            Self::ProviderRateLimited => "provider_rate_limited",
            Self::ProviderTimeout => "provider_timeout",
            Self::ProviderUnavailable => "provider_unavailable",
            Self::ProviderBadRequest => "provider_bad_request",
            Self::ContextTooLarge => "context_too_large",
            Self::ProviderProtocol => "provider_protocol",
            Self::IncompleteStream => "incomplete_stream",
        }
    }

    /// Проверяет, допустим ли повтор запроса к тому же провайдеру до первого чанка.
    pub fn is_retryable(self, status_code: Option<u16>) -> bool {
        if let Some(status) = status_code
            && RETRYABLE_STATUS_CODES.contains(&status)
        {
            return true;
        }
        matches!(
            self,
            Self::ProviderRateLimited | Self::ProviderUnavailable | Self::ProviderTimeout
        )
    }

    /// Проверяет, разрешён ли переход на следующую модель в fallback-цепочке.
    ///
    /// На `provider_bad_request` (ошибка запроса клиента) слепой fallback запрещён.
    pub const fn allows_fallback(self) -> bool {
        !matches!(self, Self::ProviderBadRequest)
    }
}

impl fmt::Display for ProviderErrorCode {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for ProviderErrorCode {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        match s {
            "provider_auth" => Ok(Self::ProviderAuth),
            "provider_rate_limited" => Ok(Self::ProviderRateLimited),
            "provider_timeout" => Ok(Self::ProviderTimeout),
            "provider_unavailable" => Ok(Self::ProviderUnavailable),
            "provider_bad_request" => Ok(Self::ProviderBadRequest),
            "context_too_large" => Ok(Self::ContextTooLarge),
            "provider_protocol" => Ok(Self::ProviderProtocol),
            "incomplete_stream" => Ok(Self::IncompleteStream),
            other => Err(AppError::validation(format!(
                "Неизвестный код ошибки провайдера: '{other}'"
            ))),
        }
    }
}

/// Нормализованный отказ провайдера без утечки ключей, прокси-кредов и тела запроса.
#[derive(Debug, Clone, PartialEq)]
pub struct ProviderError {
    pub code: ProviderErrorCode,
    pub message: String,
    pub status_code: Option<u16>,
    pub retry_after: Option<f64>,
}

impl ProviderError {
    /// Создаёт ошибку провайдера с кодом и безопасным сообщением по умолчанию.
    pub fn new(code: ProviderErrorCode) -> Self {
        Self {
            code,
            message: code.as_str().to_string(),
            status_code: None,
            retry_after: None,
        }
    }

    /// Устанавливает безопасное диагностическое сообщение (без секретов и тела запроса).
    pub fn with_message(mut self, message: impl Into<String>) -> Self {
        let msg = message.into();
        if !msg.is_empty() {
            self.message = msg;
        }
        self
    }

    /// Прикрепляет HTTP-статус ответа провайдера.
    pub const fn with_status(mut self, status_code: u16) -> Self {
        self.status_code = Some(status_code);
        self
    }

    /// Прикрепляет разобранную задержку `Retry-After` в секундах.
    pub const fn with_retry_after(mut self, retry_after: Option<f64>) -> Self {
        self.retry_after = retry_after;
        self
    }

    /// Возвращает `true`, если ошибка подлежит повтору до первого чанка.
    pub fn is_retryable(&self) -> bool {
        self.code.is_retryable(self.status_code)
    }

    /// Возвращает `true`, если ошибка допускает fallback на следующую модель цепочки.
    pub const fn allows_fallback(&self) -> bool {
        self.code.allows_fallback()
    }
}

impl fmt::Display for ProviderError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", self.code, self.message)
    }
}

impl std::error::Error for ProviderError {}

/// Ошибка компактизации истории сессии: ход завершается отказом, а не молчаливым усечением.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompactionError {
    pub message: String,
}

impl CompactionError {
    /// Канонический код отказа при компактизации.
    pub const CODE: &'static str = COMPACTION_FAILED_CODE;

    /// Создаёт ошибку компактизации с пояснением.
    pub fn new(message: impl Into<String>) -> Self {
        Self {
            message: message.into(),
        }
    }
}

impl Default for CompactionError {
    fn default() -> Self {
        Self {
            message: "Не удалось сжать контекст сессии".to_string(),
        }
    }
}

impl fmt::Display for CompactionError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", Self::CODE, self.message)
    }
}

impl std::error::Error for CompactionError {}

/// Приводит HTTP-статус ответа провайдера к коду отказа.
pub const fn error_code_for_status(status_code: u16) -> ProviderErrorCode {
    match status_code {
        401 | 403 => ProviderErrorCode::ProviderAuth,
        429 => ProviderErrorCode::ProviderRateLimited,
        400..=499 => ProviderErrorCode::ProviderBadRequest,
        500.. => ProviderErrorCode::ProviderUnavailable,
        _ => ProviderErrorCode::ProviderProtocol,
    }
}

/// Проверяет, содержит ли тело ответа признаки переполнения окна контекста.
pub fn mentions_context_limit(body: &str) -> bool {
    let lowered = body.to_ascii_lowercase();
    CONTEXT_TOO_LARGE_MARKERS
        .iter()
        .any(|marker| lowered.contains(marker))
}

/// Определяет код отказа по HTTP-статусу и тексту ответа (сам текст в ошибку не включается).
pub fn error_code_for_failure(status_code: u16, body: &str) -> ProviderErrorCode {
    if status_code == 400 && mentions_context_limit(body) {
        return ProviderErrorCode::ContextTooLarge;
    }
    if status_code == 529 {
        return ProviderErrorCode::ProviderUnavailable;
    }
    error_code_for_status(status_code)
}

/// Конфликт: в сессии уже выполняется активный ход (`409 turn_active`).
pub fn turn_active_error(message: impl Into<String>) -> AppError {
    AppError::conflict_code(TURN_ACTIVE_CODE, message)
}

/// Конфликт: сессия архивирована (`409 session_archived`).
pub fn session_archived_error(message: impl Into<String>) -> AppError {
    AppError::conflict_code(SESSION_ARCHIVED_CODE, message)
}

/// Конфликт: для проекта/workspace не назначена ни одна модель (`409 model_not_configured`).
pub fn model_not_configured_error(message: impl Into<String>) -> AppError {
    AppError::conflict_code(MODEL_NOT_CONFIGURED_CODE, message)
}

/// Конфликт: события потока до курсора клиента уже удалены (`409 stream_cursor_expired`).
pub fn stream_cursor_expired_error(message: impl Into<String>) -> AppError {
    AppError::conflict_code(STREAM_CURSOR_EXPIRED_CODE, message)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn error_code_mapping_and_fallback_rules() {
        assert_eq!(error_code_for_status(401), ProviderErrorCode::ProviderAuth);
        assert_eq!(error_code_for_status(403), ProviderErrorCode::ProviderAuth);
        assert_eq!(
            error_code_for_status(429),
            ProviderErrorCode::ProviderRateLimited
        );
        assert_eq!(
            error_code_for_status(400),
            ProviderErrorCode::ProviderBadRequest
        );
        assert_eq!(
            error_code_for_status(422),
            ProviderErrorCode::ProviderBadRequest
        );
        assert_eq!(
            error_code_for_status(500),
            ProviderErrorCode::ProviderUnavailable
        );
        assert_eq!(
            error_code_for_status(503),
            ProviderErrorCode::ProviderUnavailable
        );
        assert_eq!(
            error_code_for_status(302),
            ProviderErrorCode::ProviderProtocol
        );

        assert_eq!(
            error_code_for_failure(400, r#"{"error":{"message":"context_length_exceeded"}}"#),
            ProviderErrorCode::ContextTooLarge
        );
        assert_eq!(
            error_code_for_failure(400, r#"{"error":{"message":"Prompt is too long"}}"#),
            ProviderErrorCode::ContextTooLarge
        );
        assert_eq!(
            error_code_for_failure(529, "overloaded"),
            ProviderErrorCode::ProviderUnavailable
        );

        assert!(!ProviderErrorCode::ProviderBadRequest.allows_fallback());
        assert!(ProviderErrorCode::ProviderRateLimited.allows_fallback());
        assert!(ProviderErrorCode::ProviderTimeout.allows_fallback());
        assert!(ProviderErrorCode::ProviderUnavailable.allows_fallback());
        assert!(ProviderErrorCode::ProviderAuth.allows_fallback());
        assert!(ProviderErrorCode::ContextTooLarge.allows_fallback());
        assert!(ProviderErrorCode::IncompleteStream.allows_fallback());

        assert!(ProviderErrorCode::ProviderRateLimited.is_retryable(Some(429)));
        assert!(ProviderErrorCode::ProviderUnavailable.is_retryable(Some(529)));
        assert!(ProviderErrorCode::ProviderTimeout.is_retryable(None));
        assert!(!ProviderErrorCode::ProviderAuth.is_retryable(Some(401)));
        assert!(!ProviderErrorCode::ProviderBadRequest.is_retryable(Some(400)));
    }

    #[test]
    fn provider_error_code_roundtrip() {
        let all = [
            ProviderErrorCode::ProviderAuth,
            ProviderErrorCode::ProviderRateLimited,
            ProviderErrorCode::ProviderTimeout,
            ProviderErrorCode::ProviderUnavailable,
            ProviderErrorCode::ProviderBadRequest,
            ProviderErrorCode::ContextTooLarge,
            ProviderErrorCode::ProviderProtocol,
            ProviderErrorCode::IncompleteStream,
        ];
        for code in all {
            assert_eq!(ProviderErrorCode::from_str(code.as_str()).unwrap(), code);
            let json = serde_json::to_string(&code).unwrap();
            assert_eq!(json, format!("\"{}\"", code.as_str()));
        }
    }
}
