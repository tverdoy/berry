//! Маршруты провайдеров LLM, моделей, проверки подключения и назначений моделей.

use std::collections::BTreeMap;

use axum::extract::State;
use axum::routing::{get, patch, post};
use axum::{Json, Router};
use berry_agent::{
    CreateModelInput, CreateProviderInput, EVENT_MODEL_ASSIGNMENT_UPDATED, EVENT_PROVIDER_CREATED,
    EVENT_PROVIDER_DELETED, EVENT_PROVIDER_MODEL_CREATED, EVENT_PROVIDER_MODEL_DELETED,
    EVENT_PROVIDER_MODEL_UPDATED, EVENT_PROVIDER_UPDATED, ModelProvider, ProviderModel,
    SCOPE_PROJECT, SCOPE_WORKSPACE, UpdateModelInput, UpdateProviderInput,
    check_provider_connection, create_model, create_provider, delete_model, delete_provider,
    find_assignment, get_assignment, get_model, get_provider, list_chain, list_models,
    list_providers, provider_api_key, provider_proxy_url, replace_chain, update_model,
    update_provider, validate_provider_urls_dns,
};
use berry_core::AppError;
use berry_events::{PublishInput, publish_event};
use berry_identity::{Action, AuthActor, policy::authorize};
use chrono::{DateTime, Utc};
use http::{HeaderMap, StatusCode};
use rust_decimal::Decimal;
use rust_decimal::prelude::ToPrimitive;
use serde::{Deserialize, Serialize};
use serde_json::json;
use sqlx::PgConnection;
use uuid::Uuid;

use crate::extractors::{
    ApiJson, ApiPath, ApiResult, Authenticated, deserialize_double_option, require_csrf,
    with_actor_context,
};
use crate::state::AppState;

/// Подроутер провайдеров, моделей и назначений workspace/project.
pub fn router() -> Router<AppState> {
    Router::new()
        .route(
            "/workspaces/{workspace_id}/providers",
            get(list_providers_handler).post(create_provider_handler),
        )
        .route(
            "/workspaces/{workspace_id}/providers/{provider_id}",
            get(get_provider_handler)
                .patch(update_provider_handler)
                .delete(delete_provider_handler),
        )
        .route(
            "/workspaces/{workspace_id}/providers/{provider_id}/models",
            get(list_models_handler).post(create_model_handler),
        )
        .route(
            "/workspaces/{workspace_id}/providers/{provider_id}/models/{model_pk}",
            patch(update_model_handler).delete(delete_model_handler),
        )
        .route(
            "/workspaces/{workspace_id}/providers/{provider_id}/check",
            post(check_provider_handler),
        )
        .route(
            "/workspaces/{workspace_id}/model-assignments",
            get(get_workspace_assignment_handler).put(set_workspace_assignment_handler),
        )
        .route(
            "/workspaces/{workspace_id}/projects/{project_id}/model-assignments",
            get(get_project_assignment_handler).put(set_project_assignment_handler),
        )
}

fn default_true() -> bool {
    true
}

fn default_max_tokens_param() -> String {
    "max_tokens".to_string()
}

fn default_currency() -> String {
    "USD".to_string()
}

#[derive(Debug, Deserialize)]
struct ProviderCreateRequest {
    name: String,
    #[serde(rename = "type")]
    provider_type: String,
    base_url: String,
    api_key: String,
    #[serde(default)]
    proxy_url: Option<String>,
    #[serde(default = "default_true")]
    enabled: bool,
    #[serde(default)]
    extra_headers: BTreeMap<String, String>,
}

#[derive(Debug, Deserialize)]
struct ProviderUpdateRequest {
    #[serde(default)]
    name: Option<String>,
    #[serde(rename = "type", default)]
    provider_type: Option<String>,
    #[serde(default)]
    base_url: Option<String>,
    #[serde(default)]
    api_key: Option<String>,
    #[serde(default, deserialize_with = "deserialize_double_option")]
    proxy_url: Option<Option<String>>,
    #[serde(default)]
    enabled: Option<bool>,
    #[serde(default)]
    extra_headers: Option<BTreeMap<String, String>>,
}

#[derive(Debug, Serialize)]
struct ProviderResponse {
    id: Uuid,
    workspace_id: Uuid,
    name: String,
    #[serde(rename = "type")]
    provider_type: String,
    base_url: String,
    key_mask: String,
    proxy_url_mask: Option<String>,
    extra_headers: BTreeMap<String, String>,
    enabled: bool,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
}

impl From<ModelProvider> for ProviderResponse {
    fn from(p: ModelProvider) -> Self {
        Self {
            id: p.id,
            workspace_id: p.workspace_id,
            name: p.name,
            provider_type: p.provider_type,
            base_url: p.base_url,
            key_mask: p.key_mask,
            proxy_url_mask: p.proxy_url_mask,
            extra_headers: p.extra_headers,
            enabled: p.enabled,
            created_at: p.created_at,
            updated_at: p.updated_at,
        }
    }
}

#[derive(Debug, Deserialize)]
struct ModelCreateRequest {
    model_id: String,
    display_name: String,
    context_window: i32,
    max_output_tokens: i32,
    #[serde(default = "default_true")]
    supports_streaming: bool,
    #[serde(default)]
    supports_tools: bool,
    #[serde(default)]
    supports_images: bool,
    #[serde(default)]
    supports_prompt_caching: bool,
    #[serde(default)]
    supports_extended_thinking: bool,
    #[serde(default = "default_true")]
    supports_stream_options: bool,
    #[serde(default = "default_true")]
    supports_temperature: bool,
    #[serde(default = "default_max_tokens_param")]
    max_tokens_param: String,
    #[serde(default)]
    input_price_per_million: Option<Decimal>,
    #[serde(default)]
    output_price_per_million: Option<Decimal>,
    #[serde(default)]
    cached_price_per_million: Option<Decimal>,
    #[serde(default)]
    cache_creation_price_per_million: Option<Decimal>,
    #[serde(default)]
    reasoning_price_per_million: Option<Decimal>,
    #[serde(default = "default_currency")]
    currency: String,
    #[serde(default = "default_true")]
    enabled: bool,
}

#[derive(Debug, Deserialize)]
struct ModelUpdateRequest {
    #[serde(default)]
    display_name: Option<String>,
    #[serde(default)]
    context_window: Option<i32>,
    #[serde(default)]
    max_output_tokens: Option<i32>,
    #[serde(default)]
    supports_streaming: Option<bool>,
    #[serde(default)]
    supports_tools: Option<bool>,
    #[serde(default)]
    supports_images: Option<bool>,
    #[serde(default)]
    supports_prompt_caching: Option<bool>,
    #[serde(default)]
    supports_extended_thinking: Option<bool>,
    #[serde(default)]
    supports_stream_options: Option<bool>,
    #[serde(default)]
    supports_temperature: Option<bool>,
    #[serde(default)]
    max_tokens_param: Option<String>,
    #[serde(default)]
    input_price_per_million: Option<Decimal>,
    #[serde(default)]
    output_price_per_million: Option<Decimal>,
    #[serde(default)]
    cached_price_per_million: Option<Decimal>,
    #[serde(default)]
    cache_creation_price_per_million: Option<Decimal>,
    #[serde(default)]
    reasoning_price_per_million: Option<Decimal>,
    #[serde(default)]
    enabled: Option<bool>,
}

#[derive(Debug, Serialize)]
struct ModelResponse {
    id: Uuid,
    provider_id: Uuid,
    model_id: String,
    display_name: String,
    supports_streaming: bool,
    supports_tools: bool,
    supports_images: bool,
    supports_prompt_caching: bool,
    supports_extended_thinking: bool,
    supports_stream_options: bool,
    supports_temperature: bool,
    max_tokens_param: String,
    context_window: i32,
    max_output_tokens: i32,
    input_price_per_million: Option<f64>,
    output_price_per_million: Option<f64>,
    cached_price_per_million: Option<f64>,
    cache_creation_price_per_million: Option<f64>,
    reasoning_price_per_million: Option<f64>,
    currency: String,
    enabled: bool,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
}

impl From<ProviderModel> for ModelResponse {
    fn from(m: ProviderModel) -> Self {
        Self {
            id: m.id,
            provider_id: m.provider_id,
            model_id: m.model_id,
            display_name: m.display_name,
            supports_streaming: m.supports_streaming,
            supports_tools: m.supports_tools,
            supports_images: m.supports_images,
            supports_prompt_caching: m.supports_prompt_caching,
            supports_extended_thinking: m.supports_extended_thinking,
            supports_stream_options: m.supports_stream_options,
            supports_temperature: m.supports_temperature,
            max_tokens_param: m.max_tokens_param,
            context_window: m.context_window,
            max_output_tokens: m.max_output_tokens,
            input_price_per_million: m.input_price_per_million.and_then(|d| d.to_f64()),
            output_price_per_million: m.output_price_per_million.and_then(|d| d.to_f64()),
            cached_price_per_million: m.cached_price_per_million.and_then(|d| d.to_f64()),
            cache_creation_price_per_million: m
                .cache_creation_price_per_million
                .and_then(|d| d.to_f64()),
            reasoning_price_per_million: m.reasoning_price_per_million.and_then(|d| d.to_f64()),
            currency: m.currency,
            enabled: m.enabled,
            created_at: m.created_at,
            updated_at: m.updated_at,
        }
    }
}

#[derive(Debug, Deserialize)]
struct AssignmentRequest {
    model_ids: Vec<Uuid>,
}

#[derive(Debug, Serialize)]
struct AssignmentResponse {
    scope: &'static str,
    project_id: Option<Uuid>,
    model_ids: Vec<Uuid>,
    effective_model_ids: Vec<Uuid>,
}

#[derive(Debug, Serialize)]
struct ConnectionCheckResponse {
    ok: bool,
    error: Option<String>,
}

async fn build_assignment_response(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Option<Uuid>,
) -> berry_core::Result<AssignmentResponse> {
    let own = find_assignment(conn, workspace_id, project_id, None).await?;
    let effective = get_assignment(conn, workspace_id, project_id, None, &[]).await?;
    let own_ids = match own {
        Some(a) => list_chain(conn, a.id)
            .await?
            .into_iter()
            .map(|m| m.id)
            .collect(),
        None => Vec::new(),
    };
    let effective_ids = match effective {
        Some(a) => list_chain(conn, a.id)
            .await?
            .into_iter()
            .map(|m| m.id)
            .collect(),
        None => Vec::new(),
    };
    Ok(AssignmentResponse {
        scope: if project_id.is_some() {
            SCOPE_PROJECT
        } else {
            SCOPE_WORKSPACE
        },
        project_id,
        model_ids: own_ids,
        effective_model_ids: effective_ids,
    })
}

async fn publish_assignment_change(
    conn: &mut PgConnection,
    actor: &AuthActor,
    workspace_id: Uuid,
    project_id: Option<Uuid>,
    assignment_id: Uuid,
    previous_model_ids: &[Uuid],
    new_model_ids: &[Uuid],
) -> berry_core::Result<()> {
    let mut input = PublishInput::new(
        EVENT_MODEL_ASSIGNMENT_UPDATED,
        format!("model_assignment:{assignment_id}:updated:{}", Uuid::new_v4()),
        json!({
            "entity_type": "model_assignment",
            "entity_id": assignment_id.to_string(),
            "scope": if project_id.is_some() { SCOPE_PROJECT } else { SCOPE_WORKSPACE },
            "project_id": project_id.map(|id| id.to_string()),
            "previous_model_ids": previous_model_ids.iter().map(Uuid::to_string).collect::<Vec<_>>(),
            "new_model_ids": new_model_ids.iter().map(Uuid::to_string).collect::<Vec<_>>(),
        }),
    )
    .with_workspace_id(workspace_id)
    .with_actor(actor.to_core_actor());
    if let Some(pid) = project_id {
        input = input.with_project_id(pid);
    }
    let _ = publish_event(conn, &input).await?;
    Ok(())
}

async fn list_providers_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(workspace_id): ApiPath<Uuid>,
) -> ApiResult<Json<Vec<ProviderResponse>>> {
    let rows = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::ProviderRead,
            None,
        )
        .await?;
        list_providers(&mut conn, workspace_id).await
    })
    .await?;
    Ok(Json(rows.into_iter().map(ProviderResponse::from).collect()))
}

async fn create_provider_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(workspace_id): ApiPath<Uuid>,
    ApiJson(payload): ApiJson<ProviderCreateRequest>,
) -> ApiResult<(StatusCode, Json<ProviderResponse>)> {
    require_csrf(&actor, &headers)?;
    let keyring = state.settings.keyring()?;
    // Предварительная авторизация и DNS/SSRF-проверка base_url/proxy_url строго ДО `pool.begin()`.
    with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::ProviderManage,
            None,
        )
        .await?;
        Ok::<(), AppError>(())
    })
    .await?;
    validate_provider_urls_dns(
        Some(&payload.base_url),
        payload.proxy_url.as_deref(),
        state.settings.agent_allow_private_provider_urls,
    )
    .await?;
    let provider = with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::ProviderManage,
            None,
        )
        .await?;
        let created = create_provider(
            &mut tx,
            &keyring,
            &state.settings,
            CreateProviderInput {
                workspace_id,
                name: payload.name,
                provider_type: payload.provider_type,
                base_url: payload.base_url,
                api_key: payload.api_key,
                proxy_url: payload.proxy_url,
                enabled: payload.enabled,
                extra_headers: payload.extra_headers,
            },
        )
        .await?;
        let ev = PublishInput::new(
            EVENT_PROVIDER_CREATED,
            format!("provider:{}:created", created.id),
            json!({
                "entity_type": "provider",
                "entity_id": created.id.to_string(),
                "name": created.name,
                "type": created.provider_type,
                "base_url": created.base_url,
                "enabled": created.enabled,
                "has_proxy": created.encrypted_proxy_url.is_some(),
            }),
        )
        .with_workspace_id(workspace_id)
        .with_actor(actor.to_core_actor());
        let _ = publish_event(&mut tx, &ev).await?;
        tx.commit().await?;
        Ok::<_, AppError>(created)
    })
    .await?;
    Ok((StatusCode::CREATED, Json(ProviderResponse::from(provider))))
}

async fn get_provider_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath((workspace_id, provider_id)): ApiPath<(Uuid, Uuid)>,
) -> ApiResult<Json<ProviderResponse>> {
    let provider = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::ProviderRead,
            None,
        )
        .await?;
        get_provider(&mut conn, workspace_id, provider_id).await
    })
    .await?;
    Ok(Json(ProviderResponse::from(provider)))
}

async fn update_provider_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, provider_id)): ApiPath<(Uuid, Uuid)>,
    ApiJson(payload): ApiJson<ProviderUpdateRequest>,
) -> ApiResult<Json<ProviderResponse>> {
    require_csrf(&actor, &headers)?;
    let keyring = state.settings.keyring()?;
    // Предварительная авторизация и DNS/SSRF-проверка обновляемых URL строго ДО `pool.begin()`.
    with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::ProviderManage,
            None,
        )
        .await?;
        Ok::<(), AppError>(())
    })
    .await?;
    let proxy_for_dns = payload.proxy_url.as_ref().and_then(|opt| opt.as_deref());
    validate_provider_urls_dns(
        payload.base_url.as_deref(),
        proxy_for_dns,
        state.settings.agent_allow_private_provider_urls,
    )
    .await?;
    let updated = with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::ProviderManage,
            None,
        )
        .await?;
        let existing = get_provider(&mut tx, workspace_id, provider_id).await?;
        let res = update_provider(
            &mut tx,
            &keyring,
            &state.settings,
            &existing,
            UpdateProviderInput {
                name: payload.name,
                provider_type: payload.provider_type,
                base_url: payload.base_url,
                api_key: payload.api_key,
                proxy_url: payload.proxy_url,
                enabled: payload.enabled,
                extra_headers: payload.extra_headers,
            },
        )
        .await?;
        if !res.changed_fields.is_empty() {
            let ev = PublishInput::new(
                EVENT_PROVIDER_UPDATED,
                format!("provider:{}:updated:{}", res.provider.id, Uuid::new_v4()),
                json!({
                    "entity_type": "provider",
                    "entity_id": res.provider.id.to_string(),
                    "name": res.provider.name,
                    "type": res.provider.provider_type,
                    "base_url": res.provider.base_url,
                    "enabled": res.provider.enabled,
                    "has_proxy": res.provider.encrypted_proxy_url.is_some(),
                    "changed_fields": res.changed_fields,
                }),
            )
            .with_workspace_id(workspace_id)
            .with_actor(actor.to_core_actor());
            let _ = publish_event(&mut tx, &ev).await?;
        }
        tx.commit().await?;
        Ok::<_, AppError>(res.provider)
    })
    .await?;
    Ok(Json(ProviderResponse::from(updated)))
}

async fn delete_provider_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, provider_id)): ApiPath<(Uuid, Uuid)>,
) -> ApiResult<StatusCode> {
    require_csrf(&actor, &headers)?;
    with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::ProviderManage,
            None,
        )
        .await?;
        let existing = get_provider(&mut tx, workspace_id, provider_id).await?;
        // delete_provider проверяет использование в любых model_assignment_targets (включая scope = role).
        delete_provider(&mut tx, existing.id).await?;
        let ev = PublishInput::new(
            EVENT_PROVIDER_DELETED,
            format!("provider:{}:deleted", existing.id),
            json!({
                "entity_type": "provider",
                "entity_id": existing.id.to_string(),
                "name": existing.name,
            }),
        )
        .with_workspace_id(workspace_id)
        .with_actor(actor.to_core_actor());
        let _ = publish_event(&mut tx, &ev).await?;
        tx.commit().await?;
        Ok::<(), AppError>(())
    })
    .await?;
    Ok(StatusCode::NO_CONTENT)
}

async fn list_models_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath((workspace_id, provider_id)): ApiPath<(Uuid, Uuid)>,
) -> ApiResult<Json<Vec<ModelResponse>>> {
    let rows = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::ProviderRead,
            None,
        )
        .await?;
        let provider = get_provider(&mut conn, workspace_id, provider_id).await?;
        list_models(&mut conn, provider.id).await
    })
    .await?;
    Ok(Json(rows.into_iter().map(ModelResponse::from).collect()))
}

async fn create_model_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, provider_id)): ApiPath<(Uuid, Uuid)>,
    ApiJson(payload): ApiJson<ModelCreateRequest>,
) -> ApiResult<(StatusCode, Json<ModelResponse>)> {
    require_csrf(&actor, &headers)?;
    let model = with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::ProviderManage,
            None,
        )
        .await?;
        let provider = get_provider(&mut tx, workspace_id, provider_id).await?;
        let created = create_model(
            &mut tx,
            provider.id,
            CreateModelInput {
                model_id: payload.model_id,
                display_name: payload.display_name,
                context_window: payload.context_window,
                max_output_tokens: payload.max_output_tokens,
                supports_streaming: payload.supports_streaming,
                supports_tools: payload.supports_tools,
                supports_images: payload.supports_images,
                supports_prompt_caching: payload.supports_prompt_caching,
                supports_extended_thinking: payload.supports_extended_thinking,
                supports_stream_options: payload.supports_stream_options,
                supports_temperature: payload.supports_temperature,
                max_tokens_param: payload.max_tokens_param,
                input_price_per_million: payload.input_price_per_million,
                output_price_per_million: payload.output_price_per_million,
                cached_price_per_million: payload.cached_price_per_million,
                cache_creation_price_per_million: payload.cache_creation_price_per_million,
                reasoning_price_per_million: payload.reasoning_price_per_million,
                currency: payload.currency,
                enabled: payload.enabled,
            },
        )
        .await?;
        let ev = PublishInput::new(
            EVENT_PROVIDER_MODEL_CREATED,
            format!("provider_model:{}:created", created.id),
            json!({
                "entity_type": "provider_model",
                "entity_id": created.id.to_string(),
                "provider_id": provider.id.to_string(),
                "model_id": created.model_id,
                "display_name": created.display_name,
                "supports_streaming": created.supports_streaming,
                "supports_tools": created.supports_tools,
                "supports_images": created.supports_images,
                "supports_prompt_caching": created.supports_prompt_caching,
                "context_window": created.context_window,
                "max_output_tokens": created.max_output_tokens,
                "currency": created.currency,
                "enabled": created.enabled,
            }),
        )
        .with_workspace_id(workspace_id)
        .with_actor(actor.to_core_actor());
        let _ = publish_event(&mut tx, &ev).await?;
        tx.commit().await?;
        Ok::<_, AppError>(created)
    })
    .await?;
    Ok((StatusCode::CREATED, Json(ModelResponse::from(model))))
}

async fn update_model_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, provider_id, model_pk)): ApiPath<(Uuid, Uuid, Uuid)>,
    ApiJson(payload): ApiJson<ModelUpdateRequest>,
) -> ApiResult<Json<ModelResponse>> {
    require_csrf(&actor, &headers)?;
    let model = with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::ProviderManage,
            None,
        )
        .await?;
        let provider = get_provider(&mut tx, workspace_id, provider_id).await?;
        let existing = get_model(&mut tx, provider.id, model_pk).await?;
        let res = update_model(
            &mut tx,
            &existing,
            UpdateModelInput {
                display_name: payload.display_name,
                context_window: payload.context_window,
                max_output_tokens: payload.max_output_tokens,
                supports_streaming: payload.supports_streaming,
                supports_tools: payload.supports_tools,
                supports_images: payload.supports_images,
                supports_prompt_caching: payload.supports_prompt_caching,
                supports_extended_thinking: payload.supports_extended_thinking,
                supports_stream_options: payload.supports_stream_options,
                supports_temperature: payload.supports_temperature,
                max_tokens_param: payload.max_tokens_param,
                input_price_per_million: payload.input_price_per_million,
                output_price_per_million: payload.output_price_per_million,
                cached_price_per_million: payload.cached_price_per_million,
                cache_creation_price_per_million: payload.cache_creation_price_per_million,
                reasoning_price_per_million: payload.reasoning_price_per_million,
                enabled: payload.enabled,
            },
        )
        .await?;
        if !res.changed_fields.is_empty() {
            let ev = PublishInput::new(
                EVENT_PROVIDER_MODEL_UPDATED,
                format!("provider_model:{}:updated:{}", res.model.id, Uuid::new_v4()),
                json!({
                    "entity_type": "provider_model",
                    "entity_id": res.model.id.to_string(),
                    "provider_id": provider.id.to_string(),
                    "model_id": res.model.model_id,
                    "enabled": res.model.enabled,
                    "changed_fields": res.changed_fields,
                }),
            )
            .with_workspace_id(workspace_id)
            .with_actor(actor.to_core_actor());
            let _ = publish_event(&mut tx, &ev).await?;
        }
        tx.commit().await?;
        Ok::<_, AppError>(res.model)
    })
    .await?;
    Ok(Json(ModelResponse::from(model)))
}

async fn delete_model_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, provider_id, model_pk)): ApiPath<(Uuid, Uuid, Uuid)>,
) -> ApiResult<StatusCode> {
    require_csrf(&actor, &headers)?;
    with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::ProviderManage,
            None,
        )
        .await?;
        let provider = get_provider(&mut tx, workspace_id, provider_id).await?;
        let model = get_model(&mut tx, provider.id, model_pk).await?;
        delete_model(&mut tx, model.id).await?;
        let ev = PublishInput::new(
            EVENT_PROVIDER_MODEL_DELETED,
            format!("provider_model:{}:deleted", model.id),
            json!({
                "entity_type": "provider_model",
                "entity_id": model.id.to_string(),
                "provider_id": provider.id.to_string(),
                "model_id": model.model_id,
            }),
        )
        .with_workspace_id(workspace_id)
        .with_actor(actor.to_core_actor());
        let _ = publish_event(&mut tx, &ev).await?;
        tx.commit().await?;
        Ok::<(), AppError>(())
    })
    .await?;
    Ok(StatusCode::NO_CONTENT)
}

async fn check_provider_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, provider_id)): ApiPath<(Uuid, Uuid)>,
) -> ApiResult<Json<ConnectionCheckResponse>> {
    require_csrf(&actor, &headers)?;
    let keyring = state.settings.keyring()?;

    // Чтение провайдера в короткой DB-сессии: внешний HTTP I/O выполняется строго вне транзакции БД.
    let (provider_type, base_url, api_key, proxy_url, extra_headers) =
        with_actor_context(&actor, Some(workspace_id), async {
            let mut conn = state.db.pool().acquire().await?;
            let _ = authorize(
                state.db.pool(),
                &mut conn,
                &actor,
                workspace_id,
                Action::ProviderManage,
                None,
            )
            .await?;
            let provider = get_provider(&mut conn, workspace_id, provider_id).await?;
            let api_key = provider_api_key(&keyring, &provider)?;
            let proxy_url = provider_proxy_url(&keyring, &provider)?;
            Ok::<_, AppError>((
                provider.provider_type,
                provider.base_url,
                api_key,
                proxy_url,
                provider.extra_headers,
            ))
        })
        .await?;

    let result = check_provider_connection(
        &provider_type,
        &base_url,
        &api_key,
        proxy_url.as_deref(),
        &extra_headers,
        &state.settings,
    )
    .await?;

    Ok(Json(ConnectionCheckResponse {
        ok: result.ok,
        error: result.error,
    }))
}

async fn get_workspace_assignment_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(workspace_id): ApiPath<Uuid>,
) -> ApiResult<Json<AssignmentResponse>> {
    let resp = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::ProviderRead,
            None,
        )
        .await?;
        build_assignment_response(&mut conn, workspace_id, None).await
    })
    .await?;
    Ok(Json(resp))
}

async fn set_workspace_assignment_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(workspace_id): ApiPath<Uuid>,
    ApiJson(payload): ApiJson<AssignmentRequest>,
) -> ApiResult<Json<AssignmentResponse>> {
    require_csrf(&actor, &headers)?;
    let resp = with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::ProviderManage,
            None,
        )
        .await?;
        let change = replace_chain(&mut tx, workspace_id, None, &payload.model_ids, None).await?;
        publish_assignment_change(
            &mut tx,
            &actor,
            workspace_id,
            None,
            change.assignment.id,
            &change.previous_model_ids,
            &change.new_model_ids,
        )
        .await?;
        let out = build_assignment_response(&mut tx, workspace_id, None).await?;
        tx.commit().await?;
        Ok::<_, AppError>(out)
    })
    .await?;
    Ok(Json(resp))
}

async fn get_project_assignment_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath((workspace_id, project_id)): ApiPath<(Uuid, Uuid)>,
) -> ApiResult<Json<AssignmentResponse>> {
    let resp = with_actor_context(&actor, Some(workspace_id), async {
        let mut conn = state.db.pool().acquire().await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::ProviderRead,
            Some(project_id),
        )
        .await?;
        build_assignment_response(&mut conn, workspace_id, Some(project_id)).await
    })
    .await?;
    Ok(Json(resp))
}

async fn set_project_assignment_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((workspace_id, project_id)): ApiPath<(Uuid, Uuid)>,
    ApiJson(payload): ApiJson<AssignmentRequest>,
) -> ApiResult<Json<AssignmentResponse>> {
    require_csrf(&actor, &headers)?;
    let resp = with_actor_context(&actor, Some(workspace_id), async {
        let mut tx = state.db.pool().begin().await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::ProviderManage,
            Some(project_id),
        )
        .await?;
        let change = replace_chain(
            &mut tx,
            workspace_id,
            Some(project_id),
            &payload.model_ids,
            None,
        )
        .await?;
        publish_assignment_change(
            &mut tx,
            &actor,
            workspace_id,
            Some(project_id),
            change.assignment.id,
            &change.previous_model_ids,
            &change.new_model_ids,
        )
        .await?;
        let out = build_assignment_response(&mut tx, workspace_id, Some(project_id)).await?;
        tx.commit().await?;
        Ok::<_, AppError>(out)
    })
    .await?;
    Ok(Json(resp))
}
