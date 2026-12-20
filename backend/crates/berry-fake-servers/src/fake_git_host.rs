//! Фиктивный GitHub-совместимый REST git-хост в памяти процесса.
//!
//! Поддерживает подмножество GitHub REST API, используемое git-провайдером `berry`:
//! - `GET /health`
//! - `GET /repos/{owner}/{repo}`
//! - `GET /repos/{owner}/{repo}/pulls` (с фильтрами `state`, `head`, `base`)
//! - `POST /repos/{owner}/{repo}/pulls`
//! - `GET /repos/{owner}/{repo}/pulls/{number}`
//! - `PATCH /repos/{owner}/{repo}/pulls/{number}`
//! - `GET /repos/{owner}/{repo}/commits/{sha}/status`
//! - `GET /repos/{owner}/{repo}/pulls/{number}/reviews`
//! - `GET /_fake/requests` (журнал принятых запросов без значений токенов)

use std::collections::{BTreeMap, HashMap};
use std::sync::Arc;

use axum::Router;
use axum::body::Bytes;
use axum::extract::{Path, Query, State};
use axum::response::{IntoResponse, Json, Response};
use axum::routing::get;
use berry_core::{AppError, Result};
use chrono::Utc;
use http::{HeaderMap, StatusCode, header};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use tokio::sync::RwLock;

/// Хост по умолчанию.
pub const DEFAULT_HOST: &str = "127.0.0.1";
/// Порт по умолчанию.
pub const DEFAULT_PORT: u16 = 8002;
/// Ветка по умолчанию для автоматически создаваемых репозиториев.
pub const DEFAULT_BRANCH: &str = "main";
/// Имя заголовка версии API GitHub.
pub const API_VERSION_HEADER: &str = "x-github-api-version";
/// Ожидаемая версия GitHub REST API.
pub const EXPECTED_API_VERSION: &str = "2022-11-28";

/// Запись журнала принятых запросов (без секретов и значений заголовка `Authorization`).
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct RequestLogEntry {
    pub method: String,
    pub path: String,
    pub authorized: bool,
    pub api_version: Option<String>,
}

/// Отзыв (review) на pull request в форме GitHub REST.
#[derive(Debug, Clone, Serialize, Deserialize)]
struct PullRequestReview {
    id: u64,
    state: String,
    body: String,
    user: ReviewUser,
    submitted_at: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct ReviewUser {
    login: String,
}

/// Pull request в памяти фиктивного хоста.
#[derive(Debug, Clone)]
struct PullRequest {
    number: u64,
    state: String,
    title: String,
    body: String,
    head: String,
    head_sha: String,
    base: String,
    draft: bool,
    merged: bool,
    owner: String,
    repo: String,
    created_at: String,
    updated_at: String,
    reviews: Vec<PullRequestReview>,
}

impl PullRequest {
    fn payload(&self) -> Value {
        let full_name = format!("{}/{}", self.owner, self.repo);
        json!({
            "id": self.number,
            "number": self.number,
            "state": self.state,
            "title": self.title,
            "body": self.body,
            "draft": self.draft,
            "head": {
                "ref": self.head,
                "label": format!("{}:{}", self.owner, self.head),
                "sha": self.head_sha,
            },
            "base": {
                "ref": self.base,
                "label": format!("{}:{}", self.owner, self.base),
            },
            "html_url": format!("https://github.com/{full_name}/pull/{}", self.number),
            "url": format!("https://api.github.com/repos/{full_name}/pulls/{}", self.number),
            "user": {"login": "berry-agent"},
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "merged": self.merged,
            "mergeable_state": "unknown",
        })
    }
}

#[derive(Debug, Clone)]
struct Repository {
    owner: String,
    name: String,
    default_branch: String,
    pulls: BTreeMap<u64, PullRequest>,
    next_number: u64,
    commit_statuses: HashMap<String, String>,
}

impl Repository {
    fn new(owner: String, name: String) -> Self {
        Self {
            owner,
            name,
            default_branch: DEFAULT_BRANCH.to_string(),
            pulls: BTreeMap::new(),
            next_number: 1,
            commit_statuses: HashMap::new(),
        }
    }

    fn payload(&self) -> Value {
        let full_name = format!("{}/{}", self.owner, self.name);
        json!({
            "id": stable_id(&full_name),
            "name": self.name,
            "full_name": full_name,
            "private": false,
            "owner": {"login": self.owner},
            "html_url": format!("https://github.com/{full_name}"),
            "clone_url": format!("https://github.com/{full_name}.git"),
            "default_branch": self.default_branch,
            "permissions": {
                "pull": true,
                "push": true,
                "admin": false,
            },
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        })
    }
}

#[derive(Debug, Default)]
struct Store {
    repositories: HashMap<(String, String), Repository>,
    requests: Vec<RequestLogEntry>,
}

impl Store {
    fn repo_mut(&mut self, owner: &str, repo: &str) -> &mut Repository {
        self.repositories
            .entry((owner.to_string(), repo.to_string()))
            .or_insert_with(|| Repository::new(owner.to_string(), repo.to_string()))
    }

    fn record(
        &mut self,
        method: &str,
        path: String,
        authorized: bool,
        api_version: Option<String>,
    ) {
        self.requests.push(RequestLogEntry {
            method: method.to_string(),
            path,
            authorized,
            api_version,
        });
    }
}

#[derive(Debug)]
struct GitHostState {
    expected_token: Option<String>,
    store: RwLock<Store>,
}

#[derive(Debug, Default, Deserialize)]
struct ListPullsQuery {
    state: Option<String>,
    head: Option<String>,
    base: Option<String>,
}

fn stable_id(value: &str) -> u32 {
    let digest = Sha256::digest(value.as_bytes());
    let num = u32::from_be_bytes([digest[0], digest[1], digest[2], digest[3]]);
    num % 100_000
}

fn deterministic_sha(seed: &str) -> String {
    let digest = Sha256::digest(seed.as_bytes());
    let mut hex = String::with_capacity(40);
    for byte in &digest[..20] {
        use std::fmt::Write;
        let _ = write!(&mut hex, "{byte:02x}");
    }
    hex
}

fn extract_api_version(headers: &HeaderMap) -> Option<String> {
    headers
        .get(API_VERSION_HEADER)
        .and_then(|v| v.to_str().ok())
        .map(ToOwned::to_owned)
}

fn is_authorized(headers: &HeaderMap, expected_token: Option<&str>) -> bool {
    let Some(raw) = headers
        .get(header::AUTHORIZATION)
        .and_then(|v| v.to_str().ok())
    else {
        return false;
    };
    let Some((scheme, token)) = raw.split_once(' ') else {
        return false;
    };
    if !scheme.eq_ignore_ascii_case("bearer") {
        return false;
    }
    let trimmed = token.trim();
    if trimmed.is_empty() {
        return false;
    }
    match expected_token {
        Some(expected) => trimmed == expected,
        None => true,
    }
}

fn github_error(status: StatusCode, message: &str, errors: Option<Vec<Value>>) -> Response {
    let mut body = json!({
        "message": message,
        "documentation_url": "https://docs.github.com/rest",
    });
    if let Some(errs) = errors
        && let Some(obj) = body.as_object_mut()
    {
        obj.insert("errors".to_string(), Value::Array(errs));
    }
    (status, Json(body)).into_response()
}

fn unauthorized_response() -> Response {
    github_error(StatusCode::UNAUTHORIZED, "Bad credentials", None)
}

fn value_as_non_empty_trimmed_str(value: Option<&Value>) -> String {
    match value {
        Some(Value::String(s)) => s.trim().to_string(),
        Some(Value::Null) | None => String::new(),
        Some(other) => other.to_string().trim().to_string(),
    }
}

async fn health_handler() -> Json<Value> {
    Json(json!({"status": "ok"}))
}

async fn requests_log_handler(State(state): State<Arc<GitHostState>>) -> Json<Value> {
    let store = state.store.read().await;
    Json(json!({"requests": store.requests}))
}

async fn get_repository_handler(
    State(state): State<Arc<GitHostState>>,
    Path((owner, repo)): Path<(String, String)>,
    headers: HeaderMap,
) -> Response {
    let authed = is_authorized(&headers, state.expected_token.as_deref());
    let api_version = extract_api_version(&headers);
    let mut store = state.store.write().await;
    store.record("GET", format!("/repos/{owner}/{repo}"), authed, api_version);
    if !authed {
        return unauthorized_response();
    }
    let payload = store.repo_mut(&owner, &repo).payload();
    Json(payload).into_response()
}

async fn list_pulls_handler(
    State(state): State<Arc<GitHostState>>,
    Path((owner, repo)): Path<(String, String)>,
    Query(query): Query<ListPullsQuery>,
    headers: HeaderMap,
) -> Response {
    let authed = is_authorized(&headers, state.expected_token.as_deref());
    let api_version = extract_api_version(&headers);
    let mut store = state.store.write().await;
    store.record(
        "GET",
        format!("/repos/{owner}/{repo}/pulls"),
        authed,
        api_version,
    );
    if !authed {
        return unauthorized_response();
    }
    let repository = store.repo_mut(&owner, &repo);
    let pulls: Vec<Value> = repository
        .pulls
        .values()
        .filter(|pr| {
            if let Some(ref wanted_state) = query.state
                && wanted_state != "all"
                && pr.state != *wanted_state
            {
                return false;
            }
            if let Some(ref wanted_head) = query.head {
                let labeled = format!("{}:{}", pr.owner, pr.head);
                if pr.head != *wanted_head && labeled != *wanted_head {
                    return false;
                }
            }
            if let Some(ref wanted_base) = query.base
                && pr.base != *wanted_base
            {
                return false;
            }
            true
        })
        .map(PullRequest::payload)
        .collect();
    Json(pulls).into_response()
}

async fn create_pull_handler(
    State(state): State<Arc<GitHostState>>,
    Path((owner, repo)): Path<(String, String)>,
    headers: HeaderMap,
    raw_body: Bytes,
) -> Response {
    let authed = is_authorized(&headers, state.expected_token.as_deref());
    let api_version = extract_api_version(&headers);
    let mut store = state.store.write().await;
    store.record(
        "POST",
        format!("/repos/{owner}/{repo}/pulls"),
        authed,
        api_version,
    );
    if !authed {
        return unauthorized_response();
    }

    let body: Value = match serde_json::from_slice(&raw_body) {
        Ok(v) => v,
        Err(_) => return github_error(StatusCode::BAD_REQUEST, "Problems parsing JSON", None),
    };
    let Some(obj) = body.as_object() else {
        return github_error(StatusCode::BAD_REQUEST, "Problems parsing JSON", None);
    };

    let title = value_as_non_empty_trimmed_str(obj.get("title"));
    let head = value_as_non_empty_trimmed_str(obj.get("head"));
    let base = value_as_non_empty_trimmed_str(obj.get("base"));
    let mut problems = Vec::new();
    if title.is_empty() {
        problems
            .push(json!({"resource": "PullRequest", "field": "title", "code": "missing_field"}));
    }
    if head.is_empty() {
        problems.push(json!({"resource": "PullRequest", "field": "head", "code": "missing_field"}));
    }
    if base.is_empty() {
        problems.push(json!({"resource": "PullRequest", "field": "base", "code": "missing_field"}));
    }
    if !problems.is_empty() {
        return github_error(
            StatusCode::UNPROCESSABLE_ENTITY,
            "Validation Failed",
            Some(problems),
        );
    }

    let pr_body = match obj.get("body") {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Null) | None => String::new(),
        Some(other) => other.to_string(),
    };
    let draft = obj.get("draft").and_then(Value::as_bool).unwrap_or(false);

    let repository = store.repo_mut(&owner, &repo);
    let number = repository.next_number;
    repository.next_number += 1;
    let now = Utc::now().to_rfc3339();
    let head_sha = deterministic_sha(&format!("{owner}/{repo}/{head}/{number}"));
    let pull = PullRequest {
        number,
        state: "open".to_string(),
        title,
        body: pr_body,
        head,
        head_sha,
        base,
        draft,
        merged: false,
        owner: owner.clone(),
        repo: repo.clone(),
        created_at: now.clone(),
        updated_at: now,
        reviews: Vec::new(),
    };
    let payload = pull.payload();
    repository.pulls.insert(number, pull);
    (StatusCode::CREATED, Json(payload)).into_response()
}

async fn get_pull_handler(
    State(state): State<Arc<GitHostState>>,
    Path((owner, repo, number)): Path<(String, String, u64)>,
    headers: HeaderMap,
) -> Response {
    let authed = is_authorized(&headers, state.expected_token.as_deref());
    let api_version = extract_api_version(&headers);
    let mut store = state.store.write().await;
    store.record(
        "GET",
        format!("/repos/{owner}/{repo}/pulls/{number}"),
        authed,
        api_version,
    );
    if !authed {
        return unauthorized_response();
    }
    let repository = store.repo_mut(&owner, &repo);
    let Some(pull) = repository.pulls.get(&number) else {
        return github_error(StatusCode::NOT_FOUND, "Not Found", None);
    };
    Json(pull.payload()).into_response()
}

async fn patch_pull_handler(
    State(state): State<Arc<GitHostState>>,
    Path((owner, repo, number)): Path<(String, String, u64)>,
    headers: HeaderMap,
    raw_body: Bytes,
) -> Response {
    let authed = is_authorized(&headers, state.expected_token.as_deref());
    let api_version = extract_api_version(&headers);
    let mut store = state.store.write().await;
    store.record(
        "PATCH",
        format!("/repos/{owner}/{repo}/pulls/{number}"),
        authed,
        api_version,
    );
    if !authed {
        return unauthorized_response();
    }

    let body: Value = match serde_json::from_slice(&raw_body) {
        Ok(v) => v,
        Err(_) => return github_error(StatusCode::BAD_REQUEST, "Problems parsing JSON", None),
    };
    let Some(obj) = body.as_object() else {
        return github_error(StatusCode::BAD_REQUEST, "Problems parsing JSON", None);
    };

    let repository = store.repo_mut(&owner, &repo);
    let Some(pull) = repository.pulls.get_mut(&number) else {
        return github_error(StatusCode::NOT_FOUND, "Not Found", None);
    };

    if let Some(title_val) = obj.get("title") {
        let trimmed = value_as_non_empty_trimmed_str(Some(title_val));
        if trimmed.is_empty() {
            return github_error(
                StatusCode::UNPROCESSABLE_ENTITY,
                "Validation Failed",
                Some(vec![json!({
                    "resource": "PullRequest",
                    "field": "title",
                    "code": "invalid"
                })]),
            );
        }
        pull.title = trimmed;
    }
    if let Some(body_val) = obj.get("body") {
        pull.body = match body_val {
            Value::String(s) => s.clone(),
            Value::Null => String::new(),
            other => other.to_string(),
        };
    }
    if let Some(base_val) = obj.get("base") {
        let trimmed = value_as_non_empty_trimmed_str(Some(base_val));
        if !trimmed.is_empty() {
            pull.base = trimmed;
        }
    }
    if let Some(state_val) = obj.get("state").and_then(Value::as_str) {
        match state_val {
            "open" | "closed" => pull.state = state_val.to_string(),
            _ => {
                return github_error(
                    StatusCode::UNPROCESSABLE_ENTITY,
                    "Validation Failed",
                    Some(vec![json!({
                        "resource": "PullRequest",
                        "field": "state",
                        "code": "invalid"
                    })]),
                );
            }
        }
    }
    if let Some(draft) = obj.get("draft").and_then(Value::as_bool) {
        pull.draft = draft;
    }
    if let Some(merged) = obj.get("merged").and_then(Value::as_bool) {
        pull.merged = merged;
        if merged {
            pull.state = "closed".to_string();
        }
    }
    pull.updated_at = Utc::now().to_rfc3339();
    Json(pull.payload()).into_response()
}

async fn get_commit_status_handler(
    State(state): State<Arc<GitHostState>>,
    Path((owner, repo, sha)): Path<(String, String, String)>,
    headers: HeaderMap,
) -> Response {
    let authed = is_authorized(&headers, state.expected_token.as_deref());
    let api_version = extract_api_version(&headers);
    let mut store = state.store.write().await;
    store.record(
        "GET",
        format!("/repos/{owner}/{repo}/commits/{sha}/status"),
        authed,
        api_version,
    );
    if !authed {
        return unauthorized_response();
    }
    let repository = store.repo_mut(&owner, &repo);
    let commit_state = repository
        .commit_statuses
        .get(&sha)
        .cloned()
        .unwrap_or_else(|| "success".to_string());
    let repo_payload = repository.payload();
    Json(json!({
        "state": commit_state,
        "sha": sha,
        "total_count": 0,
        "statuses": [],
        "repository": repo_payload,
    }))
    .into_response()
}

async fn get_pull_reviews_handler(
    State(state): State<Arc<GitHostState>>,
    Path((owner, repo, number)): Path<(String, String, u64)>,
    headers: HeaderMap,
) -> Response {
    let authed = is_authorized(&headers, state.expected_token.as_deref());
    let api_version = extract_api_version(&headers);
    let mut store = state.store.write().await;
    store.record(
        "GET",
        format!("/repos/{owner}/{repo}/pulls/{number}/reviews"),
        authed,
        api_version,
    );
    if !authed {
        return unauthorized_response();
    }
    let repository = store.repo_mut(&owner, &repo);
    let Some(pull) = repository.pulls.get(&number) else {
        return github_error(StatusCode::NOT_FOUND, "Not Found", None);
    };
    Json(&pull.reviews).into_response()
}

/// Создаёт `axum::Router` фиктивного GitHub REST git-хоста.
///
/// Если `token` не задан (`None`), принимается любой непустой `Authorization: Bearer <token>`.
pub fn fake_git_host_router(token: Option<String>) -> Router {
    let state = Arc::new(GitHostState {
        expected_token: token.filter(|t| !t.is_empty()),
        store: RwLock::new(Store::default()),
    });
    Router::new()
        .route("/health", get(health_handler))
        .route("/_fake/requests", get(requests_log_handler))
        .route("/repos/{owner}/{repo}", get(get_repository_handler))
        .route(
            "/repos/{owner}/{repo}/pulls",
            get(list_pulls_handler).post(create_pull_handler),
        )
        .route(
            "/repos/{owner}/{repo}/pulls/{number}",
            get(get_pull_handler).patch(patch_pull_handler),
        )
        .route(
            "/repos/{owner}/{repo}/commits/{sha}/status",
            get(get_commit_status_handler),
        )
        .route(
            "/repos/{owner}/{repo}/pulls/{number}/reviews",
            get(get_pull_reviews_handler),
        )
        .with_state(state)
}

/// Запускает HTTP-сервер фиктивного GitHub REST git-хоста.
pub async fn serve_fake_git_host(host: &str, port: u16, token: Option<String>) -> Result<()> {
    let addr = format!("{host}:{port}");
    let listener = tokio::net::TcpListener::bind(&addr)
        .await
        .map_err(|err| AppError::internal(format!("Не удалось открыть сокет {addr}: {err}")))?;
    tracing::info!(address = %addr, "Запуск фиктивного GitHub REST git-хоста");
    axum::serve(listener, fake_git_host_router(token))
        .await
        .map_err(|err| AppError::internal(format!("Ошибка сервера fake_git_host на {addr}: {err}")))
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
    ) -> (StatusCode, Value) {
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
        let bytes = resp.into_body().collect().await.unwrap().to_bytes();
        let json_val: Value = serde_json::from_slice(&bytes).unwrap();
        (status, json_val)
    }

    #[tokio::test]
    async fn health_auth_and_request_log_without_secret_leak() {
        let app = fake_git_host_router(Some("secret-token".to_string()));

        let (status, body) = send(&app, "GET", "/health", &[], None).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body, json!({"status": "ok"}));

        let (status, body) = send(&app, "GET", "/repos/berry/tools", &[], None).await;
        assert_eq!(status, StatusCode::UNAUTHORIZED);
        assert_eq!(body["message"], "Bad credentials");

        let (status, _) = send(
            &app,
            "GET",
            "/repos/berry/tools",
            &[("Authorization", "Bearer wrong-token")],
            None,
        )
        .await;
        assert_eq!(status, StatusCode::UNAUTHORIZED);

        let (status, repo) = send(
            &app,
            "GET",
            "/repos/berry/tools",
            &[
                ("Authorization", "Bearer secret-token"),
                ("X-GitHub-Api-Version", "2022-11-28"),
            ],
            None,
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(repo["full_name"], "berry/tools");
        assert_eq!(repo["default_branch"], "main");
        assert_eq!(repo["owner"]["login"], "berry");

        let (status, log) = send(&app, "GET", "/_fake/requests", &[], None).await;
        assert_eq!(status, StatusCode::OK);
        let serialized = serde_json::to_string(&log).unwrap();
        assert!(!serialized.contains("secret-token"));
        assert!(!serialized.contains("wrong-token"));
        let entries = log["requests"].as_array().unwrap();
        assert_eq!(entries.len(), 3);
        assert_eq!(entries[0]["authorized"], false);
        assert_eq!(entries[2]["authorized"], true);
        assert_eq!(entries[2]["api_version"], "2022-11-28");
    }

    #[tokio::test]
    async fn pull_request_crud_status_and_reviews() {
        let app = fake_git_host_router(None);
        let auth = [("Authorization", "Bearer any-nonempty-token")];

        // Validation error when title is missing
        let (status, err) = send(
            &app,
            "POST",
            "/repos/berry/tools/pulls",
            &auth,
            Some(json!({"head": "feat", "base": "main"})),
        )
        .await;
        assert_eq!(status, StatusCode::UNPROCESSABLE_ENTITY);
        assert_eq!(err["message"], "Validation Failed");

        // Create PR #1
        let (status, pr) = send(
            &app,
            "POST",
            "/repos/berry/tools/pulls",
            &auth,
            Some(json!({
                "title": "Правки",
                "head": "feature-1",
                "base": "main",
                "body": "Описание",
                "draft": true
            })),
        )
        .await;
        assert_eq!(status, StatusCode::CREATED);
        assert_eq!(pr["number"], 1);
        assert_eq!(pr["state"], "open");
        assert_eq!(pr["draft"], true);
        assert_eq!(pr["head"]["ref"], "feature-1");
        assert!(pr["html_url"].as_str().unwrap().ends_with("/pull/1"));
        let sha = pr["head"]["sha"].as_str().unwrap().to_string();
        assert_eq!(sha.len(), 40);

        // Filter list by head/base/state
        let (status, list) = send(
            &app,
            "GET",
            "/repos/berry/tools/pulls?state=open&head=berry:feature-1&base=main",
            &auth,
            None,
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(list.as_array().unwrap().len(), 1);

        // PATCH PR #1
        let (status, patched) = send(
            &app,
            "PATCH",
            "/repos/berry/tools/pulls/1",
            &auth,
            Some(json!({"title": "Обновлённый PR", "body": "Новое описание", "draft": false})),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(patched["title"], "Обновлённый PR");
        assert_eq!(patched["body"], "Новое описание");
        assert_eq!(patched["draft"], false);

        // GET PR #1
        let (status, fetched) = send(&app, "GET", "/repos/berry/tools/pulls/1", &auth, None).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(fetched["title"], "Обновлённый PR");

        // GET commit status
        let (status, ci) = send(
            &app,
            "GET",
            &format!("/repos/berry/tools/commits/{sha}/status"),
            &auth,
            None,
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(ci["state"], "success");
        assert_eq!(ci["sha"], sha);

        // GET reviews
        let (status, reviews) = send(
            &app,
            "GET",
            "/repos/berry/tools/pulls/1/reviews",
            &auth,
            None,
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(reviews, json!([]));

        // Unknown PR returns 404
        let (status, _) = send(&app, "GET", "/repos/berry/tools/pulls/999", &auth, None).await;
        assert_eq!(status, StatusCode::NOT_FOUND);

        // PATCH invalid state -> 422, merged -> closed
        let (status, _) = send(
            &app,
            "PATCH",
            "/repos/berry/tools/pulls/1",
            &auth,
            Some(json!({"state": "invalid"})),
        )
        .await;
        assert_eq!(status, StatusCode::UNPROCESSABLE_ENTITY);

        let (status, merged_pr) = send(
            &app,
            "PATCH",
            "/repos/berry/tools/pulls/1",
            &auth,
            Some(json!({"merged": true})),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(merged_pr["merged"], true);
        assert_eq!(merged_pr["state"], "closed");

        // Filter state=open now returns empty list
        let (status, open_list) = send(
            &app,
            "GET",
            "/repos/berry/tools/pulls?state=open",
            &auth,
            None,
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(open_list.as_array().unwrap().len(), 0);
    }
}
