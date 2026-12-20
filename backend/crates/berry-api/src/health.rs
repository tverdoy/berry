//! Корневые маршруты наблюдаемости: `/health/live`, `/health/ready` и `/metrics`.

use axum::Json;
use axum::extract::State;
use axum::response::{IntoResponse, Response};
use berry_observability::{metrics, render_api_metrics};
use http::header::CONTENT_TYPE;
use http::{HeaderValue, StatusCode};
use serde_json::json;

use crate::state::AppState;

/// Content-Type формата Prometheus Text Exposition 0.0.4.
pub const PROMETHEUS_CONTENT_TYPE: &str = "text/plain; version=0.0.4; charset=utf-8";

/// `GET /health/live` — проверка живости процесса API без обращения к БД.
pub async fn health_live() -> impl IntoResponse {
    (StatusCode::OK, Json(json!({ "status": "ok" })))
}

/// `GET /health/ready` — проверка доступности PostgreSQL и актуальности миграций.
pub async fn health_ready(State(state): State<AppState>) -> Response {
    if let Err(err) = state.db.ping().await {
        return (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(json!({
                "status": "not_ready",
                "checks": {
                    "database": format!("unavailable: {}", err.code),
                    "migrations": "skipped",
                }
            })),
        )
            .into_response();
    }

    match state.db.migration_status().await {
        Ok(status) => {
            metrics().set_gauge("db_migrations_pending", &[], status.pending_count as f64);
            if !status.up_to_date {
                return (
                    StatusCode::SERVICE_UNAVAILABLE,
                    Json(json!({
                        "status": "not_ready",
                        "checks": {
                            "database": "ok",
                            "migrations": format!(
                                "outdated: current={:?}, expected={}",
                                status.current, status.expected
                            ),
                        }
                    })),
                )
                    .into_response();
            }
            (
                StatusCode::OK,
                Json(json!({
                    "status": "ready",
                    "checks": {
                        "database": "ok",
                        "migrations": "ok",
                    },
                    "revision": status.current,
                })),
            )
                .into_response()
        }
        Err(err) => (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(json!({
                "status": "not_ready",
                "checks": {
                    "database": format!("unavailable: {}", err.code),
                    "migrations": "skipped",
                }
            })),
        )
            .into_response(),
    }
}

/// `GET /metrics` — экспорт Prometheus-метрик процесса API (без worker/sandbox/workflow-префиксов).
pub async fn api_metrics() -> Response {
    let body = render_api_metrics();
    (
        StatusCode::OK,
        [(
            CONTENT_TYPE,
            HeaderValue::from_static(PROMETHEUS_CONTENT_TYPE),
        )],
        body,
    )
        .into_response()
}
