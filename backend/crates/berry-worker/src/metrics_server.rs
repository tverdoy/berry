//! Лёгкий HTTP-сервер метрик и liveness-пробы воркера на базе Axum.
//!
//! Эндпоинты:
//! - `GET /metrics` — метрики процесса воркера в формате Prometheus 0.0.4 (`render_worker_metrics()`);
//! - `GET /health/live` — проверка живости процесса (`{"status":"ok"}`).

use axum::http::{HeaderValue, StatusCode, header};
use axum::response::IntoResponse;
use axum::routing::get;
use axum::{Json, Router};
use serde_json::json;
use tokio::net::TcpListener;
use tokio_util::sync::CancellationToken;

use berry_core::{AppError, Result, Settings};
use berry_observability::render_worker_metrics;

/// Путь эндпоинта метрик Prometheus процесса воркера.
pub const METRICS_PATH: &str = "/metrics";
/// Путь эндпоинта liveness-пробы воркера.
pub const HEALTH_PATH: &str = "/health/live";
/// Заголовок Content-Type для Prometheus Text Exposition Format 0.0.4.
pub const METRICS_CONTENT_TYPE: &str = "text/plain; version=0.0.4; charset=utf-8";

/// Создаёт Axum `Router` с маршрутами `GET /metrics` и `GET /health/live`.
pub fn metrics_router() -> Router {
    Router::new()
        .route(METRICS_PATH, get(metrics_handler))
        .route(HEALTH_PATH, get(health_live_handler))
}

async fn metrics_handler() -> impl IntoResponse {
    let body = render_worker_metrics();
    (
        StatusCode::OK,
        [(
            header::CONTENT_TYPE,
            HeaderValue::from_static(METRICS_CONTENT_TYPE),
        )],
        body,
    )
}

async fn health_live_handler() -> impl IntoResponse {
    (StatusCode::OK, Json(json!({ "status": "ok" })))
}

/// Запускает HTTP-сервер метрик на адресе `BERRY_WORKER_METRICS_HOST:BERRY_WORKER_METRICS_PORT`
/// до отмены `shutdown`. Недоступный порт логируется предупреждением и не роняет воркер.
pub async fn serve_metrics(settings: &Settings, shutdown: CancellationToken) -> Result<()> {
    serve_metrics_addr(
        &settings.worker_metrics_host,
        settings.worker_metrics_port,
        shutdown,
    )
    .await
}

/// Запускает HTTP-сервер метрик на указанных `host` и `port` с graceful shutdown.
pub async fn serve_metrics_addr(host: &str, port: u16, shutdown: CancellationToken) -> Result<()> {
    let listener = match TcpListener::bind((host, port)).await {
        Ok(listener) => listener,
        Err(err) => {
            tracing::warn!(
                host,
                port,
                error = %err,
                "worker.metrics_server_failed"
            );
            shutdown.cancelled().await;
            return Ok(());
        }
    };

    serve_metrics_on_listener(listener, shutdown).await
}

/// Запускает HTTP-сервер метрик на уже привязанном `TcpListener` с graceful shutdown.
pub async fn serve_metrics_on_listener(
    listener: TcpListener,
    shutdown: CancellationToken,
) -> Result<()> {
    let local_addr = listener.local_addr().ok();
    tracing::info!(addr = ?local_addr, "worker.metrics_server_started");

    let serve_result = axum::serve(listener, metrics_router())
        .with_graceful_shutdown(shutdown.cancelled_owned())
        .await;

    tracing::info!(addr = ?local_addr, "worker.metrics_server_stopped");

    serve_result.map_err(|err| AppError::internal(format!("Ошибка сервера метрик воркера: {err}")))
}

#[cfg(test)]
mod tests {
    use std::net::SocketAddr;
    use std::time::Duration;

    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpStream;

    use berry_observability::metrics;

    use crate::queue::{record_background_job, record_dead_letter_job};

    use super::*;

    async fn http_get(addr: SocketAddr, path: &str) -> (String, String) {
        let mut stream = TcpStream::connect(addr).await.unwrap();
        let req = format!("GET {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n");
        stream.write_all(req.as_bytes()).await.unwrap();

        let mut buf = Vec::new();
        stream.read_to_end(&mut buf).await.unwrap();
        let raw = String::from_utf8(buf).unwrap();
        let (head, body) = raw.split_once("\r\n\r\n").unwrap();
        (head.to_string(), body.to_string())
    }

    #[tokio::test]
    async fn metrics_server_serves_health_and_worker_metrics_and_shuts_down() {
        metrics().record_http_request("GET", "/api/internal-test", 200, 0.01);
        record_background_job("metrics_server.test", "success", 0.125);
        record_dead_letter_job("metrics_server.poison");

        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let shutdown = CancellationToken::new();

        let server_task = tokio::spawn(serve_metrics_on_listener(listener, shutdown.clone()));

        // GET /health/live
        let (health_head, health_body) = http_get(addr, HEALTH_PATH).await;
        assert!(health_head.starts_with("HTTP/1.1 200 OK"), "{health_head}");
        assert!(
            health_head
                .to_ascii_lowercase()
                .contains("content-type: application/json"),
            "{health_head}"
        );
        let parsed: serde_json::Value = serde_json::from_str(&health_body).unwrap();
        assert_eq!(parsed, json!({ "status": "ok" }));

        // GET /metrics
        let (metrics_head, metrics_body) = http_get(addr, METRICS_PATH).await;
        assert!(
            metrics_head.starts_with("HTTP/1.1 200 OK"),
            "{metrics_head}"
        );
        assert!(
            metrics_head
                .to_ascii_lowercase()
                .contains("content-type: text/plain; version=0.0.4"),
            "{metrics_head}"
        );
        assert!(metrics_body.contains("background_jobs_total"));
        assert!(metrics_body.contains("metrics_server.test"));
        assert!(metrics_body.contains("worker_dead_letter_jobs_total"));
        assert!(metrics_body.contains("metrics_server.poison"));
        assert!(!metrics_body.contains("http_requests_total"));

        // GET /unknown -> 404
        let (not_found_head, _) = http_get(addr, "/unknown").await;
        assert!(
            not_found_head.starts_with("HTTP/1.1 404 Not Found"),
            "{not_found_head}"
        );

        // Graceful shutdown
        shutdown.cancel();
        let res = tokio::time::timeout(Duration::from_secs(2), server_task)
            .await
            .unwrap()
            .unwrap();
        assert!(res.is_ok());
    }

    #[tokio::test]
    async fn metrics_server_busy_port_does_not_fail_worker() {
        let occupied = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = occupied.local_addr().unwrap().port();
        let shutdown = CancellationToken::new();
        let trigger = shutdown.clone();
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis(20)).await;
            trigger.cancel();
        });
        let res = tokio::time::timeout(
            Duration::from_secs(2),
            serve_metrics_addr("127.0.0.1", port, shutdown),
        )
        .await
        .unwrap();
        assert!(res.is_ok());
        drop(occupied);
    }
}
