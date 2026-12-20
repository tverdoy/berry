//! Адаптеры LLM (`OpenAICompatibleAdapter`, `AnthropicAdapter`), ретраи до первого чанка и fallback.

use std::collections::BTreeMap;
use std::fmt;
use std::future::Future;
use std::sync::Arc;
use std::time::{Duration, Instant};

use async_trait::async_trait;
use berry_core::{AppError, CryptoKeyring, Result, Settings};
use berry_observability::metrics;
use chrono::{DateTime, Utc};
use futures::stream::{BoxStream, StreamExt};
use reqwest::header::{ACCEPT, AUTHORIZATION, CONTENT_TYPE, HeaderMap, HeaderName, HeaderValue};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};

use crate::errors::{
    ProviderError, ProviderErrorCode, error_code_for_failure, mentions_context_limit,
    model_not_configured_error,
};
use crate::models::{
    PROVIDER_TYPE_ANTHROPIC, PROVIDER_TYPE_OPENAI_COMPATIBLE, ProviderModel, ResolvedModel,
    TurnAttemptRecord,
};
use crate::providers::{
    ANTHROPIC_VERSION, FORBIDDEN_PROVIDER_HEADERS, anthropic_endpoint, provider_api_key,
    provider_proxy_url,
};
use crate::sse::{MAX_SSE_FRAME_BYTES, MAX_SSE_LINE_BYTES, SseFrame, parse_sse_stream};
use crate::tool_contract::ToolDefinition;
use crate::transcript::{
    ContentBlock, TranscriptDialect, TranscriptMessage, TranscriptRole, sanitize_transcript,
};
use crate::urls::{
    ProviderHttpTimeouts, build_pinned_http_client, validate_and_resolve_provider_url,
};
use crate::usage::calculate_cost;

/// Максимальная задержка ретрая по заголовку `Retry-After` (сек).
pub const MAX_RETRY_AFTER_SECONDS: f64 = 30.0;
/// Базовая задержка экспоненциального backoff при ретрае до первого чанка (сек).
pub const BASE_RETRY_BACKOFF_SECONDS: f64 = 0.5;
/// Результат успешной попытки вызова модели.
pub const ATTEMPT_RESULT_SUCCESS: &str = "success";
/// Результат неуспешной попытки вызова модели.
pub const ATTEMPT_RESULT_ERROR: &str = "error";

/// Токены одного вызова модели.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct TokenUsage {
    pub input_tokens: i32,
    pub output_tokens: i32,
    pub cached_tokens: i32,
    pub cache_creation_tokens: i32,
    pub reasoning_tokens: i32,
}

impl TokenUsage {
    /// Складывает счётчики токенов двух вызовов модели.
    pub fn add(&self, other: &Self) -> Self {
        Self {
            input_tokens: self.input_tokens.saturating_add(other.input_tokens),
            output_tokens: self.output_tokens.saturating_add(other.output_tokens),
            cached_tokens: self.cached_tokens.saturating_add(other.cached_tokens),
            cache_creation_tokens: self
                .cache_creation_tokens
                .saturating_add(other.cache_creation_tokens),
            reasoning_tokens: self.reasoning_tokens.saturating_add(other.reasoning_tokens),
        }
    }
}

/// Нормализованное событие потока модели (общее для OpenAI-compatible и Anthropic).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub enum ModelStreamEvent {
    /// Текстовый фрагмент ответа модели.
    TextDelta { text: String },
    /// Фрагмент рассуждений модели (`thinking`/`reasoning_content`) и опциональная подпись.
    ThinkingDelta {
        text: String,
        signature: Option<String>,
    },
    /// Собранный вызов тулза; при битом JSON аргументов заполняется `arguments_error`.
    ToolCall {
        provider_call_id: String,
        name: String,
        arguments: Value,
        raw_arguments: Option<String>,
        arguments_error: Option<String>,
    },
    /// Итоговое потребление токенов вызова.
    Usage(TokenUsage),
    /// Корректное завершение ответа модели с причиной остановки и фактической моделью.
    Done {
        finish_reason: Option<String>,
        served_model: Option<String>,
    },
}

/// Нейтральный запрос к адаптеру LLM.
#[derive(Debug, Clone)]
pub struct ModelRequest {
    pub model: String,
    pub messages: Vec<TranscriptMessage>,
    pub max_output_tokens: i32,
    pub temperature: Option<f64>,
    pub stream: bool,
    pub tools: Vec<ToolDefinition>,
    pub prompt_caching: bool,
    pub session_id: Option<String>,
    pub max_tokens_param: String,
    pub supports_temperature: bool,
    pub supports_stream_options: bool,
    pub extended_thinking: bool,
}

impl ModelRequest {
    /// Собирает `ModelRequest` из параметров `ProviderModel`, транскрипта и описаний тулзов.
    pub fn from_model(
        model: &ProviderModel,
        messages: Vec<TranscriptMessage>,
        tools: Vec<ToolDefinition>,
        session_id: Option<String>,
    ) -> Self {
        Self {
            model: model.model_id.clone(),
            messages,
            max_output_tokens: model.max_output_tokens,
            temperature: None,
            stream: model.supports_streaming,
            tools: if model.supports_tools {
                tools
            } else {
                Vec::new()
            },
            prompt_caching: model.supports_prompt_caching,
            session_id,
            max_tokens_param: model.max_tokens_param.clone(),
            supports_temperature: model.supports_temperature,
            supports_stream_options: model.supports_stream_options,
            extended_thinking: model.supports_extended_thinking,
        }
    }
}

/// Конфигурация сетевого вызова адаптера (секреты скрыты в `Debug`).
#[derive(Clone)]
pub struct AdapterConfig {
    pub base_url: String,
    pub api_key: String,
    pub proxy_url: Option<String>,
    pub extra_headers: BTreeMap<String, String>,
    pub timeouts: ProviderHttpTimeouts,
    pub max_retries: usize,
    pub allow_private_urls: bool,
}

impl fmt::Debug for AdapterConfig {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("AdapterConfig")
            .field("base_url", &self.base_url)
            .field("api_key", &"[REDACTED]")
            .field("has_proxy", &self.proxy_url.is_some())
            .field("extra_headers_count", &self.extra_headers.len())
            .field("timeouts", &self.timeouts)
            .field("max_retries", &self.max_retries)
            .field("allow_private_urls", &self.allow_private_urls)
            .finish()
    }
}

/// Трейт адаптера модели, возвращающего поток нормализованных событий `ModelStreamEvent`.
#[async_trait]
pub trait ModelAdapter: Send + Sync {
    /// Выполняет потоковый (или буферизованный при `stream=false`) вызов модели.
    async fn stream(
        &self,
        request: ModelRequest,
    ) -> std::result::Result<
        BoxStream<'static, std::result::Result<ModelStreamEvent, ProviderError>>,
        ProviderError,
    >;
}

/// Фабрика адаптеров моделей (подменяется в тестах и evals для сценарных провайдеров).
pub trait AdapterFactory: Send + Sync {
    /// Создаёт экземпляр `ModelAdapter` для разрешённой пары `(provider, model)`.
    fn create_adapter(
        &self,
        resolved: &ResolvedModel,
        config: AdapterConfig,
    ) -> Result<Arc<dyn ModelAdapter>>;
}

/// Стандартная фабрика адаптеров (`openai_compatible` и `anthropic`).
#[derive(Debug, Default)]
pub struct DefaultAdapterFactory;

impl AdapterFactory for DefaultAdapterFactory {
    fn create_adapter(
        &self,
        resolved: &ResolvedModel,
        config: AdapterConfig,
    ) -> Result<Arc<dyn ModelAdapter>> {
        match resolved.provider.provider_type.as_str() {
            PROVIDER_TYPE_OPENAI_COMPATIBLE => Ok(Arc::new(OpenAICompatibleAdapter::new(config))),
            PROVIDER_TYPE_ANTHROPIC => Ok(Arc::new(AnthropicAdapter::new(config))),
            other => Err(AppError::validation(format!(
                "Неподдерживаемый тип провайдера: {other}"
            ))),
        }
    }
}

/// Собирает `AdapterConfig` и адаптер для `ResolvedModel`, расшифровывая ключ и прокси на лету.
pub fn build_adapter_for_resolved(
    resolved: &ResolvedModel,
    settings: &Settings,
    keyring: &CryptoKeyring,
    factory: &dyn AdapterFactory,
) -> Result<Arc<dyn ModelAdapter>> {
    let api_key = provider_api_key(keyring, &resolved.provider)?;
    let proxy_url = provider_proxy_url(keyring, &resolved.provider)?;
    let config = AdapterConfig {
        base_url: resolved.provider.base_url.clone(),
        api_key,
        proxy_url,
        extra_headers: resolved.provider.extra_headers.clone(),
        timeouts: ProviderHttpTimeouts::from_settings(settings),
        max_retries: settings.agent_provider_max_retries,
        allow_private_urls: settings.agent_allow_private_provider_urls,
    };
    factory.create_adapter(resolved, config)
}

/// Разбирает заголовок `Retry-After` (секунды или HTTP-дата RFC 2822) с ограничением сверху 30с.
pub fn parse_retry_after(value: Option<&str>, now: DateTime<Utc>) -> Option<f64> {
    let stripped = value?.trim();
    if stripped.is_empty() {
        return None;
    }
    if let Ok(secs) = stripped.parse::<f64>()
        && secs.is_finite()
        && secs >= 0.0
    {
        return Some(secs.min(MAX_RETRY_AFTER_SECONDS));
    }
    if let Ok(target) = DateTime::parse_from_rfc2822(stripped) {
        let delta = (target.with_timezone(&Utc) - now).num_milliseconds() as f64 / 1000.0;
        return Some(delta.clamp(0.0, MAX_RETRY_AFTER_SECONDS));
    }
    None
}

/// Вычисляет задержку ретрая до первого чанка: `Retry-After` (до 30с) или `0.5 * 2^attempt` (до 30с).
pub fn retry_delay_seconds(attempt: usize, retry_after: Option<f64>) -> f64 {
    if let Some(ra) = retry_after {
        return ra.clamp(0.0, MAX_RETRY_AFTER_SECONDS);
    }
    let exp = attempt.min(16) as i32;
    (BASE_RETRY_BACKOFF_SECONDS * 2.0_f64.powi(exp)).min(MAX_RETRY_AFTER_SECONDS)
}

/// Безопасный разбор JSON-аргументов тулза: при ошибке возвращает `({}, Some(msg))`.
pub fn parse_tool_arguments_safe(raw: &str) -> (Value, Option<String>) {
    if raw.trim().is_empty() {
        return (Value::Object(Map::new()), None);
    }
    match serde_json::from_str::<Value>(raw) {
        Ok(Value::Object(map)) => (Value::Object(map), None),
        Ok(_) => (
            Value::Object(Map::new()),
            Some("Аргументы тулза должны быть JSON-объектом".to_string()),
        ),
        Err(err) => (
            Value::Object(Map::new()),
            Some(format!("Невалидный JSON аргументов тулза: {err}")),
        ),
    }
}

/// Адаптер провайдера `openai_compatible` (`POST {base_url}/chat/completions`).
#[derive(Debug, Clone)]
pub struct OpenAICompatibleAdapter {
    config: AdapterConfig,
}

impl OpenAICompatibleAdapter {
    /// Создаёт новый адаптер `openai_compatible`.
    pub fn new(config: AdapterConfig) -> Self {
        Self { config }
    }

    /// URL конечной точки `/chat/completions`.
    pub fn endpoint(base_url: &str) -> String {
        format!("{}/chat/completions", base_url.trim_end_matches('/'))
    }

    /// Собирает тело запроса OpenAI Chat Completions API с нормализацией транскрипта.
    pub fn build_request_body(request: &ModelRequest) -> Value {
        let sanitized = sanitize_transcript(&request.messages, TranscriptDialect::OpenAiCompatible);
        let max_param = if request.max_tokens_param.is_empty() {
            "max_tokens"
        } else {
            request.max_tokens_param.as_str()
        };

        let mut body = Map::new();
        body.insert("model".to_string(), Value::String(request.model.clone()));
        body.insert(
            "messages".to_string(),
            Value::Array(openai_messages(&sanitized)),
        );
        body.insert(
            max_param.to_string(),
            Value::Number(request.max_output_tokens.into()),
        );
        body.insert("stream".to_string(), Value::Bool(request.stream));

        if let Some(temp) = request.temperature
            && request.supports_temperature
            && max_param != "max_completion_tokens"
            && let Some(num) = serde_json::Number::from_f64(temp)
        {
            body.insert("temperature".to_string(), Value::Number(num));
        }

        if !request.tools.is_empty() {
            let tools = request
                .tools
                .iter()
                .map(|t| {
                    json!({
                        "type": "function",
                        "function": {
                            "name": t.name,
                            "description": t.description,
                            "parameters": t.parameters,
                        }
                    })
                })
                .collect();
            body.insert("tools".to_string(), Value::Array(tools));
        }

        if request.stream && request.supports_stream_options {
            body.insert(
                "stream_options".to_string(),
                json!({ "include_usage": true }),
            );
        }

        Value::Object(body)
    }

    /// Разбирает не-потоковый JSON-ответ OpenAI Chat Completions API.
    pub fn parse_json_response(
        raw: &str,
    ) -> std::result::Result<Vec<ModelStreamEvent>, ProviderError> {
        let payload = decode_json_object(raw)?;
        if let Some(err_val) = payload
            .get("error")
            .filter(|v| !v.is_null() && **v != Value::Bool(false))
        {
            return Err(ProviderError::new(code_for_error_payload(err_val)));
        }
        let served_model = payload
            .get("model")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_string);

        let mut events = Vec::new();
        let mut finish_reason: Option<String> = None;

        if let Some(choice) = payload
            .get("choices")
            .and_then(Value::as_array)
            .and_then(|arr| arr.first())
        {
            finish_reason = choice
                .get("finish_reason")
                .and_then(Value::as_str)
                .map(str::to_string);
            if let Some(message) = choice.get("message") {
                let reasoning = message
                    .get("reasoning_content")
                    .or_else(|| message.get("reasoning"))
                    .and_then(Value::as_str)
                    .filter(|s| !s.is_empty());
                if let Some(r) = reasoning {
                    events.push(ModelStreamEvent::ThinkingDelta {
                        text: r.to_string(),
                        signature: None,
                    });
                }
                if let Some(text) = message
                    .get("content")
                    .and_then(Value::as_str)
                    .filter(|s| !s.is_empty())
                {
                    events.push(ModelStreamEvent::TextDelta {
                        text: text.to_string(),
                    });
                }
                if let Some(tool_calls) = message.get("tool_calls").and_then(Value::as_array) {
                    for (idx, call) in tool_calls.iter().enumerate() {
                        let func = call.get("function").unwrap_or(&Value::Null);
                        let raw_args = func.get("arguments").and_then(Value::as_str).unwrap_or("");
                        let (parsed, err) = parse_tool_arguments_safe(raw_args);
                        let id = call
                            .get("id")
                            .and_then(Value::as_str)
                            .filter(|s| !s.is_empty())
                            .map(str::to_string)
                            .unwrap_or_else(|| format!("call_{idx}"));
                        let name = func
                            .get("name")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_string();
                        events.push(ModelStreamEvent::ToolCall {
                            provider_call_id: id,
                            name,
                            arguments: parsed,
                            raw_arguments: err.as_ref().map(|_| raw_args.to_string()),
                            arguments_error: err,
                        });
                    }
                }
            }
        }

        if matches!(finish_reason.as_deref(), Some("content_filter" | "refusal")) {
            let reason = finish_reason.as_deref().unwrap_or("refusal");
            return Err(ProviderError::new(ProviderErrorCode::ProviderProtocol)
                .with_message(format!("Ответ модели отклонён провайдером ({reason})")));
        }

        if let Some(usage) = payload.get("usage").filter(|v| v.is_object()) {
            events.push(ModelStreamEvent::Usage(parse_openai_usage(usage)));
        }
        events.push(ModelStreamEvent::Done {
            finish_reason,
            served_model,
        });
        Ok(events)
    }
}

/// Пошаговый парсер SSE-кадров потока OpenAI Chat Completions API.
#[derive(Debug, Default)]
pub struct OpenAiStreamParser {
    calls: BTreeMap<usize, AccumulatedToolCall>,
    id_to_index: BTreeMap<String, usize>,
    finish_reason: Option<String>,
    served_model: Option<String>,
    saw_done: bool,
}

#[derive(Debug, Default)]
struct AccumulatedToolCall {
    id: String,
    name: String,
    arguments: String,
}

impl OpenAiStreamParser {
    /// Создаёт новый парсер потока OpenAI.
    pub fn new() -> Self {
        Self::default()
    }

    /// Возвращает `true`, если уже встречен завершающий маркер `[DONE]`.
    pub const fn is_done(&self) -> bool {
        self.saw_done
    }

    /// Обрабатывает один SSE-кадр и возвращает немедленные события (`TextDelta`/`ThinkingDelta`/`Usage`).
    pub fn feed_frame(
        &mut self,
        frame: &SseFrame,
    ) -> std::result::Result<Vec<ModelStreamEvent>, ProviderError> {
        if self.saw_done {
            return Ok(Vec::new());
        }
        if frame.data.trim() == "[DONE]" {
            self.saw_done = true;
            return Ok(Vec::new());
        }
        let payload = decode_frame(&frame.data)?;
        if let Some(err_val) = payload
            .get("error")
            .filter(|v| !v.is_null() && **v != Value::Bool(false))
        {
            return Err(ProviderError::new(code_for_error_payload(err_val)));
        }
        if self.served_model.is_none()
            && let Some(model) = payload
                .get("model")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
        {
            self.served_model = Some(model.to_string());
        }

        let mut events = Vec::new();
        if let Some(choices) = payload.get("choices").and_then(Value::as_array) {
            for choice in choices {
                if let Some(delta) = choice.get("delta") {
                    let reasoning = delta
                        .get("reasoning_content")
                        .or_else(|| delta.get("reasoning"))
                        .and_then(Value::as_str)
                        .filter(|s| !s.is_empty());
                    if let Some(r) = reasoning {
                        events.push(ModelStreamEvent::ThinkingDelta {
                            text: r.to_string(),
                            signature: None,
                        });
                    }
                    if let Some(text) = delta
                        .get("content")
                        .and_then(Value::as_str)
                        .filter(|s| !s.is_empty())
                    {
                        events.push(ModelStreamEvent::TextDelta {
                            text: text.to_string(),
                        });
                    }
                    if let Some(tool_calls) = delta.get("tool_calls").and_then(Value::as_array) {
                        for call in tool_calls {
                            self.accumulate_call(call);
                        }
                    }
                }
                if let Some(fr) = choice
                    .get("finish_reason")
                    .and_then(Value::as_str)
                    .filter(|s| !s.is_empty())
                {
                    self.finish_reason = Some(fr.to_string());
                }
            }
        }

        if let Some(usage) = payload.get("usage").filter(|v| v.is_object()) {
            events.push(ModelStreamEvent::Usage(parse_openai_usage(usage)));
        }

        Ok(events)
    }

    /// Завершает разбор потока: проверяет `[DONE]` и `finish_reason`, отдаёт накопленные `ToolCall` и `Done`.
    pub fn finish(mut self) -> std::result::Result<Vec<ModelStreamEvent>, ProviderError> {
        if !self.saw_done {
            return Err(ProviderError::new(ProviderErrorCode::IncompleteStream)
                .with_message("Поток провайдера оборвался до маркера [DONE]"));
        }
        if matches!(
            self.finish_reason.as_deref(),
            Some("content_filter" | "refusal")
        ) {
            let reason = self.finish_reason.as_deref().unwrap_or("refusal");
            return Err(ProviderError::new(ProviderErrorCode::ProviderProtocol)
                .with_message(format!("Ответ модели отклонён провайдером ({reason})")));
        }

        let mut events = Vec::with_capacity(self.calls.len() + 1);
        for (index, state) in std::mem::take(&mut self.calls) {
            let (parsed, err) = parse_tool_arguments_safe(&state.arguments);
            let id = if state.id.is_empty() {
                format!("call_{index}")
            } else {
                state.id
            };
            events.push(ModelStreamEvent::ToolCall {
                provider_call_id: id,
                name: state.name,
                arguments: parsed,
                raw_arguments: err.as_ref().map(|_| state.arguments),
                arguments_error: err,
            });
        }
        events.push(ModelStreamEvent::Done {
            finish_reason: self.finish_reason,
            served_model: self.served_model,
        });
        Ok(events)
    }

    fn accumulate_call(&mut self, call: &Value) {
        let raw_id = call
            .get("id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let raw_index = call
            .get("index")
            .and_then(Value::as_u64)
            .map(|n| n as usize);

        let index = if let Some(idx) = raw_index {
            idx
        } else if !raw_id.is_empty()
            && let Some(&existing) = self.id_to_index.get(&raw_id)
        {
            existing
        } else if !raw_id.is_empty() {
            self.calls.keys().next_back().map_or(0, |last| last + 1)
        } else if let Some(&last) = self.calls.keys().next_back() {
            last
        } else {
            0
        };

        if !raw_id.is_empty() {
            self.id_to_index.insert(raw_id.clone(), index);
        }

        let entry = self.calls.entry(index).or_default();
        if !raw_id.is_empty() {
            entry.id = raw_id;
        }
        if let Some(func) = call.get("function") {
            if let Some(name) = func
                .get("name")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
            {
                entry.name = name.to_string();
            }
            if let Some(args) = func.get("arguments").and_then(Value::as_str) {
                entry.arguments.push_str(args);
            }
        }
    }
}

#[async_trait]
impl ModelAdapter for OpenAICompatibleAdapter {
    async fn stream(
        &self,
        request: ModelRequest,
    ) -> std::result::Result<
        BoxStream<'static, std::result::Result<ModelStreamEvent, ProviderError>>,
        ProviderError,
    > {
        let body = Self::build_request_body(&request);
        let config = self.config.clone();
        let is_stream = request.stream;
        Ok(execute_adapter_with_retry(
            config,
            ProviderKind::OpenAi,
            body,
            is_stream,
        ))
    }
}

/// Адаптер провайдера `anthropic` (`POST .../v1/messages`).
#[derive(Debug, Clone)]
pub struct AnthropicAdapter {
    config: AdapterConfig,
}

impl AnthropicAdapter {
    /// Создаёт новый адаптер Anthropic Messages API.
    pub fn new(config: AdapterConfig) -> Self {
        Self { config }
    }

    /// URL конечной точки `/v1/messages` с защитой от дублирования `/v1/v1/`.
    pub fn endpoint(base_url: &str) -> String {
        anthropic_endpoint(base_url, "messages")
    }

    /// Собирает тело запроса Anthropic Messages API с `cache_control` и `thinking`.
    pub fn build_request_body(request: &ModelRequest) -> Value {
        let sanitized = sanitize_transcript(&request.messages, TranscriptDialect::Anthropic);
        let system_parts: Vec<&str> = sanitized
            .iter()
            .filter(|m| m.role == TranscriptRole::System)
            .flat_map(|m| m.content.iter())
            .filter_map(|b| match b {
                ContentBlock::Text { text } => Some(text.as_str()),
                _ => None,
            })
            .collect();
        let system_text = system_parts.join("\n\n");

        let mut body = Map::new();
        body.insert("model".to_string(), Value::String(request.model.clone()));
        body.insert(
            "max_tokens".to_string(),
            Value::Number(request.max_output_tokens.into()),
        );
        body.insert(
            "messages".to_string(),
            Value::Array(anthropic_messages(&sanitized, request.prompt_caching)),
        );
        body.insert("stream".to_string(), Value::Bool(request.stream));

        if !system_text.is_empty() {
            let mut sys_block = Map::new();
            sys_block.insert("type".to_string(), Value::String("text".to_string()));
            sys_block.insert("text".to_string(), Value::String(system_text));
            if request.prompt_caching {
                sys_block.insert("cache_control".to_string(), json!({ "type": "ephemeral" }));
            }
            body.insert(
                "system".to_string(),
                Value::Array(vec![Value::Object(sys_block)]),
            );
        }

        if request.extended_thinking {
            let budget = (request.max_output_tokens / 2).clamp(1024, 16_384);
            if request.max_output_tokens > budget {
                body.insert(
                    "thinking".to_string(),
                    json!({ "type": "enabled", "budget_tokens": budget }),
                );
            }
        } else if let Some(temp) = request.temperature
            && request.supports_temperature
            && let Some(num) = serde_json::Number::from_f64(temp)
        {
            body.insert("temperature".to_string(), Value::Number(num));
        }

        if !request.tools.is_empty() {
            let tools = request
                .tools
                .iter()
                .map(|t| {
                    json!({
                        "name": t.name,
                        "description": t.description,
                        "input_schema": t.parameters,
                    })
                })
                .collect();
            body.insert("tools".to_string(), Value::Array(tools));
        }

        Value::Object(body)
    }

    /// Разбирает не-потоковый JSON-ответ Anthropic Messages API.
    pub fn parse_json_response(
        raw: &str,
    ) -> std::result::Result<Vec<ModelStreamEvent>, ProviderError> {
        let payload = decode_json_object(raw)?;
        if payload.get("type").and_then(Value::as_str) == Some("error")
            || payload
                .get("error")
                .is_some_and(|v| !v.is_null() && *v != Value::Bool(false))
        {
            return Err(ProviderError::new(anthropic_error_code(
                payload.get("error"),
            )));
        }

        let served_model = payload
            .get("model")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_string);

        let mut events = Vec::new();
        if let Some(content) = payload.get("content").and_then(Value::as_array) {
            for (idx, block) in content.iter().enumerate() {
                match block.get("type").and_then(Value::as_str) {
                    Some("thinking") => {
                        let thinking = block
                            .get("thinking")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_string();
                        let signature = block
                            .get("signature")
                            .and_then(Value::as_str)
                            .map(str::to_string);
                        events.push(ModelStreamEvent::ThinkingDelta {
                            text: thinking,
                            signature,
                        });
                    }
                    Some("text") => {
                        if let Some(text) = block
                            .get("text")
                            .and_then(Value::as_str)
                            .filter(|s| !s.is_empty())
                        {
                            events.push(ModelStreamEvent::TextDelta {
                                text: text.to_string(),
                            });
                        }
                    }
                    Some("tool_use") => {
                        let id = block
                            .get("id")
                            .and_then(Value::as_str)
                            .filter(|s| !s.is_empty())
                            .map(str::to_string)
                            .unwrap_or_else(|| format!("toolu_{idx}"));
                        let name = block
                            .get("name")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_string();
                        match block.get("input") {
                            Some(Value::Object(map)) => {
                                events.push(ModelStreamEvent::ToolCall {
                                    provider_call_id: id,
                                    name,
                                    arguments: Value::Object(map.clone()),
                                    raw_arguments: None,
                                    arguments_error: None,
                                });
                            }
                            other => {
                                events.push(ModelStreamEvent::ToolCall {
                                    provider_call_id: id,
                                    name,
                                    arguments: Value::Object(Map::new()),
                                    raw_arguments: other.map(Value::to_string),
                                    arguments_error: Some(
                                        "Аргументы тулза должны быть JSON-объектом".to_string(),
                                    ),
                                });
                            }
                        }
                    }
                    _ => {}
                }
            }
        }

        let stop_reason = payload
            .get("stop_reason")
            .and_then(Value::as_str)
            .map(str::to_string);
        if stop_reason.as_deref() == Some("refusal") {
            return Err(ProviderError::new(ProviderErrorCode::ProviderProtocol)
                .with_message("Ответ модели отклонён провайдером (refusal)"));
        }

        let usage_obj = payload.get("usage").unwrap_or(&Value::Null);
        let input_base = json_i32(usage_obj.get("input_tokens"));
        let cache_creation = json_i32(usage_obj.get("cache_creation_input_tokens"));
        let cache_read = json_i32(usage_obj.get("cache_read_input_tokens"));
        let output_tokens = json_i32(usage_obj.get("output_tokens"));

        events.push(ModelStreamEvent::Usage(TokenUsage {
            input_tokens: input_base
                .saturating_add(cache_creation)
                .saturating_add(cache_read),
            output_tokens,
            cached_tokens: cache_read,
            cache_creation_tokens: cache_creation,
            reasoning_tokens: 0,
        }));
        events.push(ModelStreamEvent::Done {
            finish_reason: stop_reason,
            served_model,
        });
        Ok(events)
    }
}

/// Пошаговый парсер SSE-кадров потока Anthropic Messages API.
#[derive(Debug, Default)]
pub struct AnthropicStreamParser {
    input_tokens: i32,
    cache_creation: i32,
    cache_read: i32,
    output_tokens: i32,
    stop_reason: Option<String>,
    served_model: Option<String>,
    saw_message_stop: bool,
    tool_blocks: BTreeMap<usize, AccumulatedToolCall>,
}

impl AnthropicStreamParser {
    /// Создаёт новый парсер потока Anthropic.
    pub fn new() -> Self {
        Self::default()
    }

    /// Возвращает `true`, если уже получено событие `message_stop`.
    pub const fn is_done(&self) -> bool {
        self.saw_message_stop
    }

    /// Обрабатывает один SSE-кадр потока Anthropic и возвращает немедленные события.
    pub fn feed_frame(
        &mut self,
        frame: &SseFrame,
    ) -> std::result::Result<Vec<ModelStreamEvent>, ProviderError> {
        if self.saw_message_stop {
            return Ok(Vec::new());
        }
        let payload = decode_frame(&frame.data)?;
        let event_name = payload
            .get("type")
            .and_then(Value::as_str)
            .or(frame.event.as_deref())
            .unwrap_or("");

        let mut events = Vec::new();
        match event_name {
            "error" => {
                return Err(ProviderError::new(anthropic_error_code(
                    payload.get("error"),
                )));
            }
            "message_start" => {
                if let Some(msg) = payload.get("message") {
                    if let Some(model) = msg
                        .get("model")
                        .and_then(Value::as_str)
                        .map(str::trim)
                        .filter(|s| !s.is_empty())
                    {
                        self.served_model = Some(model.to_string());
                    }
                    if let Some(usage) = msg.get("usage") {
                        self.input_tokens = json_i32(usage.get("input_tokens"));
                        self.cache_creation = json_i32(usage.get("cache_creation_input_tokens"));
                        self.cache_read = json_i32(usage.get("cache_read_input_tokens"));
                    }
                }
            }
            "content_block_start" => {
                let index = payload.get("index").and_then(Value::as_u64).unwrap_or(0) as usize;
                if let Some(block) = payload.get("content_block") {
                    match block.get("type").and_then(Value::as_str) {
                        Some("tool_use") => {
                            self.tool_blocks.insert(
                                index,
                                AccumulatedToolCall {
                                    id: block
                                        .get("id")
                                        .and_then(Value::as_str)
                                        .unwrap_or("")
                                        .to_string(),
                                    name: block
                                        .get("name")
                                        .and_then(Value::as_str)
                                        .unwrap_or("")
                                        .to_string(),
                                    arguments: String::new(),
                                },
                            );
                        }
                        Some("thinking") => {
                            let initial = block
                                .get("thinking")
                                .and_then(Value::as_str)
                                .unwrap_or("")
                                .to_string();
                            let sig = block
                                .get("signature")
                                .and_then(Value::as_str)
                                .map(str::to_string);
                            if !initial.is_empty() || sig.is_some() {
                                events.push(ModelStreamEvent::ThinkingDelta {
                                    text: initial,
                                    signature: sig,
                                });
                            }
                        }
                        _ => {
                            if let Some(text) = block
                                .get("text")
                                .and_then(Value::as_str)
                                .filter(|s| !s.is_empty())
                            {
                                events.push(ModelStreamEvent::TextDelta {
                                    text: text.to_string(),
                                });
                            }
                        }
                    }
                }
            }
            "content_block_delta" => {
                let index = payload.get("index").and_then(Value::as_u64).unwrap_or(0) as usize;
                if let Some(delta) = payload.get("delta") {
                    match delta.get("type").and_then(Value::as_str) {
                        Some("text_delta") => {
                            if let Some(text) = delta
                                .get("text")
                                .and_then(Value::as_str)
                                .filter(|s| !s.is_empty())
                            {
                                events.push(ModelStreamEvent::TextDelta {
                                    text: text.to_string(),
                                });
                            }
                        }
                        Some("thinking_delta") => {
                            if let Some(thinking) = delta
                                .get("thinking")
                                .and_then(Value::as_str)
                                .filter(|s| !s.is_empty())
                            {
                                events.push(ModelStreamEvent::ThinkingDelta {
                                    text: thinking.to_string(),
                                    signature: None,
                                });
                            }
                        }
                        Some("signature_delta") => {
                            if let Some(sig) = delta
                                .get("signature")
                                .and_then(Value::as_str)
                                .filter(|s| !s.is_empty())
                            {
                                events.push(ModelStreamEvent::ThinkingDelta {
                                    text: String::new(),
                                    signature: Some(sig.to_string()),
                                });
                            }
                        }
                        Some("input_json_delta") => {
                            if let Some(entry) = self.tool_blocks.get_mut(&index)
                                && let Some(partial) =
                                    delta.get("partial_json").and_then(Value::as_str)
                            {
                                entry.arguments.push_str(partial);
                            }
                        }
                        _ => {}
                    }
                }
            }
            "content_block_stop" => {
                let index = payload.get("index").and_then(Value::as_u64).unwrap_or(0) as usize;
                if let Some(state) = self.tool_blocks.remove(&index) {
                    events.push(finalize_anthropic_tool_call(state, index));
                }
            }
            "message_delta" => {
                if let Some(delta) = payload.get("delta")
                    && let Some(sr) = delta
                        .get("stop_reason")
                        .and_then(Value::as_str)
                        .filter(|s| !s.is_empty())
                {
                    self.stop_reason = Some(sr.to_string());
                }
                if let Some(usage) = payload.get("usage")
                    && let Some(out) = usage.get("output_tokens").and_then(Value::as_i64)
                {
                    self.output_tokens = out as i32;
                }
            }
            "message_stop" => {
                self.saw_message_stop = true;
            }
            _ => {}
        }

        Ok(events)
    }

    /// Завершает поток Anthropic: проверяет `message_stop` и `refusal`, отдаёт `Usage` и `Done`.
    pub fn finish(mut self) -> std::result::Result<Vec<ModelStreamEvent>, ProviderError> {
        if !self.saw_message_stop {
            return Err(ProviderError::new(ProviderErrorCode::IncompleteStream)
                .with_message("Поток Anthropic оборвался до события message_stop"));
        }
        if self.stop_reason.as_deref() == Some("refusal") {
            return Err(ProviderError::new(ProviderErrorCode::ProviderProtocol)
                .with_message("Ответ модели отклонён провайдером (refusal)"));
        }

        let mut events = Vec::with_capacity(self.tool_blocks.len() + 2);
        for (idx, state) in std::mem::take(&mut self.tool_blocks) {
            events.push(finalize_anthropic_tool_call(state, idx));
        }
        events.push(ModelStreamEvent::Usage(TokenUsage {
            input_tokens: self
                .input_tokens
                .saturating_add(self.cache_creation)
                .saturating_add(self.cache_read),
            output_tokens: self.output_tokens,
            cached_tokens: self.cache_read,
            cache_creation_tokens: self.cache_creation,
            reasoning_tokens: 0,
        }));
        events.push(ModelStreamEvent::Done {
            finish_reason: self.stop_reason,
            served_model: self.served_model,
        });
        Ok(events)
    }
}

#[async_trait]
impl ModelAdapter for AnthropicAdapter {
    async fn stream(
        &self,
        request: ModelRequest,
    ) -> std::result::Result<
        BoxStream<'static, std::result::Result<ModelStreamEvent, ProviderError>>,
        ProviderError,
    > {
        let body = Self::build_request_body(&request);
        let config = self.config.clone();
        let is_stream = request.stream;
        Ok(execute_adapter_with_retry(
            config,
            ProviderKind::Anthropic,
            body,
            is_stream,
        ))
    }
}

/// Итог вызова `call_model_with_fallback`: выбранная модель, попытки, usage и `finish_reason`.
#[derive(Debug, Clone)]
pub struct ModelCallOutcome {
    pub resolved: ResolvedModel,
    pub served_model: Option<String>,
    pub usage: Option<TokenUsage>,
    pub finish_reason: Option<String>,
    pub attempts: Vec<TurnAttemptRecord>,
    pub stopped_early: bool,
}

/// Управляет продолжением чтения потока в callback `call_model_with_fallback`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StreamControl {
    Continue,
    Stop,
}

/// Ошибка выполнения `call_model_with_fallback` с сохранением списка уже выполненных попыток.
#[derive(Debug)]
pub struct FallbackCallError {
    pub error: ProviderError,
    pub attempts: Vec<TurnAttemptRecord>,
    pub last_resolved: Option<Box<ResolvedModel>>,
    pub last_served_model: Option<String>,
}

/// Вызывает модель по fallback-цепочке с перепроверкой контекста при переключении и метриками.
///
/// Гарантии:
/// - Отказ до первого отданного фрагмента (`TextDelta | ThinkingDelta | ToolCall`), кроме
///   `ProviderBadRequest`, переключает вызов на следующую модель цепочки.
/// - После первого фрагмента ошибка поднимается наружу (без дублирования текста в поток).
/// - По каждой попытке пишутся метрики `agent_model_calls_total`, `agent_model_call_duration_seconds`,
///   `agent_tokens_total`, `agent_cost_total` и `agent_fallbacks_total`.
#[allow(clippy::too_many_arguments)]
pub async fn call_model_with_fallback<OnEvent, OnEventFut, PrepareFn, PrepareFut>(
    chain: &[ResolvedModel],
    initial_messages: Vec<TranscriptMessage>,
    tools: &[ToolDefinition],
    session_id: Option<String>,
    settings: &Settings,
    keyring: &CryptoKeyring,
    adapter_factory: &dyn AdapterFactory,
    mut prepare_messages: PrepareFn,
    mut on_event: OnEvent,
) -> std::result::Result<ModelCallOutcome, FallbackCallError>
where
    OnEvent: FnMut(ModelStreamEvent) -> OnEventFut,
    OnEventFut: Future<Output = std::result::Result<StreamControl, ProviderError>>,
    PrepareFn: FnMut(&ResolvedModel, Vec<TranscriptMessage>) -> PrepareFut,
    PrepareFut: Future<Output = std::result::Result<Vec<TranscriptMessage>, ProviderError>>,
{
    if chain.is_empty() {
        return Err(FallbackCallError {
            error: ProviderError::new(ProviderErrorCode::ProviderUnavailable).with_message(
                model_not_configured_error("Для проекта не назначена модель").message,
            ),
            attempts: Vec::new(),
            last_resolved: None,
            last_served_model: None,
        });
    }

    let mut current_messages = initial_messages;
    let mut attempts = Vec::new();

    for (index, resolved) in chain.iter().enumerate() {
        if index > 0 {
            match prepare_messages(resolved, current_messages).await {
                Ok(next_msgs) => current_messages = next_msgs,
                Err(err) => {
                    return Err(FallbackCallError {
                        error: err,
                        attempts,
                        last_resolved: Some(Box::new(resolved.clone())),
                        last_served_model: None,
                    });
                }
            }
        }

        let request = ModelRequest::from_model(
            &resolved.model,
            current_messages.clone(),
            tools.to_vec(),
            session_id.clone(),
        );
        let adapter = match build_adapter_for_resolved(resolved, settings, keyring, adapter_factory)
        {
            Ok(a) => a,
            Err(app_err) => {
                let err = ProviderError::new(ProviderErrorCode::ProviderUnavailable)
                    .with_message(app_err.message);
                attempts.push(TurnAttemptRecord {
                    model_id: Some(resolved.model.id.to_string()),
                    provider_type: resolved.provider.provider_type.clone(),
                    model_identifier: resolved.model.model_id.clone(),
                    served_model: None,
                    result: ATTEMPT_RESULT_ERROR.to_string(),
                    error_code: Some(err.code.as_str().to_string()),
                });
                if index + 1 < chain.len() {
                    record_fallback_metric(
                        &resolved.provider.provider_type,
                        &resolved.model.model_id,
                    );
                    continue;
                }
                return Err(FallbackCallError {
                    error: err,
                    attempts,
                    last_resolved: Some(Box::new(resolved.clone())),
                    last_served_model: None,
                });
            }
        };

        let started = Instant::now();
        let mut emitted = false;
        let mut usage: Option<TokenUsage> = None;
        let mut served_model: Option<String> = None;
        let mut finish_reason: Option<String> = None;
        let mut stopped_early = false;
        let mut attempt_error: Option<ProviderError> = None;

        match adapter.stream(request).await {
            Ok(mut stream) => {
                while let Some(item) = stream.next().await {
                    match item {
                        Ok(ev) => {
                            match &ev {
                                ModelStreamEvent::TextDelta { .. }
                                | ModelStreamEvent::ThinkingDelta { .. }
                                | ModelStreamEvent::ToolCall { .. } => {
                                    emitted = true;
                                }
                                ModelStreamEvent::Usage(u) => {
                                    usage = Some(u.clone());
                                }
                                ModelStreamEvent::Done {
                                    finish_reason: fr,
                                    served_model: sm,
                                } => {
                                    finish_reason = fr.clone();
                                    if sm.is_some() {
                                        served_model = sm.clone();
                                    }
                                }
                            }
                            match on_event(ev).await {
                                Ok(StreamControl::Continue) => {}
                                Ok(StreamControl::Stop) => {
                                    stopped_early = true;
                                    break;
                                }
                                Err(err) => {
                                    attempt_error = Some(err);
                                    break;
                                }
                            }
                        }
                        Err(err) => {
                            attempt_error = Some(err);
                            break;
                        }
                    }
                }
            }
            Err(err) => {
                attempt_error = Some(err);
            }
        }

        let duration = started.elapsed().as_secs_f64();
        let (result_str, err_code_opt) = match &attempt_error {
            None => (ATTEMPT_RESULT_SUCCESS, None),
            Some(err) => (ATTEMPT_RESULT_ERROR, Some(err.code.as_str().to_string())),
        };

        record_attempt_metrics(resolved, result_str, usage.as_ref(), duration);
        attempts.push(TurnAttemptRecord {
            model_id: Some(resolved.model.id.to_string()),
            provider_type: resolved.provider.provider_type.clone(),
            model_identifier: resolved.model.model_id.clone(),
            served_model: served_model.clone(),
            result: result_str.to_string(),
            error_code: err_code_opt,
        });

        let Some(err) = attempt_error else {
            return Ok(ModelCallOutcome {
                resolved: resolved.clone(),
                served_model,
                usage,
                finish_reason,
                attempts,
                stopped_early,
            });
        };

        if emitted || !err.allows_fallback() {
            return Err(FallbackCallError {
                error: err,
                attempts,
                last_resolved: Some(Box::new(resolved.clone())),
                last_served_model: served_model,
            });
        }

        if index + 1 < chain.len() {
            record_fallback_metric(&resolved.provider.provider_type, &resolved.model.model_id);
            continue;
        }

        return Err(FallbackCallError {
            error: err,
            attempts,
            last_resolved: Some(Box::new(resolved.clone())),
            last_served_model: served_model,
        });
    }

    Err(FallbackCallError {
        error: ProviderError::new(ProviderErrorCode::ProviderUnavailable),
        attempts,
        last_resolved: None,
        last_served_model: None,
    })
}

/// Увеличивает счётчик `agent_fallbacks_total`.
pub fn record_fallback_metric(provider_type: &str, model: &str) {
    metrics().inc_counter(
        "agent_fallbacks_total",
        &[("provider_type", provider_type), ("model", model)],
    );
}

fn record_attempt_metrics(
    resolved: &ResolvedModel,
    result: &str,
    usage: Option<&TokenUsage>,
    duration_secs: f64,
) {
    let reg = metrics();
    let provider_type = resolved.provider.provider_type.as_str();
    let model = resolved.model.model_id.as_str();

    reg.inc_counter(
        "agent_model_calls_total",
        &[
            ("provider_type", provider_type),
            ("model", model),
            ("result", result),
        ],
    );
    reg.observe_histogram(
        "agent_model_call_duration_seconds",
        &[("provider_type", provider_type), ("model", model)],
        duration_secs.max(0.0),
    );

    if result != ATTEMPT_RESULT_SUCCESS {
        return;
    }
    let Some(u) = usage else {
        return;
    };
    reg.add_counter(
        "agent_tokens_total",
        &[
            ("provider_type", provider_type),
            ("model", model),
            ("direction", "input"),
        ],
        f64::from(u.input_tokens.max(0)),
    );
    reg.add_counter(
        "agent_tokens_total",
        &[
            ("provider_type", provider_type),
            ("model", model),
            ("direction", "output"),
        ],
        f64::from(u.output_tokens.max(0)),
    );
    if u.cached_tokens > 0 {
        reg.add_counter(
            "agent_tokens_total",
            &[
                ("provider_type", provider_type),
                ("model", model),
                ("direction", "cached"),
            ],
            f64::from(u.cached_tokens),
        );
    }

    if let Some(cost) = calculate_cost(&resolved.model, u)
        && let Ok(amount_f64) = cost.amount.to_string().parse::<f64>()
    {
        reg.add_counter(
            "agent_cost_total",
            &[
                ("provider_type", provider_type),
                ("model", model),
                ("currency", cost.currency.as_str()),
            ],
            amount_f64,
        );
    }
}

#[derive(Clone, Copy)]
enum ProviderKind {
    OpenAi,
    Anthropic,
}

fn execute_adapter_with_retry(
    config: AdapterConfig,
    kind: ProviderKind,
    body: Value,
    is_stream: bool,
) -> BoxStream<'static, std::result::Result<ModelStreamEvent, ProviderError>> {
    let (tx, rx) = tokio::sync::mpsc::channel(64);

    tokio::spawn(async move {
        let mut attempt = 0usize;
        loop {
            let mut emitted = false;
            match execute_once(&config, kind, &body, is_stream, &tx, &mut emitted).await {
                Ok(()) => return,
                Err(err) => {
                    if !emitted && attempt < config.max_retries && err.is_retryable() {
                        let delay = retry_delay_seconds(attempt, err.retry_after);
                        attempt += 1;
                        tokio::time::sleep(Duration::from_secs_f64(delay)).await;
                        continue;
                    }
                    let _ = tx.send(Err(err)).await;
                    return;
                }
            }
        }
    });

    futures::stream::unfold(rx, |mut receiver| async move {
        receiver.recv().await.map(|item| (item, receiver))
    })
    .boxed()
}

async fn execute_once(
    config: &AdapterConfig,
    kind: ProviderKind,
    body: &Value,
    is_stream: bool,
    tx: &tokio::sync::mpsc::Sender<std::result::Result<ModelStreamEvent, ProviderError>>,
    emitted: &mut bool,
) -> std::result::Result<(), ProviderError> {
    let validated = validate_and_resolve_provider_url(&config.base_url, config.allow_private_urls)
        .await
        .map_err(|err| {
            ProviderError::new(ProviderErrorCode::ProviderUnavailable).with_message(err.message)
        })?;

    let endpoint = match kind {
        ProviderKind::OpenAi => OpenAICompatibleAdapter::endpoint(&validated.normalized),
        ProviderKind::Anthropic => AnthropicAdapter::endpoint(&validated.normalized),
    };

    let client = build_pinned_http_client(
        &validated.host,
        &validated.addrs,
        config.proxy_url.as_deref(),
        config.timeouts,
    )
    .await
    .map_err(|err| {
        ProviderError::new(ProviderErrorCode::ProviderUnavailable).with_message(err.message)
    })?;

    let headers = build_adapter_headers(kind, &config.api_key, &config.extra_headers)?;
    let response = client
        .post(&endpoint)
        .headers(headers)
        .json(body)
        .send()
        .await
        .map_err(map_reqwest_error)?;

    let status = response.status().as_u16();
    if status != 200 {
        let retry_after = parse_retry_after(
            response
                .headers()
                .get("retry-after")
                .and_then(|v| v.to_str().ok()),
            Utc::now(),
        );
        let text = response.text().await.unwrap_or_default();
        return Err(ProviderError::new(error_code_for_failure(status, &text))
            .with_status(status)
            .with_retry_after(retry_after));
    }

    if !is_stream {
        let raw_text = response.text().await.map_err(map_reqwest_error)?;
        let events = match kind {
            ProviderKind::OpenAi => OpenAICompatibleAdapter::parse_json_response(&raw_text)?,
            ProviderKind::Anthropic => AnthropicAdapter::parse_json_response(&raw_text)?,
        };
        for ev in events {
            if is_content_event(&ev) {
                *emitted = true;
            }
            if tx.send(Ok(ev)).await.is_err() {
                return Ok(());
            }
        }
        return Ok(());
    }

    let mut sse_stream = parse_sse_stream(
        response.bytes_stream(),
        MAX_SSE_LINE_BYTES,
        MAX_SSE_FRAME_BYTES,
        map_reqwest_error,
    );

    match kind {
        ProviderKind::OpenAi => {
            let mut parser = OpenAiStreamParser::new();
            while let Some(frame_res) = sse_stream.next().await {
                let frame = frame_res?;
                let events = parser.feed_frame(&frame)?;
                for ev in events {
                    if is_content_event(&ev) {
                        *emitted = true;
                    }
                    if tx.send(Ok(ev)).await.is_err() {
                        return Ok(());
                    }
                }
                if parser.is_done() {
                    break;
                }
            }
            for ev in parser.finish()? {
                if is_content_event(&ev) {
                    *emitted = true;
                }
                if tx.send(Ok(ev)).await.is_err() {
                    return Ok(());
                }
            }
        }
        ProviderKind::Anthropic => {
            let mut parser = AnthropicStreamParser::new();
            while let Some(frame_res) = sse_stream.next().await {
                let frame = frame_res?;
                let events = parser.feed_frame(&frame)?;
                for ev in events {
                    if is_content_event(&ev) {
                        *emitted = true;
                    }
                    if tx.send(Ok(ev)).await.is_err() {
                        return Ok(());
                    }
                }
                if parser.is_done() {
                    break;
                }
            }
            for ev in parser.finish()? {
                if is_content_event(&ev) {
                    *emitted = true;
                }
                if tx.send(Ok(ev)).await.is_err() {
                    return Ok(());
                }
            }
        }
    }

    Ok(())
}

fn is_content_event(event: &ModelStreamEvent) -> bool {
    matches!(
        event,
        ModelStreamEvent::TextDelta { .. }
            | ModelStreamEvent::ThinkingDelta { .. }
            | ModelStreamEvent::ToolCall { .. }
    )
}

fn map_reqwest_error(err: reqwest::Error) -> ProviderError {
    if err.is_timeout() {
        ProviderError::new(ProviderErrorCode::ProviderTimeout)
    } else {
        ProviderError::new(ProviderErrorCode::ProviderUnavailable)
    }
}

fn build_adapter_headers(
    kind: ProviderKind,
    api_key: &str,
    extra_headers: &BTreeMap<String, String>,
) -> std::result::Result<HeaderMap, ProviderError> {
    let mut headers = HeaderMap::new();
    headers.insert(CONTENT_TYPE, HeaderValue::from_static("application/json"));
    headers.insert(ACCEPT, HeaderValue::from_static("text/event-stream"));

    match kind {
        ProviderKind::OpenAi => {
            let auth = HeaderValue::from_str(&format!("Bearer {api_key}")).map_err(|_| {
                ProviderError::new(ProviderErrorCode::ProviderAuth)
                    .with_message("Недопустимый формат API-ключа")
            })?;
            headers.insert(AUTHORIZATION, auth);
        }
        ProviderKind::Anthropic => {
            let key_val = HeaderValue::from_str(api_key).map_err(|_| {
                ProviderError::new(ProviderErrorCode::ProviderAuth)
                    .with_message("Недопустимый формат API-ключа")
            })?;
            headers.insert(HeaderName::from_static("x-api-key"), key_val);
            headers.insert(
                HeaderName::from_static("anthropic-version"),
                HeaderValue::from_static(ANTHROPIC_VERSION),
            );
        }
    }

    for (raw_key, raw_val) in extra_headers {
        let key = raw_key.trim();
        let val = raw_val.trim();
        if key.is_empty()
            || FORBIDDEN_PROVIDER_HEADERS.contains(&key.to_ascii_lowercase().as_str())
            || key
                .chars()
                .any(|c| matches!(c, '\r' | '\n' | ':' | ' ' | '\t'))
            || val.chars().any(|c| matches!(c, '\r' | '\n'))
        {
            continue;
        }
        if let (Ok(name), Ok(value)) = (
            HeaderName::from_bytes(key.as_bytes()),
            HeaderValue::from_str(val),
        ) {
            headers.insert(name, value);
        }
    }
    Ok(headers)
}

fn openai_messages(messages: &[TranscriptMessage]) -> Vec<Value> {
    let mut out = Vec::new();
    for msg in messages {
        if msg.role == TranscriptRole::Tool {
            for block in &msg.content {
                if let ContentBlock::ToolResult {
                    tool_call_id,
                    content,
                    is_error,
                    error_code,
                    ..
                } = block
                {
                    let formatted =
                        format_tool_result_text(content, *is_error, error_code.as_deref());
                    out.push(json!({
                        "role": "tool",
                        "tool_call_id": tool_call_id,
                        "content": formatted,
                    }));
                }
            }
            continue;
        }

        let mut text_joined = String::new();
        let mut thinking_parts = Vec::new();
        let mut tool_calls = Vec::new();

        for block in &msg.content {
            match block {
                ContentBlock::Text { text } => text_joined.push_str(text),
                ContentBlock::Thinking { thinking, .. } => thinking_parts.push(thinking.as_str()),
                ContentBlock::ToolUse {
                    id,
                    name,
                    arguments,
                    ..
                } => {
                    let args_str =
                        serde_json::to_string(arguments).unwrap_or_else(|_| "{}".to_string());
                    tool_calls.push(json!({
                        "id": id,
                        "type": "function",
                        "function": {
                            "name": name,
                            "arguments": args_str,
                        }
                    }));
                }
                ContentBlock::ToolResult { .. } => {}
            }
        }

        let mut entry = Map::new();
        entry.insert(
            "role".to_string(),
            Value::String(msg.role.as_str().to_string()),
        );
        entry.insert("content".to_string(), Value::String(text_joined));
        if msg.role == TranscriptRole::Assistant && !thinking_parts.is_empty() {
            entry.insert(
                "reasoning_content".to_string(),
                Value::String(thinking_parts.join("\n")),
            );
        }
        if !tool_calls.is_empty() {
            entry.insert("tool_calls".to_string(), Value::Array(tool_calls));
        }
        out.push(Value::Object(entry));
    }
    out
}

fn anthropic_messages(messages: &[TranscriptMessage], prompt_caching: bool) -> Vec<Value> {
    let mut out: Vec<Value> = Vec::new();
    for msg in messages {
        if msg.role == TranscriptRole::System {
            continue;
        }
        let role = if msg.role == TranscriptRole::Tool {
            "user"
        } else {
            msg.role.as_str()
        };
        let blocks: Vec<Value> = msg.content.iter().map(anthropic_block).collect();
        out.push(json!({
            "role": role,
            "content": blocks,
        }));
    }

    if prompt_caching
        && let Some(last_msg) = out.last_mut()
        && let Some(content) = last_msg.get_mut("content").and_then(Value::as_array_mut)
        && let Some(Value::Object(last_block)) = content.last_mut()
    {
        last_block.insert("cache_control".to_string(), json!({ "type": "ephemeral" }));
    }
    out
}

fn anthropic_block(block: &ContentBlock) -> Value {
    match block {
        ContentBlock::Text { text } => json!({ "type": "text", "text": text }),
        ContentBlock::Thinking {
            thinking,
            signature,
        } => {
            let mut map = Map::new();
            map.insert("type".to_string(), Value::String("thinking".to_string()));
            map.insert("thinking".to_string(), Value::String(thinking.clone()));
            if let Some(sig) = signature {
                map.insert("signature".to_string(), Value::String(sig.clone()));
            }
            Value::Object(map)
        }
        ContentBlock::ToolUse {
            id,
            name,
            arguments,
            ..
        } => json!({
            "type": "tool_use",
            "id": id,
            "name": name,
            "input": arguments,
        }),
        ContentBlock::ToolResult {
            tool_call_id,
            content,
            is_error,
            error_code,
            ..
        } => {
            let formatted = format_tool_result_text(content, *is_error, error_code.as_deref());
            let mut map = Map::new();
            map.insert("type".to_string(), Value::String("tool_result".to_string()));
            map.insert(
                "tool_use_id".to_string(),
                Value::String(tool_call_id.clone()),
            );
            map.insert("content".to_string(), Value::String(formatted));
            if *is_error {
                map.insert("is_error".to_string(), Value::Bool(true));
            }
            Value::Object(map)
        }
    }
}

fn format_tool_result_text(content: &str, is_error: bool, error_code: Option<&str>) -> String {
    if !is_error {
        return content.to_string();
    }
    let Some(code) = error_code.filter(|s| !s.is_empty()) else {
        return content.to_string();
    };
    if content.contains(code) {
        content.to_string()
    } else {
        format!("[error:{code}] {content}")
    }
}

fn decode_frame(data: &str) -> std::result::Result<Map<String, Value>, ProviderError> {
    match serde_json::from_str::<Value>(data) {
        Ok(Value::Object(map)) => Ok(map),
        Ok(_) => Err(ProviderError::new(ProviderErrorCode::ProviderProtocol)
            .with_message("Кадр потока не является объектом JSON")),
        Err(_) => Err(ProviderError::new(ProviderErrorCode::ProviderProtocol)
            .with_message("Кадр потока не содержит JSON")),
    }
}

fn decode_json_object(raw: &str) -> std::result::Result<Map<String, Value>, ProviderError> {
    match serde_json::from_str::<Value>(raw) {
        Ok(Value::Object(map)) => Ok(map),
        Ok(_) => Err(ProviderError::new(ProviderErrorCode::ProviderProtocol)
            .with_message("Ответ провайдера не является объектом JSON")),
        Err(_) => Err(ProviderError::new(ProviderErrorCode::ProviderProtocol)
            .with_message("Ответ провайдера не содержит JSON")),
    }
}

fn code_for_error_payload(error: &Value) -> ProviderErrorCode {
    if let Some(obj) = error.as_object() {
        let text = obj
            .get("message")
            .or_else(|| obj.get("type"))
            .or_else(|| obj.get("code"))
            .and_then(Value::as_str)
            .unwrap_or("");
        if mentions_context_limit(text) {
            return ProviderErrorCode::ContextTooLarge;
        }
    }
    ProviderErrorCode::ProviderProtocol
}

fn anthropic_error_code(error: Option<&Value>) -> ProviderErrorCode {
    let Some(val) = error else {
        return ProviderErrorCode::ProviderProtocol;
    };
    if let Some(obj) = val.as_object() {
        let msg = obj.get("message").and_then(Value::as_str).unwrap_or("");
        if mentions_context_limit(msg) {
            return ProviderErrorCode::ContextTooLarge;
        }
        match obj.get("type").and_then(Value::as_str).unwrap_or("") {
            "authentication_error" | "permission_error" => return ProviderErrorCode::ProviderAuth,
            "rate_limit_error" => return ProviderErrorCode::ProviderRateLimited,
            "overloaded_error" | "api_error" => return ProviderErrorCode::ProviderUnavailable,
            "timeout_error" => return ProviderErrorCode::ProviderTimeout,
            "invalid_request_error" | "not_found_error" => {
                return ProviderErrorCode::ProviderBadRequest;
            }
            _ => {}
        }
    }
    code_for_error_payload(val)
}

fn parse_openai_usage(usage: &Value) -> TokenUsage {
    let prompt_details = usage.get("prompt_tokens_details").unwrap_or(&Value::Null);
    let completion_details = usage
        .get("completion_tokens_details")
        .unwrap_or(&Value::Null);
    TokenUsage {
        input_tokens: json_i32(usage.get("prompt_tokens")),
        output_tokens: json_i32(usage.get("completion_tokens")),
        cached_tokens: json_i32(prompt_details.get("cached_tokens")),
        cache_creation_tokens: json_i32(prompt_details.get("cache_creation_tokens")),
        reasoning_tokens: json_i32(completion_details.get("reasoning_tokens")),
    }
}

fn finalize_anthropic_tool_call(state: AccumulatedToolCall, index: usize) -> ModelStreamEvent {
    let (parsed, err) = parse_tool_arguments_safe(&state.arguments);
    let id = if state.id.is_empty() {
        format!("toolu_{index}")
    } else {
        state.id
    };
    ModelStreamEvent::ToolCall {
        provider_call_id: id,
        name: state.name,
        arguments: parsed,
        raw_arguments: err.as_ref().map(|_| state.arguments),
        arguments_error: err,
    }
}

fn json_i32(val: Option<&Value>) -> i32 {
    val.and_then(Value::as_i64)
        .and_then(|n| i32::try_from(n).ok())
        .unwrap_or(0)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn retry_after_and_backoff_calculation() {
        let now = DateTime::parse_from_rfc2822("Wed, 21 Oct 2026 07:28:00 GMT")
            .unwrap()
            .with_timezone(&Utc);
        assert_eq!(parse_retry_after(Some("12"), now), Some(12.0));
        assert_eq!(parse_retry_after(Some("120"), now), Some(30.0));
        assert_eq!(parse_retry_after(Some("-5"), now), None);
        assert_eq!(
            parse_retry_after(Some("Wed, 21 Oct 2026 07:28:15 GMT"), now),
            Some(15.0)
        );
        assert_eq!(
            parse_retry_after(Some("Wed, 21 Oct 2026 07:35:00 GMT"), now),
            Some(30.0)
        );

        assert_eq!(retry_delay_seconds(0, None), 0.5);
        assert_eq!(retry_delay_seconds(1, None), 1.0);
        assert_eq!(retry_delay_seconds(2, None), 2.0);
        assert_eq!(retry_delay_seconds(10, None), 30.0);
        assert_eq!(retry_delay_seconds(0, Some(7.5)), 7.5);
    }

    #[test]
    fn openai_request_body_and_stream_parsing() {
        let req = ModelRequest {
            model: "o3-mini".to_string(),
            messages: vec![
                TranscriptMessage::text(TranscriptRole::System, "You are helpful"),
                TranscriptMessage::text(TranscriptRole::User, "hi"),
            ],
            max_output_tokens: 4096,
            temperature: Some(0.7),
            stream: true,
            tools: vec![ToolDefinition {
                name: "read_file".to_string(),
                description: "Read a file".to_string(),
                parameters: json!({"type": "object"}),
            }],
            prompt_caching: false,
            session_id: None,
            max_tokens_param: "max_completion_tokens".to_string(),
            supports_temperature: true,
            supports_stream_options: true,
            extended_thinking: false,
        };

        let body = OpenAICompatibleAdapter::build_request_body(&req);
        assert_eq!(body["max_completion_tokens"], 4096);
        assert!(body.get("max_tokens").is_none());
        // temperature запрещён для max_completion_tokens
        assert!(body.get("temperature").is_none());
        assert_eq!(body["stream_options"]["include_usage"], true);

        // Потоковый разбор с reasoning, text, chunked tool_calls, usage и [DONE].
        let mut parser = OpenAiStreamParser::new();
        let frames = [
            SseFrame {
                event: None,
                data: json!({
                    "model": "o3-mini-2025",
                    "choices": [{"delta": {"reasoning_content": "step1"}}]
                })
                .to_string(),
            },
            SseFrame {
                event: None,
                data: json!({
                    "choices": [{"delta": {"content": "Hello ", "tool_calls": [{"index": 0, "id": "call_abc", "function": {"name": "read_file", "arguments": "{\"path\":"}}]}}]
                })
                .to_string(),
            },
            SseFrame {
                event: None,
                data: json!({
                    "choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "\"a.rs\"}"}}]}, "finish_reason": "tool_calls"}]
                })
                .to_string(),
            },
            SseFrame {
                event: None,
                data: json!({
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 100,
                        "completion_tokens": 40,
                        "prompt_tokens_details": {"cached_tokens": 20},
                        "completion_tokens_details": {"reasoning_tokens": 15}
                    }
                })
                .to_string(),
            },
            SseFrame {
                event: None,
                data: "[DONE]".to_string(),
            },
        ];

        let mut events = Vec::new();
        for f in &frames {
            events.extend(parser.feed_frame(f).unwrap());
        }
        events.extend(parser.finish().unwrap());

        assert!(events.iter().any(|e| matches!(
            e,
            ModelStreamEvent::ThinkingDelta { text, signature: None } if text == "step1"
        )));
        assert!(events.iter().any(|e| matches!(
            e,
            ModelStreamEvent::TextDelta { text } if text == "Hello "
        )));
        assert!(events.iter().any(|e| matches!(
            e,
            ModelStreamEvent::ToolCall { provider_call_id, name, arguments, arguments_error: None, .. }
            if provider_call_id == "call_abc" && name == "read_file" && arguments["path"] == "a.rs"
        )));
        assert!(events.iter().any(|e| matches!(
            e,
            ModelStreamEvent::Usage(u)
            if u.input_tokens == 100 && u.output_tokens == 40 && u.cached_tokens == 20 && u.reasoning_tokens == 15
        )));
        assert!(events.iter().any(|e| matches!(
            e,
            ModelStreamEvent::Done { finish_reason: Some(fr), served_model: Some(sm) }
            if fr == "tool_calls" && sm == "o3-mini-2025"
        )));

        // Обрыв без [DONE] -> IncompleteStream.
        let p_incomplete = OpenAiStreamParser::new();
        assert_eq!(
            p_incomplete.finish().unwrap_err().code,
            ProviderErrorCode::IncompleteStream
        );

        // content_filter -> ProviderProtocol.
        let mut p_refusal = OpenAiStreamParser::new();
        p_refusal
            .feed_frame(&SseFrame {
                event: None,
                data: json!({"choices": [{"delta": {}, "finish_reason": "content_filter"}]})
                    .to_string(),
            })
            .unwrap();
        p_refusal
            .feed_frame(&SseFrame {
                event: None,
                data: "[DONE]".to_string(),
            })
            .unwrap();
        assert_eq!(
            p_refusal.finish().unwrap_err().code,
            ProviderErrorCode::ProviderProtocol
        );
    }

    #[test]
    fn anthropic_request_body_and_stream_parsing() {
        let req = ModelRequest {
            model: "claude-sonnet-4".to_string(),
            messages: vec![
                TranscriptMessage::text(TranscriptRole::System, "Sys instructions"),
                TranscriptMessage::text(TranscriptRole::User, "Check repo"),
            ],
            max_output_tokens: 8192,
            temperature: Some(0.5),
            stream: true,
            tools: vec![],
            prompt_caching: true,
            session_id: None,
            max_tokens_param: "max_tokens".to_string(),
            supports_temperature: true,
            supports_stream_options: true,
            extended_thinking: true,
        };

        let body = AnthropicAdapter::build_request_body(&req);
        assert_eq!(body["system"][0]["cache_control"]["type"], "ephemeral");
        assert_eq!(
            body["messages"][0]["content"][0]["cache_control"]["type"],
            "ephemeral"
        );
        assert_eq!(body["thinking"]["type"], "enabled");
        assert_eq!(body["thinking"]["budget_tokens"], 4096);
        // При extended_thinking температура не передаётся.
        assert!(body.get("temperature").is_none());

        let mut parser = AnthropicStreamParser::new();
        let frames = [
            SseFrame {
                event: Some("message_start".to_string()),
                data: json!({
                    "type": "message_start",
                    "message": {
                        "model": "claude-sonnet-4-20250514",
                        "usage": {
                            "input_tokens": 100,
                            "cache_creation_input_tokens": 50,
                            "cache_read_input_tokens": 250
                        }
                    }
                })
                .to_string(),
            },
            SseFrame {
                event: Some("content_block_start".to_string()),
                data: json!({
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "thinking", "thinking": ""}
                })
                .to_string(),
            },
            SseFrame {
                event: Some("content_block_delta".to_string()),
                data: json!({
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "thinking_delta", "thinking": "hmm"}
                })
                .to_string(),
            },
            SseFrame {
                event: Some("content_block_delta".to_string()),
                data: json!({
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "signature_delta", "signature": "sig_xyz"}
                })
                .to_string(),
            },
            SseFrame {
                event: Some("content_block_start".to_string()),
                data: json!({
                    "type": "content_block_start",
                    "index": 1,
                    "content_block": {"type": "tool_use", "id": "toolu_1", "name": "ls"}
                })
                .to_string(),
            },
            SseFrame {
                event: Some("content_block_delta".to_string()),
                data: json!({
                    "type": "content_block_delta",
                    "index": 1,
                    "delta": {"type": "input_json_delta", "partial_json": "{\"dir\":\".\"}"}
                })
                .to_string(),
            },
            SseFrame {
                event: Some("content_block_stop".to_string()),
                data: json!({"type": "content_block_stop", "index": 1}).to_string(),
            },
            SseFrame {
                event: Some("message_delta".to_string()),
                data: json!({
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use"},
                    "usage": {"output_tokens": 75}
                })
                .to_string(),
            },
            SseFrame {
                event: Some("message_stop".to_string()),
                data: json!({"type": "message_stop"}).to_string(),
            },
        ];

        let mut events = Vec::new();
        for f in &frames {
            events.extend(parser.feed_frame(f).unwrap());
        }
        events.extend(parser.finish().unwrap());

        // Total input = 100 + 50 + 250 = 400!
        assert!(events.iter().any(|e| matches!(
            e,
            ModelStreamEvent::Usage(u)
            if u.input_tokens == 400
                && u.output_tokens == 75
                && u.cached_tokens == 250
                && u.cache_creation_tokens == 50
        )));
        assert!(events.iter().any(|e| matches!(
            e,
            ModelStreamEvent::ThinkingDelta { text, signature: Some(sig) }
            if text.is_empty() && sig == "sig_xyz"
        )));
        assert!(events.iter().any(|e| matches!(
            e,
            ModelStreamEvent::ToolCall { provider_call_id, name, arguments, .. }
            if provider_call_id == "toolu_1" && name == "ls" && arguments["dir"] == "."
        )));
        assert!(events.iter().any(|e| matches!(
            e,
            ModelStreamEvent::Done { finish_reason: Some(fr), served_model: Some(sm) }
            if fr == "tool_use" && sm == "claude-sonnet-4-20250514"
        )));

        // Без message_stop -> IncompleteStream.
        let p_inc = AnthropicStreamParser::new();
        assert_eq!(
            p_inc.finish().unwrap_err().code,
            ProviderErrorCode::IncompleteStream
        );
    }

    #[test]
    fn non_streaming_and_invalid_tool_arguments_safe_parsing() {
        let raw = json!({
            "model": "gpt-4o-mini",
            "choices": [{
                "finish_reason": "tool_calls",
                "message": {
                    "content": "Calling tool",
                    "tool_calls": [{
                        "id": "call_bad",
                        "function": {"name": "read", "arguments": "{broken json"}
                    }]
                }
            }],
            "usage": {"prompt_tokens": 12, "completion_tokens": 8}
        })
        .to_string();

        let events = OpenAICompatibleAdapter::parse_json_response(&raw).unwrap();
        assert!(events.iter().any(|e| matches!(
            e,
            ModelStreamEvent::ToolCall {
                provider_call_id,
                arguments_error: Some(_),
                raw_arguments: Some(raw_a),
                ..
            } if provider_call_id == "call_bad" && raw_a == "{broken json"
        )));

        let anthropic_raw = json!({
            "model": "claude-3-7-sonnet",
            "stop_reason": "end_turn",
            "content": [
                {"type": "thinking", "thinking": "reason", "signature": "sig1"},
                {"type": "text", "text": "answer"}
            ],
            "usage": {
                "input_tokens": 10,
                "cache_creation_input_tokens": 20,
                "cache_read_input_tokens": 30,
                "output_tokens": 15
            }
        })
        .to_string();
        let a_events = AnthropicAdapter::parse_json_response(&anthropic_raw).unwrap();
        assert!(a_events.iter().any(|e| matches!(
            e,
            ModelStreamEvent::Usage(u) if u.input_tokens == 60 && u.cached_tokens == 30 && u.cache_creation_tokens == 20
        )));
    }

    struct ScriptedAdapter {
        items: Vec<std::result::Result<ModelStreamEvent, ProviderError>>,
    }

    #[async_trait]
    impl ModelAdapter for ScriptedAdapter {
        async fn stream(
            &self,
            _request: ModelRequest,
        ) -> std::result::Result<
            BoxStream<'static, std::result::Result<ModelStreamEvent, ProviderError>>,
            ProviderError,
        > {
            let items = self.items.clone();
            Ok(futures::stream::iter(items).boxed())
        }
    }

    struct ScriptedFactory {
        by_model: BTreeMap<String, Vec<std::result::Result<ModelStreamEvent, ProviderError>>>,
    }

    impl AdapterFactory for ScriptedFactory {
        fn create_adapter(
            &self,
            resolved: &ResolvedModel,
            _config: AdapterConfig,
        ) -> Result<Arc<dyn ModelAdapter>> {
            let items = self
                .by_model
                .get(&resolved.model.model_id)
                .cloned()
                .unwrap_or_default();
            Ok(Arc::new(ScriptedAdapter { items }))
        }
    }

    fn test_resolved(ring: &CryptoKeyring, model_id: &str) -> ResolvedModel {
        let ws = uuid::Uuid::new_v4();
        let pid = uuid::Uuid::new_v4();
        let now = Utc::now();
        let enc_key = ring
            .encrypt(
                "sk-test-key-1234",
                &crate::providers::provider_v2_aad(ws, pid),
            )
            .unwrap();
        ResolvedModel {
            provider: crate::models::ModelProvider {
                id: pid,
                workspace_id: ws,
                name: format!("prov-{model_id}"),
                provider_type: PROVIDER_TYPE_OPENAI_COMPATIBLE.to_string(),
                base_url: "https://api.example.com/v1".to_string(),
                encrypted_key: enc_key,
                key_mask: "********1234".to_string(),
                encrypted_proxy_url: None,
                proxy_url_mask: None,
                extra_headers: BTreeMap::new(),
                enabled: true,
                created_at: now,
                updated_at: now,
            },
            model: ProviderModel {
                id: uuid::Uuid::new_v4(),
                provider_id: pid,
                model_id: model_id.to_string(),
                display_name: model_id.to_string(),
                supports_streaming: true,
                supports_tools: true,
                supports_images: false,
                supports_prompt_caching: false,
                supports_extended_thinking: false,
                supports_stream_options: true,
                supports_temperature: true,
                max_tokens_param: "max_tokens".to_string(),
                context_window: 128_000,
                max_output_tokens: 4_096,
                input_price_per_million: None,
                output_price_per_million: None,
                cached_price_per_million: None,
                cache_creation_price_per_million: None,
                reasoning_price_per_million: None,
                currency: "USD".to_string(),
                enabled: true,
                created_at: now,
                updated_at: now,
            },
        }
    }

    #[tokio::test]
    async fn call_model_with_fallback_switches_on_429_but_not_on_400_or_after_chunk() {
        let key = CryptoKeyring::generate_key_b64();
        let ring = CryptoKeyring::from_raw(Some(&format!("k1:{key}")), None).unwrap();
        let settings = Settings::default();
        let m1 = test_resolved(&ring, "primary");
        let m2 = test_resolved(&ring, "backup");

        // 1. 429 до первого чанка -> успешный fallback на backup.
        let factory_ok = ScriptedFactory {
            by_model: BTreeMap::from([
                (
                    "primary".to_string(),
                    vec![Err(ProviderError::new(
                        ProviderErrorCode::ProviderRateLimited,
                    )
                    .with_status(429))],
                ),
                (
                    "backup".to_string(),
                    vec![
                        Ok(ModelStreamEvent::TextDelta {
                            text: "from backup".to_string(),
                        }),
                        Ok(ModelStreamEvent::Done {
                            finish_reason: Some("stop".to_string()),
                            served_model: Some("backup-v1".to_string()),
                        }),
                    ],
                ),
            ]),
        };

        let mut collected = String::new();
        let outcome = call_model_with_fallback(
            &[m1.clone(), m2.clone()],
            vec![TranscriptMessage::text(TranscriptRole::User, "hi")],
            &[],
            None,
            &settings,
            &ring,
            &factory_ok,
            |_res, msgs| async move { Ok(msgs) },
            |ev| {
                if let ModelStreamEvent::TextDelta { text } = ev {
                    collected.push_str(&text);
                }
                async { Ok(StreamControl::Continue) }
            },
        )
        .await
        .unwrap();
        assert_eq!(collected, "from backup");
        assert_eq!(outcome.attempts.len(), 2);
        assert_eq!(outcome.resolved.model.model_id, "backup");
        assert_eq!(outcome.served_model.as_deref(), Some("backup-v1"));

        // 2. 400 BadRequest -> fallback запрещён (только 1 попытка).
        let factory_400 = ScriptedFactory {
            by_model: BTreeMap::from([
                (
                    "primary".to_string(),
                    vec![Err(ProviderError::new(
                        ProviderErrorCode::ProviderBadRequest,
                    )
                    .with_status(400))],
                ),
                (
                    "backup".to_string(),
                    vec![Ok(ModelStreamEvent::TextDelta {
                        text: "should not run".to_string(),
                    })],
                ),
            ]),
        };
        let err_400 = call_model_with_fallback(
            &[m1.clone(), m2.clone()],
            vec![TranscriptMessage::text(TranscriptRole::User, "hi")],
            &[],
            None,
            &settings,
            &ring,
            &factory_400,
            |_res, msgs| async move { Ok(msgs) },
            |_ev| async { Ok(StreamControl::Continue) },
        )
        .await
        .unwrap_err();
        assert_eq!(err_400.error.code, ProviderErrorCode::ProviderBadRequest);
        assert_eq!(err_400.attempts.len(), 1);

        // 3. Обрыв после первого чанка -> fallback запрещён (только 1 попытка).
        let factory_mid = ScriptedFactory {
            by_model: BTreeMap::from([
                (
                    "primary".to_string(),
                    vec![
                        Ok(ModelStreamEvent::TextDelta {
                            text: "partial".to_string(),
                        }),
                        Err(ProviderError::new(ProviderErrorCode::IncompleteStream)),
                    ],
                ),
                (
                    "backup".to_string(),
                    vec![Ok(ModelStreamEvent::TextDelta {
                        text: "should not run".to_string(),
                    })],
                ),
            ]),
        };
        let err_mid = call_model_with_fallback(
            &[m1, m2],
            vec![TranscriptMessage::text(TranscriptRole::User, "hi")],
            &[],
            None,
            &settings,
            &ring,
            &factory_mid,
            |_res, msgs| async move { Ok(msgs) },
            |_ev| async { Ok(StreamControl::Continue) },
        )
        .await
        .unwrap_err();
        assert_eq!(err_mid.error.code, ProviderErrorCode::IncompleteStream);
        assert_eq!(err_mid.attempts.len(), 1);
    }
}
