//! Фиктивный MCP-сервер (Streamable HTTP/SSE JSON-RPC 2.0) для integration, eval и e2e.
//!
//! Поддерживает:
//! - `GET /health`
//! - `POST /mcp` (`initialize`, `notifications/initialized`, `tools/list`, `tools/call`)
//! - `DELETE /mcp` (завершение активной сессии `Mcp-Session-Id`)
//! - Опциональную Bearer-авторизацию (параметр `token` или `BERRY_FAKE_MCP_TOKEN`)
//! - Ответ в формате `application/json` или `text/event-stream` (SSE) в зависимости от `Accept`
//! - Тулзы `echo(text)` и `sum(a, b)`

use std::collections::HashSet;
use std::sync::Arc;

use axum::Router;
use axum::body::Bytes;
use axum::extract::State;
use axum::response::{IntoResponse, Json, Response};
use axum::routing::{get, post};
use berry_core::{AppError, Result};
use http::header::{self, HeaderName};
use http::{HeaderMap, HeaderValue, StatusCode};
use serde_json::{Map, Value, json};
use tokio::sync::RwLock;
use uuid::Uuid;

/// Хост по умолчанию.
pub const DEFAULT_HOST: &str = "127.0.0.1";
/// Порт по умолчанию.
pub const DEFAULT_PORT: u16 = 8003;
/// Имя сервера в ответе `initialize`.
pub const DEFAULT_SERVER_NAME: &str = "berry-fake-mcp";
/// Версия сервера в ответе `initialize`.
pub const DEFAULT_SERVER_VERSION: &str = "1.0.0";
/// Версия протокола MCP в ответе `initialize`.
pub const PROTOCOL_VERSION: &str = "2024-11-05";
/// Заголовок идентификатора сессии MCP.
pub const SESSION_HEADER: &str = "Mcp-Session-Id";
/// Переменная окружения с опциональным Bearer-секретом.
pub const CREDENTIAL_ENV: &str = "BERRY_FAKE_MCP_TOKEN";

/// Код ошибки JSON-RPC 2.0: неизвестный метод.
pub const METHOD_NOT_FOUND: i64 = -32601;
/// Код ошибки JSON-RPC 2.0: некорректный запрос.
pub const INVALID_REQUEST: i64 = -32600;
/// Код ошибки JSON-RPC 2.0: некорректные параметры.
pub const INVALID_PARAMS: i64 = -32602;

const SESSION_HEADER_LOWER: &str = "mcp-session-id";

#[derive(Debug)]
struct McpState {
    expected_token: Option<String>,
    sessions: RwLock<HashSet<String>>,
}

fn tool_definitions() -> Value {
    json!([
        {
            "name": "echo",
            "description": "Возвращает переданный текст без изменений.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"}
                },
                "required": ["text"]
            }
        },
        {
            "name": "sum",
            "description": "Складывает два числа и возвращает сумму.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "a": {"type": "number"},
                    "b": {"type": "number"}
                },
                "required": ["a", "b"]
            }
        }
    ])
}

fn text_result(text: impl Into<String>, is_error: bool) -> Value {
    json!({
        "content": [{"type": "text", "text": text.into()}],
        "isError": is_error,
    })
}

fn call_tool(name: &str, arguments: &Map<String, Value>) -> Value {
    match name {
        "echo" => match arguments.get("text").and_then(Value::as_str) {
            Some(text) => text_result(text, false),
            None => text_result("Аргумент text должен быть строкой", true),
        },
        "sum" => {
            let Some(Value::Number(first)) = arguments.get("a") else {
                return text_result("Аргумент a должен быть числом", true);
            };
            let Some(Value::Number(second)) = arguments.get("b") else {
                return text_result("Аргумент b должен быть числом", true);
            };
            let formatted = if let (Some(x), Some(y)) = (first.as_i64(), second.as_i64())
                && let Some(sum) = x.checked_add(y)
            {
                sum.to_string()
            } else if let (Some(x), Some(y)) = (first.as_u64(), second.as_u64())
                && let Some(sum) = x.checked_add(y)
            {
                sum.to_string()
            } else if let (Some(x), Some(y)) = (first.as_f64(), second.as_f64()) {
                (x + y).to_string()
            } else {
                return text_result("Аргументы a и b должны быть конечными числами", true);
            };
            text_result(formatted, false)
        }
        _ => text_result(format!("Неизвестный тулз: {name}"), true),
    }
}

fn jsonrpc_result(payload: Value, request_id: Value) -> Value {
    json!({
        "jsonrpc": "2.0",
        "id": request_id,
        "result": payload,
    })
}

fn jsonrpc_error(request_id: Value, code: i64, message: impl Into<String>) -> Value {
    json!({
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {
            "code": code,
            "message": message.into(),
        }
    })
}

fn is_authorized(headers: &HeaderMap, expected_token: Option<&str>) -> bool {
    let Some(expected) = expected_token else {
        return true;
    };
    let Some(raw) = headers
        .get(header::AUTHORIZATION)
        .and_then(|v| v.to_str().ok())
    else {
        return false;
    };
    let Some((scheme, value)) = raw.split_once(' ') else {
        return false;
    };
    scheme.eq_ignore_ascii_case("bearer") && value.trim() == expected
}

fn wants_sse(headers: &HeaderMap) -> bool {
    let Some(accept) = headers.get(header::ACCEPT).and_then(|v| v.to_str().ok()) else {
        return false;
    };
    let mut has_sse = false;
    let mut has_json = false;
    for part in accept.split(',') {
        let media = part.split(';').next().unwrap_or_default().trim();
        if media.eq_ignore_ascii_case("text/event-stream") {
            has_sse = true;
        } else if media.eq_ignore_ascii_case("application/json") {
            has_json = true;
        }
    }
    has_sse && !has_json
}

fn rpc_response(payload: Value, sse: bool, session_id: Option<&str>) -> Response {
    let mut headers = HeaderMap::new();
    if let Some(sid) = session_id
        && let Ok(val) = HeaderValue::from_str(sid)
    {
        headers.insert(HeaderName::from_static(SESSION_HEADER_LOWER), val);
    }

    if !sse {
        return (StatusCode::OK, headers, Json(payload)).into_response();
    }

    let encoded = serde_json::to_string(&payload).unwrap_or_else(|_| "{}".to_string());
    let body = format!("event: message\ndata: {encoded}\n\n");
    headers.insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("text/event-stream"),
    );
    headers.insert(header::CACHE_CONTROL, HeaderValue::from_static("no-cache"));
    (StatusCode::OK, headers, body).into_response()
}

fn unauthorized_response() -> Response {
    (
        StatusCode::UNAUTHORIZED,
        Json(json!({
            "error": "unauthorized",
            "message": "Требуется корректный токен",
        })),
    )
        .into_response()
}

fn session_not_found_response() -> Response {
    (
        StatusCode::NOT_FOUND,
        Json(json!({
            "error": "session_not_found",
            "message": "Сессия MCP неизвестна",
        })),
    )
        .into_response()
}

async fn health_handler() -> Json<Value> {
    Json(json!({"status": "ok"}))
}

async fn mcp_post_handler(
    State(state): State<Arc<McpState>>,
    headers: HeaderMap,
    raw_body: Bytes,
) -> Response {
    if !is_authorized(&headers, state.expected_token.as_deref()) {
        return unauthorized_response();
    }

    if let Some(sid_header) = headers.get(SESSION_HEADER_LOWER) {
        let valid_session = match sid_header.to_str() {
            Ok(sid) => state.sessions.read().await.contains(sid),
            Err(_) => false,
        };
        if !valid_session {
            return session_not_found_response();
        }
    }

    let body: Value = match serde_json::from_slice(&raw_body) {
        Ok(v) => v,
        Err(_) => {
            return (
                StatusCode::BAD_REQUEST,
                Json(jsonrpc_error(
                    Value::Null,
                    INVALID_REQUEST,
                    "Тело запроса не содержит JSON",
                )),
            )
                .into_response();
        }
    };
    let Some(obj) = body.as_object() else {
        return (
            StatusCode::BAD_REQUEST,
            Json(jsonrpc_error(
                Value::Null,
                INVALID_REQUEST,
                "Тело запроса должно быть объектом",
            )),
        )
            .into_response();
    };

    let method = obj
        .get("method")
        .and_then(Value::as_str)
        .unwrap_or_default();
    let empty_map = Map::new();
    let params = obj
        .get("params")
        .and_then(Value::as_object)
        .unwrap_or(&empty_map);
    let is_notification = !obj.contains_key("id");
    let request_id = obj.get("id").cloned().unwrap_or(Value::Null);
    let sse = wants_sse(&headers);

    match method {
        "initialize" => {
            let session_id = format!("mcp-session-{}", Uuid::new_v4().simple());
            state.sessions.write().await.insert(session_id.clone());
            let payload = jsonrpc_result(
                json!({
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": false}},
                    "serverInfo": {
                        "name": DEFAULT_SERVER_NAME,
                        "version": DEFAULT_SERVER_VERSION,
                    },
                }),
                request_id,
            );
            rpc_response(payload, sse, Some(&session_id))
        }
        "notifications/initialized" => StatusCode::ACCEPTED.into_response(),
        "tools/list" => {
            let payload = jsonrpc_result(json!({"tools": tool_definitions()}), request_id);
            rpc_response(payload, sse, None)
        }
        "tools/call" => {
            let tool_name = params
                .get("name")
                .and_then(Value::as_str)
                .unwrap_or_default();
            let arguments = params
                .get("arguments")
                .and_then(Value::as_object)
                .unwrap_or(&empty_map);
            let payload = jsonrpc_result(call_tool(tool_name, arguments), request_id);
            rpc_response(payload, sse, None)
        }
        _ => {
            if is_notification {
                return StatusCode::ACCEPTED.into_response();
            }
            let payload = jsonrpc_error(
                request_id,
                METHOD_NOT_FOUND,
                format!("Неизвестный метод: {method}"),
            );
            rpc_response(payload, sse, None)
        }
    }
}

async fn mcp_delete_handler(State(state): State<Arc<McpState>>, headers: HeaderMap) -> Response {
    if !is_authorized(&headers, state.expected_token.as_deref()) {
        return unauthorized_response();
    }

    let Some(sid) = headers
        .get(SESSION_HEADER_LOWER)
        .and_then(|v| v.to_str().ok())
        .filter(|s| !s.is_empty())
    else {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({
                "error": "missing_session",
                "message": "Отсутствует заголовок Mcp-Session-Id",
            })),
        )
            .into_response();
    };

    let removed = state.sessions.write().await.remove(sid);
    if !removed {
        return session_not_found_response();
    }
    StatusCode::NO_CONTENT.into_response()
}

/// Создаёт `axum::Router` фиктивного MCP-сервера.
///
/// Если `token` не задан (`None`), сервер пытается прочитать секрет из переменной
/// окружения `BERRY_FAKE_MCP_TOKEN`; если и она пуста, проверка `Authorization` отключена.
pub fn fake_mcp_router(token: Option<String>) -> Router {
    let expected_token = token
        .filter(|t| !t.is_empty())
        .or_else(|| std::env::var(CREDENTIAL_ENV).ok().filter(|t| !t.is_empty()));
    let state = Arc::new(McpState {
        expected_token,
        sessions: RwLock::new(HashSet::new()),
    });
    Router::new()
        .route("/health", get(health_handler))
        .route("/mcp", post(mcp_post_handler).delete(mcp_delete_handler))
        .with_state(state)
}

/// Запускает HTTP-сервер фиктивного MCP-сервера.
pub async fn serve_fake_mcp(host: &str, port: u16, token: Option<String>) -> Result<()> {
    let addr = format!("{host}:{port}");
    let listener = tokio::net::TcpListener::bind(&addr)
        .await
        .map_err(|err| AppError::internal(format!("Не удалось открыть сокет {addr}: {err}")))?;
    tracing::info!(address = %addr, "Запуск фиктивного MCP-сервера");
    axum::serve(listener, fake_mcp_router(token))
        .await
        .map_err(|err| AppError::internal(format!("Ошибка сервера fake_mcp на {addr}: {err}")))
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::body::Body;
    use http::Request;
    use http_body_util::BodyExt;
    use tower::ServiceExt;

    async fn send(
        router: &Router,
        method: &str,
        uri: &str,
        headers_in: &[(&str, &str)],
        body: Option<Value>,
    ) -> (StatusCode, HeaderMap, String) {
        let mut builder = Request::builder().method(method).uri(uri);
        for (k, v) in headers_in {
            builder = builder.header(*k, *v);
        }
        let req_body = match body {
            Some(v) => {
                builder = builder.header(header::CONTENT_TYPE, "application/json");
                Body::from(serde_json::to_vec(&v).unwrap())
            }
            None => Body::empty(),
        };
        let req = builder.body(req_body).unwrap();
        let resp = router.clone().oneshot(req).await.unwrap();
        let status = resp.status();
        let headers = resp.headers().clone();
        let bytes = resp.into_body().collect().await.unwrap().to_bytes();
        (status, headers, String::from_utf8(bytes.to_vec()).unwrap())
    }

    #[tokio::test]
    async fn full_mcp_lifecycle_json_and_delete_session() {
        let app = fake_mcp_router(None);

        let (status, _, body) = send(&app, "GET", "/health", &[], None).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(
            serde_json::from_str::<Value>(&body).unwrap(),
            json!({"status": "ok"})
        );

        // initialize
        let (status, headers, body) = send(
            &app,
            "POST",
            "/mcp",
            &[],
            Some(json!({"jsonrpc": "2.0", "id": 1, "method": "initialize"})),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let session_id = headers
            .get("mcp-session-id")
            .unwrap()
            .to_str()
            .unwrap()
            .to_string();
        assert!(session_id.starts_with("mcp-session-"));
        let init: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(init["result"]["serverInfo"]["name"], "berry-fake-mcp");
        assert_eq!(init["result"]["protocolVersion"], PROTOCOL_VERSION);

        // notifications/initialized
        let (status, _, body) = send(
            &app,
            "POST",
            "/mcp",
            &[(SESSION_HEADER, &session_id)],
            Some(json!({"jsonrpc": "2.0", "method": "notifications/initialized"})),
        )
        .await;
        assert_eq!(status, StatusCode::ACCEPTED);
        assert!(body.is_empty());

        // tools/list
        let (status, _, body) = send(
            &app,
            "POST",
            "/mcp",
            &[(SESSION_HEADER, &session_id)],
            Some(json!({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let list: Value = serde_json::from_str(&body).unwrap();
        let names: Vec<&str> = list["result"]["tools"]
            .as_array()
            .unwrap()
            .iter()
            .map(|t| t["name"].as_str().unwrap())
            .collect();
        assert_eq!(names, vec!["echo", "sum"]);

        // tools/call echo
        let (status, _, body) = send(
            &app,
            "POST",
            "/mcp",
            &[(SESSION_HEADER, &session_id)],
            Some(json!({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "echo", "arguments": {"text": "привет"}}
            })),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let echo: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(echo["result"]["content"][0]["text"], "привет");
        assert_eq!(echo["result"]["isError"], false);

        // tools/call sum (valid & invalid)
        let (status, _, body) = send(
            &app,
            "POST",
            "/mcp",
            &[(SESSION_HEADER, &session_id)],
            Some(json!({
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "sum", "arguments": {"a": 2, "b": 3}}
            })),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let sum: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(sum["result"]["content"][0]["text"], "5");
        assert_eq!(sum["result"]["isError"], false);

        let (status, _, body) = send(
            &app,
            "POST",
            "/mcp",
            &[(SESSION_HEADER, &session_id)],
            Some(json!({
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "sum", "arguments": {"a": "x", "b": 3}}
            })),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let bad_sum: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(bad_sum["result"]["isError"], true);

        // Unknown method -> -32601
        let (status, _, body) = send(
            &app,
            "POST",
            "/mcp",
            &[(SESSION_HEADER, &session_id)],
            Some(json!({"jsonrpc": "2.0", "id": 7, "method": "tools/unknown"})),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let err: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(err["id"], 7);
        assert_eq!(err["error"]["code"], METHOD_NOT_FOUND);

        // DELETE /mcp terminates session
        let (status, _, _) = send(
            &app,
            "DELETE",
            "/mcp",
            &[(SESSION_HEADER, &session_id)],
            None,
        )
        .await;
        assert_eq!(status, StatusCode::NO_CONTENT);

        // Using deleted session -> 404
        let (status, _, _) = send(
            &app,
            "POST",
            "/mcp",
            &[(SESSION_HEADER, &session_id)],
            Some(json!({"jsonrpc": "2.0", "id": 8, "method": "tools/list"})),
        )
        .await;
        assert_eq!(status, StatusCode::NOT_FOUND);
    }

    #[tokio::test]
    async fn sse_negotiation_and_bearer_auth() {
        let app = fake_mcp_router(Some("mcp-secret".to_string()));

        // Without token -> 401
        let (status, _, _) = send(
            &app,
            "POST",
            "/mcp",
            &[],
            Some(json!({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})),
        )
        .await;
        assert_eq!(status, StatusCode::UNAUTHORIZED);

        // Wrong token -> 401
        let (status, _, _) = send(
            &app,
            "POST",
            "/mcp",
            &[("Authorization", "Bearer wrong")],
            Some(json!({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})),
        )
        .await;
        assert_eq!(status, StatusCode::UNAUTHORIZED);

        // Correct token + Accept: text/event-stream -> SSE frame
        let (status, headers, body) = send(
            &app,
            "POST",
            "/mcp",
            &[
                ("Authorization", "Bearer mcp-secret"),
                ("Accept", "text/event-stream"),
            ],
            Some(json!({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(
            headers.get(header::CONTENT_TYPE).unwrap(),
            "text/event-stream"
        );
        assert!(body.starts_with("event: message\ndata: "));
        let json_line = body
            .lines()
            .find_map(|line| line.strip_prefix("data: "))
            .unwrap();
        let parsed: Value = serde_json::from_str(json_line).unwrap();
        assert_eq!(parsed["result"]["tools"].as_array().unwrap().len(), 2);

        // DELETE without token -> 401
        let (status, _, _) = send(&app, "DELETE", "/mcp", &[], None).await;
        assert_eq!(status, StatusCode::UNAUTHORIZED);

        // Accept: application/json, text/event-stream -> JSON (не SSE)
        let (status, headers, _) = send(
            &app,
            "POST",
            "/mcp",
            &[
                ("Authorization", "Bearer mcp-secret"),
                ("Accept", "application/json, text/event-stream"),
            ],
            Some(json!({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert!(
            headers
                .get(header::CONTENT_TYPE)
                .unwrap()
                .to_str()
                .unwrap()
                .starts_with("application/json")
        );

        // Float sum, bool rejection, unknown tool, unknown notification, DELETE missing header
        let (status, _, body) = send(
            &app,
            "POST",
            "/mcp",
            &[("Authorization", "Bearer mcp-secret")],
            Some(json!({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "sum", "arguments": {"a": 1.5, "b": 2.25}}
            })),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let parsed: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(parsed["result"]["content"][0]["text"], "3.75");

        let (status, _, body) = send(
            &app,
            "POST",
            "/mcp",
            &[("Authorization", "Bearer mcp-secret")],
            Some(json!({
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "sum", "arguments": {"a": true, "b": 1}}
            })),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let parsed: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(parsed["result"]["isError"], true);

        let (status, _, body) = send(
            &app,
            "POST",
            "/mcp",
            &[("Authorization", "Bearer mcp-secret")],
            Some(json!({"jsonrpc": "2.0", "method": "notifications/custom"})),
        )
        .await;
        assert_eq!(status, StatusCode::ACCEPTED);
        assert!(body.is_empty());

        let (status, _, _) = send(
            &app,
            "DELETE",
            "/mcp",
            &[("Authorization", "Bearer mcp-secret")],
            None,
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
    }
}
