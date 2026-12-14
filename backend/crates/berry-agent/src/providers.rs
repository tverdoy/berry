//! CRUD-сервис реестра провайдеров моделей, моделей провайдеров и проверки подключения.
//!
//! Ключ провайдера и опциональный URL прокси хранятся только в зашифрованном виде
//! (`AES-256-GCM` v2 с привязкой к workspace/entity через AAD и обратной совместимостью v1).
//! Наружу возвращаются только маски (`key_mask`, `proxy_url_mask`).

use std::collections::BTreeMap;

use berry_core::{AppError, CryptoKeyring, Result, Settings, build_secret_aad, mask_secret};
use chrono::Utc;
use reqwest::header::{HeaderMap, HeaderName, HeaderValue};
use rust_decimal::Decimal;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sqlx::{Connection, PgConnection};
use uuid::Uuid;

use crate::errors::{ProviderErrorCode, error_code_for_status};
use crate::models::{
    CURRENCY_USD, ModelProvider, PROVIDER_TYPE_ANTHROPIC, PROVIDER_TYPES, ProviderModel,
};
use crate::urls::{
    ProviderHttpTimeouts, build_pinned_http_client, mask_proxy_url,
    validate_and_resolve_provider_url, validate_provider_base_url,
    validate_provider_base_url_syntax, validate_provider_proxy_url,
    validate_provider_proxy_url_syntax,
};

/// Версия протокола Anthropic API.
pub const ANTHROPIC_VERSION: &str = "2023-06-01";

/// Допустимые значения диалектного параметра лимита выходных токенов.
pub const MAX_TOKENS_PARAMS: &[&str] = &["max_tokens", "max_completion_tokens"];

/// Заголовки HTTP, запрещённые к переопределению через `ModelProvider.extra_headers`.
pub const FORBIDDEN_PROVIDER_HEADERS: &[&str] = &[
    "authorization",
    "x-api-key",
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "keep-alive",
    "upgrade",
];

const PROVIDER_COLUMNS: &str = "id, workspace_id, name, type, base_url, encrypted_key, key_mask, \
    encrypted_proxy_url, proxy_url_mask, extra_headers, enabled, created_at, updated_at";

const MODEL_COLUMNS: &str = "id, provider_id, model_id, display_name, supports_streaming, \
    supports_tools, supports_images, supports_prompt_caching, supports_extended_thinking, \
    supports_stream_options, supports_temperature, max_tokens_param, context_window, \
    max_output_tokens, input_price_per_million, output_price_per_million, \
    cached_price_per_million, cache_creation_price_per_million, reasoning_price_per_million, \
    currency, enabled, created_at, updated_at";

/// Результат проверки подключения к провайдеру без вызова генерации.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ConnectionCheck {
    pub ok: bool,
    pub error: Option<String>,
}

/// Входные данные создания провайдера моделей.
#[derive(Debug, Clone)]
pub struct CreateProviderInput {
    pub workspace_id: Uuid,
    pub name: String,
    pub provider_type: String,
    pub base_url: String,
    pub api_key: String,
    pub proxy_url: Option<String>,
    pub enabled: bool,
    pub extra_headers: BTreeMap<String, String>,
}

/// Входные данные частичного обновления провайдера моделей.
///
/// Для `proxy_url`:
/// - `None` — поле не передано (не изменять);
/// - `Some(None)` или `Some(Some(""))` — очистить прокси;
/// - `Some(Some(url))` — проверить, зашифровать и сохранить новый URL прокси.
#[derive(Debug, Clone, Default)]
pub struct UpdateProviderInput {
    pub name: Option<String>,
    pub provider_type: Option<String>,
    pub base_url: Option<String>,
    pub api_key: Option<String>,
    pub proxy_url: Option<Option<String>>,
    pub enabled: Option<bool>,
    pub extra_headers: Option<BTreeMap<String, String>>,
}

/// Результат обновления провайдера: обновлённая запись и список имён изменённых полей.
#[derive(Debug, Clone)]
pub struct ProviderUpdateResult {
    pub provider: ModelProvider,
    pub changed_fields: Vec<String>,
}

/// Входные данные добавления модели провайдера.
#[derive(Debug, Clone)]
pub struct CreateModelInput {
    pub model_id: String,
    pub display_name: String,
    pub context_window: i32,
    pub max_output_tokens: i32,
    pub supports_streaming: bool,
    pub supports_tools: bool,
    pub supports_images: bool,
    pub supports_prompt_caching: bool,
    pub supports_extended_thinking: bool,
    pub supports_stream_options: bool,
    pub supports_temperature: bool,
    pub max_tokens_param: String,
    pub input_price_per_million: Option<Decimal>,
    pub output_price_per_million: Option<Decimal>,
    pub cached_price_per_million: Option<Decimal>,
    pub cache_creation_price_per_million: Option<Decimal>,
    pub reasoning_price_per_million: Option<Decimal>,
    pub currency: String,
    pub enabled: bool,
}

impl CreateModelInput {
    /// Создаёт входные данные модели со стандартными capability-флагами и валютой `USD`.
    pub fn new(
        model_id: impl Into<String>,
        display_name: impl Into<String>,
        context_window: i32,
        max_output_tokens: i32,
    ) -> Self {
        Self {
            model_id: model_id.into(),
            display_name: display_name.into(),
            context_window,
            max_output_tokens,
            supports_streaming: true,
            supports_tools: false,
            supports_images: false,
            supports_prompt_caching: false,
            supports_extended_thinking: false,
            supports_stream_options: true,
            supports_temperature: true,
            max_tokens_param: "max_tokens".to_string(),
            input_price_per_million: None,
            output_price_per_million: None,
            cached_price_per_million: None,
            cache_creation_price_per_million: None,
            reasoning_price_per_million: None,
            currency: CURRENCY_USD.to_string(),
            enabled: true,
        }
    }
}

/// Входные данные частичного обновления модели провайдера.
#[derive(Debug, Clone, Default)]
pub struct UpdateModelInput {
    pub display_name: Option<String>,
    pub context_window: Option<i32>,
    pub max_output_tokens: Option<i32>,
    pub supports_streaming: Option<bool>,
    pub supports_tools: Option<bool>,
    pub supports_images: Option<bool>,
    pub supports_prompt_caching: Option<bool>,
    pub supports_extended_thinking: Option<bool>,
    pub supports_stream_options: Option<bool>,
    pub supports_temperature: Option<bool>,
    pub max_tokens_param: Option<String>,
    pub input_price_per_million: Option<Decimal>,
    pub output_price_per_million: Option<Decimal>,
    pub cached_price_per_million: Option<Decimal>,
    pub cache_creation_price_per_million: Option<Decimal>,
    pub reasoning_price_per_million: Option<Decimal>,
    pub enabled: Option<bool>,
}

/// Результат обновления модели: обновлённая запись и перечень изменённых полей.
#[derive(Debug, Clone)]
pub struct ModelUpdateResult {
    pub model: ProviderModel,
    pub changed_fields: Vec<String>,
}

/// Legacy v1 AAD ключа провайдера: `model_provider:<provider_id>`.
pub fn provider_legacy_v1_aad(provider_id: Uuid) -> String {
    format!("model_provider:{provider_id}")
}

/// Структурированный v2 AAD ключа провайдера с привязкой к `workspace_id`.
pub fn provider_v2_aad(workspace_id: Uuid, provider_id: Uuid) -> String {
    build_secret_aad(workspace_id, None, "model_provider", provider_id)
}

/// Структурированный v2 AAD для URL прокси провайдера (отдельный от AAD ключа).
pub fn provider_proxy_v2_aad(workspace_id: Uuid, provider_id: Uuid) -> String {
    build_secret_aad(workspace_id, None, "model_provider_proxy", provider_id)
}

/// Расшифровывает API-ключ провайдера на время вызова модели (v2 AAD + fallback на legacy v1 AAD).
pub fn provider_api_key(keyring: &CryptoKeyring, provider: &ModelProvider) -> Result<String> {
    let aad = provider_v2_aad(provider.workspace_id, provider.id);
    let legacy = provider_legacy_v1_aad(provider.id);
    keyring.decrypt(&provider.encrypted_key, &aad, Some(&legacy))
}

/// Расшифровывает опциональный URL прокси провайдера на время сетевого вызова.
pub fn provider_proxy_url(
    keyring: &CryptoKeyring,
    provider: &ModelProvider,
) -> Result<Option<String>> {
    let Some(encrypted) = provider.encrypted_proxy_url.as_deref() else {
        return Ok(None);
    };
    if encrypted.is_empty() {
        return Ok(None);
    }
    let aad = provider_proxy_v2_aad(provider.workspace_id, provider.id);
    keyring.decrypt(encrypted, &aad, None).map(Some)
}

/// Проверяет допустимость типа провайдера (`openai_compatible` или `anthropic`).
pub fn validate_provider_type(provider_type: &str) -> Result<&str> {
    if PROVIDER_TYPES.contains(&provider_type) {
        Ok(provider_type)
    } else {
        Err(AppError::validation(format!(
            "Неподдерживаемый тип провайдера: {provider_type}. Доступны: {}",
            PROVIDER_TYPES.join(", ")
        )))
    }
}

/// Проверяет пользовательские заголовки `extra_headers` и отклоняет запрещённые/битые заголовки.
pub fn validate_extra_headers(
    extra_headers: &BTreeMap<String, String>,
) -> Result<BTreeMap<String, String>> {
    let mut cleaned = BTreeMap::new();
    for (raw_key, raw_val) in extra_headers {
        let key = raw_key.trim();
        let val = raw_val.trim();
        if key.is_empty()
            || key
                .chars()
                .any(|ch| matches!(ch, '\r' | '\n' | ':' | ' ' | '\t'))
        {
            return Err(AppError::validation(format!(
                "Недопустимое имя HTTP-заголовка: '{key}'"
            )));
        }
        if val.chars().any(|ch| matches!(ch, '\r' | '\n')) {
            return Err(AppError::validation(format!(
                "Недопустимое значение HTTP-заголовка '{key}'"
            )));
        }
        if FORBIDDEN_PROVIDER_HEADERS.contains(&key.to_ascii_lowercase().as_str()) {
            return Err(AppError::validation(format!(
                "Заголовок '{key}' нельзя переопределять в extra_headers"
            )));
        }
        cleaned.insert(key.to_string(), val.to_string());
    }
    Ok(cleaned)
}

/// Проверяет допустимость диалектного параметра `max_tokens_param`.
pub fn validate_max_tokens_param(param: &str) -> Result<&str> {
    if MAX_TOKENS_PARAMS.contains(&param) {
        Ok(param)
    } else {
        Err(AppError::validation(format!(
            "Недопустимый параметр max_tokens_param: {param}. Доступны: {}",
            MAX_TOKENS_PARAMS.join(", ")
        )))
    }
}

/// Проверяет лимиты окна контекста и выходных токенов модели.
pub fn validate_model_limits(context_window: i32, max_output_tokens: i32) -> Result<()> {
    if context_window <= 0 {
        return Err(AppError::validation(
            "Окно контекста модели должно быть больше нуля",
        ));
    }
    if max_output_tokens <= 0 {
        return Err(AppError::validation(
            "Лимит выходных токенов должен быть больше нуля",
        ));
    }
    Ok(())
}

/// Проверяет валюту (`USD`) и неотрицательность всех цен за миллион токенов.
pub fn validate_model_prices(
    input_price: Option<Decimal>,
    output_price: Option<Decimal>,
    cached_price: Option<Decimal>,
    cache_creation_price: Option<Decimal>,
    reasoning_price: Option<Decimal>,
    currency: &str,
) -> Result<()> {
    if currency != CURRENCY_USD {
        return Err(AppError::validation(format!(
            "Поддерживается только валюта {CURRENCY_USD}"
        )));
    }
    for price in [
        input_price,
        output_price,
        cached_price,
        cache_creation_price,
        reasoning_price,
    ]
    .into_iter()
    .flatten()
    {
        if price.is_sign_negative() {
            return Err(AppError::validation(
                "Цена токенов не может быть отрицательной",
            ));
        }
    }
    Ok(())
}

/// Нормализует `/v1` в адресе Anthropic, предотвращая `/v1/v1/...`.
pub fn anthropic_endpoint(base_url: &str, path: &str) -> String {
    let trimmed = base_url.trim_end_matches('/');
    let suffix = path.trim_start_matches('/');
    if trimmed.ends_with("/v1") {
        format!("{trimmed}/{suffix}")
    } else {
        format!("{trimmed}/v1/{suffix}")
    }
}

/// Выполняет полную DNS/SSRF-валидацию `base_url` и опционального `proxy_url` провайдера.
///
/// Должна вызываться HTTP-обработчиками ДО `pool.begin()`, чтобы сетевое разрешение DNS
/// (`tokio::net::lookup_host`) никогда не выполнялось внутри открытой транзакции PostgreSQL.
pub async fn validate_provider_urls_dns(
    base_url: Option<&str>,
    proxy_url: Option<&str>,
    allow_private: bool,
) -> Result<()> {
    if let Some(raw_base) = base_url {
        let _ = validate_provider_base_url(raw_base, allow_private).await?;
    }
    if let Some(raw_proxy) = proxy_url.map(str::trim).filter(|s| !s.is_empty()) {
        let _ = validate_provider_proxy_url(raw_proxy).await?;
    }
    Ok(())
}

/// Создаёт провайдера моделей: проверяет синтаксис/литеральные IP (без DNS I/O в транзакции БД)
/// и шифрует ключ и опциональный прокси через `CryptoKeyring`.
pub async fn create_provider(
    conn: &mut PgConnection,
    keyring: &CryptoKeyring,
    settings: &Settings,
    input: CreateProviderInput,
) -> Result<ModelProvider> {
    validate_provider_type(&input.provider_type)?;
    if input.api_key.is_empty() {
        return Err(AppError::validation("API-ключ провайдера обязателен"));
    }
    let headers = validate_extra_headers(&input.extra_headers)?;
    let base_url = validate_provider_base_url_syntax(
        &input.base_url,
        settings.agent_allow_private_provider_urls,
    )?;

    let provider_id = Uuid::new_v4();
    let encrypted_key = keyring.encrypt(
        &input.api_key,
        &provider_v2_aad(input.workspace_id, provider_id),
    )?;
    let key_mask = mask_secret(&input.api_key);

    let (encrypted_proxy_url, proxy_url_mask) = match input
        .proxy_url
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        Some(raw_proxy) => {
            let normalized = validate_provider_proxy_url_syntax(raw_proxy)?;
            let enc = keyring.encrypt(
                &normalized,
                &provider_proxy_v2_aad(input.workspace_id, provider_id),
            )?;
            let mask = mask_proxy_url(&normalized);
            (Some(enc), Some(mask))
        }
        None => (None, None),
    };

    let now = Utc::now();
    let sql = format!(
        "INSERT INTO model_providers ( \
            id, workspace_id, name, type, base_url, encrypted_key, key_mask, \
            encrypted_proxy_url, proxy_url_mask, extra_headers, enabled, created_at, updated_at \
         ) \
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $12) \
         RETURNING {PROVIDER_COLUMNS}"
    );

    let mut sp = conn.begin().await?;
    let res: std::result::Result<ModelProvider, sqlx::Error> = sqlx::query_as(&sql)
        .bind(provider_id)
        .bind(input.workspace_id)
        .bind(&input.name)
        .bind(&input.provider_type)
        .bind(&base_url)
        .bind(&encrypted_key)
        .bind(&key_mask)
        .bind(&encrypted_proxy_url)
        .bind(&proxy_url_mask)
        .bind(sqlx::types::Json(&headers))
        .bind(input.enabled)
        .bind(now)
        .fetch_one(&mut *sp)
        .await;

    match res {
        Ok(provider) => {
            sp.commit().await?;
            Ok(provider)
        }
        Err(err) => {
            let _ = sp.rollback().await;
            if is_unique_violation(&err) {
                return Err(AppError::conflict(
                    "Провайдер с таким названием уже есть в workspace",
                ));
            }
            Err(AppError::from(err))
        }
    }
}

/// Частично обновляет провайдера моделей и возвращает обновлённую запись со списком изменённых полей.
pub async fn update_provider(
    conn: &mut PgConnection,
    keyring: &CryptoKeyring,
    settings: &Settings,
    existing: &ModelProvider,
    input: UpdateProviderInput,
) -> Result<ProviderUpdateResult> {
    let mut next = existing.clone();
    let mut changed = Vec::new();

    if let Some(name) = input.name
        && name != next.name
    {
        next.name = name;
        changed.push("name".to_string());
    }
    if let Some(provider_type) = input.provider_type
        && provider_type != next.provider_type
    {
        validate_provider_type(&provider_type)?;
        next.provider_type = provider_type;
        changed.push("type".to_string());
    }
    if let Some(base_url) = input.base_url
        && base_url != next.base_url
    {
        next.base_url = validate_provider_base_url_syntax(
            &base_url,
            settings.agent_allow_private_provider_urls,
        )?;
        changed.push("base_url".to_string());
    }
    if let Some(api_key) = input.api_key {
        if api_key.is_empty() {
            return Err(AppError::validation(
                "API-ключ провайдера не может быть пустым",
            ));
        }
        next.encrypted_key =
            keyring.encrypt(&api_key, &provider_v2_aad(next.workspace_id, next.id))?;
        next.key_mask = mask_secret(&api_key);
        changed.push("api_key".to_string());
    }
    if let Some(proxy_opt) = input.proxy_url {
        match proxy_opt
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            None => {
                if next.encrypted_proxy_url.is_some() || next.proxy_url_mask.is_some() {
                    next.encrypted_proxy_url = None;
                    next.proxy_url_mask = None;
                    changed.push("proxy_url".to_string());
                }
            }
            Some(raw_proxy) => {
                let normalized = validate_provider_proxy_url_syntax(raw_proxy)?;
                let current_proxy = provider_proxy_url(keyring, &next)?;
                if current_proxy.as_deref() != Some(normalized.as_str()) {
                    next.encrypted_proxy_url = Some(keyring.encrypt(
                        &normalized,
                        &provider_proxy_v2_aad(next.workspace_id, next.id),
                    )?);
                    next.proxy_url_mask = Some(mask_proxy_url(&normalized));
                    changed.push("proxy_url".to_string());
                }
            }
        }
    }
    if let Some(enabled) = input.enabled
        && enabled != next.enabled
    {
        next.enabled = enabled;
        changed.push("enabled".to_string());
    }
    if let Some(headers) = input.extra_headers {
        let validated = validate_extra_headers(&headers)?;
        if validated != next.extra_headers {
            next.extra_headers = validated;
            changed.push("extra_headers".to_string());
        }
    }

    if changed.is_empty() {
        return Ok(ProviderUpdateResult {
            provider: next,
            changed_fields: changed,
        });
    }

    let now = Utc::now();
    let sql = format!(
        "UPDATE model_providers \
         SET name = $2, type = $3, base_url = $4, encrypted_key = $5, key_mask = $6, \
             encrypted_proxy_url = $7, proxy_url_mask = $8, extra_headers = $9, \
             enabled = $10, updated_at = $11 \
         WHERE id = $1 \
         RETURNING {PROVIDER_COLUMNS}"
    );

    let mut sp = conn.begin().await?;
    let res: std::result::Result<ModelProvider, sqlx::Error> = sqlx::query_as(&sql)
        .bind(next.id)
        .bind(&next.name)
        .bind(&next.provider_type)
        .bind(&next.base_url)
        .bind(&next.encrypted_key)
        .bind(&next.key_mask)
        .bind(&next.encrypted_proxy_url)
        .bind(&next.proxy_url_mask)
        .bind(sqlx::types::Json(&next.extra_headers))
        .bind(next.enabled)
        .bind(now)
        .fetch_one(&mut *sp)
        .await;

    match res {
        Ok(updated) => {
            sp.commit().await?;
            Ok(ProviderUpdateResult {
                provider: updated,
                changed_fields: changed,
            })
        }
        Err(err) => {
            let _ = sp.rollback().await;
            if is_unique_violation(&err) {
                return Err(AppError::conflict(
                    "Провайдер с таким названием уже есть в workspace",
                ));
            }
            Err(AppError::from(err))
        }
    }
}

/// Удаляет провайдера (и каскадно его модели), если ни одна его модель не участвует в назначении.
pub async fn delete_provider(conn: &mut PgConnection, provider_id: Uuid) -> Result<()> {
    let used: Option<(Uuid,)> = sqlx::query_as(
        "SELECT t.assignment_id \
         FROM model_assignment_targets t \
         JOIN provider_models m ON m.id = t.model_id \
         WHERE m.provider_id = $1 \
         LIMIT 1",
    )
    .bind(provider_id)
    .fetch_optional(&mut *conn)
    .await?;

    if used.is_some() {
        return Err(AppError::conflict(
            "Провайдер используется в назначении моделей",
        ));
    }

    sqlx::query("DELETE FROM model_providers WHERE id = $1")
        .bind(provider_id)
        .execute(&mut *conn)
        .await?;
    Ok(())
}

/// Возвращает провайдера внутри `workspace_id`; чужой workspace не раскрывается (`404`).
pub async fn get_provider(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    provider_id: Uuid,
) -> Result<ModelProvider> {
    let sql = format!("SELECT {PROVIDER_COLUMNS} FROM model_providers WHERE id = $1");
    let row: Option<ModelProvider> = sqlx::query_as(&sql)
        .bind(provider_id)
        .fetch_optional(&mut *conn)
        .await?;
    match row {
        Some(provider) if provider.workspace_id == workspace_id => Ok(provider),
        _ => Err(AppError::not_found("Провайдер не найден")),
    }
}

/// Возвращает список провайдеров workspace, отсортированный по имени.
pub async fn list_providers(
    conn: &mut PgConnection,
    workspace_id: Uuid,
) -> Result<Vec<ModelProvider>> {
    let sql = format!(
        "SELECT {PROVIDER_COLUMNS} FROM model_providers \
         WHERE workspace_id = $1 ORDER BY name ASC"
    );
    let rows: Vec<ModelProvider> = sqlx::query_as(&sql)
        .bind(workspace_id)
        .fetch_all(&mut *conn)
        .await?;
    Ok(rows)
}

/// Добавляет модель к провайдеру.
pub async fn create_model(
    conn: &mut PgConnection,
    provider_id: Uuid,
    input: CreateModelInput,
) -> Result<ProviderModel> {
    validate_model_limits(input.context_window, input.max_output_tokens)?;
    validate_max_tokens_param(&input.max_tokens_param)?;
    validate_model_prices(
        input.input_price_per_million,
        input.output_price_per_million,
        input.cached_price_per_million,
        input.cache_creation_price_per_million,
        input.reasoning_price_per_million,
        &input.currency,
    )?;

    let id = Uuid::new_v4();
    let now = Utc::now();
    let sql = format!(
        "INSERT INTO provider_models ( \
            id, provider_id, model_id, display_name, supports_streaming, supports_tools, \
            supports_images, supports_prompt_caching, supports_extended_thinking, \
            supports_stream_options, supports_temperature, max_tokens_param, context_window, \
            max_output_tokens, input_price_per_million, output_price_per_million, \
            cached_price_per_million, cache_creation_price_per_million, \
            reasoning_price_per_million, currency, enabled, created_at, updated_at \
         ) \
         VALUES ( \
            $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, \
            $17, $18, $19, $20, $21, $22, $22 \
         ) \
         RETURNING {MODEL_COLUMNS}"
    );

    let mut sp = conn.begin().await?;
    let res: std::result::Result<ProviderModel, sqlx::Error> = sqlx::query_as(&sql)
        .bind(id)
        .bind(provider_id)
        .bind(&input.model_id)
        .bind(&input.display_name)
        .bind(input.supports_streaming)
        .bind(input.supports_tools)
        .bind(input.supports_images)
        .bind(input.supports_prompt_caching)
        .bind(input.supports_extended_thinking)
        .bind(input.supports_stream_options)
        .bind(input.supports_temperature)
        .bind(&input.max_tokens_param)
        .bind(input.context_window)
        .bind(input.max_output_tokens)
        .bind(input.input_price_per_million)
        .bind(input.output_price_per_million)
        .bind(input.cached_price_per_million)
        .bind(input.cache_creation_price_per_million)
        .bind(input.reasoning_price_per_million)
        .bind(&input.currency)
        .bind(input.enabled)
        .bind(now)
        .fetch_one(&mut *sp)
        .await;

    match res {
        Ok(model) => {
            sp.commit().await?;
            Ok(model)
        }
        Err(err) => {
            let _ = sp.rollback().await;
            if is_unique_violation(&err) {
                return Err(AppError::conflict(
                    "Модель с таким идентификатором уже есть у провайдера",
                ));
            }
            Err(AppError::from(err))
        }
    }
}

/// Частично обновляет модель провайдера и возвращает перечень изменённых полей.
pub async fn update_model(
    conn: &mut PgConnection,
    existing: &ProviderModel,
    input: UpdateModelInput,
) -> Result<ModelUpdateResult> {
    let mut next = existing.clone();
    let mut changed = Vec::new();

    let next_ctx = input.context_window.unwrap_or(existing.context_window);
    let next_out = input
        .max_output_tokens
        .unwrap_or(existing.max_output_tokens);
    validate_model_limits(next_ctx, next_out)?;

    if let Some(ref param) = input.max_tokens_param {
        validate_max_tokens_param(param)?;
    }

    validate_model_prices(
        input
            .input_price_per_million
            .or(existing.input_price_per_million),
        input
            .output_price_per_million
            .or(existing.output_price_per_million),
        input
            .cached_price_per_million
            .or(existing.cached_price_per_million),
        input
            .cache_creation_price_per_million
            .or(existing.cache_creation_price_per_million),
        input
            .reasoning_price_per_million
            .or(existing.reasoning_price_per_million),
        &existing.currency,
    )?;

    macro_rules! apply_opt {
        ($field:ident, $name:literal) => {
            if let Some(v) = input.$field
                && v != next.$field
            {
                next.$field = v;
                changed.push($name.to_string());
            }
        };
    }

    apply_opt!(display_name, "display_name");
    apply_opt!(context_window, "context_window");
    apply_opt!(max_output_tokens, "max_output_tokens");
    apply_opt!(supports_streaming, "supports_streaming");
    apply_opt!(supports_tools, "supports_tools");
    apply_opt!(supports_images, "supports_images");
    apply_opt!(supports_prompt_caching, "supports_prompt_caching");
    apply_opt!(supports_extended_thinking, "supports_extended_thinking");
    apply_opt!(supports_stream_options, "supports_stream_options");
    apply_opt!(supports_temperature, "supports_temperature");
    apply_opt!(max_tokens_param, "max_tokens_param");
    apply_opt!(enabled, "enabled");

    macro_rules! apply_price {
        ($field:ident, $name:literal) => {
            if let Some(v) = input.$field
                && next.$field != Some(v)
            {
                next.$field = Some(v);
                changed.push($name.to_string());
            }
        };
    }

    apply_price!(input_price_per_million, "input_price_per_million");
    apply_price!(output_price_per_million, "output_price_per_million");
    apply_price!(cached_price_per_million, "cached_price_per_million");
    apply_price!(
        cache_creation_price_per_million,
        "cache_creation_price_per_million"
    );
    apply_price!(reasoning_price_per_million, "reasoning_price_per_million");

    if changed.is_empty() {
        return Ok(ModelUpdateResult {
            model: next,
            changed_fields: changed,
        });
    }

    let now = Utc::now();
    let sql = format!(
        "UPDATE provider_models \
         SET display_name = $2, context_window = $3, max_output_tokens = $4, \
             supports_streaming = $5, supports_tools = $6, supports_images = $7, \
             supports_prompt_caching = $8, supports_extended_thinking = $9, \
             supports_stream_options = $10, supports_temperature = $11, \
             max_tokens_param = $12, input_price_per_million = $13, \
             output_price_per_million = $14, cached_price_per_million = $15, \
             cache_creation_price_per_million = $16, reasoning_price_per_million = $17, \
             enabled = $18, updated_at = $19 \
         WHERE id = $1 \
         RETURNING {MODEL_COLUMNS}"
    );

    let updated: ProviderModel = sqlx::query_as(&sql)
        .bind(next.id)
        .bind(&next.display_name)
        .bind(next.context_window)
        .bind(next.max_output_tokens)
        .bind(next.supports_streaming)
        .bind(next.supports_tools)
        .bind(next.supports_images)
        .bind(next.supports_prompt_caching)
        .bind(next.supports_extended_thinking)
        .bind(next.supports_stream_options)
        .bind(next.supports_temperature)
        .bind(&next.max_tokens_param)
        .bind(next.input_price_per_million)
        .bind(next.output_price_per_million)
        .bind(next.cached_price_per_million)
        .bind(next.cache_creation_price_per_million)
        .bind(next.reasoning_price_per_million)
        .bind(next.enabled)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    Ok(ModelUpdateResult {
        model: updated,
        changed_fields: changed,
    })
}

/// Удаляет модель провайдера, если она не используется ни в одном назначении.
pub async fn delete_model(conn: &mut PgConnection, model_id: Uuid) -> Result<()> {
    let used: Option<(Uuid,)> = sqlx::query_as(
        "SELECT assignment_id FROM model_assignment_targets WHERE model_id = $1 LIMIT 1",
    )
    .bind(model_id)
    .fetch_optional(&mut *conn)
    .await?;

    if used.is_some() {
        return Err(AppError::conflict(
            "Модель используется в назначении моделей",
        ));
    }

    sqlx::query("DELETE FROM provider_models WHERE id = $1")
        .bind(model_id)
        .execute(&mut *conn)
        .await?;
    Ok(())
}

/// Возвращает модель конкретного провайдера (`404`, если модель не найдена или принадлежит другому).
pub async fn get_model(
    conn: &mut PgConnection,
    provider_id: Uuid,
    model_pk: Uuid,
) -> Result<ProviderModel> {
    let sql = format!("SELECT {MODEL_COLUMNS} FROM provider_models WHERE id = $1");
    let row: Option<ProviderModel> = sqlx::query_as(&sql)
        .bind(model_pk)
        .fetch_optional(&mut *conn)
        .await?;
    match row {
        Some(model) if model.provider_id == provider_id => Ok(model),
        _ => Err(AppError::not_found("Модель не найдена")),
    }
}

/// Возвращает список моделей провайдера, отсортированный по `model_id`.
pub async fn list_models(conn: &mut PgConnection, provider_id: Uuid) -> Result<Vec<ProviderModel>> {
    let sql = format!(
        "SELECT {MODEL_COLUMNS} FROM provider_models WHERE provider_id = $1 ORDER BY model_id ASC"
    );
    let rows: Vec<ProviderModel> = sqlx::query_as(&sql)
        .bind(provider_id)
        .fetch_all(&mut *conn)
        .await?;
    Ok(rows)
}

/// Проверяет доступность провайдера и валидность ключа через `GET .../models` и pinned HTTP-клиент.
pub async fn check_provider_connection(
    provider_type: &str,
    base_url: &str,
    api_key: &str,
    proxy_url: Option<&str>,
    extra_headers: &BTreeMap<String, String>,
    settings: &Settings,
) -> Result<ConnectionCheck> {
    let validated =
        validate_and_resolve_provider_url(base_url, settings.agent_allow_private_provider_urls)
            .await?;

    let endpoint = if provider_type == PROVIDER_TYPE_ANTHROPIC {
        anthropic_endpoint(&validated.normalized, "models")
    } else {
        format!("{}/models", validated.normalized.trim_end_matches('/'))
    };

    let timeouts = ProviderHttpTimeouts::from_settings(settings);
    let client = match build_pinned_http_client(
        &validated.host,
        &validated.addrs,
        proxy_url,
        timeouts,
    )
    .await
    {
        Ok(c) => c,
        Err(_) => {
            return Ok(connection_failure(
                provider_type,
                ProviderErrorCode::ProviderUnavailable,
            ));
        }
    };

    let headers = build_connection_headers(provider_type, api_key, extra_headers)?;
    let response = match client.get(&endpoint).headers(headers).send().await {
        Ok(resp) => resp,
        Err(err) if err.is_timeout() => {
            return Ok(connection_failure(
                provider_type,
                ProviderErrorCode::ProviderTimeout,
            ));
        }
        Err(_) => {
            return Ok(connection_failure(
                provider_type,
                ProviderErrorCode::ProviderUnavailable,
            ));
        }
    };

    let status = response.status().as_u16();
    if status != 200 {
        return Ok(connection_failure(
            provider_type,
            error_code_for_status(status),
        ));
    }

    let body: Value = match response.json().await {
        Ok(v) => v,
        Err(_) => {
            return Ok(connection_failure(
                provider_type,
                ProviderErrorCode::ProviderProtocol,
            ));
        }
    };
    if !body.get("data").is_some_and(Value::is_array) {
        return Ok(connection_failure(
            provider_type,
            ProviderErrorCode::ProviderProtocol,
        ));
    }

    tracing::info!(provider_type, "provider.connection_ok");
    Ok(ConnectionCheck {
        ok: true,
        error: None,
    })
}

fn build_connection_headers(
    provider_type: &str,
    api_key: &str,
    extra_headers: &BTreeMap<String, String>,
) -> Result<HeaderMap> {
    let mut headers = HeaderMap::new();
    if provider_type == PROVIDER_TYPE_ANTHROPIC {
        let key_val = HeaderValue::from_str(api_key)
            .map_err(|_| AppError::validation("API-ключ содержит недопустимые символы"))?;
        headers.insert(HeaderName::from_static("x-api-key"), key_val);
        headers.insert(
            HeaderName::from_static("anthropic-version"),
            HeaderValue::from_static(ANTHROPIC_VERSION),
        );
    } else {
        let auth = HeaderValue::from_str(&format!("Bearer {api_key}"))
            .map_err(|_| AppError::validation("API-ключ содержит недопустимые символы"))?;
        headers.insert(reqwest::header::AUTHORIZATION, auth);
    }

    for (raw_k, raw_v) in extra_headers {
        let key = raw_k.trim();
        let val = raw_v.trim();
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

fn connection_failure(provider_type: &str, code: ProviderErrorCode) -> ConnectionCheck {
    tracing::info!(
        provider_type,
        error = code.as_str(),
        "provider.connection_failed"
    );
    ConnectionCheck {
        ok: false,
        error: Some(code.as_str().to_string()),
    }
}

fn is_unique_violation(err: &sqlx::Error) -> bool {
    matches!(
        err,
        sqlx::Error::Database(db_err) if db_err.code().as_deref() == Some("23505")
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn extra_headers_validation_rejects_forbidden_and_crlf() {
        let ok = validate_extra_headers(&BTreeMap::from([(
            "X-Custom-Org".to_string(),
            "acme".to_string(),
        )]))
        .unwrap();
        assert_eq!(ok.get("X-Custom-Org").map(String::as_str), Some("acme"));

        for forbidden in FORBIDDEN_PROVIDER_HEADERS {
            let map = BTreeMap::from([(forbidden.to_uppercase(), "bad".to_string())]);
            assert!(
                validate_extra_headers(&map).is_err(),
                "expected {forbidden} to be rejected"
            );
        }

        let crlf_val = BTreeMap::from([("X-Test".to_string(), "a\r\nb".to_string())]);
        assert!(validate_extra_headers(&crlf_val).is_err());

        let bad_key = BTreeMap::from([("Bad Key".to_string(), "v".to_string())]);
        assert!(validate_extra_headers(&bad_key).is_err());
    }

    #[test]
    fn provider_crypto_v2_and_legacy_v1_fallback_and_proxy_aad() {
        let key = CryptoKeyring::generate_key_b64();
        let ring = CryptoKeyring::from_raw(Some(&format!("k1:{key}")), None).unwrap();
        let ws = Uuid::new_v4();
        let pid = Uuid::new_v4();
        let now = Utc::now();

        let v2_key = ring
            .encrypt("sk-live-secret-9999", &provider_v2_aad(ws, pid))
            .unwrap();
        let v2_proxy = ring
            .encrypt(
                "socks5://user:pass@proxy.local:1080",
                &provider_proxy_v2_aad(ws, pid),
            )
            .unwrap();

        let provider = ModelProvider {
            id: pid,
            workspace_id: ws,
            name: "test".to_string(),
            provider_type: "openai_compatible".to_string(),
            base_url: "https://api.example.com/v1".to_string(),
            encrypted_key: v2_key,
            key_mask: mask_secret("sk-live-secret-9999"),
            encrypted_proxy_url: Some(v2_proxy),
            proxy_url_mask: Some(mask_proxy_url("socks5://user:pass@proxy.local:1080")),
            extra_headers: BTreeMap::new(),
            enabled: true,
            created_at: now,
            updated_at: now,
        };

        assert_eq!(
            provider_api_key(&ring, &provider).unwrap(),
            "sk-live-secret-9999"
        );
        assert_eq!(
            provider_proxy_url(&ring, &provider).unwrap().as_deref(),
            Some("socks5://user:pass@proxy.local:1080")
        );

        // Проверяем legacy v1 AAD fallback.
        let legacy_ct = ring
            .encrypt("sk-legacy-1234", &provider_legacy_v1_aad(pid))
            .unwrap();
        let parts: Vec<&str> = legacy_ct.split('.').collect();
        let v1_envelope = format!("v1.{}.{}.{}.{}", parts[2], parts[3], parts[4], parts[5]);
        let mut legacy_provider = provider.clone();
        legacy_provider.encrypted_key = v1_envelope;
        assert_eq!(
            provider_api_key(&ring, &legacy_provider).unwrap(),
            "sk-legacy-1234"
        );

        // Секреты не попадают в сериализацию и Debug.
        let serialized = serde_json::to_string(&provider).unwrap();
        assert!(!serialized.contains("encrypted_key"));
        assert!(!serialized.contains("encrypted_proxy_url"));
        let dbg = format!("{provider:?}");
        assert!(!dbg.contains("sk-live-secret"));
    }

    #[test]
    fn anthropic_endpoint_normalizes_v1_suffix() {
        assert_eq!(
            anthropic_endpoint("https://api.anthropic.com", "messages"),
            "https://api.anthropic.com/v1/messages"
        );
        assert_eq!(
            anthropic_endpoint("https://api.anthropic.com/v1/", "/messages"),
            "https://api.anthropic.com/v1/messages"
        );
        assert_eq!(
            anthropic_endpoint("https://gateway.example.com/anthropic/v1", "models"),
            "https://gateway.example.com/anthropic/v1/models"
        );
    }

    #[tokio::test]
    async fn validate_provider_urls_dns_enforces_ssrf_for_base_and_proxy() {
        assert!(
            validate_provider_urls_dns(
                Some("https://1.1.1.1/v1"),
                Some("socks5://127.0.0.1:1080"),
                false,
            )
            .await
            .is_ok()
        );
        assert!(
            validate_provider_urls_dns(Some("https://127.0.0.1/v1"), None, false)
                .await
                .is_err()
        );
        assert!(
            validate_provider_urls_dns(
                Some("https://1.1.1.1/v1"),
                Some("http://169.254.169.254:80"),
                false,
            )
            .await
            .is_err()
        );
        assert!(
            validate_provider_urls_dns(None, Some("   "), false)
                .await
                .is_ok()
        );
    }
}
