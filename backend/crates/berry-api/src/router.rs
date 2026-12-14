//! Сборка корневого Axum-роутера `berry-api` и запуск HTTP-сервера с graceful shutdown.

use std::net::SocketAddr;

use axum::Router;
use axum::middleware::from_fn;
use axum::routing::get;
use berry_core::{AppError, Result};
use tokio::net::TcpListener;
use tokio_util::sync::CancellationToken;

use crate::extractors::ApiError;
use crate::health;
use crate::middleware::{
    build_cors_layer, capture_matched_path_middleware, request_context_middleware,
};
use crate::routes::api_router;
use crate::state::AppState;

async fn fallback_not_found() -> ApiError {
    ApiError(AppError::not_found("Маршрут не найден"))
}

/// Собирает полный Axum `Router`: корневые `/health/*`, `/metrics`, все 28 модулей под `/api`,
/// `request_context_middleware` и CORS.
pub fn build_router(state: AppState) -> Router {
    let cors = build_cors_layer(&state.settings);

    Router::new()
        .route("/health/live", get(health::health_live))
        .route("/health/ready", get(health::health_ready))
        .route("/metrics", get(health::api_metrics))
        .nest("/api", api_router())
        .fallback(fallback_not_found)
        .route_layer(from_fn(capture_matched_path_middleware))
        .with_state(state)
        .layer(from_fn(request_context_middleware))
        .layer(cors)
}

/// Запускает HTTP/SSE-сервер `berry-api` на `settings.api_host:settings.api_port`
/// с прогревом `EventFanout` и graceful shutdown по `CancellationToken`.
pub async fn serve_api(state: AppState, shutdown: CancellationToken) -> Result<()> {
    let addr = format!("{}:{}", state.settings.api_host, state.settings.api_port);
    let listener = TcpListener::bind(&addr).await.map_err(|err| {
        AppError::internal(format!("Не удалось привязать API к адресу {addr}: {err}"))
    })?;
    serve_api_on_listener(state, listener, shutdown).await
}

/// Запускает HTTP/SSE-сервер на уже открытом `TcpListener` (удобно для интеграционных тестов).
pub async fn serve_api_on_listener(
    state: AppState,
    listener: TcpListener,
    shutdown: CancellationToken,
) -> Result<()> {
    let local_addr = listener.local_addr().ok();
    tracing::info!(
        addr = ?local_addr,
        environment = %state.settings.environment,
        "api.start"
    );

    let fanout = state.fanout.clone();
    let fanout_boot = state.fanout.clone();
    tokio::spawn(async move {
        if let Err(err) = fanout_boot.ensure_started().await {
            tracing::warn!(error = %err, "api.fanout_start_failed");
        }
    });
    let app = build_router(state);

    let serve_result = axum::serve(
        listener,
        app.into_make_service_with_connect_info::<SocketAddr>(),
    )
    .with_graceful_shutdown(async move {
        shutdown.cancelled().await;
    })
    .await;

    tracing::info!("api.stop");
    fanout.stop().await;

    serve_result.map_err(|err| AppError::internal(format!("Ошибка работы HTTP-сервера API: {err}")))
}
