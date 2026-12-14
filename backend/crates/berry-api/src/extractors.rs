//! Экстракторы Axum, единый JSON-конверт ошибок, аутентификация, CSRF и cookie-хелперы.

use std::future::Future;
use std::net::SocketAddr;

use axum::Json;
use axum::extract::rejection::{JsonRejection, PathRejection, QueryRejection};
use axum::extract::{FromRef, FromRequest, FromRequestParts, Path, Query, Request};
use axum::response::{IntoResponse, Response};
use axum_extra::extract::CookieJar;
use berry_core::{AppError, RequestContext, Result, Settings, current_context, with_context};
use berry_identity::{AuthActor, authenticate_pat, authenticate_session, verify_csrf};
use http::header::{AUTHORIZATION, CONTENT_TYPE, SET_COOKIE};
use http::request::Parts;
use http::{HeaderMap, HeaderValue};
use serde::de::DeserializeOwned;
use serde_json::json;
use uuid::Uuid;

use crate::state::AppState;

/// Заголовок CSRF-токена, передаваемый браузерным клиентом в изменяющих запросах.
pub const CSRF_HEADER: &str = "x-csrf-token";

/// Обёртка над [`AppError`], формирующая единый JSON-конверт `{"error": ...}` с `correlation_id`.
#[derive(Debug)]
pub struct ApiError(pub AppError);

/// Псевдоним результата HTTP-обработчиков `berry-api`.
pub type ApiResult<T> = std::result::Result<T, ApiError>;

impl From<AppError> for ApiError {
    fn from(err: AppError) -> Self {
        Self(err)
    }
}

impl From<sqlx::Error> for ApiError {
    fn from(err: sqlx::Error) -> Self {
        Self(AppError::from(err))
    }
}

impl From<serde_json::Error> for ApiError {
    fn from(err: serde_json::Error) -> Self {
        Self(AppError::from(err))
    }
}

impl IntoResponse for ApiError {
    fn into_response(self) -> Response {
        let status = self.0.status;
        let envelope = self.0.to_envelope(None);
        let body = serde_json::to_vec(&envelope).unwrap_or_else(|_| {
            b"{\"error\":{\"code\":\"internal_error\",\"message\":\"Serialization error\",\"details\":{},\"correlation_id\":null}}".to_vec()
        });
        (
            status,
            [(CONTENT_TYPE, HeaderValue::from_static("application/json"))],
            body,
        )
            .into_response()
    }
}

fn validation_rejection(loc: &str, kind: &str, message: impl Into<String>) -> ApiError {
    let msg = message.into();
    ApiError(
        AppError::validation("Некорректные данные запроса").with_details(json!({
            "errors": [{
                "loc": [loc],
                "msg": msg,
                "type": kind,
            }]
        })),
    )
}

/// Экстрактор JSON-тела, преобразующий ошибки Axum в HTTP 400 `validation_error` JSON-конверт.
#[derive(Debug, Clone, Copy, Default)]
pub struct ApiJson<T>(pub T);

impl<S, T> FromRequest<S> for ApiJson<T>
where
    T: DeserializeOwned,
    S: Send + Sync,
{
    type Rejection = ApiError;

    async fn from_request(req: Request, state: &S) -> std::result::Result<Self, Self::Rejection> {
        match Json::<T>::from_request(req, state).await {
            Ok(Json(value)) => Ok(Self(value)),
            Err(rejection) => {
                let kind = match &rejection {
                    JsonRejection::JsonDataError(_) => "json_data_error",
                    JsonRejection::JsonSyntaxError(_) => "json_syntax_error",
                    JsonRejection::MissingJsonContentType(_) => "missing_content_type",
                    JsonRejection::BytesRejection(_) => "body_read_error",
                    _ => "json_invalid",
                };
                Err(validation_rejection("body", kind, rejection.body_text()))
            }
        }
    }
}

/// Экстрактор query-параметров, возвращающий HTTP 400 `validation_error` JSON-конверт.
#[derive(Debug, Clone, Copy, Default)]
pub struct ApiQuery<T>(pub T);

impl<S, T> FromRequestParts<S> for ApiQuery<T>
where
    T: DeserializeOwned,
    S: Send + Sync,
{
    type Rejection = ApiError;

    async fn from_request_parts(
        parts: &mut Parts,
        state: &S,
    ) -> std::result::Result<Self, Self::Rejection> {
        match Query::<T>::from_request_parts(parts, state).await {
            Ok(Query(value)) => Ok(Self(value)),
            Err(rejection) => {
                let kind = match &rejection {
                    QueryRejection::FailedToDeserializeQueryString(_) => "query_invalid",
                    _ => "query_error",
                };
                Err(validation_rejection("query", kind, rejection.body_text()))
            }
        }
    }
}

/// Экстрактор path-параметров, возвращающий HTTP 400 `validation_error` JSON-конверт.
#[derive(Debug, Clone, Copy, Default)]
pub struct ApiPath<T>(pub T);

impl<S, T> FromRequestParts<S> for ApiPath<T>
where
    T: DeserializeOwned + Send,
    S: Send + Sync,
{
    type Rejection = ApiError;

    async fn from_request_parts(
        parts: &mut Parts,
        state: &S,
    ) -> std::result::Result<Self, Self::Rejection> {
        match Path::<T>::from_request_parts(parts, state).await {
            Ok(Path(value)) => Ok(Self(value)),
            Err(rejection) => {
                let kind = match &rejection {
                    PathRejection::FailedToDeserializePathParams(_) => "path_invalid",
                    PathRejection::MissingPathParams(_) => "path_missing",
                    _ => "path_error",
                };
                Err(validation_rejection("path", kind, rejection.body_text()))
            }
        }
    }
}

/// Аутентифицированный субъект запроса (PAT из `Authorization: Bearer` или cookie-сессия).
#[derive(Debug, Clone)]
pub struct Authenticated(pub AuthActor);

/// Опциональный сетевой адрес клиента (корректно работает и без `ConnectInfo` в unit-тестах).
#[derive(Debug, Clone, Copy, Default)]
pub struct PeerAddr(pub Option<SocketAddr>);

impl<S> FromRequestParts<S> for PeerAddr
where
    S: Send + Sync,
{
    type Rejection = std::convert::Infallible;

    async fn from_request_parts(
        parts: &mut Parts,
        _state: &S,
    ) -> std::result::Result<Self, Self::Rejection> {
        let addr = parts
            .extensions
            .get::<axum::extract::ConnectInfo<SocketAddr>>()
            .map(|ci| ci.0);
        Ok(Self(addr))
    }
}

impl<S> FromRequestParts<S> for Authenticated
where
    AppState: FromRef<S>,
    S: Send + Sync,
{
    type Rejection = ApiError;

    async fn from_request_parts(
        parts: &mut Parts,
        state: &S,
    ) -> std::result::Result<Self, Self::Rejection> {
        let app_state = AppState::from_ref(state);
        let actor = extract_actor(&app_state, &parts.headers).await?;
        Ok(Self(actor))
    }
}

/// Извлекает и проверяет субъекта запроса: сначала `Authorization: Bearer`, затем cookie-сессия.
///
/// При наличии заголовка `Authorization` (в том числе пустого или некорректного) fallback
/// на cookie-сессию намеренно запрещён: запрос всегда отвечает `401 authentication_error`.
pub async fn extract_actor(state: &AppState, headers: &HeaderMap) -> Result<AuthActor> {
    if headers.contains_key(AUTHORIZATION) {
        let mut values = headers.get_all(AUTHORIZATION).iter();
        let first = values
            .next()
            .ok_or_else(|| AppError::unauthorized("Некорректный заголовок Authorization"))?;
        if values.next().is_some() {
            return Err(AppError::unauthorized(
                "Некорректный заголовок Authorization",
            ));
        }
        let raw_header = first
            .to_str()
            .map_err(|_| AppError::unauthorized("Некорректный заголовок Authorization"))?
            .trim();
        if raw_header.is_empty() {
            return Err(AppError::unauthorized(
                "Некорректный заголовок Authorization",
            ));
        }
        let mut split = raw_header.splitn(2, ' ');
        let scheme = split.next().unwrap_or("");
        let raw_token = split.next().map(str::trim).unwrap_or("");
        if !scheme.eq_ignore_ascii_case("bearer") || raw_token.is_empty() {
            return Err(AppError::unauthorized(
                "Некорректный заголовок Authorization",
            ));
        }
        let actor = authenticate_pat(state.db.pool(), raw_token).await?;
        return actor
            .ok_or_else(|| AppError::unauthorized("Токен недействителен, отозван или истёк"));
    }

    let jar = CookieJar::from_headers(headers);
    let Some(raw_session) = jar
        .get(&state.settings.session_cookie_name)
        .map(|cookie| cookie.value())
        .filter(|val| !val.is_empty())
    else {
        return Err(AppError::unauthorized("Требуется аутентификация"));
    };

    let actor = authenticate_session(state.db.pool(), raw_session).await?;
    actor.ok_or_else(|| AppError::unauthorized("Требуется аутентификация"))
}

/// Проверяет CSRF-токен для изменяющих запросов cookie-сессий через `berry_identity::verify_csrf`.
pub fn require_csrf(actor: &AuthActor, headers: &HeaderMap) -> Result<()> {
    let header_token = headers
        .get(CSRF_HEADER)
        .and_then(|value| value.to_str().ok());
    verify_csrf(actor, header_token)
}

/// Определяет IP-адрес клиента с учётом `trust_proxy_headers` и `trusted_proxy_hops`.
///
/// Проходит все значения заголовка `X-Forwarded-For` (включая множественные заголовки от прокси)
/// с разбиением по запятой, предотвращая обход через поддельный первый заголовок.
pub fn client_ip(headers: &HeaderMap, peer: Option<SocketAddr>, settings: &Settings) -> String {
    if settings.trust_proxy_headers {
        let parts: Vec<&str> = headers
            .get_all("x-forwarded-for")
            .iter()
            .filter_map(|value| value.to_str().ok())
            .flat_map(|forwarded| forwarded.split(','))
            .map(str::trim)
            .filter(|part| !part.is_empty())
            .collect();
        if !parts.is_empty() {
            let hops = settings.trusted_proxy_hops.max(1);
            let idx = parts.len().saturating_sub(hops);
            return parts[idx].to_string();
        }
    }
    peer.map(|addr| addr.ip().to_string())
        .unwrap_or_else(|| "unknown".to_string())
}

/// Форматирует заголовок `Set-Cookie` для `berry_session` (`HttpOnly`) и `berry_csrf` (читаемая JS).
pub fn set_session_cookies(
    headers: &mut HeaderMap,
    settings: &Settings,
    raw_token: &str,
    csrf_token: &str,
) {
    let max_age = settings.session_ttl_seconds.max(0);
    let secure = if settings.session_cookie_secure {
        "; Secure"
    } else {
        ""
    };
    let session_cookie = format!(
        "{}={}; Path=/; Max-Age={}; HttpOnly; SameSite=Lax{}",
        settings.session_cookie_name, raw_token, max_age, secure
    );
    let csrf_cookie = format!(
        "{}={}; Path=/; Max-Age={}; SameSite=Lax{}",
        settings.csrf_cookie_name, csrf_token, max_age, secure
    );
    if let Ok(val) = HeaderValue::from_str(&session_cookie) {
        headers.append(SET_COOKIE, val);
    }
    if let Ok(val) = HeaderValue::from_str(&csrf_cookie) {
        headers.append(SET_COOKIE, val);
    }
}

/// Очищает cookie сессии и CSRF-токена (`Max-Age=0`).
pub fn clear_session_cookies(headers: &mut HeaderMap, settings: &Settings) {
    let secure = if settings.session_cookie_secure {
        "; Secure"
    } else {
        ""
    };
    let session_cookie = format!(
        "{}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax{}",
        settings.session_cookie_name, secure
    );
    let csrf_cookie = format!(
        "{}=; Path=/; Max-Age=0; SameSite=Lax{}",
        settings.csrf_cookie_name, secure
    );
    if let Ok(val) = HeaderValue::from_str(&session_cookie) {
        headers.append(SET_COOKIE, val);
    }
    if let Ok(val) = HeaderValue::from_str(&csrf_cookie) {
        headers.append(SET_COOKIE, val);
    }
}

/// Выполняет асинхронный блок в `RequestContext`, привязанном к текущему аутентифицированному субъекту.
///
/// Гарантирует, что все публикуемые в доменных сервисах события и логи получают
/// корректного `actor = Actor::user(actor.user_id)` и унаследованный `correlation_id`.
pub async fn with_actor_context<F, T>(actor: &AuthActor, workspace_id: Option<Uuid>, fut: F) -> T
where
    F: Future<Output = T>,
{
    let base = current_context().unwrap_or_else(|| RequestContext::new(Uuid::new_v4().to_string()));
    let mut ctx = base.with_actor(actor.to_core_actor());
    if let Some(ws) = workspace_id {
        ctx = ctx.with_workspace(ws);
    }
    with_context(ctx, fut).await
}

/// Десериализует опциональное поле JSON с различением «отсутствует» (`None`), `null` (`Some(None)`) и значения (`Some(Some(T))`).
pub fn deserialize_double_option<'de, T, D>(
    deserializer: D,
) -> std::result::Result<Option<Option<T>>, D::Error>
where
    T: serde::Deserialize<'de>,
    D: serde::Deserializer<'de>,
{
    serde::Deserialize::deserialize(deserializer).map(Some)
}
