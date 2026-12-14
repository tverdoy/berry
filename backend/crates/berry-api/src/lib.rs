//! `berry-api` — HTTP/SSE-сервер `berry` поверх Axum 0.8 (все 28 модулей маршрутов `/api/*`,
//! корневые `/health/live`, `/health/ready`, `/metrics`, middleware корреляции и CORS).

pub mod extractors;
pub mod health;
pub mod middleware;
pub mod router;
pub mod routes;
pub mod state;

pub use extractors::{
    ApiError, ApiJson, ApiPath, ApiQuery, ApiResult, Authenticated, CSRF_HEADER, PeerAddr,
    clear_session_cookies, client_ip, extract_actor, require_csrf, set_session_cookies,
    with_actor_context,
};
pub use health::{PROMETHEUS_CONTENT_TYPE, api_metrics, health_live, health_ready};
pub use middleware::{
    CORRELATION_HEADER, HEAD_CURSOR_HEADER, UNMATCHED_ROUTE, build_cors_layer,
    capture_matched_path_middleware, request_context_middleware,
};
pub use router::{build_router, serve_api, serve_api_on_listener};
pub use state::{AppState, IdentityRecipientResolver, IdentitySurfaceAuthorizer};

#[cfg(test)]
mod tests {
    use std::net::{IpAddr, Ipv4Addr, SocketAddr};
    use std::sync::Arc;

    use axum::Router;
    use axum::body::Body;
    use axum::routing::{get, post};
    use berry_core::{Database, Settings};
    use berry_identity::AuthActor;
    use berry_observability::metrics;
    use berry_tools::verify_webhook_signature;
    use http::header::{AUTHORIZATION, CONTENT_TYPE, COOKIE, SET_COOKIE};
    use http::{HeaderMap, HeaderValue, Method, Request, StatusCode};
    use http_body_util::BodyExt;
    use serde::Deserialize;
    use serde_json::Value;
    use sqlx::postgres::PgPoolOptions;
    use tower::ServiceExt;
    use uuid::Uuid;

    use super::*;

    fn test_state(settings: Settings) -> AppState {
        let pool = PgPoolOptions::new()
            .connect_lazy("postgres://berry:berry@127.0.0.1:5433/berry")
            .expect("lazy pool creation must not perform I/O");
        let db = Database::from_pool(pool, settings.database_url.clone());
        AppState::new(db, Arc::new(settings))
    }

    async fn read_json_body(body: Body) -> Value {
        let bytes = body
            .collect()
            .await
            .expect("collect response body")
            .to_bytes();
        serde_json::from_slice(&bytes).expect("valid JSON response body")
    }

    #[tokio::test]
    async fn api_json_extractor_returns_400_validation_error_envelope() {
        #[derive(Debug, Deserialize)]
        struct SampleBody {
            #[allow(dead_code)]
            count: i32,
        }

        async fn sample_handler(ApiJson(_): ApiJson<SampleBody>) -> StatusCode {
            StatusCode::OK
        }

        let app = Router::new()
            .route("/sample", post(sample_handler))
            .layer(axum::middleware::from_fn(request_context_middleware));

        // Невалидный тип поля -> 400 validation_error JSON-конверт (НЕ 422 text/plain!).
        let req = Request::builder()
            .method(Method::POST)
            .uri("/sample")
            .header(CONTENT_TYPE, "application/json")
            .header("x-correlation-id", "corr-test-400")
            .body(Body::from(r#"{"count":"not-a-number"}"#))
            .expect("build request");

        let resp = app.oneshot(req).await.expect("oneshot");
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
        assert_eq!(
            resp.headers()
                .get(CONTENT_TYPE)
                .and_then(|v| v.to_str().ok()),
            Some("application/json")
        );
        assert_eq!(
            resp.headers()
                .get(CORRELATION_HEADER)
                .and_then(|v| v.to_str().ok()),
            Some("corr-test-400")
        );

        let payload = read_json_body(resp.into_body()).await;
        assert_eq!(payload["error"]["code"], "validation_error");
        assert_eq!(payload["error"]["correlation_id"], "corr-test-400");
        assert!(payload["error"]["details"]["errors"].is_array());
    }

    #[tokio::test]
    async fn correlation_id_propagation_and_sanitization() {
        let app = build_router(test_state(Settings::default()));

        // Валидный X-Correlation-ID пробрасывается как есть.
        let req_valid = Request::builder()
            .method(Method::GET)
            .uri("/health/live")
            .header("x-correlation-id", "req-abc_123")
            .body(Body::empty())
            .expect("request");
        let resp_valid = app.clone().oneshot(req_valid).await.expect("oneshot");
        assert_eq!(resp_valid.status(), StatusCode::OK);
        assert_eq!(
            resp_valid
                .headers()
                .get(CORRELATION_HEADER)
                .and_then(|v| v.to_str().ok()),
            Some("req-abc_123")
        );

        // Слишком длинный X-Correlation-ID заменяется свежим UUIDv4.
        let long_id = "x".repeat(80);
        let req_long = Request::builder()
            .method(Method::GET)
            .uri("/health/live")
            .header("x-correlation-id", long_id.as_str())
            .body(Body::empty())
            .expect("request");
        let resp_long = app.oneshot(req_long).await.expect("oneshot");
        let returned = resp_long
            .headers()
            .get(CORRELATION_HEADER)
            .and_then(|v| v.to_str().ok())
            .expect("header present");
        assert_ne!(returned, long_id);
        assert!(Uuid::parse_str(returned).is_ok());
    }

    #[tokio::test]
    async fn health_live_and_role_filtered_metrics_export() {
        // Записываем и API-метрику, и worker-метрику: `/metrics` API должен отфильтровать worker-префиксы.
        metrics().inc_counter("worker_jobs_internal_test_total", &[("queue", "default")]);
        metrics().inc_counter("workflow_nodes_internal_test_total", &[("node", "a")]);

        let app = build_router(test_state(Settings::default()));

        let live_resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/health/live")
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("oneshot");
        assert_eq!(live_resp.status(), StatusCode::OK);
        let live_json = read_json_body(live_resp.into_body()).await;
        assert_eq!(live_json, serde_json::json!({ "status": "ok" }));

        let metrics_resp = app
            .oneshot(
                Request::builder()
                    .uri("/metrics")
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("oneshot");
        assert_eq!(metrics_resp.status(), StatusCode::OK);
        assert_eq!(
            metrics_resp
                .headers()
                .get(CONTENT_TYPE)
                .and_then(|v| v.to_str().ok()),
            Some(PROMETHEUS_CONTENT_TYPE)
        );
        let body_text = String::from_utf8(
            metrics_resp
                .into_body()
                .collect()
                .await
                .expect("collect")
                .to_bytes()
                .to_vec(),
        )
        .expect("utf8");
        assert!(body_text.contains("http_requests_total"));
        assert!(!body_text.contains("worker_jobs_internal_test_total"));
        assert!(!body_text.contains("workflow_nodes_internal_test_total"));
    }

    #[tokio::test]
    async fn api_query_and_path_extractors_return_400_validation_error_envelope() {
        #[derive(Debug, Deserialize)]
        struct SampleQuery {
            #[allow(dead_code)]
            limit: i32,
        }

        async fn query_handler(ApiQuery(_): ApiQuery<SampleQuery>) -> StatusCode {
            StatusCode::OK
        }

        async fn path_handler(ApiPath(_): ApiPath<Uuid>) -> StatusCode {
            StatusCode::OK
        }

        let app = Router::new()
            .route("/q", get(query_handler))
            .route("/p/{id}", get(path_handler))
            .layer(axum::middleware::from_fn(request_context_middleware));

        let q_resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/q?limit=abc")
                    .header("x-correlation-id", "corr-q-400")
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(q_resp.status(), StatusCode::BAD_REQUEST);
        let q_json = read_json_body(q_resp.into_body()).await;
        assert_eq!(q_json["error"]["code"], "validation_error");
        assert_eq!(q_json["error"]["correlation_id"], "corr-q-400");

        let p_resp = app
            .oneshot(
                Request::builder()
                    .uri("/p/not-a-uuid")
                    .header("x-correlation-id", "corr-p-400")
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(p_resp.status(), StatusCode::BAD_REQUEST);
        let p_json = read_json_body(p_resp.into_body()).await;
        assert_eq!(p_json["error"]["code"], "validation_error");
        assert_eq!(p_json["error"]["correlation_id"], "corr-p-400");
    }

    #[tokio::test]
    async fn extract_actor_rejects_malformed_authorization_without_cookie_fallback() {
        let state = test_state(Settings::default());
        for bad_value in ["", "   ", "Basic dXNlcjpwYXNz", "Bearer", "Bearer   "] {
            let mut headers = HeaderMap::new();
            // Даже при наличии cookie и пустом/некорректном Authorization fallback запрещён -> 401.
            headers.insert(
                AUTHORIZATION,
                HeaderValue::from_str(bad_value).expect("valid header value"),
            );
            headers.insert(
                COOKIE,
                HeaderValue::from_static("berry_session=some-cookie"),
            );

            let err = extract_actor(&state, &headers)
                .await
                .expect_err("any Authorization header must fail without cookie fallback");
            assert_eq!(err.code, "authentication_error");
            assert_eq!(err.status, StatusCode::UNAUTHORIZED);
        }

        // Дублирующийся заголовок Authorization также обязан возвращать 401 без fallback на cookie.
        let mut dup_headers = HeaderMap::new();
        dup_headers.append(AUTHORIZATION, HeaderValue::from_static("Bearer first"));
        dup_headers.append(AUTHORIZATION, HeaderValue::from_static("Bearer second"));
        dup_headers.insert(
            COOKIE,
            HeaderValue::from_static("berry_session=some-cookie"),
        );
        let dup_err = extract_actor(&state, &dup_headers)
            .await
            .expect_err("duplicate Authorization must fail");
        assert_eq!(dup_err.code, "authentication_error");
        assert_eq!(dup_err.status, StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn cors_filters_wildcard_and_never_mirrors_with_credentials() {
        let settings = Settings {
            cors_origins: vec![
                "*".to_string(),
                "https://app.berry.local".to_string(),
                "   ".to_string(),
            ],
            ..Settings::default()
        };
        let app = build_router(test_state(settings));

        // Произвольный чужой Origin НЕ должен отражаться, даже если в конфиге указан "*".
        let evil_resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::GET)
                    .uri("/health/live")
                    .header("origin", "https://evil.example")
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(evil_resp.status(), StatusCode::OK);
        assert!(
            evil_resp
                .headers()
                .get("access-control-allow-origin")
                .is_none(),
            "wildcard '*' не должен разрешать произвольный origin с allow_credentials(true)"
        );

        // Явно перечисленный origin разрешён с credentials.
        let allowed_resp = app
            .oneshot(
                Request::builder()
                    .method(Method::GET)
                    .uri("/health/live")
                    .header("origin", "https://app.berry.local")
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(allowed_resp.status(), StatusCode::OK);
        assert_eq!(
            allowed_resp
                .headers()
                .get("access-control-allow-origin")
                .and_then(|v| v.to_str().ok()),
            Some("https://app.berry.local")
        );
        assert_eq!(
            allowed_resp
                .headers()
                .get("access-control-allow-credentials")
                .and_then(|v| v.to_str().ok()),
            Some("true")
        );
    }

    #[test]
    fn require_csrf_enforces_token_for_cookie_sessions_and_skips_for_pat() {
        let cookie_actor = AuthActor {
            user_id: Uuid::new_v4(),
            username: "user".to_string(),
            is_superadmin: false,
            session_id: Some(Uuid::new_v4()),
            csrf_token: Some("expected-csrf".to_string()),
            token_id: None,
            token_scopes: None,
        };
        let empty = HeaderMap::new();
        let err = require_csrf(&cookie_actor, &empty).expect_err("missing CSRF must fail");
        assert_eq!(err.status, StatusCode::FORBIDDEN);

        let mut wrong = HeaderMap::new();
        wrong.insert(CSRF_HEADER, HeaderValue::from_static("wrong-csrf"));
        assert!(require_csrf(&cookie_actor, &wrong).is_err());

        let mut valid = HeaderMap::new();
        valid.insert(CSRF_HEADER, HeaderValue::from_static("expected-csrf"));
        assert!(require_csrf(&cookie_actor, &valid).is_ok());

        let pat_actor = AuthActor {
            session_id: None,
            csrf_token: None,
            token_id: Some(Uuid::new_v4()),
            token_scopes: Some(vec!["*".to_string()]),
            ..cookie_actor
        };
        assert!(require_csrf(&pat_actor, &empty).is_ok());
    }

    #[test]
    fn session_and_csrf_cookie_flags_match_security_policy() {
        let settings = Settings {
            session_cookie_secure: true,
            session_ttl_seconds: 3600,
            ..Settings::default()
        };

        let mut headers = HeaderMap::new();
        set_session_cookies(&mut headers, &settings, "sess-tok", "csrf-tok");
        let cookies: Vec<&str> = headers
            .get_all(SET_COOKIE)
            .iter()
            .filter_map(|v| v.to_str().ok())
            .collect();
        assert_eq!(cookies.len(), 2);

        let session_cookie = cookies
            .iter()
            .find(|c| c.starts_with("berry_session="))
            .expect("session cookie");
        assert!(session_cookie.contains("HttpOnly"));
        assert!(session_cookie.contains("SameSite=Lax"));
        assert!(session_cookie.contains("Path=/"));
        assert!(session_cookie.contains("Max-Age=3600"));
        assert!(session_cookie.contains("Secure"));

        let csrf_cookie = cookies
            .iter()
            .find(|c| c.starts_with("berry_csrf="))
            .expect("csrf cookie");
        assert!(!csrf_cookie.contains("HttpOnly"));
        assert!(csrf_cookie.contains("SameSite=Lax"));
        assert!(csrf_cookie.contains("Path=/"));
        assert!(csrf_cookie.contains("Max-Age=3600"));
        assert!(csrf_cookie.contains("Secure"));

        let mut clear_headers = HeaderMap::new();
        clear_session_cookies(&mut clear_headers, &settings);
        let cleared: Vec<&str> = clear_headers
            .get_all(SET_COOKIE)
            .iter()
            .filter_map(|v| v.to_str().ok())
            .collect();
        assert_eq!(cleared.len(), 2);
        assert!(cleared.iter().all(|c| c.contains("Max-Age=0")));
    }

    #[test]
    fn client_ip_respects_proxy_settings() {
        let peer = Some(SocketAddr::new(
            IpAddr::V4(Ipv4Addr::new(10, 0, 0, 5)),
            12345,
        ));
        let mut headers = HeaderMap::new();
        headers.insert(
            "x-forwarded-for",
            HeaderValue::from_static("198.51.100.1, 203.0.113.9, 10.0.0.1"),
        );

        let mut settings = Settings {
            trust_proxy_headers: false,
            ..Settings::default()
        };
        assert_eq!(client_ip(&headers, peer, &settings), "10.0.0.5");

        settings.trust_proxy_headers = true;
        settings.trusted_proxy_hops = 1;
        assert_eq!(client_ip(&headers, peer, &settings), "10.0.0.1");

        settings.trusted_proxy_hops = 2;
        assert_eq!(client_ip(&headers, peer, &settings), "203.0.113.9");

        // Множественные заголовки X-Forwarded-For (атакующий прислал первый, прокси добавил второй).
        let mut multi_headers = HeaderMap::new();
        multi_headers.append(
            "x-forwarded-for",
            HeaderValue::from_static("1.2.3.4, 5.6.7.8"),
        );
        multi_headers.append(
            "x-forwarded-for",
            HeaderValue::from_static("203.0.113.50, 10.0.0.2"),
        );
        settings.trusted_proxy_hops = 1;
        assert_eq!(client_ip(&multi_headers, peer, &settings), "10.0.0.2");
        settings.trusted_proxy_hops = 2;
        assert_eq!(client_ip(&multi_headers, peer, &settings), "203.0.113.50");
        settings.trusted_proxy_hops = 3;
        assert_eq!(client_ip(&multi_headers, peer, &settings), "5.6.7.8");
    }

    #[tokio::test]
    async fn webhook_rejects_missing_or_invalid_provider_and_signature() {
        assert!(!verify_webhook_signature(
            "github",
            "top-secret",
            b"{}",
            "sha256=deadbeef"
        ));
        assert!(!verify_webhook_signature(
            "gitlab",
            "top-secret",
            b"{}",
            "wrong"
        ));
        assert!(verify_webhook_signature(
            "gitlab",
            "top-secret",
            b"{}",
            "top-secret"
        ));

        let app = build_router(test_state(Settings::default()));

        // Неподдерживаемый провайдер -> 400 validation_error.
        let bad_provider = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/api/webhooks/git/bitbucket")
                    .header(CONTENT_TYPE, "application/json")
                    .body(Body::from(r#"{"repository":{"full_name":"org/repo"}}"#))
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(bad_provider.status(), StatusCode::BAD_REQUEST);

        // Отсутствующий заголовок подписи -> 401 authentication_error (до обращения к БД).
        let missing_sig = app
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/api/webhooks/git/github")
                    .header(CONTENT_TYPE, "application/json")
                    .body(Body::from(r#"{"repository":{"full_name":"org/repo"}}"#))
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(missing_sig.status(), StatusCode::UNAUTHORIZED);
        let body = read_json_body(missing_sig.into_body()).await;
        assert_eq!(body["error"]["code"], "authentication_error");
    }

    #[tokio::test]
    async fn router_registration_smoke_test_all_route_groups_mounted() {
        let app = build_router(test_state(Settings::default()));
        let sample_id = Uuid::new_v4();

        // Проверяем, что защищённые маршруты всех доменов зарегистрированы (отвечают 401, а не 404/405).
        let protected_gets = [
            "/api/auth/me".to_string(),
            "/api/workspaces".to_string(),
            format!("/api/workspaces/{sample_id}"),
            format!("/api/workspaces/{sample_id}/members"),
            format!("/api/workspaces/{sample_id}/invites"),
            format!("/api/workspaces/{sample_id}/sessions"),
            format!("/api/workspaces/{sample_id}/projects"),
            format!("/api/workspaces/{sample_id}/projects/{sample_id}/members"),
            format!("/api/projects/{sample_id}/members"),
            "/api/tokens".to_string(),
            "/api/diagnostics/corr-1".to_string(),
            format!("/api/workspaces/{sample_id}/activity"),
            "/api/events/head".to_string(),
            "/api/events".to_string(),
            format!("/api/events/entities/task/{sample_id}"),
            "/api/events/stream".to_string(),
            format!("/api/workspaces/{sample_id}/providers"),
            format!("/api/workspaces/{sample_id}/model-assignments"),
            format!("/api/workspaces/{sample_id}/projects/{sample_id}/model-assignments"),
            format!("/api/workspaces/{sample_id}/projects/{sample_id}/agent-sessions"),
            format!("/api/workspaces/{sample_id}/projects/{sample_id}/tools"),
            format!("/api/workspaces/{sample_id}/projects/{sample_id}/repository"),
            format!("/api/workspaces/{sample_id}/projects/{sample_id}/pull-requests"),
            format!("/api/workspaces/{sample_id}/projects/{sample_id}/environment"),
            format!("/api/projects/{sample_id}/environments"),
            format!("/api/workspaces/{sample_id}/projects/{sample_id}/mcp-servers"),
            format!("/api/projects/{sample_id}/roles"),
            format!("/api/projects/{sample_id}/agent-profiles"),
            format!("/api/projects/{sample_id}/skills"),
            format!("/api/projects/{sample_id}/playbooks"),
            format!("/api/projects/{sample_id}/surfaces"),
            format!("/api/projects/{sample_id}/tasks"),
            format!("/api/tasks/{sample_id}"),
            format!("/api/projects/{sample_id}/questions"),
            "/api/approvals".to_string(),
            format!("/api/tasks/{sample_id}/artifacts"),
            format!("/api/artifacts/{sample_id}"),
            format!("/api/artifacts/{sample_id}/revisions"),
            "/api/notifications".to_string(),
            "/api/notifications/unread-count".to_string(),
            format!("/api/workspaces/{sample_id}/queues"),
            format!("/api/tasks/{sample_id}/workflow"),
            format!("/api/tasks/{sample_id}/workflow/run"),
            format!("/api/tasks/{sample_id}/workflow/steering"),
            format!("/api/projects/{sample_id}/coo/metrics"),
            format!("/api/projects/{sample_id}/coo/health"),
            format!("/api/projects/{sample_id}/coo/findings"),
            "/api/improvements".to_string(),
            format!("/api/improvements/{sample_id}"),
            format!("/api/tasks/{sample_id}/improvements"),
        ];

        for uri in &protected_gets {
            let resp = app
                .clone()
                .oneshot(
                    Request::builder()
                        .method(Method::GET)
                        .uri(uri)
                        .body(Body::empty())
                        .expect("req"),
                )
                .await
                .expect("oneshot");
            assert_eq!(
                resp.status(),
                StatusCode::UNAUTHORIZED,
                "Ожидался 401 на зарегистрированном маршруте GET {uri}, получено {}",
                resp.status()
            );
        }

        // Проверяем также изменяющие маршруты и фронтенд-алиасы (401 вместо 404/405).
        let protected_mutations = [
            (Method::POST, "/api/auth/logout".to_string()),
            (Method::POST, "/api/auth/password".to_string()),
            (Method::DELETE, format!("/api/auth/sessions/{sample_id}")),
            (Method::POST, "/api/workspaces".to_string()),
            (Method::POST, "/api/tokens".to_string()),
            (
                Method::POST,
                format!("/api/admin/users/{sample_id}/deactivate"),
            ),
            (
                Method::POST,
                format!("/api/workspaces/{sample_id}/providers/{sample_id}/check"),
            ),
            (
                Method::PUT,
                format!("/api/workspaces/{sample_id}/projects/{sample_id}/tools/read_file"),
            ),
            (
                Method::POST,
                format!("/api/workspaces/{sample_id}/projects/{sample_id}/repository/check"),
            ),
            (
                Method::POST,
                format!("/api/workspaces/{sample_id}/projects/{sample_id}/environment/build"),
            ),
            (
                Method::POST,
                format!(
                    "/api/workspaces/{sample_id}/projects/{sample_id}/mcp-servers/{sample_id}/check"
                ),
            ),
            (Method::POST, format!("/api/projects/{sample_id}/tasks")),
            (Method::POST, format!("/api/tasks/{sample_id}/comments")),
            (Method::POST, format!("/api/tasks/{sample_id}/cancel")),
            (Method::POST, format!("/api/tasks/{sample_id}/steps")),
            (Method::POST, format!("/api/questions/{sample_id}/answer")),
            (Method::POST, format!("/api/approvals/{sample_id}/decide")),
            (Method::PATCH, format!("/api/artifacts/{sample_id}")),
            (Method::POST, "/api/notifications/read-all".to_string()),
            (
                Method::POST,
                format!("/api/tasks/{sample_id}/workflow/versions"),
            ),
            (
                Method::POST,
                format!("/api/tasks/{sample_id}/workflow/restart"),
            ),
            (
                Method::PUT,
                format!("/api/tasks/{sample_id}/workflow/budget"),
            ),
            (
                Method::POST,
                format!("/api/tasks/{sample_id}/workflow/steering"),
            ),
            (Method::POST, format!("/api/tasks/{sample_id}/steering")),
            (
                Method::POST,
                format!("/api/projects/{sample_id}/coo/analysis"),
            ),
            (
                Method::POST,
                format!("/api/improvements/{sample_id}/decision"),
            ),
            (
                Method::POST,
                format!("/api/improvements/{sample_id}/convert"),
            ),
        ];

        for (method, uri) in &protected_mutations {
            let resp = app
                .clone()
                .oneshot(
                    Request::builder()
                        .method(method.clone())
                        .uri(uri)
                        .header(CONTENT_TYPE, "application/json")
                        .body(Body::from("{}"))
                        .expect("req"),
                )
                .await
                .expect("oneshot");
            assert_eq!(
                resp.status(),
                StatusCode::UNAUTHORIZED,
                "Ожидался 401 на зарегистрированном маршруте {method} {uri}, получено {}",
                resp.status()
            );
        }

        // Несуществующий маршрут -> 404 в едином JSON-конверте.
        let unknown = app
            .oneshot(
                Request::builder()
                    .method(Method::GET)
                    .uri("/api/does-not-exist")
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(unknown.status(), StatusCode::NOT_FOUND);
        let unknown_json = read_json_body(unknown.into_body()).await;
        assert_eq!(unknown_json["error"]["code"], "not_found");
    }

    #[derive(Debug, Clone, Copy, PartialEq, Eq)]
    enum RouteSecurity {
        Public,
        CookieOnly,
        Superadmin,
        WebhookHmac,
        Rbac {
            action: &'static str,
            csrf_on_mutate: bool,
        },
    }

    #[derive(Debug, Clone, Copy)]
    struct RouteManifestEntry {
        method: &'static str,
        path: &'static str,
        security: RouteSecurity,
    }

    const fn entry(
        method: &'static str,
        path: &'static str,
        security: RouteSecurity,
    ) -> RouteManifestEntry {
        RouteManifestEntry {
            method,
            path,
            security,
        }
    }

    const fn rbac(action: &'static str, csrf_on_mutate: bool) -> RouteSecurity {
        RouteSecurity::Rbac {
            action,
            csrf_on_mutate,
        }
    }

    /// Полный манифест безопасности всех HTTP/SSE маршрутов `/api/*` across all 28 route modules.
    ///
    /// Любой новый маршрут в `src/routes/*.rs` обязан быть явно классифицирован здесь;
    /// в противном случае гейт `rbac_route_manifest_covers_every_api_route` уронит CI.
    const ROUTE_SECURITY_MANIFEST: &[RouteManifestEntry] = &[
        // activity.rs
        entry(
            "GET",
            "/workspaces/{workspace_id}/activity",
            rbac("events.read", false),
        ),
        // admin.rs
        entry(
            "POST",
            "/admin/users/{user_id}/deactivate",
            RouteSecurity::Superadmin,
        ),
        // agent_sessions.rs
        entry(
            "GET",
            "/workspaces/{workspace_id}/projects/{project_id}/agent-sessions",
            rbac("agent_session.read", false),
        ),
        entry(
            "POST",
            "/workspaces/{workspace_id}/projects/{project_id}/agent-sessions",
            rbac("agent_session.write", true),
        ),
        entry(
            "GET",
            "/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}",
            rbac("agent_session.read", false),
        ),
        entry(
            "PATCH",
            "/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}",
            rbac("agent_session.write", true),
        ),
        entry(
            "POST",
            "/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}/archive",
            rbac("agent_session.write", true),
        ),
        entry(
            "GET",
            "/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}/messages",
            rbac("agent_session.read", false),
        ),
        entry(
            "POST",
            "/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}/messages",
            rbac("agent_session.write", true),
        ),
        entry(
            "GET",
            "/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}/totals",
            rbac("agent_session.read", false),
        ),
        entry(
            "GET",
            "/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}/usage",
            rbac("agent_session.read", false),
        ),
        entry(
            "GET",
            "/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}/tool-calls",
            rbac("agent_session.read", false),
        ),
        entry(
            "GET",
            "/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}/sandbox",
            rbac("agent_session.read", false),
        ),
        entry(
            "POST",
            "/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}/turns/{turn_id}/cancel",
            rbac("agent_session.write", true),
        ),
        entry(
            "GET",
            "/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}/stream",
            rbac("agent_session.read", false),
        ),
        // approvals.rs
        entry("GET", "/approvals", rbac("approval.read", false)),
        entry(
            "POST",
            "/approvals/{approval_id}/decide",
            rbac("approval.decide", true),
        ),
        // artifacts.rs
        entry(
            "GET",
            "/tasks/{task_id}/artifacts",
            rbac("artifact.read", false),
        ),
        entry(
            "GET",
            "/artifacts/{artifact_id}",
            rbac("artifact.read", false),
        ),
        entry(
            "PATCH",
            "/artifacts/{artifact_id}",
            rbac("artifact.write", true),
        ),
        entry(
            "GET",
            "/artifacts/{artifact_id}/revisions",
            rbac("artifact.read", false),
        ),
        // auth.rs
        entry("GET", "/auth/bootstrap/status", RouteSecurity::Public),
        entry("POST", "/auth/bootstrap", RouteSecurity::Public),
        entry("POST", "/auth/login", RouteSecurity::Public),
        entry("POST", "/auth/register", RouteSecurity::Public),
        entry("GET", "/auth/invites/{token}", RouteSecurity::Public),
        entry("GET", "/auth/me", RouteSecurity::CookieOnly),
        entry("POST", "/auth/logout", RouteSecurity::CookieOnly),
        entry("POST", "/auth/password", RouteSecurity::CookieOnly),
        entry(
            "DELETE",
            "/auth/sessions/{session_id}",
            RouteSecurity::CookieOnly,
        ),
        // coo.rs
        entry(
            "GET",
            "/projects/{project_id}/coo/metrics",
            rbac("coo.read", false),
        ),
        entry(
            "GET",
            "/projects/{project_id}/coo/health",
            rbac("coo.read", false),
        ),
        entry(
            "GET",
            "/projects/{project_id}/coo/findings",
            rbac("coo.read", false),
        ),
        entry(
            "POST",
            "/projects/{project_id}/coo/analysis",
            rbac("coo.run", true),
        ),
        // diagnostics.rs
        entry(
            "GET",
            "/diagnostics/{correlation_id}",
            RouteSecurity::Superadmin,
        ),
        // environments.rs
        entry(
            "GET",
            "/workspaces/{workspace_id}/projects/{project_id}/environment",
            rbac("environment.read", false),
        ),
        entry(
            "PUT",
            "/workspaces/{workspace_id}/projects/{project_id}/environment",
            rbac("environment.manage", true),
        ),
        entry(
            "POST",
            "/workspaces/{workspace_id}/projects/{project_id}/environment/build",
            rbac("environment.manage", true),
        ),
        entry(
            "GET",
            "/projects/{project_id}/environments",
            rbac("environment.read", false),
        ),
        // events.rs
        entry("GET", "/events/head", rbac("events.read", false)),
        entry("GET", "/events", rbac("events.read", false)),
        entry(
            "GET",
            "/events/entities/{entity_type}/{entity_id}",
            rbac("events.read", false),
        ),
        entry("GET", "/events/stream", rbac("events.read", false)),
        // improvements.rs
        entry("GET", "/improvements", rbac("imp.read", false)),
        entry("GET", "/improvements/{imp_id}", rbac("imp.read", false)),
        entry(
            "POST",
            "/improvements/{imp_id}/decision",
            rbac("imp.triage", true),
        ),
        entry(
            "POST",
            "/improvements/{imp_id}/convert",
            rbac("imp.triage", true),
        ),
        entry(
            "GET",
            "/tasks/{task_id}/improvements",
            rbac("imp.read", false),
        ),
        // mcp_servers.rs
        entry(
            "GET",
            "/workspaces/{workspace_id}/projects/{project_id}/mcp-servers",
            rbac("mcp.read", false),
        ),
        entry(
            "POST",
            "/workspaces/{workspace_id}/projects/{project_id}/mcp-servers",
            rbac("mcp.manage", true),
        ),
        entry(
            "PATCH",
            "/workspaces/{workspace_id}/projects/{project_id}/mcp-servers/{id}",
            rbac("mcp.manage", true),
        ),
        entry(
            "DELETE",
            "/workspaces/{workspace_id}/projects/{project_id}/mcp-servers/{id}",
            rbac("mcp.manage", true),
        ),
        entry(
            "POST",
            "/workspaces/{workspace_id}/projects/{project_id}/mcp-servers/{id}/check",
            rbac("mcp.manage", true),
        ),
        // members.rs
        entry(
            "GET",
            "/workspaces/{workspace_id}/members",
            rbac("member.read", false),
        ),
        entry(
            "PATCH",
            "/workspaces/{workspace_id}/members/{user_id}",
            rbac("member.update_role", true),
        ),
        entry(
            "DELETE",
            "/workspaces/{workspace_id}/members/{user_id}",
            rbac("member.remove", true),
        ),
        entry(
            "GET",
            "/workspaces/{workspace_id}/invites",
            rbac("member.invite", false),
        ),
        entry(
            "POST",
            "/workspaces/{workspace_id}/invites",
            rbac("member.invite", true),
        ),
        entry(
            "DELETE",
            "/workspaces/{workspace_id}/invites/{invite_id}",
            rbac("member.invite", true),
        ),
        entry(
            "GET",
            "/workspaces/{workspace_id}/sessions",
            rbac("session.read", false),
        ),
        entry(
            "DELETE",
            "/workspaces/{workspace_id}/sessions/{session_id}",
            rbac("session.revoke", true),
        ),
        // notifications.rs
        entry("GET", "/notifications", rbac("notification.read", false)),
        entry(
            "GET",
            "/notifications/unread-count",
            rbac("notification.read", false),
        ),
        entry(
            "POST",
            "/notifications/{notification_id}/read",
            rbac("notification.write", true),
        ),
        entry(
            "POST",
            "/notifications/read-all",
            rbac("notification.write", true),
        ),
        // playbooks.rs
        entry(
            "GET",
            "/projects/{project_id}/playbooks",
            rbac("workflow.read", false),
        ),
        entry(
            "POST",
            "/projects/{project_id}/playbooks",
            rbac("role.manage", true),
        ),
        entry(
            "PUT",
            "/projects/{project_id}/playbooks/{slug}",
            rbac("role.manage", true),
        ),
        entry(
            "DELETE",
            "/projects/{project_id}/playbooks/{slug}",
            rbac("role.manage", true),
        ),
        // projects.rs
        entry(
            "GET",
            "/workspaces/{workspace_id}/projects",
            rbac("project.read", false),
        ),
        entry(
            "POST",
            "/workspaces/{workspace_id}/projects",
            rbac("project.create", true),
        ),
        entry(
            "GET",
            "/workspaces/{workspace_id}/projects/{project_id}",
            rbac("project.read", false),
        ),
        entry(
            "PATCH",
            "/workspaces/{workspace_id}/projects/{project_id}",
            rbac("project.update", true),
        ),
        entry(
            "DELETE",
            "/workspaces/{workspace_id}/projects/{project_id}",
            rbac("project.delete", true),
        ),
        entry(
            "GET",
            "/workspaces/{workspace_id}/projects/{project_id}/members",
            rbac("project.read", false),
        ),
        entry(
            "POST",
            "/workspaces/{workspace_id}/projects/{project_id}/members",
            rbac("project_member.manage", true),
        ),
        entry(
            "DELETE",
            "/workspaces/{workspace_id}/projects/{project_id}/members/{user_id}",
            rbac("project_member.manage", true),
        ),
        entry(
            "GET",
            "/projects/{project_id}/members",
            rbac("project.read", false),
        ),
        entry(
            "POST",
            "/projects/{project_id}/members",
            rbac("project_member.manage", true),
        ),
        entry(
            "DELETE",
            "/projects/{project_id}/members/{user_id}",
            rbac("project_member.manage", true),
        ),
        // providers.rs
        entry(
            "GET",
            "/workspaces/{workspace_id}/providers",
            rbac("provider.read", false),
        ),
        entry(
            "POST",
            "/workspaces/{workspace_id}/providers",
            rbac("provider.manage", true),
        ),
        entry(
            "GET",
            "/workspaces/{workspace_id}/providers/{provider_id}",
            rbac("provider.read", false),
        ),
        entry(
            "PATCH",
            "/workspaces/{workspace_id}/providers/{provider_id}",
            rbac("provider.manage", true),
        ),
        entry(
            "DELETE",
            "/workspaces/{workspace_id}/providers/{provider_id}",
            rbac("provider.manage", true),
        ),
        entry(
            "GET",
            "/workspaces/{workspace_id}/providers/{provider_id}/models",
            rbac("provider.read", false),
        ),
        entry(
            "POST",
            "/workspaces/{workspace_id}/providers/{provider_id}/models",
            rbac("provider.manage", true),
        ),
        entry(
            "PATCH",
            "/workspaces/{workspace_id}/providers/{provider_id}/models/{model_pk}",
            rbac("provider.manage", true),
        ),
        entry(
            "DELETE",
            "/workspaces/{workspace_id}/providers/{provider_id}/models/{model_pk}",
            rbac("provider.manage", true),
        ),
        entry(
            "POST",
            "/workspaces/{workspace_id}/providers/{provider_id}/check",
            rbac("provider.manage", true),
        ),
        entry(
            "GET",
            "/workspaces/{workspace_id}/model-assignments",
            rbac("provider.read", false),
        ),
        entry(
            "PUT",
            "/workspaces/{workspace_id}/model-assignments",
            rbac("provider.manage", true),
        ),
        entry(
            "GET",
            "/workspaces/{workspace_id}/projects/{project_id}/model-assignments",
            rbac("provider.read", false),
        ),
        entry(
            "PUT",
            "/workspaces/{workspace_id}/projects/{project_id}/model-assignments",
            rbac("provider.manage", true),
        ),
        // questions.rs
        entry(
            "GET",
            "/projects/{project_id}/questions",
            rbac("question.read", false),
        ),
        entry(
            "POST",
            "/questions/{question_id}/answer",
            rbac("question.answer", true),
        ),
        // queues.rs
        entry(
            "GET",
            "/workspaces/{workspace_id}/queues",
            rbac("approval.read", false),
        ),
        // repositories.rs
        entry(
            "GET",
            "/workspaces/{workspace_id}/projects/{project_id}/repository",
            rbac("repository.read", false),
        ),
        entry(
            "PUT",
            "/workspaces/{workspace_id}/projects/{project_id}/repository",
            rbac("repository.manage", true),
        ),
        entry(
            "DELETE",
            "/workspaces/{workspace_id}/projects/{project_id}/repository",
            rbac("repository.manage", true),
        ),
        entry(
            "POST",
            "/workspaces/{workspace_id}/projects/{project_id}/repository/check",
            rbac("repository.manage", true),
        ),
        entry(
            "GET",
            "/workspaces/{workspace_id}/projects/{project_id}/pull-requests",
            rbac("repository.read", false),
        ),
        // roles.rs
        entry(
            "GET",
            "/projects/{project_id}/roles",
            rbac("role.read", false),
        ),
        entry(
            "POST",
            "/projects/{project_id}/roles",
            rbac("role.manage", true),
        ),
        entry(
            "PUT",
            "/projects/{project_id}/roles/{role_key}",
            rbac("role.manage", true),
        ),
        entry(
            "DELETE",
            "/projects/{project_id}/roles/{role_key}",
            rbac("role.manage", true),
        ),
        entry(
            "GET",
            "/projects/{project_id}/roles/{role_key}/assignment",
            rbac("role.read", false),
        ),
        entry(
            "PUT",
            "/projects/{project_id}/roles/{role_key}/assignment",
            rbac("provider.manage", true),
        ),
        entry(
            "GET",
            "/projects/{project_id}/skills",
            rbac("role.read", false),
        ),
        entry(
            "POST",
            "/projects/{project_id}/skills",
            rbac("role.manage", true),
        ),
        entry(
            "PUT",
            "/projects/{project_id}/skills/{skill_id}",
            rbac("role.manage", true),
        ),
        entry(
            "DELETE",
            "/projects/{project_id}/skills/{skill_id}",
            rbac("role.manage", true),
        ),
        entry(
            "GET",
            "/projects/{project_id}/agent-profiles",
            rbac("role.read", false),
        ),
        // surfaces.rs
        entry(
            "GET",
            "/projects/{project_id}/surfaces",
            rbac("surface.read", false),
        ),
        // tasks.rs
        entry(
            "GET",
            "/projects/{project_id}/tasks",
            rbac("task.read", false),
        ),
        entry(
            "POST",
            "/projects/{project_id}/tasks",
            rbac("task.create", true),
        ),
        entry("GET", "/tasks/{task_id}", rbac("task.read", false)),
        entry(
            "POST",
            "/tasks/{task_id}/comments",
            rbac("task.write", true),
        ),
        entry("POST", "/tasks/{task_id}/cancel", rbac("task.write", true)),
        entry("POST", "/tasks/{task_id}/steps", rbac("task.write", true)),
        // tokens.rs
        entry("GET", "/tokens", RouteSecurity::CookieOnly),
        entry("POST", "/tokens", RouteSecurity::CookieOnly),
        entry("DELETE", "/tokens/{token_id}", RouteSecurity::CookieOnly),
        // tools.rs
        entry(
            "GET",
            "/workspaces/{workspace_id}/projects/{project_id}/tools",
            rbac("tool.read", false),
        ),
        entry(
            "PUT",
            "/workspaces/{workspace_id}/projects/{project_id}/tools/{tool_name}",
            rbac("tool.manage", true),
        ),
        // webhooks.rs
        entry(
            "POST",
            "/webhooks/git/{provider}",
            RouteSecurity::WebhookHmac,
        ),
        // workflow.rs
        entry(
            "GET",
            "/tasks/{task_id}/workflow",
            rbac("workflow.read", false),
        ),
        entry(
            "POST",
            "/tasks/{task_id}/workflow/versions",
            rbac("workflow.write", true),
        ),
        entry(
            "GET",
            "/tasks/{task_id}/workflow/run",
            rbac("workflow.read", false),
        ),
        entry(
            "POST",
            "/tasks/{task_id}/workflow/restart",
            rbac("workflow.write", true),
        ),
        entry(
            "PUT",
            "/tasks/{task_id}/workflow/budget",
            rbac("workflow.write", true),
        ),
        entry(
            "GET",
            "/tasks/{task_id}/workflow/steering",
            rbac("task.read", false),
        ),
        entry(
            "POST",
            "/tasks/{task_id}/workflow/steering",
            rbac("task.write", true),
        ),
        entry(
            "POST",
            "/tasks/{task_id}/steering",
            rbac("task.write", true),
        ),
        // workspaces.rs
        entry("GET", "/workspaces", rbac("workspace.read", false)),
        entry("POST", "/workspaces", rbac("workspace.create", true)),
        entry(
            "GET",
            "/workspaces/{workspace_id}",
            rbac("workspace.read", false),
        ),
        entry(
            "PATCH",
            "/workspaces/{workspace_id}",
            rbac("workspace.update", true),
        ),
        entry(
            "DELETE",
            "/workspaces/{workspace_id}",
            rbac("workspace.delete", true),
        ),
    ];

    fn extract_balanced_block(src: &str, open_idx: usize, open_ch: u8, close_ch: u8) -> &str {
        let bytes = src.as_bytes();
        let mut depth = 0usize;
        let mut i = open_idx;
        let mut in_str = false;
        let mut escaped = false;
        while i < bytes.len() {
            let b = bytes[i];
            if in_str {
                if escaped {
                    escaped = false;
                } else if b == b'\\' {
                    escaped = true;
                } else if b == b'"' {
                    in_str = false;
                }
            } else if b == b'"' {
                in_str = true;
            } else if b == open_ch {
                depth += 1;
            } else if b == close_ch {
                depth = depth.saturating_sub(1);
                if depth == 0 {
                    return &src[open_idx + 1..i];
                }
            }
            i += 1;
        }
        panic!("Не найдена закрывающая скобка блока в источнике маршрутов");
    }

    fn split_top_level_comma(args: &str) -> (&str, &str) {
        let bytes = args.as_bytes();
        let mut depth_paren = 0usize;
        let mut depth_brace = 0usize;
        let mut in_str = false;
        let mut escaped = false;
        for (i, &b) in bytes.iter().enumerate() {
            if in_str {
                if escaped {
                    escaped = false;
                } else if b == b'\\' {
                    escaped = true;
                } else if b == b'"' {
                    in_str = false;
                }
            } else {
                match b {
                    b'"' => in_str = true,
                    b'(' => depth_paren += 1,
                    b')' => depth_paren = depth_paren.saturating_sub(1),
                    b'{' => depth_brace += 1,
                    b'}' => depth_brace = depth_brace.saturating_sub(1),
                    b',' if depth_paren == 0 && depth_brace == 0 => {
                        return (args[..i].trim(), args[i + 1..].trim());
                    }
                    _ => {}
                }
            }
        }
        panic!("Ожидались два аргумента .route(path, method_router): {args}");
    }

    fn resolve_route_path(expr: &str, base: Option<&str>) -> String {
        let trimmed = expr.trim();
        if trimmed == "base" {
            return base
                .expect("маршрут ссылается на `base`, но переменная base не найдена")
                .to_string();
        }
        if let Some(inner) = trimmed.strip_prefix('"').and_then(|s| s.strip_suffix('"')) {
            return inner.to_string();
        }
        if let Some(fmt_start) = trimmed.find("format!(\"") {
            let rest = &trimmed[fmt_start + "format!(\"".len()..];
            let end_quote = rest.find('"').expect("незакрытая строка формата в route()");
            let template = &rest[..end_quote];
            let expanded = if let Some(b) = base {
                template.replace("{base}", b)
            } else {
                template.to_string()
            };
            return expanded.replace("{{", "{").replace("}}", "}");
        }
        panic!("Неподдерживаемое выражение пути в .route(): {trimmed}");
    }

    fn parse_route_methods(method_expr: &str) -> Vec<(&'static str, String)> {
        let mut results = Vec::new();
        let bytes = method_expr.as_bytes();
        let mut i = 0usize;
        while i < bytes.len() {
            if let Some((method, kw_len)) = [
                ("GET", "get("),
                ("POST", "post("),
                ("PUT", "put("),
                ("PATCH", "patch("),
                ("DELETE", "delete("),
            ]
            .into_iter()
            .find(|(_, kw)| {
                method_expr[i..].starts_with(kw)
                    && (i == 0 || !(bytes[i - 1].is_ascii_alphanumeric() || bytes[i - 1] == b'_'))
            }) {
                let start = i + kw_len.len();
                let end = method_expr[start..]
                    .find(')')
                    .expect("незакрытая скобка обработчика метода")
                    + start;
                let handler = method_expr[start..end].trim().to_string();
                results.push((method, handler));
                i = end + 1;
            } else {
                i += 1;
            }
        }
        assert!(
            !results.is_empty(),
            "Не найдено ни одного HTTP-метода в выражении: {method_expr}"
        );
        results
    }

    fn extract_handler_source<'a>(src: &'a str, handler_name: &str) -> &'a str {
        let needle = format!("async fn {handler_name}(");
        let start = src
            .find(&needle)
            .unwrap_or_else(|| panic!("Обработчик `{handler_name}` не найден в файле маршрута"));
        let rest = &src[start..];
        let body_open = rest
            .find('{')
            .unwrap_or_else(|| panic!("Не найдено тело обработчика `{handler_name}`"));
        let body_inner = extract_balanced_block(rest, body_open, b'{', b'}');
        let total_len = body_open + 1 + body_inner.len() + 1;
        &rest[..total_len]
    }

    fn substitute_path_params(path: &str) -> String {
        let mut out = String::with_capacity(path.len() + 36);
        let mut rest = path;
        let sample_uuid = "00000000-0000-0000-0000-000000000001";
        while let Some(open) = rest.find('{') {
            out.push_str(&rest[..open]);
            let after_open = &rest[open + 1..];
            let close = after_open
                .find('}')
                .expect("незакрытый параметр пути {param}");
            out.push_str(sample_uuid);
            rest = &after_open[close + 1..];
        }
        out.push_str(rest);
        format!("/api{out}")
    }

    #[tokio::test]
    async fn rbac_route_manifest_covers_every_api_route() {
        use std::collections::{BTreeMap, BTreeSet};
        use std::fs;
        use std::path::Path;

        let routes_dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("src/routes");
        let mod_rs = fs::read_to_string(routes_dir.join("mod.rs")).expect("read src/routes/mod.rs");

        // 1. Индексируем манифест и проверяем отсутствие дубликатов и валидность Action.
        let mut manifest_map: BTreeMap<(&'static str, &'static str), RouteSecurity> =
            BTreeMap::new();
        for item in ROUTE_SECURITY_MANIFEST {
            let prev = manifest_map.insert((item.method, item.path), item.security);
            assert!(
                prev.is_none(),
                "Дубликат маршрута в ROUTE_SECURITY_MANIFEST: {} {}",
                item.method,
                item.path
            );
            if let RouteSecurity::Rbac { action, .. } = item.security {
                assert!(
                    berry_identity::Action::parse(action).is_some(),
                    "Неизвестное RBAC-действие '{action}' в ROUTE_SECURITY_MANIFEST для {} {}",
                    item.method,
                    item.path
                );
            }
        }

        // 2. Сканируем все файлы `src/routes/*.rs` (кроме mod.rs) на `.route(...)`.
        let mut discovered: BTreeMap<(String, String), (String, String, String)> = BTreeMap::new();
        let mut route_files: Vec<_> = fs::read_dir(&routes_dir)
            .expect("read src/routes dir")
            .filter_map(|e| e.ok())
            .map(|e| e.path())
            .filter(|p| {
                p.extension().and_then(|s| s.to_str()) == Some("rs")
                    && p.file_name().and_then(|s| s.to_str()) != Some("mod.rs")
            })
            .collect();
        route_files.sort();
        assert!(
            !route_files.is_empty(),
            "Каталог src/routes должен содержать модули маршрутов"
        );

        for file_path in route_files {
            let stem = file_path
                .file_stem()
                .and_then(|s| s.to_str())
                .expect("route file stem")
                .to_string();
            assert!(
                mod_rs.contains(&format!("{stem}::router()")),
                "Модуль маршрутов `{stem}.rs` не подключён в src/routes/mod.rs"
            );

            let src = fs::read_to_string(&file_path).expect("read route file");
            let router_sig = "pub fn router() -> Router<AppState>";
            let sig_idx = src
                .find(router_sig)
                .unwrap_or_else(|| panic!("В {stem}.rs отсутствует `{router_sig}`"));
            let open_brace = src[sig_idx..]
                .find('{')
                .expect("открывающая фигурная скобка router()")
                + sig_idx;
            let router_body = extract_balanced_block(&src, open_brace, b'{', b'}');

            let base_val = router_body.find("let base = \"").map(|idx| {
                let start = idx + "let base = \"".len();
                let end = router_body[start..]
                    .find('"')
                    .expect("незакрытый литерал base")
                    + start;
                router_body[start..end].to_string()
            });

            let mut scan = 0usize;
            while let Some(rel) = router_body[scan..].find(".route(") {
                let open_paren = scan + rel + ".route".len();
                let args = extract_balanced_block(router_body, open_paren, b'(', b')');
                let (path_expr, method_expr) = split_top_level_comma(args);
                let resolved_path = resolve_route_path(path_expr, base_val.as_deref());
                for (method, handler) in parse_route_methods(method_expr) {
                    let key = (method.to_string(), resolved_path.clone());
                    let prev = discovered.insert(key.clone(), (stem.clone(), handler, src.clone()));
                    assert!(
                        prev.is_none(),
                        "Дублирующаяся регистрация маршрута {} {} (файл {stem}.rs)",
                        key.0,
                        key.1
                    );
                }
                scan = open_paren + 1 + args.len() + 1;
            }
        }

        // 3. Строгое взаимно-однозначное соответствие маршрутов в коде и ROUTE_SECURITY_MANIFEST.
        let discovered_keys: BTreeSet<(String, String)> = discovered.keys().cloned().collect();
        let manifest_keys: BTreeSet<(String, String)> = manifest_map
            .keys()
            .map(|(m, p)| ((*m).to_string(), (*p).to_string()))
            .collect();

        let missing_from_manifest: Vec<_> = discovered_keys.difference(&manifest_keys).collect();
        assert!(
            missing_from_manifest.is_empty(),
            "Обнаружены маршруты без записи в ROUTE_SECURITY_MANIFEST: {missing_from_manifest:#?}"
        );

        let stale_in_manifest: Vec<_> = manifest_keys.difference(&discovered_keys).collect();
        assert!(
            stale_in_manifest.is_empty(),
            "В ROUTE_SECURITY_MANIFEST есть устаревшие маршруты, отсутствующие в src/routes/*.rs: {stale_in_manifest:#?}"
        );

        // 4. Статическая проверка реализации каждого обработчика (Authenticated, CSRF, HMAC).
        for ((method, path), (file_stem, handler_name, file_src)) in &discovered {
            let sec = manifest_map
                .get(&(method.as_str(), path.as_str()))
                .expect("проверено равенством множеств");
            let handler_src = extract_handler_source(file_src, handler_name);
            let is_mutating = matches!(method.as_str(), "POST" | "PUT" | "PATCH" | "DELETE");

            match *sec {
                RouteSecurity::Public => {}
                RouteSecurity::WebhookHmac => {
                    assert!(
                        handler_src.contains("verify_webhook_signature"),
                        "Webhook-обработчик {file_stem}::{handler_name} ({method} {path}) обязан вызывать verify_webhook_signature"
                    );
                }
                RouteSecurity::CookieOnly | RouteSecurity::Superadmin => {
                    assert!(
                        handler_src.contains("Authenticated("),
                        "Защищённый обработчик {file_stem}::{handler_name} ({method} {path}) обязан требовать Authenticated"
                    );
                    if is_mutating {
                        assert!(
                            handler_src.contains("require_csrf("),
                            "Мутирующий обработчик {file_stem}::{handler_name} ({method} {path}) обязан вызывать require_csrf"
                        );
                    }
                }
                RouteSecurity::Rbac { csrf_on_mutate, .. } => {
                    assert!(
                        handler_src.contains("Authenticated("),
                        "RBAC-обработчик {file_stem}::{handler_name} ({method} {path}) обязан требовать Authenticated"
                    );
                    assert_eq!(
                        csrf_on_mutate, is_mutating,
                        "Несогласованный флаг csrf_on_mutate для {method} {path}"
                    );
                    if is_mutating {
                        assert!(
                            handler_src.contains("require_csrf("),
                            "Мутирующий RBAC-обработчик {file_stem}::{handler_name} ({method} {path}) обязан вызывать require_csrf"
                        );
                    }
                }
            }
        }

        // 5. Живая проверка роутера: КАЖДЫЙ защищённый маршрут из манифеста отвечает 401 без сессии/PAT.
        let app = build_router(test_state(Settings::default()));
        for item in ROUTE_SECURITY_MANIFEST {
            if matches!(
                item.security,
                RouteSecurity::Public | RouteSecurity::WebhookHmac
            ) {
                continue;
            }
            let uri = substitute_path_params(item.path);
            let method: Method = item.method.parse().expect("valid HTTP method");
            let mut req_builder = Request::builder().method(method.clone()).uri(&uri);
            let body = if matches!(method, Method::POST | Method::PUT | Method::PATCH) {
                req_builder = req_builder.header(CONTENT_TYPE, "application/json");
                Body::from("{}")
            } else {
                Body::empty()
            };
            let resp = app
                .clone()
                .oneshot(req_builder.body(body).expect("build request"))
                .await
                .expect("oneshot");
            assert_eq!(
                resp.status(),
                StatusCode::UNAUTHORIZED,
                "Защищённый маршрут {} {} (URI {uri}) обязан возвращать 401 без аутентификации, получено {}",
                item.method,
                item.path,
                resp.status()
            );
        }
    }
}
