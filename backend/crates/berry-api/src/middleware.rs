//! HTTP middleware: `X-Correlation-ID`, `RequestContext`, метрики Prometheus, логирование и CORS.

use std::sync::{Arc, Mutex};
use std::time::Instant;

use axum::extract::{MatchedPath, Request};
use axum::middleware::Next;
use axum::response::Response;
use berry_core::{RequestContext, Settings, redact_path, sanitize_correlation_id, with_context};
use berry_observability::metrics;
use http::Method;
use http::header::{
    ACCEPT, AUTHORIZATION, CACHE_CONTROL, CONTENT_TYPE, HeaderName, HeaderValue, ORIGIN,
};
use tower_http::cors::{AllowOrigin, CorsLayer};

/// Имя заголовка сквозного идентификатора корреляции.
pub const CORRELATION_HEADER: &str = "x-correlation-id";
/// Имя заголовка курсора головы журнала событий.
pub const HEAD_CURSOR_HEADER: &str = "x-berry-head-cursor";
/// Метка пути Prometheus для нераспознанных маршрутов (защита от взрыва кардинальности и утечки секретов).
pub const UNMATCHED_ROUTE: &str = "<unmatched>";

#[derive(Clone, Default)]
struct MatchedRouteSlot(Arc<Mutex<Option<String>>>);

/// Внутренний `route_layer`, фиксирующий шаблон совпавшего маршрута (`MatchedPath`) для метрик.
pub async fn capture_matched_path_middleware(req: Request, next: Next) -> Response {
    if let Some(matched) = req.extensions().get::<MatchedPath>()
        && let Some(slot) = req.extensions().get::<MatchedRouteSlot>()
        && let Ok(mut guard) = slot.0.lock()
    {
        *guard = Some(matched.as_str().to_string());
    }
    next.run(req).await
}

/// Middleware контекста запроса: корреляция, `with_context`, HTTP-метрики и структурированный лог.
pub async fn request_context_middleware(mut req: Request, next: Next) -> Response {
    let raw_corr = req
        .headers()
        .get(CORRELATION_HEADER)
        .and_then(|value| value.to_str().ok());
    let correlation_id = sanitize_correlation_id(raw_corr);

    let method = req.method().as_str().to_string();
    let raw_path = req.uri().path().to_string();
    let redacted_path = redact_path(&raw_path);

    let route_slot = MatchedRouteSlot::default();
    if let Some(matched) = req.extensions().get::<MatchedPath>()
        && let Ok(mut guard) = route_slot.0.lock()
    {
        *guard = Some(matched.as_str().to_string());
    }
    req.extensions_mut().insert(route_slot.clone());

    let started = Instant::now();
    let ctx = RequestContext::new(correlation_id.clone());

    let mut response = with_context(ctx, next.run(req)).await;

    let duration_secs = started.elapsed().as_secs_f64();
    let status = response.status().as_u16();
    let route_path = route_slot
        .0
        .lock()
        .ok()
        .and_then(|g| g.clone())
        .unwrap_or_else(|| UNMATCHED_ROUTE.to_string());

    metrics().record_http_request(&method, &route_path, status, duration_secs);

    if let Ok(header_val) = HeaderValue::from_str(&correlation_id) {
        response
            .headers_mut()
            .insert(HeaderName::from_static(CORRELATION_HEADER), header_val);
    }

    let duration_ms = (duration_secs * 1000.0 * 100.0).round() / 100.0;
    tracing::info!(
        method = %method,
        path = %redacted_path,
        route = %route_path,
        status = status,
        duration_ms = duration_ms,
        correlation_id = %correlation_id,
        "http.request"
    );

    response
}

/// Строит слой CORS из `settings.cors_origins` с поддержкой credentials и кастомных заголовков `berry`.
///
/// Wildcard-значения (`"*"`) намеренно отфильтровываются: `AllowOrigin::mirror_request()` никогда
/// не комбинируется с `allow_credentials(true)`, чтобы исключить кросс-доменную кражу cookie-сессий.
pub fn build_cors_layer(settings: &Settings) -> CorsLayer {
    let origins: Vec<HeaderValue> = settings
        .cors_origins
        .iter()
        .map(|origin| origin.trim())
        .filter(|origin| !origin.is_empty() && *origin != "*")
        .filter_map(|origin| HeaderValue::from_str(origin).ok())
        .collect();

    CorsLayer::new()
        .allow_origin(AllowOrigin::list(origins))
        .allow_credentials(true)
        .allow_methods([
            Method::GET,
            Method::POST,
            Method::PUT,
            Method::PATCH,
            Method::DELETE,
            Method::OPTIONS,
            Method::HEAD,
        ])
        .allow_headers([
            AUTHORIZATION,
            CONTENT_TYPE,
            ACCEPT,
            ORIGIN,
            CACHE_CONTROL,
            HeaderName::from_static("x-csrf-token"),
            HeaderName::from_static(CORRELATION_HEADER),
            HeaderName::from_static("last-event-id"),
        ])
        .expose_headers([
            HeaderName::from_static(CORRELATION_HEADER),
            HeaderName::from_static(HEAD_CURSOR_HEADER),
        ])
}
