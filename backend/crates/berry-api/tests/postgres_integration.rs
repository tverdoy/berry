//! Комплексный набор интеграционных тестов `berry-api` против реального PostgreSQL 16.
//!
//! Тесты безопасно выключены по умолчанию (при отсутствии `BERRY_RUN_INTEGRATION=1` каждый тест
//! мгновенно завершается, чтобы DB-free `cargo test --workspace` проходил на 100% без БД).
//! Для запуска против изолированной БД выполните:
//! ```bash
//! BERRY_RUN_INTEGRATION=1 \
//! BERRY_DATABASE_URL="postgresql://berry:berry@127.0.0.1:5433/berry_wt_rust_backend_rewrite" \
//! BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS=true \
//! cargo test -p berry-api --test postgres_integration -- --test-threads=1
//! ```

use std::collections::HashMap;
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::Arc;
use std::time::Duration;

use async_trait::async_trait;
use berry_agent::{
    AgentSession, AgentTurn, ExecuteTurnRequest, STREAM_DELTA, SuspendTrigger, TURN_SUCCEEDED,
    TURN_WAITING_HUMAN, ToolKind, ToolMode, ToolSpec, TurnExecutionConfig,
    TurnExecutorBuildRequest, TurnRuntimeHooks, TurnToolExecutor, WaitingHumanRecord,
    append_stream_event, execute_turn, get_turn, list_messages,
};
use berry_api::{AppState, PROMETHEUS_CONTENT_TYPE, serve_api_on_listener};
use berry_core::{
    Actor, AppError, CryptoKeyring, Database, MIGRATIONS, RequestContext, Result as CoreResult,
    Settings, db::LEGACY_ALEMBIC_HEAD, with_context,
};
use berry_events::{
    EventCursor, ProjectionEngine, PublishInput, WorkspaceActivityProjection, publish_event,
};
use berry_fake_servers::fake_provider_router;
use berry_identity::hash_password;
use berry_observability::metrics;
use berry_office::{
    ApprovalKind, ArtifactKind, AskQuestionInput, CreateArtifactInput, OfficeApprovalBackend,
    RequestApprovalInput, ask_question, create_artifact, request_approval,
};
use berry_tools::{
    ApprovalBackend, DockerCli, ToolApprovalRequest, ToolBootstrapContext, ToolExecContext,
    ToolExecResult, ToolExecutorBuildInput, ToolExecutorImpl, ToolHandler, ToolProvider,
    ToolRegistryBuilder, ToolServices,
};
use berry_worker::{
    EnqueueInput, JobContext, JobHandler, NOOP_JOB, WorkerRegistry, claim_next, enqueue_pool,
    process_next,
};
use chrono::Utc;
use http::StatusCode;
use reqwest::Client;
use reqwest::header::{AUTHORIZATION, COOKIE, HeaderMap as ReqwestHeaderMap, SET_COOKIE};
use serde_json::{Value, json};
use sqlx::{Executor as _, PgConnection};
use tokio::net::TcpListener;
use tokio::process::Command;
use tokio::task::JoinHandle;
use tokio::time::timeout;
use tokio_stream::StreamExt;
use tokio_util::sync::CancellationToken;
use uuid::Uuid;

/// Возвращает URL БД для интеграционных тестов, если явно включён флаг `BERRY_RUN_INTEGRATION=1`.
fn integration_database_url() -> Option<String> {
    if std::env::var("BERRY_RUN_INTEGRATION").ok().as_deref() != Some("1") {
        return None;
    }
    let url = std::env::var("BERRY_INTEGRATION_DATABASE_URL")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .or_else(|| {
            std::env::var("BERRY_DATABASE_URL")
                .ok()
                .filter(|s| !s.trim().is_empty())
        })
        .expect(
            "При BERRY_RUN_INTEGRATION=1 необходимо задать BERRY_INTEGRATION_DATABASE_URL или BERRY_DATABASE_URL",
        );
    Some(url)
}

/// Формирует настройки тестового экземпляра API с заданным кольцом мастер-ключей.
fn build_test_settings(database_url: String, master_keys: Option<String>) -> Settings {
    let allow_private = std::env::var("BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS")
        .ok()
        .map(|v| matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes"))
        .unwrap_or(true);

    Settings {
        database_url,
        db_pool_size: 6,
        db_max_overflow: 4,
        session_cookie_secure: false,
        master_keys: master_keys
            .or_else(|| Some(format!("k1:{}", CryptoKeyring::generate_key_b64()))),
        master_key: None,
        agent_allow_private_provider_urls: allow_private,
        ..Settings::default()
    }
}

/// Подключается к PostgreSQL и гарантирует актуальную схему и партиции событий.
async fn connect_and_migrate(settings: &Settings) -> Database {
    let db = Database::connect(settings)
        .await
        .expect("подключение к интеграционной PostgreSQL");
    let status = db
        .run_migrations()
        .await
        .expect("применение миграций схемы");
    assert!(status.up_to_date, "миграции схемы должны быть актуальны");
    db
}

/// Управляемый экземпляр реального HTTP/SSE-сервера `berry-api` на эфемерном порту.
struct RunningApiServer {
    base_url: String,
    state: AppState,
    shutdown: CancellationToken,
    handle: JoinHandle<CoreResult<()>>,
}

impl RunningApiServer {
    /// Поднимает `berry-api` на `127.0.0.1:0` с реальным `EventFanout` и graceful shutdown.
    async fn start(db: Database, settings: Settings) -> Self {
        let state = AppState::new(db, Arc::new(settings));
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("привязка эфемерного TCP-порта API");
        let addr = listener.local_addr().expect("локальный адрес слушателя");
        let shutdown = CancellationToken::new();

        // Прогреваем EventFanout до приёма HTTP-соединений, чтобы LISTEN гарантированно был активен.
        state
            .fanout
            .ensure_started()
            .await
            .expect("запуск EventFanout LISTEN/NOTIFY");

        let server_state = state.clone();
        let server_shutdown = shutdown.clone();
        let handle = tokio::spawn(async move {
            serve_api_on_listener(server_state, listener, server_shutdown).await
        });

        Self {
            base_url: format!("http://{addr}"),
            state,
            shutdown,
            handle,
        }
    }

    fn url(&self, path: &str) -> String {
        format!("{}{}", self.base_url, path)
    }

    async fn stop(self) {
        self.shutdown.cancel();
        let _ = timeout(Duration::from_secs(5), self.handle).await;
    }
}

/// Учёт созданных тестом сущностей и их аккуратная очистка без `TRUNCATE` глобальных таблиц.
#[derive(Default)]
struct TestCleanup {
    workspace_ids: Vec<Uuid>,
    user_ids: Vec<Uuid>,
    usernames: Vec<String>,
    job_ids: Vec<Uuid>,
}

impl TestCleanup {
    fn track_workspace(&mut self, id: Uuid) {
        if !self.workspace_ids.contains(&id) {
            self.workspace_ids.push(id);
        }
    }

    fn track_user(&mut self, id: Uuid, username: impl Into<String>) {
        if !self.user_ids.contains(&id) {
            self.user_ids.push(id);
        }
        let uname = username.into();
        if !self.usernames.contains(&uname) {
            self.usernames.push(uname);
        }
    }

    fn track_job(&mut self, id: Uuid) {
        if !self.job_ids.contains(&id) {
            self.job_ids.push(id);
        }
    }

    /// Удаляет все строки, созданные текущим тестом, включая записи append-only журнала `events`
    /// с помощью `SET LOCAL berry.retention = 'on'`.
    async fn run(&self, db: &Database) {
        let ws_strings: Vec<String> = self.workspace_ids.iter().map(ToString::to_string).collect();
        let user_strings: Vec<String> = self.user_ids.iter().map(ToString::to_string).collect();

        let mut tx = db.pool().begin().await.expect("начало транзакции очистки");

        // 1. Удаляем фоновые задачи, привязанные к нашим workspace или явно отслеживаемые.
        if !self.workspace_ids.is_empty() || !self.job_ids.is_empty() {
            sqlx::query("DELETE FROM jobs WHERE workspace_id = ANY($1) OR id = ANY($2)")
                .bind(&self.workspace_ids)
                .bind(&self.job_ids)
                .execute(&mut *tx)
                .await
                .expect("очистка jobs");
        }

        // 2. Очищаем строки проекции активности для наших workspace.
        if !ws_strings.is_empty() {
            sqlx::query("DELETE FROM workspace_activity WHERE workspace_key = ANY($1)")
                .bind(&ws_strings)
                .execute(&mut *tx)
                .await
                .expect("очистка workspace_activity");
        }

        // 3. Удаляем рабочие пространства (каскадно чистят projects, tasks, artifacts, sessions и т.д.).
        if !self.workspace_ids.is_empty() {
            sqlx::query("DELETE FROM workspaces WHERE id = ANY($1)")
                .bind(&self.workspace_ids)
                .execute(&mut *tx)
                .await
                .expect("очистка workspaces");
        }

        // 4. Удаляем события и ключи идемпотентности текущего теста под `berry.retention = 'on'`.
        if !self.workspace_ids.is_empty() || !user_strings.is_empty() {
            sqlx::query("SET LOCAL berry.retention = 'on'")
                .execute(&mut *tx)
                .await
                .expect("включение режима retention для очистки events");

            sqlx::query(
                "DELETE FROM event_idempotency \
                 WHERE workspace_key = ANY($1) \
                    OR event_id IN ( \
                        SELECT id FROM events \
                        WHERE workspace_id = ANY($1) \
                           OR actor_id = ANY($2) \
                           OR payload->>'user_id' = ANY($2) \
                           OR payload->>'workspace_id' = ANY($3) \
                    )",
            )
            .bind(&self.workspace_ids)
            .bind(&user_strings)
            .bind(&ws_strings)
            .execute(&mut *tx)
            .await
            .expect("очистка event_idempotency");

            sqlx::query(
                "DELETE FROM events \
                 WHERE workspace_id = ANY($1) \
                    OR actor_id = ANY($2) \
                    OR payload->>'user_id' = ANY($2) \
                    OR payload->>'workspace_id' = ANY($3)",
            )
            .bind(&self.workspace_ids)
            .bind(&user_strings)
            .bind(&ws_strings)
            .execute(&mut *tx)
            .await
            .expect("очистка events");
        }

        // 5. Очищаем попытки входа и тестовых пользователей.
        if !self.usernames.is_empty() {
            sqlx::query("DELETE FROM login_attempts WHERE username = ANY($1)")
                .bind(&self.usernames)
                .execute(&mut *tx)
                .await
                .expect("очистка login_attempts");
        }

        if !self.user_ids.is_empty() {
            sqlx::query("DELETE FROM users WHERE id = ANY($1)")
                .bind(&self.user_ids)
                .execute(&mut *tx)
                .await
                .expect("очистка users");
        }

        tx.commit().await.expect("коммит транзакции очистки");
    }
}

/// Учётные данные активной cookie-сессии для реальных HTTP-запросов через `reqwest`.
#[derive(Debug, Clone)]
struct CookieSession {
    user_id: Uuid,
    username: String,
    session_cookie: String,
    csrf_cookie: String,
    raw_set_cookies: Vec<String>,
}

impl CookieSession {
    fn from_response(body: &Value, headers: &ReqwestHeaderMap) -> Self {
        let user_id = Uuid::parse_str(
            body["user"]["id"]
                .as_str()
                .expect("user.id в ответе аутентификации"),
        )
        .expect("валидный UUID user.id");
        let username = body["user"]["username"]
            .as_str()
            .expect("user.username в ответе аутентификации")
            .to_string();

        let raw_set_cookies: Vec<String> = headers
            .get_all(SET_COOKIE)
            .iter()
            .filter_map(|v| v.to_str().ok().map(str::to_string))
            .collect();

        let mut cookies = HashMap::new();
        for raw in &raw_set_cookies {
            if let Some(first_pair) = raw.split(';').next()
                && let Some((name, val)) = first_pair.split_once('=')
            {
                cookies.insert(name.trim().to_string(), val.trim().to_string());
            }
        }

        let session_cookie = cookies
            .get("berry_session")
            .cloned()
            .expect("cookie berry_session должен быть установлен");
        let csrf_cookie = cookies
            .get("berry_csrf")
            .cloned()
            .expect("cookie berry_csrf должен быть установлен");

        Self {
            user_id,
            username,
            session_cookie,
            csrf_cookie,
            raw_set_cookies,
        }
    }

    fn cookie_header_value(&self) -> String {
        format!(
            "berry_session={}; berry_csrf={}",
            self.session_cookie, self.csrf_cookie
        )
    }

    fn get(&self, client: &Client, url: String) -> reqwest::RequestBuilder {
        client.get(url).header(COOKIE, self.cookie_header_value())
    }

    fn post_json(&self, client: &Client, url: String, body: Value) -> reqwest::RequestBuilder {
        client
            .post(url)
            .header(COOKIE, self.cookie_header_value())
            .header("X-CSRF-Token", &self.csrf_cookie)
            .json(&body)
    }

    fn post_json_no_csrf(
        &self,
        client: &Client,
        url: String,
        body: Value,
    ) -> reqwest::RequestBuilder {
        client
            .post(url)
            .header(COOKIE, self.cookie_header_value())
            .json(&body)
    }

    fn put_json(&self, client: &Client, url: String, body: Value) -> reqwest::RequestBuilder {
        client
            .put(url)
            .header(COOKIE, self.cookie_header_value())
            .header("X-CSRF-Token", &self.csrf_cookie)
            .json(&body)
    }

    fn patch_json(&self, client: &Client, url: String, body: Value) -> reqwest::RequestBuilder {
        client
            .patch(url)
            .header(COOKIE, self.cookie_header_value())
            .header("X-CSRF-Token", &self.csrf_cookie)
            .json(&body)
    }

    fn delete(&self, client: &Client, url: String) -> reqwest::RequestBuilder {
        client
            .delete(url)
            .header(COOKIE, self.cookie_header_value())
            .header("X-CSRF-Token", &self.csrf_cookie)
    }
}

/// Генерирует уникальное имя пользователя с префиксом (совместимое с regex `^[a-z0-9][a-z0-9_.-]{2,63}$`).
fn unique_username(prefix: &str) -> String {
    let suffix = Uuid::new_v4().simple().to_string();
    format!("{prefix}_{}", &suffix[..12])
}

/// Создаёт изолированного владельца и workspace: использует `/api/auth/bootstrap`, если БД пуста,
/// иначе создаёт отдельного пользователя + вход через `/api/auth/login` + `POST /api/workspaces`.
async fn provision_owner_and_workspace(
    client: &Client,
    server: &RunningApiServer,
    db: &Database,
    cleanup: &mut TestCleanup,
    prefix: &str,
) -> (CookieSession, Uuid, String, bool) {
    let username = unique_username(prefix);
    let password = format!("Str0ng-Pass-{}", Uuid::new_v4().simple());
    let ws_name = format!(
        "Workspace {prefix} {}",
        &Uuid::new_v4().simple().to_string()[..8]
    );

    let status_resp = client
        .get(server.url("/api/auth/bootstrap/status"))
        .send()
        .await
        .expect("GET /api/auth/bootstrap/status");
    assert_eq!(status_resp.status(), StatusCode::OK);
    let status_json: Value = status_resp.json().await.expect("JSON bootstrap status");
    let bootstrap_open = status_json["open"].as_bool().unwrap_or(false);

    if bootstrap_open {
        let resp = client
            .post(server.url("/api/auth/bootstrap"))
            .json(&json!({
                "username": username,
                "password": password,
                "workspace_name": ws_name,
            }))
            .send()
            .await
            .expect("POST /api/auth/bootstrap");
        assert_eq!(resp.status(), StatusCode::CREATED);
        let headers = resp.headers().clone();
        let body: Value = resp.json().await.expect("JSON bootstrap response");
        let session = CookieSession::from_response(&body, &headers);
        cleanup.track_user(session.user_id, session.username.clone());

        // Получаем ID созданного при bootstrap рабочего пространства через `/api/auth/me`.
        let me_resp = session
            .get(client, server.url("/api/auth/me"))
            .send()
            .await
            .expect("GET /api/auth/me");
        assert_eq!(me_resp.status(), StatusCode::OK);
        let me_json: Value = me_resp.json().await.expect("JSON /api/auth/me");
        let ws_id = Uuid::parse_str(
            me_json["workspaces"][0]["workspace_id"]
                .as_str()
                .expect("workspace_id в /api/auth/me"),
        )
        .expect("валидный UUID workspace_id");
        cleanup.track_workspace(ws_id);

        return (session, ws_id, password, true);
    }

    // Если в БД уже есть пользователи, создаём изолированного пользователя и входим через HTTP login.
    let user_id = Uuid::new_v4();
    let pw_hash = hash_password(&password).await.expect("хеширование пароля");
    let now = Utc::now();
    sqlx::query(
        "INSERT INTO users (id, username, password_hash, is_active, is_superadmin, created_at, updated_at) \
         VALUES ($1, $2, $3, true, false, $4, $4)",
    )
    .bind(user_id)
    .bind(&username)
    .bind(&pw_hash)
    .bind(now)
    .execute(db.pool())
    .await
    .expect("вставка изолированного тестового пользователя");
    cleanup.track_user(user_id, username.clone());

    let login_resp = client
        .post(server.url("/api/auth/login"))
        .json(&json!({
            "username": username,
            "password": password,
        }))
        .send()
        .await
        .expect("POST /api/auth/login");
    assert_eq!(login_resp.status(), StatusCode::OK);
    let headers = login_resp.headers().clone();
    let body: Value = login_resp.json().await.expect("JSON login response");
    let session = CookieSession::from_response(&body, &headers);

    let ws_resp = session
        .post_json(
            client,
            server.url("/api/workspaces"),
            json!({ "name": ws_name }),
        )
        .send()
        .await
        .expect("POST /api/workspaces");
    assert_eq!(ws_resp.status(), StatusCode::CREATED);
    let ws_json: Value = ws_resp.json().await.expect("JSON created workspace");
    let ws_id = Uuid::parse_str(ws_json["id"].as_str().expect("workspace id"))
        .expect("валидный UUID workspace");
    cleanup.track_workspace(ws_id);

    (session, ws_id, password, false)
}

/// Создаёт проект в рабочем пространстве через HTTP и возвращает его UUID.
async fn create_project_http(
    client: &Client,
    server: &RunningApiServer,
    session: &CookieSession,
    workspace_id: Uuid,
    name: &str,
    visibility: &str,
) -> Uuid {
    let resp = session
        .post_json(
            client,
            server.url(&format!("/api/workspaces/{workspace_id}/projects")),
            json!({
                "name": name,
                "visibility": visibility,
            }),
        )
        .send()
        .await
        .expect("POST /api/workspaces/{id}/projects");
    assert_eq!(resp.status(), StatusCode::CREATED);
    let body: Value = resp.json().await.expect("JSON project");
    Uuid::parse_str(body["id"].as_str().expect("project id")).expect("валидный UUID project")
}

/// Приглашает и регистрирует нового участника с указанной ролью через реальные HTTP-маршруты.
async fn invite_and_register_user(
    client: &Client,
    server: &RunningApiServer,
    owner: &CookieSession,
    workspace_id: Uuid,
    role: &str,
    prefix: &str,
    cleanup: &mut TestCleanup,
) -> CookieSession {
    let invite_resp = owner
        .post_json(
            client,
            server.url(&format!("/api/workspaces/{workspace_id}/invites")),
            json!({ "role": role }),
        )
        .send()
        .await
        .expect("POST /api/workspaces/{id}/invites");
    assert_eq!(invite_resp.status(), StatusCode::CREATED);
    let invite_json: Value = invite_resp.json().await.expect("JSON invite");
    let raw_token = invite_json["token"]
        .as_str()
        .expect("raw invite token")
        .to_string();

    let username = unique_username(prefix);
    let password = format!("Inv1ted-Pass-{}", Uuid::new_v4().simple());
    let reg_resp = client
        .post(server.url("/api/auth/register"))
        .json(&json!({
            "invite_token": raw_token,
            "username": username,
            "password": password,
        }))
        .send()
        .await
        .expect("POST /api/auth/register");
    assert_eq!(reg_resp.status(), StatusCode::CREATED);
    let headers = reg_resp.headers().clone();
    let reg_json: Value = reg_resp.json().await.expect("JSON register");
    let session = CookieSession::from_response(&reg_json, &headers);
    cleanup.track_user(session.user_id, session.username.clone());
    session
}

/// Разобранный SSE-кадр (`event`, `id`, `data`).
#[derive(Debug, Clone)]
struct ParsedSseFrame {
    event: Option<String>,
    id: Option<String>,
    data: Option<String>,
}

fn parse_sse_block(block: &str) -> ParsedSseFrame {
    let mut event = None;
    let mut id = None;
    let mut data_lines = Vec::new();
    for line in block.lines() {
        if let Some(rest) = line.strip_prefix("event:") {
            event = Some(rest.trim().to_string());
        } else if let Some(rest) = line.strip_prefix("id:") {
            id = Some(rest.trim().to_string());
        } else if let Some(rest) = line.strip_prefix("data:") {
            data_lines.push(rest.trim().to_string());
        }
    }
    let data = if data_lines.is_empty() {
        None
    } else {
        Some(data_lines.join("\n"))
    };
    ParsedSseFrame { event, id, data }
}

/// Простой тестовый обработчик задачи воркера, всегда завершающийся ошибкой.
struct AlwaysFailHandler;

#[async_trait]
impl JobHandler for AlwaysFailHandler {
    async fn handle(&self, _ctx: JobContext) -> CoreResult<()> {
        Err(AppError::internal("synthetic integration worker failure"))
    }
}

/// Запускает встроенный `fake_provider_router` на эфемерном TCP-порту.
async fn spawn_fake_provider(api_key: String) -> (SocketAddr, CancellationToken, JoinHandle<()>) {
    let listener = TcpListener::bind("127.0.0.1:0")
        .await
        .expect("привязка эфемерного порта fake_provider");
    let addr = listener
        .local_addr()
        .expect("локальный адрес fake_provider");
    let shutdown = CancellationToken::new();
    let router = fake_provider_router(Some(api_key));

    let stop_token = shutdown.clone();
    let handle = tokio::spawn(async move {
        let _ = axum::serve(listener, router)
            .with_graceful_shutdown(async move {
                stop_token.cancelled().await;
            })
            .await;
    });
    (addr, shutdown, handle)
}

// ============================================================================
// 1. Health & Metrics
// ============================================================================

#[tokio::test]
async fn test_health_and_metrics() {
    let Some(db_url) = integration_database_url() else {
        return;
    };

    let settings = build_test_settings(db_url, None);
    let db = connect_and_migrate(&settings).await;
    let server = RunningApiServer::start(db.clone(), settings).await;
    let client = Client::new();

    // Намеренно инкрементируем worker-метрику в общем реестре, чтобы проверить её фильтрацию на `/metrics` API.
    metrics().inc_counter(
        "background_jobs_total",
        &[("type", "noop"), ("result", "success")],
    );

    let live_resp = client
        .get(server.url("/health/live"))
        .send()
        .await
        .expect("GET /health/live");
    assert_eq!(live_resp.status(), StatusCode::OK);
    let live_body: Value = live_resp.json().await.expect("JSON /health/live");
    assert_eq!(live_body["status"], "ok");

    let ready_resp = client
        .get(server.url("/health/ready"))
        .send()
        .await
        .expect("GET /health/ready");
    assert_eq!(ready_resp.status(), StatusCode::OK);
    let ready_body: Value = ready_resp.json().await.expect("JSON /health/ready");
    assert_eq!(ready_body["status"], "ready");
    assert_eq!(ready_body["checks"]["database"], "ok");
    assert_eq!(ready_body["checks"]["migrations"], "ok");

    let metrics_resp = client
        .get(server.url("/metrics"))
        .send()
        .await
        .expect("GET /metrics");
    assert_eq!(metrics_resp.status(), StatusCode::OK);
    assert_eq!(
        metrics_resp
            .headers()
            .get(reqwest::header::CONTENT_TYPE)
            .and_then(|v| v.to_str().ok()),
        Some(PROMETHEUS_CONTENT_TYPE)
    );
    let metrics_text = metrics_resp.text().await.expect("текст /metrics");
    assert!(
        metrics_text.contains("http_requests_total"),
        "/metrics должен содержать http_requests_total"
    );
    assert!(
        metrics_text.contains("process_resident_memory_bytes"),
        "/metrics должен содержать process_resident_memory_bytes"
    );
    assert!(
        !metrics_text.contains("background_jobs_total"),
        "/metrics процесса API не должен экспортировать background_jobs_total"
    );

    server.stop().await;
}

// ============================================================================
// 2. Auth, Bootstrap/Login, CSRF, PAT Scopes, RBAC, Restricted & Foreign Workspace
// ============================================================================

#[tokio::test]
async fn test_auth_bootstrap_login_csrf_pat_rbac_restricted() {
    let Some(db_url) = integration_database_url() else {
        return;
    };

    let settings = build_test_settings(db_url, None);
    let db = connect_and_migrate(&settings).await;
    let server = RunningApiServer::start(db.clone(), settings).await;
    let client = Client::new();
    let mut cleanup = TestCleanup::default();

    let (owner_initial, workspace_id, owner_password, did_bootstrap) =
        provision_owner_and_workspace(&client, &server, &db, &mut cleanup, "owner").await;

    // Проверяем флаги cookie-сессии: `berry_session` — HttpOnly, `berry_csrf` — доступен JS (не HttpOnly).
    let raw_session_cookie = owner_initial
        .raw_set_cookies
        .iter()
        .find(|c| c.starts_with("berry_session="))
        .expect("Set-Cookie berry_session");
    assert!(
        raw_session_cookie.contains("HttpOnly"),
        "berry_session должен иметь флаг HttpOnly: {raw_session_cookie}"
    );
    let raw_csrf_cookie = owner_initial
        .raw_set_cookies
        .iter()
        .find(|c| c.starts_with("berry_csrf="))
        .expect("Set-Cookie berry_csrf");
    assert!(
        !raw_csrf_cookie.contains("HttpOnly"),
        "berry_csrf не должен иметь флаг HttpOnly: {raw_csrf_cookie}"
    );

    // Если старт шёл через bootstrap, дополнительно проверяем реальный вход через `POST /api/auth/login`.
    let owner = if did_bootstrap {
        let login_resp = client
            .post(server.url("/api/auth/login"))
            .json(&json!({
                "username": owner_initial.username,
                "password": owner_password,
            }))
            .send()
            .await
            .expect("POST /api/auth/login");
        assert_eq!(login_resp.status(), StatusCode::OK);
        let headers = login_resp.headers().clone();
        let body: Value = login_resp.json().await.expect("JSON login");
        CookieSession::from_response(&body, &headers)
    } else {
        owner_initial
    };

    // 1. GET /api/auth/me работает с cookie-сессией.
    let me_resp = owner
        .get(&client, server.url("/api/auth/me"))
        .send()
        .await
        .expect("GET /api/auth/me");
    assert_eq!(me_resp.status(), StatusCode::OK);
    let me_json: Value = me_resp.json().await.expect("JSON /api/auth/me");
    assert_eq!(me_json["user"]["id"], owner.user_id.to_string());
    assert_eq!(me_json["csrf_token"], owner.csrf_cookie);

    // 2. Мутирующий POST без X-CSRF-Token -> 403; с валидным X-CSRF-Token -> 201.
    let no_csrf_resp = owner
        .post_json_no_csrf(
            &client,
            server.url(&format!("/api/workspaces/{workspace_id}/projects")),
            json!({ "name": "CSRF Blocked Project", "visibility": "workspace" }),
        )
        .send()
        .await
        .expect("POST без CSRF");
    assert_eq!(
        no_csrf_resp.status(),
        StatusCode::FORBIDDEN,
        "мутирующий POST с cookie без X-CSRF-Token обязан возвращать 403"
    );

    let ws_project_id = create_project_http(
        &client,
        &server,
        &owner,
        workspace_id,
        "Workspace Visible Project",
        "workspace",
    )
    .await;
    let restricted_project_id = create_project_http(
        &client,
        &server,
        &owner,
        workspace_id,
        "Restricted Secret Project",
        "restricted",
    )
    .await;

    // 3. PAT с ограниченным скоупом `["tasks:read"]`.
    let pat_resp = owner
        .post_json(
            &client,
            server.url("/api/tokens"),
            json!({
                "name": "readonly-tasks-pat",
                "scopes": ["tasks:read"],
            }),
        )
        .send()
        .await
        .expect("POST /api/tokens");
    assert_eq!(pat_resp.status(), StatusCode::CREATED);
    let pat_json: Value = pat_resp.json().await.expect("JSON PAT");
    let raw_pat = pat_json["token"]
        .as_str()
        .expect("raw PAT token")
        .to_string();
    assert!(
        raw_pat.starts_with("ber_pat_"),
        "PAT обязан начинаться с префикса ber_pat_: {raw_pat}"
    );
    let bearer = format!("Bearer {raw_pat}");

    // PAT `tasks:read` -> 200 на GET /api/projects/{id}/tasks.
    let pat_get_tasks = client
        .get(server.url(&format!("/api/projects/{ws_project_id}/tasks")))
        .header(AUTHORIZATION, &bearer)
        .send()
        .await
        .expect("GET tasks по PAT");
    assert_eq!(pat_get_tasks.status(), StatusCode::OK);

    // PAT `tasks:read` -> 403 на POST /api/projects/{id}/tasks.
    let pat_post_task = client
        .post(server.url(&format!("/api/projects/{ws_project_id}/tasks")))
        .header(AUTHORIZATION, &bearer)
        .json(&json!({ "title": "Should be forbidden by PAT scope" }))
        .send()
        .await
        .expect("POST task по PAT");
    assert_eq!(pat_post_task.status(), StatusCode::FORBIDDEN);

    // PAT -> 403 на cookie-only маршруте GET /api/tokens.
    let pat_list_tokens = client
        .get(server.url("/api/tokens"))
        .header(AUTHORIZATION, &bearer)
        .send()
        .await
        .expect("GET /api/tokens по PAT");
    assert_eq!(pat_list_tokens.status(), StatusCode::FORBIDDEN);

    // 4. Приглашаем `member`: видит `workspace`-проект, получает 404 (non-disclosure) на `restricted`
    //    с публикацией `identity.access_denied`; после добавления в `project_members` видит его.
    let member = invite_and_register_user(
        &client,
        &server,
        &owner,
        workspace_id,
        "member",
        "member",
        &mut cleanup,
    )
    .await;

    let member_list_resp = member
        .get(
            &client,
            server.url(&format!("/api/workspaces/{workspace_id}/projects")),
        )
        .send()
        .await
        .expect("GET projects от member");
    assert_eq!(member_list_resp.status(), StatusCode::OK);
    let member_projects: Vec<Value> = member_list_resp.json().await.expect("JSON projects");
    let visible_ids: Vec<&str> = member_projects
        .iter()
        .filter_map(|p| p["id"].as_str())
        .collect();
    assert!(visible_ids.contains(&ws_project_id.to_string().as_str()));
    assert!(!visible_ids.contains(&restricted_project_id.to_string().as_str()));

    let denied_restricted = member
        .get(
            &client,
            server.url(&format!(
                "/api/workspaces/{workspace_id}/projects/{restricted_project_id}"
            )),
        )
        .send()
        .await
        .expect("GET restricted project от member");
    assert_eq!(
        denied_restricted.status(),
        StatusCode::NOT_FOUND,
        "закрытый проект не должен раскрывать своё существование (404)"
    );

    // Проверяем публикацию аудитного события `identity.access_denied` в журнале событий.
    let denied_events_count: i64 = sqlx::query_scalar(
        "SELECT COUNT(*)::bigint FROM events \
         WHERE workspace_id = $1 \
           AND type = 'identity.access_denied' \
           AND actor_id = $2",
    )
    .bind(workspace_id)
    .bind(member.user_id.to_string())
    .fetch_one(db.pool())
    .await
    .expect("запрос audit-события identity.access_denied");
    assert!(
        denied_events_count >= 1,
        "при отказе доступа к restricted-проекту должно публиковаться событие identity.access_denied"
    );

    // Добавляем `member` в `project_members` -> теперь доступ к `restricted`-проекту разрешён.
    let add_pm_resp = owner
        .post_json(
            &client,
            server.url(&format!(
                "/api/workspaces/{workspace_id}/projects/{restricted_project_id}/members"
            )),
            json!({ "user_id": member.user_id }),
        )
        .send()
        .await
        .expect("POST project_members");
    assert_eq!(add_pm_resp.status(), StatusCode::CREATED);

    let allowed_restricted = member
        .get(
            &client,
            server.url(&format!(
                "/api/workspaces/{workspace_id}/projects/{restricted_project_id}"
            )),
        )
        .send()
        .await
        .expect("GET restricted project после добавления в project_members");
    assert_eq!(allowed_restricted.status(), StatusCode::OK);

    // 5. Приглашаем `viewer`: чтение разрешено, создание задачи -> 403.
    let viewer = invite_and_register_user(
        &client,
        &server,
        &owner,
        workspace_id,
        "viewer",
        "viewer",
        &mut cleanup,
    )
    .await;

    let viewer_read = viewer
        .get(
            &client,
            server.url(&format!("/api/projects/{ws_project_id}/tasks")),
        )
        .send()
        .await
        .expect("GET tasks от viewer");
    assert_eq!(viewer_read.status(), StatusCode::OK);

    let viewer_create = viewer
        .post_json(
            &client,
            server.url(&format!("/api/projects/{ws_project_id}/tasks")),
            json!({ "title": "Viewer must not create tasks" }),
        )
        .send()
        .await
        .expect("POST tasks от viewer");
    assert_eq!(viewer_create.status(), StatusCode::FORBIDDEN);

    // 6. Доступ к чужому workspace -> 404 (non-disclosure).
    let foreign_ws_resp = owner
        .post_json(
            &client,
            server.url("/api/workspaces"),
            json!({ "name": format!("Foreign WS {}", &Uuid::new_v4().simple().to_string()[..8]) }),
        )
        .send()
        .await
        .expect("POST чужой workspace");
    assert_eq!(foreign_ws_resp.status(), StatusCode::CREATED);
    let foreign_ws_json: Value = foreign_ws_resp
        .json()
        .await
        .expect("JSON foreign workspace");
    let foreign_ws_id = Uuid::parse_str(
        foreign_ws_json["id"]
            .as_str()
            .expect("foreign workspace id"),
    )
    .expect("валидный UUID foreign workspace");
    cleanup.track_workspace(foreign_ws_id);

    let member_foreign_ws = member
        .get(
            &client,
            server.url(&format!("/api/workspaces/{foreign_ws_id}")),
        )
        .send()
        .await
        .expect("GET чужого workspace от member");
    assert_eq!(
        member_foreign_ws.status(),
        StatusCode::NOT_FOUND,
        "доступ к чужому workspace обязан возвращать 404"
    );

    server.stop().await;
    cleanup.run(&db).await;
}

// ============================================================================
// 3. Event Log, Head Cursor, Live SSE (LISTEN/NOTIFY) & Activity Projection
// ============================================================================

#[tokio::test]
async fn test_event_log_head_cursor_sse_and_activity_projection() {
    let Some(db_url) = integration_database_url() else {
        return;
    };

    let settings = build_test_settings(db_url, None);
    let db = connect_and_migrate(&settings).await;
    let server = RunningApiServer::start(db.clone(), settings).await;
    let client = Client::new();
    let mut cleanup = TestCleanup::default();

    let (owner, workspace_id, _, _) =
        provision_owner_and_workspace(&client, &server, &db, &mut cleanup, "sse").await;
    let project_id = create_project_http(
        &client,
        &server,
        &owner,
        workspace_id,
        "SSE Stream Project",
        "workspace",
    )
    .await;

    // 1. Открываем живое SSE-подключение с `after_cursor=latest` на реальном TcpListener.
    let sse_resp = owner
        .get(
            &client,
            server.url(&format!(
                "/api/events/stream?workspace_id={workspace_id}&after_cursor=latest"
            )),
        )
        .send()
        .await
        .expect("GET /api/events/stream");
    assert_eq!(sse_resp.status(), StatusCode::OK);
    let mut byte_stream = sse_resp.bytes_stream();

    // Ждём стартовый фрейм `retry: 3000`, чтобы убедиться, что подписка в EventFanout активна.
    let mut sse_buffer = String::new();
    timeout(Duration::from_secs(3), async {
        while !sse_buffer.contains("retry:") {
            let chunk = byte_stream
                .next()
                .await
                .expect("SSE-поток не должен закрыться")
                .expect("чтение стартового SSE-чанка");
            sse_buffer.push_str(&String::from_utf8_lossy(&chunk));
        }
    })
    .await
    .expect("таймаут ожидания стартового retry-кадра SSE");
    sse_buffer.clear();

    // 2. Создаём задачу по HTTP и ждём живой доставки `event: task.created` через LISTEN/NOTIFY!
    let create_task_resp = owner
        .post_json(
            &client,
            server.url(&format!("/api/projects/{project_id}/tasks")),
            json!({
                "title": "SSE Integration Task",
                "description": "Triggers task.created over LISTEN/NOTIFY",
            }),
        )
        .send()
        .await
        .expect("POST /api/projects/{id}/tasks");
    assert_eq!(create_task_resp.status(), StatusCode::CREATED);
    let created_task: Value = create_task_resp.json().await.expect("JSON created task");
    let task_id = created_task["id"].as_str().expect("task.id").to_string();

    let received_frame = timeout(Duration::from_secs(3), async {
        loop {
            while let Some(pos) = sse_buffer.find("\n\n") {
                let block = sse_buffer[..pos].to_string();
                sse_buffer.drain(..pos + 2);
                let frame = parse_sse_block(&block);
                if frame.event.as_deref() == Some("task.created") {
                    return frame;
                }
            }
            let chunk = byte_stream
                .next()
                .await
                .expect("SSE-поток закрылся до получения task.created")
                .expect("ошибка чтения SSE-чанка");
            sse_buffer.push_str(&String::from_utf8_lossy(&chunk));
        }
    })
    .await
    .expect("SSE должен доставить event: task.created в течение 3 секунд");

    let sse_id = received_frame
        .id
        .as_deref()
        .expect("SSE-кадр task.created обязан содержать id: <txid>:<seq>");
    let sse_cursor = EventCursor::parse(sse_id).expect("валидный составной курсор <txid>:<seq>");
    assert!(sse_cursor.txid > 0 && sse_cursor.seq > 0);
    let sse_data: Value = serde_json::from_str(
        received_frame
            .data
            .as_deref()
            .expect("SSE-кадр должен содержать JSON data"),
    )
    .expect("валидный JSON в SSE data");
    assert_eq!(sse_data["type"], "task.created");
    assert_eq!(sse_data["cursor"], sse_id);
    assert_eq!(sse_data["task_id"], task_id);

    // Закрываем SSE-поток перед проверкой заголовков и проекции.
    drop(byte_stream);

    // 3. Проверяем заголовок `X-Berry-Head-Cursor` на GET /api/projects/{id}/tasks и GET /api/events.
    let list_tasks_resp = owner
        .get(
            &client,
            server.url(&format!("/api/projects/{project_id}/tasks")),
        )
        .send()
        .await
        .expect("GET /api/projects/{id}/tasks");
    assert_eq!(list_tasks_resp.status(), StatusCode::OK);
    let head_header = list_tasks_resp
        .headers()
        .get("x-berry-head-cursor")
        .and_then(|v| v.to_str().ok())
        .expect("заголовок X-Berry-Head-Cursor должен присутствовать");
    let head_cursor = EventCursor::parse(head_header).expect("валидный X-Berry-Head-Cursor");
    assert!(
        head_cursor >= sse_cursor,
        "X-Berry-Head-Cursor ({head_cursor:?}) должен быть >= курсора SSE ({sse_cursor:?})"
    );

    let events_head_resp = owner
        .get(
            &client,
            server.url(&format!("/api/events/head?workspace_id={workspace_id}")),
        )
        .send()
        .await
        .expect("GET /api/events/head");
    assert_eq!(events_head_resp.status(), StatusCode::OK);
    let events_head_json: Value = events_head_resp
        .json()
        .await
        .expect("JSON /api/events/head");
    assert_eq!(events_head_json["head_cursor"], head_header);

    // 4. Догоняем проекцию `WorkspaceActivityProjection` и проверяем `GET /api/workspaces/{ws}/activity`.
    let engine = ProjectionEngine::new(db.clone());
    let _applied = engine
        .catch_up(&WorkspaceActivityProjection, None)
        .await
        .expect("ProjectionEngine::catch_up для WorkspaceActivityProjection");

    let activity_resp = owner
        .get(
            &client,
            server.url(&format!("/api/workspaces/{workspace_id}/activity")),
        )
        .send()
        .await
        .expect("GET /api/workspaces/{ws}/activity");
    assert_eq!(activity_resp.status(), StatusCode::OK);
    let activity_json: Value = activity_resp.json().await.expect("JSON activity");
    assert_eq!(activity_json["consistency"], "current");
    assert_eq!(activity_json["lag_events"], 0);
    let items = activity_json["items"]
        .as_array()
        .expect("items массив в activity");
    let task_created_item = items
        .iter()
        .find(|item| item["event_type"] == "task.created")
        .expect("проекция workspace_activity должна содержать task.created");
    assert!(
        task_created_item["event_count"].as_i64().unwrap_or(0) >= 1,
        "счётчик task.created должен быть >= 1"
    );

    server.stop().await;
    cleanup.run(&db).await;
}

// ============================================================================
// 4. Providers, AES-256-GCM Key Rotation, Agent Session & Idempotent Turn Enqueue
// ============================================================================

#[tokio::test]
async fn test_providers_crypto_rotation_and_agent_session_turn() {
    let Some(db_url) = integration_database_url() else {
        return;
    };

    let raw_api_key = format!("sk-fake-secret-{}", Uuid::new_v4().simple());
    let (fake_addr, fake_shutdown, fake_handle) = spawn_fake_provider(raw_api_key.clone()).await;

    let key1 = CryptoKeyring::generate_key_b64();
    let key2 = CryptoKeyring::generate_key_b64();

    let settings_k1 = build_test_settings(db_url.clone(), Some(format!("k1:{key1}")));
    let db = connect_and_migrate(&settings_k1).await;
    let server_k1 = RunningApiServer::start(db.clone(), settings_k1).await;
    let client = Client::new();
    let mut cleanup = TestCleanup::default();

    let (owner, workspace_id, _, _) =
        provision_owner_and_workspace(&client, &server_k1, &db, &mut cleanup, "prov").await;
    let project_id = create_project_http(
        &client,
        &server_k1,
        &owner,
        workspace_id,
        "Providers & Agent Project",
        "workspace",
    )
    .await;

    // 1. Создаём ModelProvider, направленный на локальный in-process `fake_provider_router`.
    let prov_resp = owner
        .post_json(
            &client,
            server_k1.url(&format!("/api/workspaces/{workspace_id}/providers")),
            json!({
                "name": "Local Fake OpenAI",
                "type": "openai_compatible",
                "base_url": format!("http://{fake_addr}/v1"),
                "api_key": raw_api_key,
            }),
        )
        .send()
        .await
        .expect("POST provider");
    assert_eq!(prov_resp.status(), StatusCode::CREATED);
    let prov_json: Value = prov_resp.json().await.expect("JSON provider");
    let provider_id =
        Uuid::parse_str(prov_json["id"].as_str().expect("provider.id")).expect("UUID provider");
    let key_mask = prov_json["key_mask"].as_str().expect("key_mask");
    assert!(
        !key_mask.contains(&raw_api_key) && key_mask != raw_api_key,
        "key_mask обязан скрывать сырой API-ключ: {key_mask}"
    );
    assert!(
        prov_json.get("encrypted_key").is_none() && prov_json.get("api_key").is_none(),
        "ответ API не должен содержать сырой или зашифрованный ключ"
    );

    let encrypted_v1: String =
        sqlx::query_scalar("SELECT encrypted_key FROM model_providers WHERE id = $1")
            .bind(provider_id)
            .fetch_one(db.pool())
            .await
            .expect("чтение encrypted_key из БД");
    assert!(
        encrypted_v1.starts_with("v2.k1."),
        "секрет обязан быть зашифрован активным ключом k1: {encrypted_v1}"
    );

    // 2. Создаём ProviderModel и назначаем модель в ModelAssignment workspace.
    let model_resp = owner
        .post_json(
            &client,
            server_k1.url(&format!(
                "/api/workspaces/{workspace_id}/providers/{provider_id}/models"
            )),
            json!({
                "model_id": "fake-gpt",
                "display_name": "Fake GPT",
                "context_window": 128_000,
                "max_output_tokens": 4_096,
                "supports_tools": true,
            }),
        )
        .send()
        .await
        .expect("POST provider model");
    assert_eq!(model_resp.status(), StatusCode::CREATED);
    let model_json: Value = model_resp.json().await.expect("JSON model");
    let model_pk =
        Uuid::parse_str(model_json["id"].as_str().expect("model.id")).expect("UUID model");

    let assign_resp = owner
        .put_json(
            &client,
            server_k1.url(&format!("/api/workspaces/{workspace_id}/model-assignments")),
            json!({ "model_ids": [model_pk] }),
        )
        .send()
        .await
        .expect("PUT workspace model-assignments");
    assert_eq!(assign_resp.status(), StatusCode::OK);
    let assign_json: Value = assign_resp.json().await.expect("JSON assignment");
    assert_eq!(assign_json["effective_model_ids"][0], model_pk.to_string());

    // 3. Проверяем подключение к fake_provider через `POST .../check` -> 200 `{ ok: true }`.
    let check_resp = owner
        .post_json(
            &client,
            server_k1.url(&format!(
                "/api/workspaces/{workspace_id}/providers/{provider_id}/check"
            )),
            json!({}),
        )
        .send()
        .await
        .expect("POST provider check (k1)");
    assert_eq!(check_resp.status(), StatusCode::OK);
    let check_json: Value = check_resp.json().await.expect("JSON check");
    assert_eq!(check_json["ok"], true, "ошибка check: {check_json}");

    server_k1.stop().await;

    // 4. Ротация мастер-ключей: запускаем API с кольцом `k2:<key2>,k1:<key1>`, проверяем расшифровку
    //    старого секрета `k1`, перешифровываем на `k2` через PATCH и проверяем после вывода `k1`.
    let settings_rot = build_test_settings(db_url.clone(), Some(format!("k2:{key2},k1:{key1}")));
    let server_rot = RunningApiServer::start(db.clone(), settings_rot).await;

    let check_rot = owner
        .post_json(
            &client,
            server_rot.url(&format!(
                "/api/workspaces/{workspace_id}/providers/{provider_id}/check"
            )),
            json!({}),
        )
        .send()
        .await
        .expect("POST provider check (rotated ring k2,k1)");
    assert_eq!(check_rot.status(), StatusCode::OK);
    let check_rot_json: Value = check_rot.json().await.expect("JSON check rotated");
    assert_eq!(check_rot_json["ok"], true);

    let reencrypt_resp = owner
        .patch_json(
            &client,
            server_rot.url(&format!(
                "/api/workspaces/{workspace_id}/providers/{provider_id}"
            )),
            json!({ "api_key": raw_api_key }),
        )
        .send()
        .await
        .expect("PATCH provider re-encrypt");
    assert_eq!(reencrypt_resp.status(), StatusCode::OK);

    let encrypted_v2: String =
        sqlx::query_scalar("SELECT encrypted_key FROM model_providers WHERE id = $1")
            .bind(provider_id)
            .fetch_one(db.pool())
            .await
            .expect("чтение перешифрованного encrypted_key");
    assert!(
        encrypted_v2.starts_with("v2.k2."),
        "после перешифрования ключ должен использовать новый активный kid=k2: {encrypted_v2}"
    );
    server_rot.stop().await;

    // Запускаем API только с `k2` (старый `k1` выведен из кольца) — проверка подключения всё ещё `ok: true`.
    let settings_k2 = build_test_settings(db_url, Some(format!("k2:{key2}")));
    let server_k2 = RunningApiServer::start(db.clone(), settings_k2).await;

    let check_k2 = owner
        .post_json(
            &client,
            server_k2.url(&format!(
                "/api/workspaces/{workspace_id}/providers/{provider_id}/check"
            )),
            json!({}),
        )
        .send()
        .await
        .expect("POST provider check (only k2)");
    assert_eq!(check_k2.status(), StatusCode::OK);
    let check_k2_json: Value = check_k2.json().await.expect("JSON check k2");
    assert_eq!(check_k2_json["ok"], true);

    // 5. Создаём agent-session и отправляем сообщение с идемпотентным `client_message_id`.
    let sess_resp = owner
        .post_json(
            &client,
            server_k2.url(&format!(
                "/api/workspaces/{workspace_id}/projects/{project_id}/agent-sessions"
            )),
            json!({ "title": "Integration Agent Session" }),
        )
        .send()
        .await
        .expect("POST agent-sessions");
    assert_eq!(sess_resp.status(), StatusCode::CREATED);
    let sess_json: Value = sess_resp.json().await.expect("JSON session");
    let session_id =
        Uuid::parse_str(sess_json["id"].as_str().expect("session.id")).expect("UUID session");

    let client_msg_id = format!("idem-{}", Uuid::new_v4().simple());
    let msg_url = server_k2.url(&format!(
        "/api/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}/messages"
    ));

    let msg_resp_1 = owner
        .post_json(
            &client,
            msg_url.clone(),
            json!({
                "content": "Привет от интеграционного теста",
                "client_message_id": client_msg_id,
            }),
        )
        .send()
        .await
        .expect("первый POST messages");
    assert_eq!(msg_resp_1.status(), StatusCode::CREATED);
    let msg_json_1: Value = msg_resp_1.json().await.expect("JSON message 1");
    assert_eq!(msg_json_1["created"], true);
    let message_id_1 = msg_json_1["message"]["id"]
        .as_str()
        .expect("message.id")
        .to_string();
    let turn_id_1 = msg_json_1["turn"]["id"]
        .as_str()
        .expect("turn.id")
        .to_string();
    assert_eq!(msg_json_1["turn"]["status"], "queued");

    // Повторная отправка с тем же `client_message_id` обязана быть идемпотентной.
    let msg_resp_2 = owner
        .post_json(
            &client,
            msg_url.clone(),
            json!({
                "content": "Привет от интеграционного теста",
                "client_message_id": client_msg_id,
            }),
        )
        .send()
        .await
        .expect("повторный POST messages");
    assert_eq!(msg_resp_2.status(), StatusCode::CREATED);
    let msg_json_2: Value = msg_resp_2.json().await.expect("JSON message 2");
    assert_eq!(msg_json_2["created"], false);
    assert_eq!(msg_json_2["message"]["id"], message_id_1);
    assert_eq!(msg_json_2["turn"]["id"], turn_id_1);

    // Проверяем, что в таблице `jobs` поставлена ровно одна задача `agent.run_turn`.
    let enqueued_jobs: Vec<(Uuid, String, String)> = sqlx::query_as(
        "SELECT id, queue, status FROM jobs \
         WHERE workspace_id = $1 \
           AND type = 'agent.run_turn' \
           AND payload->>'turn_id' = $2",
    )
    .bind(workspace_id)
    .bind(&turn_id_1)
    .fetch_all(db.pool())
    .await
    .expect("запрос agent.run_turn в jobs");
    assert_eq!(
        enqueued_jobs.len(),
        1,
        "должна быть поставлена ровно одна задача agent.run_turn"
    );
    assert_eq!(enqueued_jobs[0].1, "agent");
    assert_eq!(enqueued_jobs[0].2, "queued");

    // Проверяем чтение сообщений через `GET .../messages`.
    let list_msgs_resp = owner
        .get(&client, msg_url)
        .send()
        .await
        .expect("GET messages");
    assert_eq!(list_msgs_resp.status(), StatusCode::OK);
    let list_msgs_json: Value = list_msgs_resp.json().await.expect("JSON message page");
    let msgs = list_msgs_json["messages"]
        .as_array()
        .expect("messages массив");
    assert_eq!(msgs.len(), 1);
    assert_eq!(msgs[0]["role"], "user");
    assert_eq!(msgs[0]["content"], "Привет от интеграционного теста");
    assert_eq!(msgs[0]["client_message_id"], client_msg_id);

    server_k2.stop().await;
    fake_shutdown.cancel();
    let _ = timeout(Duration::from_secs(3), fake_handle).await;
    cleanup.run(&db).await;
}

// ============================================================================
// 5. Office Tasks, Questions, Approvals, Artifacts, Workflow & COO
// ============================================================================

#[tokio::test]
async fn test_office_tasks_questions_approvals_artifacts_workflow_coo() {
    let Some(db_url) = integration_database_url() else {
        return;
    };

    let settings = build_test_settings(db_url, None);
    let db = connect_and_migrate(&settings).await;
    let server = RunningApiServer::start(db.clone(), settings.clone()).await;
    let client = Client::new();
    let mut cleanup = TestCleanup::default();

    let (owner, workspace_id, _, _) =
        provision_owner_and_workspace(&client, &server, &db, &mut cleanup, "office").await;
    let project_id = create_project_http(
        &client,
        &server,
        &owner,
        workspace_id,
        "Office Full-Cycle Project",
        "workspace",
    )
    .await;

    // 1. Создаём задачу с фронтенд-алиасом `playbook_id: "quick_fix"`.
    let task_resp = owner
        .post_json(
            &client,
            server.url(&format!("/api/projects/{project_id}/tasks")),
            json!({
                "title": "Fix login button alignment",
                "description": "Quick fix playbook smoke",
                "playbook_id": "quick_fix",
            }),
        )
        .send()
        .await
        .expect("POST /api/projects/{id}/tasks");
    assert_eq!(task_resp.status(), StatusCode::CREATED);
    let task_json: Value = task_resp.json().await.expect("JSON task");
    let task_id = Uuid::parse_str(task_json["id"].as_str().expect("task.id")).expect("UUID task");

    // Проверяем `GET /api/tasks/{id}/workflow` и `GET /api/tasks/{id}/workflow/run`.
    let wf_plan_resp = owner
        .get(
            &client,
            server.url(&format!("/api/tasks/{task_id}/workflow")),
        )
        .send()
        .await
        .expect("GET /api/tasks/{id}/workflow");
    assert_eq!(wf_plan_resp.status(), StatusCode::OK);
    let wf_plan_json: Value = wf_plan_resp.json().await.expect("JSON workflow plan");
    assert!(
        wf_plan_json["active_version"].is_object(),
        "должна быть активная версия плана workflow"
    );
    assert!(
        wf_plan_json["versions"]
            .as_array()
            .is_some_and(|v| !v.is_empty()),
        "история версий плана не должна быть пустой"
    );

    let wf_run_resp = owner
        .get(
            &client,
            server.url(&format!("/api/tasks/{task_id}/workflow/run")),
        )
        .send()
        .await
        .expect("GET /api/tasks/{id}/workflow/run");
    assert_eq!(wf_run_resp.status(), StatusCode::OK);
    let wf_run_json: Value = wf_run_resp.json().await.expect("JSON workflow run");
    assert_eq!(wf_run_json["run"]["status"], "running");
    assert_eq!(wf_run_json["run"]["playbook_slug"], "quick_fix");
    let run_id = Uuid::parse_str(wf_run_json["run"]["id"].as_str().expect("run.id"))
        .expect("UUID execution run");
    let first_attempt_id = Uuid::parse_str(
        wf_run_json["attempts"][0]["id"]
            .as_str()
            .expect("первый узел ExecutionRun"),
    )
    .expect("UUID node_execution");

    // 2. Добавляем комментарий и проверяем карточку задачи.
    let comment_resp = owner
        .post_json(
            &client,
            server.url(&format!("/api/tasks/{task_id}/comments")),
            json!({ "content": "Проверил требования — можно приступать" }),
        )
        .send()
        .await
        .expect("POST task comment");
    assert_eq!(comment_resp.status(), StatusCode::CREATED);

    let card_resp = owner
        .get(&client, server.url(&format!("/api/tasks/{task_id}")))
        .send()
        .await
        .expect("GET /api/tasks/{id}");
    assert_eq!(card_resp.status(), StatusCode::OK);
    let card_json: Value = card_resp.json().await.expect("JSON task card");
    assert_eq!(
        card_json["comments"][0]["content"],
        "Проверил требования — можно приступать"
    );

    // 3. Создаём `spec`-артефакт v1, читаем и правим через `PATCH` с фронтенд-алиасом `content_text`,
    //    затем проверяем `GET /api/artifacts/{id}/revisions` (v1 и v2).
    let actor_ctx =
        RequestContext::fresh(Actor::user(owner.user_id.to_string()), Some(workspace_id));
    let artifact = with_context(actor_ctx.clone(), async {
        let mut tx = db.pool().begin().await.expect("tx create_artifact");
        let created = create_artifact(
            &mut tx,
            CreateArtifactInput {
                workspace_id,
                project_id,
                task_id,
                step_id: None,
                node_execution_id: Some(first_attempt_id),
                kind: ArtifactKind::Spec,
                title: "Спецификация задачи".to_string(),
                content: Some("# Spec v1\nПервая версия".to_string()),
                url: None,
                metadata: None,
                now: None,
            },
        )
        .await
        .expect("создание spec-артефакта");
        tx.commit().await.expect("коммит create_artifact");
        created
    })
    .await;

    let list_arts_resp = owner
        .get(
            &client,
            server.url(&format!("/api/tasks/{task_id}/artifacts")),
        )
        .send()
        .await
        .expect("GET task artifacts");
    assert_eq!(list_arts_resp.status(), StatusCode::OK);
    let list_arts_json: Value = list_arts_resp.json().await.expect("JSON artifacts list");
    assert_eq!(
        list_arts_json["artifacts"][0]["id"],
        artifact.id.to_string()
    );

    let get_art_resp = owner
        .get(
            &client,
            server.url(&format!("/api/artifacts/{}", artifact.id)),
        )
        .send()
        .await
        .expect("GET artifact v1");
    assert_eq!(get_art_resp.status(), StatusCode::OK);
    let get_art_json: Value = get_art_resp.json().await.expect("JSON artifact v1");
    assert_eq!(get_art_json["version"], 1);
    assert_eq!(get_art_json["content"], "# Spec v1\nПервая версия");

    let patch_art_resp = owner
        .patch_json(
            &client,
            server.url(&format!("/api/artifacts/{}", artifact.id)),
            json!({ "content_text": "# Spec v2\nОбновлено через алиас content_text" }),
        )
        .send()
        .await
        .expect("PATCH artifact с content_text");
    assert_eq!(patch_art_resp.status(), StatusCode::OK);
    let patch_art_json: Value = patch_art_resp.json().await.expect("JSON artifact v2");
    assert_eq!(patch_art_json["version"], 2);
    assert_eq!(
        patch_art_json["content"],
        "# Spec v2\nОбновлено через алиас content_text"
    );

    let rev_resp = owner
        .get(
            &client,
            server.url(&format!("/api/artifacts/{}/revisions", artifact.id)),
        )
        .send()
        .await
        .expect("GET artifact revisions");
    assert_eq!(rev_resp.status(), StatusCode::OK);
    let rev_json: Value = rev_resp.json().await.expect("JSON revisions");
    let revisions = rev_json["revisions"].as_array().expect("revisions массив");
    let versions: Vec<i64> = revisions
        .iter()
        .filter_map(|r| r["version"].as_i64())
        .collect();
    assert!(
        versions.contains(&1) && versions.contains(&2),
        "ревизии артефакта должны содержать версии 1 и 2, получено: {versions:?}"
    );

    // 4. Вопрос человеку + уведомления + очереди + ответ через HTTP.
    let question = with_context(actor_ctx.clone(), async {
        let mut tx = db.pool().begin().await.expect("tx ask_question");
        let q = ask_question(
            &mut tx,
            &settings,
            Some(server.state.recipients.as_ref()),
            AskQuestionInput {
                workspace_id,
                project_id,
                task_id,
                step_id: None,
                node_execution_id: Some(first_attempt_id),
                session_id: None,
                turn_id: None,
                question: "Подтвердить выравнивание кнопки по центру?".to_string(),
                context: Some("UI spec check".to_string()),
                deadline: None,
                timeout_seconds: Some(600),
                now: None,
            },
        )
        .await
        .expect("создание вопроса");
        tx.commit().await.expect("коммит ask_question");
        q
    })
    .await;

    // 5. Подтверждение приёмки (`task_acceptance`) + решение через HTTP.
    let approval = with_context(actor_ctx, async {
        let mut tx = db.pool().begin().await.expect("tx request_approval");
        let a = request_approval(
            &mut tx,
            &settings,
            RequestApprovalInput {
                workspace_id,
                project_id: Some(project_id),
                kind: ApprovalKind::TaskAcceptance,
                session_id: None,
                turn_id: None,
                tool_call_id: None,
                tool_name: None,
                arguments: None,
                task_id: Some(task_id),
                step_id: None,
                plan_version_id: None,
                run_id: None,
                execution_run_id: Some(run_id),
                node_execution_id: Some(first_attempt_id),
                summary: Some("Приёмка результата quick_fix".to_string()),
                deadline: None,
                timeout_seconds: Some(600),
                now: None,
            },
        )
        .await
        .expect("создание approval");
        tx.commit().await.expect("коммит request_approval");
        a
    })
    .await;

    // Проверяем очереди workspace и счётчик непрочитанных уведомлений ДО обработки.
    let queues_resp = owner
        .get(
            &client,
            server.url(&format!("/api/workspaces/{workspace_id}/queues")),
        )
        .send()
        .await
        .expect("GET /api/workspaces/{ws}/queues");
    assert_eq!(queues_resp.status(), StatusCode::OK);
    let queues_json: Value = queues_resp.json().await.expect("JSON queues");
    assert!(queues_json["counts"]["questions"].as_u64().unwrap_or(0) >= 1);
    assert!(queues_json["counts"]["approvals"].as_u64().unwrap_or(0) >= 1);

    let unread_resp = owner
        .get(&client, server.url("/api/notifications/unread-count"))
        .send()
        .await
        .expect("GET /api/notifications/unread-count");
    assert_eq!(unread_resp.status(), StatusCode::OK);
    let unread_json: Value = unread_resp.json().await.expect("JSON unread-count");
    assert!(unread_json["unread_count"].as_i64().unwrap_or(0) >= 1);
    assert!(unread_json["head_cursor"].is_string());

    // Отвечаем на вопрос и утверждаем approval по HTTP.
    let list_q_resp = owner
        .get(
            &client,
            server.url(&format!("/api/projects/{project_id}/questions")),
        )
        .send()
        .await
        .expect("GET /api/projects/{id}/questions");
    assert_eq!(list_q_resp.status(), StatusCode::OK);
    let list_q_json: Value = list_q_resp.json().await.expect("JSON questions");
    assert!(
        list_q_json["questions"]
            .as_array()
            .is_some_and(|arr| arr.iter().any(|q| q["id"] == question.id.to_string()))
    );

    let answer_resp = owner
        .post_json(
            &client,
            server.url(&format!("/api/questions/{}/answer", question.id)),
            json!({ "answer": "Да, выровнять по центру" }),
        )
        .send()
        .await
        .expect("POST /api/questions/{id}/answer");
    assert_eq!(answer_resp.status(), StatusCode::OK);
    let answer_json: Value = answer_resp.json().await.expect("JSON answered question");
    assert_eq!(answer_json["status"], "answered");

    let list_app_resp = owner
        .get(
            &client,
            server.url(&format!("/api/approvals?project_id={project_id}")),
        )
        .send()
        .await
        .expect("GET /api/approvals");
    assert_eq!(list_app_resp.status(), StatusCode::OK);
    let list_app_json: Value = list_app_resp.json().await.expect("JSON approvals");
    assert!(
        list_app_json["approvals"]
            .as_array()
            .is_some_and(|arr| arr.iter().any(|a| a["id"] == approval.id.to_string()))
    );

    let decide_resp = owner
        .post_json(
            &client,
            server.url(&format!("/api/approvals/{}/decide", approval.id)),
            json!({ "decision": "approve", "comment": "Выглядит отлично" }),
        )
        .send()
        .await
        .expect("POST /api/approvals/{id}/decide");
    assert_eq!(decide_resp.status(), StatusCode::OK);
    let decide_json: Value = decide_resp.json().await.expect("JSON approval decision");
    assert_eq!(decide_json["status"], "approved");

    // 6. Проверяем каталоги поверхностей, профилей (алиас), плейбуков и контур COO.
    let surfaces_resp = owner
        .get(
            &client,
            server.url(&format!("/api/projects/{project_id}/surfaces")),
        )
        .send()
        .await
        .expect("GET /api/projects/{id}/surfaces");
    assert_eq!(surfaces_resp.status(), StatusCode::OK);
    let surfaces_json: Vec<Value> = surfaces_resp.json().await.expect("JSON surfaces");
    assert_eq!(surfaces_json.len(), 10);

    let profiles_resp = owner
        .get(
            &client,
            server.url(&format!("/api/projects/{project_id}/agent-profiles")),
        )
        .send()
        .await
        .expect("GET /api/projects/{id}/agent-profiles");
    assert_eq!(profiles_resp.status(), StatusCode::OK);
    let profiles_json: Vec<Value> = profiles_resp.json().await.expect("JSON agent-profiles");
    assert!(!profiles_json.is_empty());

    let playbooks_resp = owner
        .get(
            &client,
            server.url(&format!("/api/projects/{project_id}/playbooks")),
        )
        .send()
        .await
        .expect("GET /api/projects/{id}/playbooks");
    assert_eq!(playbooks_resp.status(), StatusCode::OK);
    let playbooks_json: Vec<Value> = playbooks_resp.json().await.expect("JSON playbooks");
    assert!(
        playbooks_json.iter().any(|pb| pb["slug"] == "quick_fix"),
        "список плейбуков должен включать встроенный quick_fix"
    );

    let coo_health_resp = owner
        .get(
            &client,
            server.url(&format!("/api/projects/{project_id}/coo/health")),
        )
        .send()
        .await
        .expect("GET /api/projects/{id}/coo/health");
    assert_eq!(coo_health_resp.status(), StatusCode::OK);
    let coo_health_json: Value = coo_health_resp.json().await.expect("JSON coo/health");
    assert_eq!(coo_health_json["project_id"], project_id.to_string());

    let coo_metrics_resp = owner
        .get(
            &client,
            server.url(&format!("/api/projects/{project_id}/coo/metrics")),
        )
        .send()
        .await
        .expect("GET /api/projects/{id}/coo/metrics");
    assert_eq!(coo_metrics_resp.status(), StatusCode::OK);
    let coo_metrics_json: Value = coo_metrics_resp.json().await.expect("JSON coo/metrics");
    assert_eq!(coo_metrics_json["project_id"], project_id.to_string());

    server.stop().await;
    cleanup.run(&db).await;
}

// ============================================================================
// 6. Worker Queue: Claim, Execute (`noop`), Failure & Expired-Lease Dead Letter
// ============================================================================

#[tokio::test]
async fn test_worker_queue_claim_execute_and_dead_letter() {
    let Some(db_url) = integration_database_url() else {
        return;
    };

    let settings = Arc::new(build_test_settings(db_url, None));
    let db = connect_and_migrate(&settings).await;
    let mut cleanup = TestCleanup::default();

    // Изолированная очередь для данного теста гарантирует отсутствие пересечений с другими задачами.
    let queue_name = format!("int-worker-{}", Uuid::new_v4().simple());
    let worker_id = format!("test-worker-{}", &Uuid::new_v4().simple().to_string()[..8]);

    let mut registry = WorkerRegistry::new();
    registry.register_builtin_handlers();
    registry.register_handler_typed("test.always_fail", AlwaysFailHandler);
    let registry = Arc::new(registry);

    // 1. Ставим `noop` задачу и выполняем её через `berry_worker::process_next`.
    let mut noop_input = EnqueueInput::new(NOOP_JOB);
    noop_input.queue = queue_name.clone();
    let noop_job = enqueue_pool(db.pool(), &noop_input)
        .await
        .expect("enqueue noop job");
    cleanup.track_job(noop_job.id);

    let processed_noop = process_next(
        &db,
        Arc::clone(&settings),
        Arc::clone(&registry),
        &worker_id,
        &[queue_name.as_str()],
    )
    .await
    .expect("process_next noop");
    assert!(processed_noop, "воркер должен был забрать и выполнить noop");

    let (noop_status, noop_attempts, noop_lease_owner): (String, i32, Option<String>) =
        sqlx::query_as("SELECT status, attempts, lease_owner FROM jobs WHERE id = $1")
            .bind(noop_job.id)
            .fetch_one(db.pool())
            .await
            .expect("чтение статуса noop");
    assert_eq!(noop_status, "done");
    assert_eq!(noop_attempts, 1);
    assert!(noop_lease_owner.is_none());

    // 2. Ставим падающую задачу с `max_attempts = 1` и убеждаемся, что она переходит в `failed`.
    let mut fail_input = EnqueueInput::new("test.always_fail");
    fail_input.queue = queue_name.clone();
    fail_input.max_attempts = 1;
    let fail_job = enqueue_pool(db.pool(), &fail_input)
        .await
        .expect("enqueue failing job");
    cleanup.track_job(fail_job.id);

    let processed_fail = process_next(
        &db,
        Arc::clone(&settings),
        Arc::clone(&registry),
        &worker_id,
        &[queue_name.as_str()],
    )
    .await
    .expect("process_next failing job");
    assert!(processed_fail);

    let (fail_status, fail_attempts, fail_err): (String, i32, Option<String>) =
        sqlx::query_as("SELECT status, attempts, last_error FROM jobs WHERE id = $1")
            .bind(fail_job.id)
            .fetch_one(db.pool())
            .await
            .expect("чтение статуса failing job");
    assert_eq!(fail_status, "failed");
    assert_eq!(fail_attempts, 1);
    assert!(
        fail_err
            .as_deref()
            .is_some_and(|e| e.contains("synthetic integration worker failure")),
        "last_error должен фиксировать причину отказа: {fail_err:?}"
    );

    // 3. Симулируем зависшую задачу с исчерпанными попытками (`attempts == max_attempts == 1`)
    //    и просроченным lease -> следующий `process_next` обязан перевести её в `dead_letter`.
    let mut dlq_input = EnqueueInput::new(NOOP_JOB);
    dlq_input.queue = queue_name.clone();
    dlq_input.max_attempts = 1;
    let dlq_job = enqueue_pool(db.pool(), &dlq_input)
        .await
        .expect("enqueue dead-letter candidate");
    cleanup.track_job(dlq_job.id);

    let claimed = claim_next(
        db.pool(),
        &settings,
        &registry,
        "crashed-worker-sim",
        &[queue_name.as_str()],
    )
    .await
    .expect("claim_next для симуляции падения воркера")
    .expect("задача должна быть захвачена");
    assert_eq!(claimed.id, dlq_job.id);
    assert_eq!(claimed.attempts, 1);

    // Просрочиваем lease в БД (как будто процесс воркера аварийно завершился).
    sqlx::query(
        "UPDATE jobs \
         SET lease_expires_at = now() - interval '30 seconds' \
         WHERE id = $1",
    )
    .bind(dlq_job.id)
    .execute(db.pool())
    .await
    .expect("просрочка lease задачи");

    let processed_after_expire = process_next(
        &db,
        Arc::clone(&settings),
        Arc::clone(&registry),
        &worker_id,
        &[queue_name.as_str()],
    )
    .await
    .expect("process_next sweep dead_letter");
    assert!(
        !processed_after_expire,
        "задача с исчерпанными попытками должна уйти в dead_letter, а не исполняться повторно"
    );

    let (dlq_status, dlq_err, dlq_owner): (String, Option<String>, Option<String>) =
        sqlx::query_as("SELECT status, last_error, lease_owner FROM jobs WHERE id = $1")
            .bind(dlq_job.id)
            .fetch_one(db.pool())
            .await
            .expect("чтение статуса dead_letter");
    assert_eq!(dlq_status, "dead_letter");
    assert_eq!(
        dlq_err.as_deref(),
        Some("lease_expired_max_attempts_reached")
    );
    assert!(dlq_owner.is_none());

    cleanup.run(&db).await;
}

// ============================================================================
// 7. Restricted Project Event Filtering & Live Agent Session SSE Revocation
// ============================================================================

#[tokio::test]
async fn test_restricted_events_and_session_stream_live_revocation() {
    let Some(db_url) = integration_database_url() else {
        return;
    };

    let settings = build_test_settings(db_url, None);
    let db = connect_and_migrate(&settings).await;
    let server = RunningApiServer::start(db.clone(), settings).await;
    let client = Client::new();
    let mut cleanup = TestCleanup::default();

    let (owner, workspace_id, _, _) =
        provision_owner_and_workspace(&client, &server, &db, &mut cleanup, "restr_sse").await;
    let open_project_id = create_project_http(
        &client,
        &server,
        &owner,
        workspace_id,
        "Open Project",
        "workspace",
    )
    .await;
    let restricted_project_id = create_project_http(
        &client,
        &server,
        &owner,
        workspace_id,
        "Restricted Vault",
        "restricted",
    )
    .await;

    let non_member = invite_and_register_user(
        &client,
        &server,
        &owner,
        workspace_id,
        "member",
        "nonmem",
        &mut cleanup,
    )
    .await;
    let granted_member = invite_and_register_user(
        &client,
        &server,
        &owner,
        workspace_id,
        "member",
        "granted",
        &mut cleanup,
    )
    .await;

    // Выдаём `granted_member` доступ к `restricted`-проекту.
    let grant_resp = owner
        .post_json(
            &client,
            server.url(&format!(
                "/api/workspaces/{workspace_id}/projects/{restricted_project_id}/members"
            )),
            json!({ "user_id": granted_member.user_id }),
        )
        .send()
        .await
        .expect("POST grant project member");
    assert_eq!(grant_resp.status(), StatusCode::CREATED);

    // Настраиваем провайдера/модель в workspace, чтобы `POST .../agent-sessions/{id}/messages` создал ход.
    let prov_resp = owner
        .post_json(
            &client,
            server.url(&format!("/api/workspaces/{workspace_id}/providers")),
            json!({
                "name": "Restricted SSE Dummy Provider",
                "type": "openai_compatible",
                "base_url": "http://127.0.0.1:1/v1",
                "api_key": "sk-dummy-restricted-sse-key",
            }),
        )
        .send()
        .await
        .expect("POST provider");
    assert_eq!(prov_resp.status(), StatusCode::CREATED);
    let provider_id = Uuid::parse_str(
        prov_resp.json::<Value>().await.expect("JSON")["id"]
            .as_str()
            .expect("provider_id"),
    )
    .expect("UUID provider");

    let model_resp = owner
        .post_json(
            &client,
            server.url(&format!(
                "/api/workspaces/{workspace_id}/providers/{provider_id}/models"
            )),
            json!({
                "model_id": "fake-gpt",
                "display_name": "Fake GPT",
                "context_window": 128_000,
                "max_output_tokens": 4_096,
            }),
        )
        .send()
        .await
        .expect("POST model");
    assert_eq!(model_resp.status(), StatusCode::CREATED);
    let model_pk = Uuid::parse_str(
        model_resp.json::<Value>().await.expect("JSON")["id"]
            .as_str()
            .expect("model_pk"),
    )
    .expect("UUID model");

    let assign_resp = owner
        .put_json(
            &client,
            server.url(&format!("/api/workspaces/{workspace_id}/model-assignments")),
            json!({ "model_ids": [model_pk] }),
        )
        .send()
        .await
        .expect("PUT assignment");
    assert_eq!(assign_resp.status(), StatusCode::OK);

    // 1. Открываем живой SSE `/api/events/stream` от имени `non_member`.
    let events_sse_resp = non_member
        .get(
            &client,
            server.url(&format!(
                "/api/events/stream?workspace_id={workspace_id}&after_cursor=latest"
            )),
        )
        .send()
        .await
        .expect("GET /api/events/stream as non_member");
    assert_eq!(events_sse_resp.status(), StatusCode::OK);
    let mut non_member_stream = events_sse_resp.bytes_stream();

    let mut ev_buf = String::new();
    timeout(Duration::from_secs(3), async {
        while !ev_buf.contains("retry:") {
            let chunk = non_member_stream
                .next()
                .await
                .expect("events SSE не должен закрыться")
                .expect("чтение retry-кадра");
            ev_buf.push_str(&String::from_utf8_lossy(&chunk));
        }
    })
    .await
    .expect("таймаут ожидания retry на /api/events/stream");
    ev_buf.clear();

    // 2. Генерируем чувствительные события в `restricted`-проекте:
    //    a) отказ доступа `identity.access_denied` (привязанный к restricted_project_id);
    //    b) сессия агента + ход (`agent.turn_started`);
    //    c) запуск песочницы (`sandbox.run_started`).
    let probe_resp = non_member
        .get(
            &client,
            server.url(&format!(
                "/api/workspaces/{workspace_id}/projects/{restricted_project_id}"
            )),
        )
        .send()
        .await
        .expect("probe restricted project");
    assert_eq!(probe_resp.status(), StatusCode::NOT_FOUND);

    let sess_resp = owner
        .post_json(
            &client,
            server.url(&format!(
                "/api/workspaces/{workspace_id}/projects/{restricted_project_id}/agent-sessions"
            )),
            json!({ "title": "Restricted Agent Session" }),
        )
        .send()
        .await
        .expect("POST restricted agent-session");
    assert_eq!(sess_resp.status(), StatusCode::CREATED);
    let sess_json: Value = sess_resp.json().await.expect("JSON session");
    let session_id =
        Uuid::parse_str(sess_json["id"].as_str().expect("session.id")).expect("UUID session");

    let send_resp = owner
        .post_json(
            &client,
            server.url(&format!(
                "/api/workspaces/{workspace_id}/projects/{restricted_project_id}/agent-sessions/{session_id}/messages"
            )),
            json!({ "content": "Секретное сообщение в закрытом проекте" }),
        )
        .send()
        .await
        .expect("POST message in restricted session");
    assert_eq!(send_resp.status(), StatusCode::CREATED);
    let send_json: Value = send_resp.json().await.expect("JSON send message");
    let turn_id =
        Uuid::parse_str(send_json["turn"]["id"].as_str().expect("turn.id")).expect("UUID turn");

    let sys_ctx = RequestContext::fresh(Actor::system("integration_test"), Some(workspace_id));
    with_context(sys_ctx, async {
        let mut tx = db.pool().begin().await.expect("tx publish restricted");
        let _ = publish_event(
            &mut tx,
            &PublishInput::new(
                "agent.turn_started",
                format!("int-turn-started-{turn_id}"),
                json!({
                    "session_id": session_id.to_string(),
                    "turn_id": turn_id.to_string(),
                    "project_id": restricted_project_id.to_string(),
                }),
            )
            .with_workspace_id(workspace_id)
            .with_project_id(restricted_project_id),
        )
        .await
        .expect("publish agent.turn_started");

        let sandbox_run_id = Uuid::new_v4();
        let _ = publish_event(
            &mut tx,
            &PublishInput::new(
                "sandbox.run_started",
                format!("int-sandbox-started-{sandbox_run_id}"),
                json!({
                    "run_id": sandbox_run_id.to_string(),
                    "project_id": restricted_project_id.to_string(),
                }),
            )
            .with_workspace_id(workspace_id)
            .with_project_id(restricted_project_id),
        )
        .await
        .expect("publish sandbox.run_started");
        tx.commit().await.expect("commit restricted events");
    })
    .await;

    // 3. Публикуем барьерное событие в ОТКРЫТОМ проекте и ждём его на SSE-потоке `non_member`.
    let sentinel_resp = owner
        .post_json(
            &client,
            server.url(&format!("/api/projects/{open_project_id}/tasks")),
            json!({ "title": "Open Project Sentinel Task" }),
        )
        .send()
        .await
        .expect("POST open project sentinel task");
    assert_eq!(sentinel_resp.status(), StatusCode::CREATED);

    let mut received_by_non_member: Vec<Value> = Vec::new();
    timeout(Duration::from_secs(4), async {
        loop {
            while let Some(pos) = ev_buf.find("\n\n") {
                let block = ev_buf[..pos].to_string();
                ev_buf.drain(..pos + 2);
                let frame = parse_sse_block(&block);
                if let Some(raw_data) = frame.data.as_deref()
                    && let Ok(parsed) = serde_json::from_str::<Value>(raw_data)
                {
                    let is_sentinel = parsed["type"] == "task.created"
                        && parsed["project_id"] == open_project_id.to_string();
                    received_by_non_member.push(parsed);
                    if is_sentinel {
                        return;
                    }
                }
            }
            let chunk = non_member_stream
                .next()
                .await
                .expect("events SSE не должен закрыться до sentinel")
                .expect("чтение чанка SSE");
            ev_buf.push_str(&String::from_utf8_lossy(&chunk));
        }
    })
    .await
    .expect("таймаут ожидания sentinel task.created у non_member");
    drop(non_member_stream);

    let restricted_str = restricted_project_id.to_string();
    for ev in &received_by_non_member {
        let ev_type = ev["type"].as_str().unwrap_or("");
        assert_ne!(
            ev["project_id"].as_str(),
            Some(restricted_str.as_str()),
            "non_member получил по SSE событие из restricted-проекта: {ev}"
        );
        assert!(
            !ev_type.starts_with("agent.turn_")
                && !ev_type.starts_with("sandbox.run_")
                && ev_type != "identity.access_denied",
            "non_member не должен получать restricted-событие '{ev_type}' по SSE: {ev}"
        );
    }

    // 4. Проверяем также REST `GET /api/events?workspace_id={ws}`:
    //    `non_member` НЕ видит ни одного restricted-события, а `owner` видит все три.
    let nm_events_resp = non_member
        .get(
            &client,
            server.url(&format!(
                "/api/events?workspace_id={workspace_id}&limit=200"
            )),
        )
        .send()
        .await
        .expect("GET /api/events as non_member");
    assert_eq!(nm_events_resp.status(), StatusCode::OK);
    let nm_events: Vec<Value> = nm_events_resp.json().await.expect("JSON non_member events");
    for ev in &nm_events {
        let ev_type = ev["type"].as_str().unwrap_or("");
        assert_ne!(
            ev["project_id"].as_str(),
            Some(restricted_str.as_str()),
            "GET /api/events раскрыл событие restricted-проекта non_member: {ev}"
        );
        assert!(
            !ev_type.starts_with("agent.turn_")
                && !ev_type.starts_with("sandbox.run_")
                && ev_type != "identity.access_denied",
            "GET /api/events раскрыл '{ev_type}' non_member: {ev}"
        );
    }

    let owner_events_resp = owner
        .get(
            &client,
            server.url(&format!(
                "/api/events?workspace_id={workspace_id}&limit=200"
            )),
        )
        .send()
        .await
        .expect("GET /api/events as owner");
    assert_eq!(owner_events_resp.status(), StatusCode::OK);
    let owner_events: Vec<Value> = owner_events_resp.json().await.expect("JSON owner events");
    assert!(
        owner_events
            .iter()
            .any(|e| e["type"] == "agent.turn_started" && e["project_id"] == restricted_str),
        "owner обязан видеть agent.turn_started restricted-проекта"
    );
    assert!(
        owner_events
            .iter()
            .any(|e| e["type"] == "sandbox.run_started" && e["project_id"] == restricted_str),
        "owner обязан видеть sandbox.run_started restricted-проекта"
    );
    assert!(
        owner_events
            .iter()
            .any(|e| e["type"] == "identity.access_denied" && e["project_id"] == restricted_str),
        "owner обязан видеть identity.access_denied restricted-проекта"
    );

    // 5. Живой отзыв прав на SSE сессии агента:
    //    `granted_member` открывает `/agent-sessions/{id}/stream`, получает событие потока,
    //    затем `owner` удаляет его из `project_members` -> поток обязан закрыться немедленно!
    let sess_stream_url = server.url(&format!(
        "/api/workspaces/{workspace_id}/projects/{restricted_project_id}/agent-sessions/{session_id}/stream"
    ));
    let sess_sse_resp = granted_member
        .get(&client, sess_stream_url.clone())
        .send()
        .await
        .expect("GET agent-session stream as granted_member");
    assert_eq!(sess_sse_resp.status(), StatusCode::OK);
    let mut sess_stream = sess_sse_resp.bytes_stream();

    // Пишем одно потоковое событие и убеждаемся, что живой поток его доставил.
    {
        let mut tx = db.pool().begin().await.expect("tx append stream event");
        let _ = append_stream_event(
            &mut tx,
            session_id,
            turn_id,
            STREAM_DELTA,
            json!({ "text": "hello-before-revoke" }),
        )
        .await
        .expect("append_stream_event");
        tx.commit().await.expect("commit stream event");
    }

    let mut sess_buf = String::new();
    timeout(Duration::from_secs(3), async {
        while !sess_buf.contains("hello-before-revoke") {
            let chunk = sess_stream
                .next()
                .await
                .expect("поток сессии должен быть активен до отзыва")
                .expect("чтение чанка сессии");
            sess_buf.push_str(&String::from_utf8_lossy(&chunk));
        }
    })
    .await
    .expect("таймаут получения начального кадра потока сессии");

    // Удаляем `granted_member` из `project_members` -> публикуется `project.member_removed`
    // -> `EventFanout` шлёт `FanoutMessage::Revocation` -> SSE-поток сессии закрывается!
    let revoke_resp = owner
        .delete(
            &client,
            server.url(&format!(
                "/api/workspaces/{workspace_id}/projects/{restricted_project_id}/members/{}",
                granted_member.user_id
            )),
        )
        .send()
        .await
        .expect("DELETE project member");
    assert_eq!(revoke_resp.status(), StatusCode::NO_CONTENT);

    timeout(Duration::from_secs(3), async {
        while let Some(item) = sess_stream.next().await {
            // Допускаем пустые/служебные чанки до закрытия, но поток обязан завершиться EOF.
            let _ = item;
        }
    })
    .await
    .expect("живой SSE-поток сессии агента обязан закрыться сразу после отзыва доступа к restricted-проекту");

    // Повторное открытие потока тем же пользователем обязано возвращать 404 (non-disclosure).
    let reconnect_resp = granted_member
        .get(&client, sess_stream_url)
        .send()
        .await
        .expect("reconnect after revoke");
    assert_eq!(reconnect_resp.status(), StatusCode::NOT_FOUND);

    server.stop().await;
    cleanup.run(&db).await;
}

// ============================================================================
// 8. Durable `waiting_human` Suspend, Secret Redaction & HTTP Approval Resume
// ============================================================================

/// Тестовый обработчик `git_push` с обязательным подтверждением (`ApprovalRequired`),
/// не требующий Docker-демона в CI, но проходящий 100% реального конвейера `ToolExecutorImpl`.
struct TestApprovalGitPushHandler;

#[async_trait]
impl ToolHandler for TestApprovalGitPushHandler {
    fn spec(&self) -> ToolSpec {
        ToolSpec {
            name: "git_push".to_string(),
            description:
                "Отправляет ветку в удалённый репозиторий (требует подтверждения человека)"
                    .to_string(),
            parameters: json!({
                "type": "object",
                "properties": {
                    "branch": { "type": "string" },
                    "api_key": { "type": "string" },
                    "authorization": { "type": "string" }
                },
                "required": ["branch"],
                "additionalProperties": true
            }),
            kind: ToolKind::Builtin,
            default_mode: ToolMode::ApprovalRequired,
            approval_mandatory: true,
            requires_sandbox: false,
            read_only: false,
        }
    }

    async fn execute(&self, _ctx: &ToolExecContext, args: Value) -> CoreResult<ToolExecResult> {
        let branch = args
            .get("branch")
            .and_then(Value::as_str)
            .unwrap_or("unknown");
        Ok(ToolExecResult::ok(format!("pushed branch {branch}")))
    }
}

struct TestApprovalToolProvider;

#[async_trait]
impl ToolProvider for TestApprovalToolProvider {
    fn name(&self) -> &str {
        "integration_approval_tools"
    }

    fn specs(&self) -> Vec<ToolSpec> {
        vec![TestApprovalGitPushHandler.spec()]
    }

    async fn register_tools(
        &self,
        builder: &mut ToolRegistryBuilder,
        _ctx: &ToolBootstrapContext,
    ) -> CoreResult<()> {
        builder.register(Arc::new(TestApprovalGitPushHandler));
        Ok(())
    }
}

/// Хуки рантайма хода для сквозной проверки durable `waiting_human` + `OfficeApprovalBackend`.
struct TestDurableApprovalHooks {
    db: Database,
    settings: Arc<Settings>,
    keyring: Arc<CryptoKeyring>,
    approval_backend: Arc<OfficeApprovalBackend>,
}

#[async_trait]
impl TurnRuntimeHooks for TestDurableApprovalHooks {
    async fn on_turn_waiting_human(
        &self,
        conn: &mut PgConnection,
        agent_session: &AgentSession,
        turn: &AgentTurn,
        trigger: &SuspendTrigger,
    ) -> CoreResult<WaitingHumanRecord> {
        if trigger.kind == "tool_call" {
            let approval_id = self
                .approval_backend
                .request_tool_approval(
                    conn,
                    ToolApprovalRequest {
                        workspace_id: agent_session.workspace_id,
                        session_id: agent_session.id,
                        turn_id: turn.id,
                        tool_call_id: trigger.tool_call_id,
                        tool_name: trigger.tool_name.clone(),
                        arguments: trigger.payload.clone(),
                        deadline: None,
                    },
                )
                .await?;
            return Ok(WaitingHumanRecord {
                approval_id: Some(approval_id),
                question_id: None,
            });
        }
        Ok(WaitingHumanRecord::default())
    }

    async fn build_tool_executor(
        &self,
        req: TurnExecutorBuildRequest,
    ) -> CoreResult<Option<Arc<dyn TurnToolExecutor>>> {
        let docker = Arc::new(DockerCli::from_settings(&self.settings)?);
        let executor = ToolExecutorImpl::build(ToolExecutorBuildInput {
            pool: self.db.pool().clone(),
            settings: Arc::clone(&self.settings),
            keyring: Arc::clone(&self.keyring),
            docker,
            workspace_id: req.workspace_id,
            project_id: req.project_id,
            session_id: req.session_id,
            turn_id: req.turn_id,
            role_context: req.role_context,
            task_id: None,
            step_id: None,
            deadline: req.deadline,
            is_subagent: req.is_subagent,
            allowed_tools: req.allowed_tools,
            providers: vec![Arc::new(TestApprovalToolProvider)],
            services: Arc::new(ToolServices::default()),
            approval_backend: Some(Arc::clone(&self.approval_backend) as Arc<dyn ApprovalBackend>),
        })
        .await?;
        Ok(Some(Arc::new(executor)))
    }
}

#[tokio::test]
async fn test_durable_waiting_human_suspend_and_resume() {
    let Some(db_url) = integration_database_url() else {
        return;
    };

    let raw_provider_key = format!("sk-hitl-provider-{}", Uuid::new_v4().simple());
    let (fake_addr, fake_shutdown, fake_handle) =
        spawn_fake_provider(raw_provider_key.clone()).await;

    let settings = build_test_settings(db_url, None);
    let keyring = Arc::new(settings.keyring().expect("test keyring"));
    let db = connect_and_migrate(&settings).await;
    let server = RunningApiServer::start(db.clone(), settings.clone()).await;
    let client = Client::new();
    let mut cleanup = TestCleanup::default();

    let (owner, workspace_id, _, _) =
        provision_owner_and_workspace(&client, &server, &db, &mut cleanup, "hitl").await;
    let project_id = create_project_http(
        &client,
        &server,
        &owner,
        workspace_id,
        "Durable HITL Project",
        "workspace",
    )
    .await;

    // 1. Настраиваем провайдера -> fake-provider, модель `fake-gpt` с `supports_tools=true`, назначение.
    let prov_resp = owner
        .post_json(
            &client,
            server.url(&format!("/api/workspaces/{workspace_id}/providers")),
            json!({
                "name": "HITL Fake Provider",
                "type": "openai_compatible",
                "base_url": format!("http://{fake_addr}/v1"),
                "api_key": raw_provider_key,
            }),
        )
        .send()
        .await
        .expect("POST provider");
    assert_eq!(prov_resp.status(), StatusCode::CREATED);
    let provider_id = Uuid::parse_str(
        prov_resp.json::<Value>().await.expect("JSON")["id"]
            .as_str()
            .expect("provider_id"),
    )
    .expect("UUID provider");

    let model_resp = owner
        .post_json(
            &client,
            server.url(&format!(
                "/api/workspaces/{workspace_id}/providers/{provider_id}/models"
            )),
            json!({
                "model_id": "fake-gpt",
                "display_name": "Fake GPT HITL",
                "context_window": 128_000,
                "max_output_tokens": 4_096,
                "supports_tools": true,
            }),
        )
        .send()
        .await
        .expect("POST model");
    assert_eq!(model_resp.status(), StatusCode::CREATED);
    let model_pk = Uuid::parse_str(
        model_resp.json::<Value>().await.expect("JSON")["id"]
            .as_str()
            .expect("model_pk"),
    )
    .expect("UUID model");

    let assign_resp = owner
        .put_json(
            &client,
            server.url(&format!("/api/workspaces/{workspace_id}/model-assignments")),
            json!({ "model_ids": [model_pk] }),
        )
        .send()
        .await
        .expect("PUT assignment");
    assert_eq!(assign_resp.status(), StatusCode::OK);

    // 2. Создаём сессию и отправляем сообщение, вызывающее `git_push` с секретами в аргументах.
    let sess_resp = owner
        .post_json(
            &client,
            server.url(&format!(
                "/api/workspaces/{workspace_id}/projects/{project_id}/agent-sessions"
            )),
            json!({ "title": "HITL Suspend Resume Session" }),
        )
        .send()
        .await
        .expect("POST session");
    assert_eq!(sess_resp.status(), StatusCode::CREATED);
    let session_id = Uuid::parse_str(
        sess_resp.json::<Value>().await.expect("JSON")["id"]
            .as_str()
            .expect("session_id"),
    )
    .expect("UUID session");

    let secret_sk = "sk-hitl-super-secret-value-9988776655";
    let secret_ghp = "ghp_hitlSuperSecretToken0123456789abcdef";
    let user_prompt = format!(
        r#"Отправь ветку в репозиторий: <tool>git_push {{"branch":"feat/durable-hitl","api_key":"{secret_sk}","authorization":"Bearer {secret_ghp}"}}</tool>"#
    );

    let msg_resp = owner
        .post_json(
            &client,
            server.url(&format!(
                "/api/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}/messages"
            )),
            json!({ "content": user_prompt }),
        )
        .send()
        .await
        .expect("POST message");
    assert_eq!(msg_resp.status(), StatusCode::CREATED);
    let msg_json: Value = msg_resp.json().await.expect("JSON send message");
    let turn_id =
        Uuid::parse_str(msg_json["turn"]["id"].as_str().expect("turn_id")).expect("UUID turn");

    // 3. Выполняем ход — он обязан перейти в durable `waiting_human` на `git_push`.
    let settings_arc = Arc::new(settings.clone());
    let approval_backend = Arc::new(OfficeApprovalBackend::new(
        Arc::clone(&settings_arc),
        Some(Arc::clone(&server.state.recipients)),
        None,
    ));
    let hooks = Arc::new(TestDurableApprovalHooks {
        db: db.clone(),
        settings: Arc::clone(&settings_arc),
        keyring: Arc::clone(&keyring),
        approval_backend,
    });
    let turn_cfg = TurnExecutionConfig::new(db.clone(), settings_arc, keyring, hooks);

    let suspend_ctx = RequestContext::fresh(Actor::system("worker_hitl"), Some(workspace_id));
    let first_status = with_context(suspend_ctx.clone(), async {
        execute_turn(&turn_cfg, ExecuteTurnRequest::new(turn_id))
            .await
            .expect("execute_turn до waiting_human")
    })
    .await;
    assert_eq!(
        first_status, TURN_WAITING_HUMAN,
        "ход обязан приостановиться в waiting_human на approval_required тулзе"
    );

    // 4. Проверяем состояние БД: ход `waiting_human`, approval `pending`, ZERO секретов в `arguments_redacted`!
    let (approval_id, approval_status, approval_tool, redacted_args): (
        Uuid,
        String,
        Option<String>,
        Option<Value>,
    ) = sqlx::query_as(
        "SELECT id, status, tool_name, arguments_redacted \
         FROM approvals \
         WHERE turn_id = $1 AND kind = 'tool_call'",
    )
    .bind(turn_id)
    .fetch_one(db.pool())
    .await
    .expect("запись approvals для приостановленного вызова git_push");
    assert_eq!(approval_status, "pending");
    assert_eq!(approval_tool.as_deref(), Some("git_push"));
    let redacted_str = serde_json::to_string(&redacted_args).expect("serialize arguments_redacted");
    assert!(
        !redacted_str.contains(secret_sk) && !redacted_str.contains(secret_ghp),
        "approvals.arguments_redacted НЕ должен содержать секреты: {redacted_str}"
    );
    assert!(
        redacted_str.contains("feat/durable-hitl"),
        "несекретные аргументы (branch) должны сохраняться: {redacted_str}"
    );

    // Проверяем также отсутствие секретов в `events` и в HTTP-ответе `GET /api/approvals`.
    let leaked_events: i64 = sqlx::query_scalar(
        "SELECT COUNT(*)::bigint FROM events \
         WHERE workspace_id = $1 \
           AND (payload::text LIKE $2 OR payload::text LIKE $3)",
    )
    .bind(workspace_id)
    .bind(format!("%{secret_sk}%"))
    .bind(format!("%{secret_ghp}%"))
    .fetch_one(db.pool())
    .await
    .expect("проверка утечек секретов в events");
    assert_eq!(
        leaked_events, 0,
        "секреты аргументов не должны попадать в events"
    );

    let list_approvals_resp = owner
        .get(
            &client,
            server.url(&format!("/api/approvals?project_id={project_id}")),
        )
        .send()
        .await
        .expect("GET /api/approvals");
    assert_eq!(list_approvals_resp.status(), StatusCode::OK);
    let approvals_text = list_approvals_resp.text().await.expect("approvals text");
    assert!(
        !approvals_text.contains(secret_sk) && !approvals_text.contains(secret_ghp),
        "GET /api/approvals не должен раскрывать секреты: {approvals_text}"
    );

    // 5. Утверждаем запрос по реальному HTTP `POST /api/approvals/{id}/decide`.
    let decide_resp = owner
        .post_json(
            &client,
            server.url(&format!("/api/approvals/{approval_id}/decide")),
            json!({ "decision": "approve", "comment": "Подтверждаю push ветки" }),
        )
        .send()
        .await
        .expect("POST /api/approvals/{id}/decide");
    assert_eq!(decide_resp.status(), StatusCode::OK);
    let decide_json: Value = decide_resp.json().await.expect("JSON approval decide");
    assert_eq!(decide_json["status"], "approved");

    // Проверяем, что `decide_approval` поставил задачу `agent.resume_turn` в очередь `agent`.
    let resume_jobs: i64 = sqlx::query_scalar(
        "SELECT COUNT(*)::bigint FROM jobs \
         WHERE workspace_id = $1 AND type = 'agent.resume_turn' AND payload->>'turn_id' = $2",
    )
    .bind(workspace_id)
    .bind(turn_id.to_string())
    .fetch_one(db.pool())
    .await
    .expect("проверка задачи agent.resume_turn");
    assert_eq!(
        resume_jobs, 1,
        "POST /api/approvals/{{id}}/decide обязан ставить задачу agent.resume_turn"
    );

    // 6. Возобновляем ход (`execute_turn` из `waiting_human`) и проверяем успешное завершение.
    let resumed_status = with_context(suspend_ctx, async {
        execute_turn(&turn_cfg, ExecuteTurnRequest::new(turn_id))
            .await
            .expect("execute_turn resume из waiting_human")
    })
    .await;
    assert_eq!(
        resumed_status, TURN_SUCCEEDED,
        "после одобрения ход обязан возобновиться и завершиться со статусом succeeded"
    );

    let mut conn = db.pool().acquire().await.expect("acquire conn");
    let final_turn = get_turn(&mut conn, turn_id).await.expect("get_turn");
    assert_eq!(final_turn.status, TURN_SUCCEEDED);

    let tool_call_status: String = sqlx::query_scalar(
        "SELECT status FROM agent_tool_calls WHERE turn_id = $1 AND name = 'git_push'",
    )
    .bind(turn_id)
    .fetch_one(&mut *conn)
    .await
    .expect("статус agent_tool_calls");
    assert_eq!(tool_call_status, "succeeded");

    let page = list_messages(&mut conn, session_id, None, 20)
        .await
        .expect("list_messages");
    assert!(
        page.messages.iter().any(|m| m.role == "assistant"),
        "после возобновления должен сохраниться финальный ответ ассистента"
    );
    drop(conn);

    server.stop().await;
    fake_shutdown.cancel();
    let _ = timeout(Duration::from_secs(3), fake_handle).await;
    cleanup.run(&db).await;
}

// ============================================================================
// 9. Real `berry worker` OS Process SIGKILL Crash Recovery & Dead-Letter Sweep
// ============================================================================

/// Автоматически завершает дочерний OS-процесс `berry worker` при выходе из области видимости / панике.
struct ChildKillGuard(Option<tokio::process::Child>);

impl Drop for ChildKillGuard {
    fn drop(&mut self) {
        if let Some(ref mut child) = self.0 {
            let _ = child.start_kill();
        }
    }
}

fn locate_berry_binary() -> PathBuf {
    if let Ok(exe) = std::env::current_exe()
        && let Some(target_profile_dir) = exe.parent().and_then(Path::parent)
    {
        let candidate = target_profile_dir.join("berry");
        if candidate.is_file() {
            return candidate;
        }
    }
    let manifest_dir = Path::new(env!("CARGO_MANIFEST_DIR"));
    for rel in ["../../target/debug/berry", "../../target/release/berry"] {
        let candidate = manifest_dir.join(rel);
        if candidate.is_file() {
            return candidate;
        }
    }
    panic!(
        "Не найден бинарник `berry` (выполните `cargo build --bin berry` перед запуском интеграционных тестов)"
    );
}

#[tokio::test]
async fn test_real_worker_sigkill_crash_recovery_and_dead_letter() {
    let Some(db_url) = integration_database_url() else {
        return;
    };

    let berry_bin = locate_berry_binary();
    let raw_api_key = format!("sk-sigkill-{}", Uuid::new_v4().simple());
    let (fake_addr, fake_shutdown, fake_handle) = spawn_fake_provider(raw_api_key.clone()).await;

    let master_keys = format!("k1:{}", CryptoKeyring::generate_key_b64());
    let settings = build_test_settings(db_url.clone(), Some(master_keys.clone()));
    let db = connect_and_migrate(&settings).await;
    let server = RunningApiServer::start(db.clone(), settings.clone()).await;
    let client = Client::new();
    let mut cleanup = TestCleanup::default();

    let (owner, workspace_id, _, _) =
        provision_owner_and_workspace(&client, &server, &db, &mut cleanup, "sigkill").await;
    let project_id = create_project_http(
        &client,
        &server,
        &owner,
        workspace_id,
        "SIGKILL Recovery Project",
        "workspace",
    )
    .await;

    // 1. Настраиваем провайдера и модель на медленный fake-provider.
    let prov_resp = owner
        .post_json(
            &client,
            server.url(&format!("/api/workspaces/{workspace_id}/providers")),
            json!({
                "name": "SIGKILL Fake Provider",
                "type": "openai_compatible",
                "base_url": format!("http://{fake_addr}/v1"),
                "api_key": raw_api_key,
            }),
        )
        .send()
        .await
        .expect("POST provider");
    assert_eq!(prov_resp.status(), StatusCode::CREATED);
    let provider_id = Uuid::parse_str(
        prov_resp.json::<Value>().await.expect("JSON")["id"]
            .as_str()
            .expect("provider_id"),
    )
    .expect("UUID provider");

    let model_resp = owner
        .post_json(
            &client,
            server.url(&format!(
                "/api/workspaces/{workspace_id}/providers/{provider_id}/models"
            )),
            json!({
                "model_id": "fake-gpt",
                "display_name": "Fake GPT SIGKILL",
                "context_window": 128_000,
                "max_output_tokens": 4_096,
            }),
        )
        .send()
        .await
        .expect("POST model");
    assert_eq!(model_resp.status(), StatusCode::CREATED);
    let model_pk = Uuid::parse_str(
        model_resp.json::<Value>().await.expect("JSON")["id"]
            .as_str()
            .expect("model_pk"),
    )
    .expect("UUID model");

    let assign_resp = owner
        .put_json(
            &client,
            server.url(&format!("/api/workspaces/{workspace_id}/model-assignments")),
            json!({ "model_ids": [model_pk] }),
        )
        .send()
        .await
        .expect("PUT assignment");
    assert_eq!(assign_resp.status(), StatusCode::OK);

    // 2. Создаём задачу + отдельную сессию в статусе `waiting_human` с `pending` question и approval,
    //    которые НЕ должны пострадать от падения (`SIGKILL`) и восстановления воркера.
    let task_resp = owner
        .post_json(
            &client,
            server.url(&format!("/api/projects/{project_id}/tasks")),
            json!({ "title": "Waiting Human Durability Task" }),
        )
        .send()
        .await
        .expect("POST task");
    assert_eq!(task_resp.status(), StatusCode::CREATED);
    let task_id = Uuid::parse_str(
        task_resp.json::<Value>().await.expect("JSON")["id"]
            .as_str()
            .expect("task_id"),
    )
    .expect("UUID task");

    let waiting_sess_resp = owner
        .post_json(
            &client,
            server.url(&format!(
                "/api/workspaces/{workspace_id}/projects/{project_id}/agent-sessions"
            )),
            json!({ "title": "Waiting Human Durable Session" }),
        )
        .send()
        .await
        .expect("POST waiting_human session");
    assert_eq!(waiting_sess_resp.status(), StatusCode::CREATED);
    let waiting_session_id = Uuid::parse_str(
        waiting_sess_resp.json::<Value>().await.expect("JSON")["id"]
            .as_str()
            .expect("waiting_session_id"),
    )
    .expect("UUID waiting_session");

    let actor_ctx =
        RequestContext::fresh(Actor::user(owner.user_id.to_string()), Some(workspace_id));
    let (waiting_turn_id, waiting_question_id, waiting_approval_id) =
        with_context(actor_ctx, async {
            let mut tx = db.pool().begin().await.expect("tx waiting_human artifacts");
            let now = Utc::now();
            let w_turn_id = Uuid::new_v4();
            let w_call_id = Uuid::new_v4();

            sqlx::query(
                "INSERT INTO agent_turns \
             (id, session_id, status, attempts, cancel_requested, current_iteration, \
              active_elapsed_ms, created_at) \
             VALUES ($1, $2, 'waiting_human', '[]'::jsonb, false, 1, 100, $3)",
            )
            .bind(w_turn_id)
            .bind(waiting_session_id)
            .bind(now)
            .execute(&mut *tx)
            .await
            .expect("insert waiting_human turn");

            sqlx::query(
                "INSERT INTO agent_tool_calls \
             (id, session_id, turn_id, seq, iteration, position, name, kind, arguments, \
              arguments_redacted, status, is_error, created_at) \
             VALUES ($1, $2, $3, 1, 1, 0, 'git_push', 'builtin', '{}'::jsonb, '{}'::jsonb, \
                     'pending_approval', false, $4)",
            )
            .bind(w_call_id)
            .bind(waiting_session_id)
            .bind(w_turn_id)
            .bind(now)
            .execute(&mut *tx)
            .await
            .expect("insert pending_approval tool_call");

            let q = ask_question(
                &mut tx,
                &settings,
                Some(server.state.recipients.as_ref()),
                AskQuestionInput {
                    workspace_id,
                    project_id,
                    task_id,
                    step_id: None,
                    node_execution_id: None,
                    session_id: Some(waiting_session_id),
                    turn_id: Some(w_turn_id),
                    question: "Сохранится ли этот вопрос после SIGKILL воркера?".to_string(),
                    context: Some("SIGKILL durability check".to_string()),
                    deadline: None,
                    timeout_seconds: Some(600),
                    now: None,
                },
            )
            .await
            .expect("ask_question");

            let a = request_approval(
                &mut tx,
                &settings,
                RequestApprovalInput {
                    workspace_id,
                    project_id: Some(project_id),
                    kind: ApprovalKind::ToolCall,
                    session_id: Some(waiting_session_id),
                    turn_id: Some(w_turn_id),
                    tool_call_id: Some(w_call_id),
                    tool_name: Some("git_push".to_string()),
                    arguments: Some(json!({ "branch": "feat/wait" })),
                    task_id: Some(task_id),
                    step_id: None,
                    plan_version_id: None,
                    run_id: None,
                    execution_run_id: None,
                    node_execution_id: None,
                    summary: Some("Сохранится ли это подтверждение после SIGKILL?".to_string()),
                    deadline: None,
                    timeout_seconds: Some(600),
                    now: None,
                },
            )
            .await
            .expect("request_approval");
            tx.commit().await.expect("commit waiting_human artifacts");
            (w_turn_id, q.id, a.id)
        })
        .await;

    // 3. Создаём сессию и отправляем медленный ход `[delay:15]`, чтобы реальный `berry worker`
    //    захватил задачу `agent.run_turn` с `max_attempts = 1` и удерживал lease до SIGKILL.
    let sess_resp = owner
        .post_json(
            &client,
            server.url(&format!(
                "/api/workspaces/{workspace_id}/projects/{project_id}/agent-sessions"
            )),
            json!({ "title": "SIGKILL Slow Turn Session" }),
        )
        .send()
        .await
        .expect("POST session");
    assert_eq!(sess_resp.status(), StatusCode::CREATED);
    let session_id = Uuid::parse_str(
        sess_resp.json::<Value>().await.expect("JSON")["id"]
            .as_str()
            .expect("session_id"),
    )
    .expect("UUID session");

    let msg_resp = owner
        .post_json(
            &client,
            server.url(&format!(
                "/api/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}/messages"
            )),
            json!({ "content": "[delay:15] Медленный ход для проверки реального SIGKILL" }),
        )
        .send()
        .await
        .expect("POST slow message");
    assert_eq!(msg_resp.status(), StatusCode::CREATED);
    let turn_id = Uuid::parse_str(
        msg_resp.json::<Value>().await.expect("JSON")["turn"]["id"]
            .as_str()
            .expect("turn_id"),
    )
    .expect("UUID turn");

    let job_id: Uuid = sqlx::query_scalar(
        "UPDATE jobs SET max_attempts = 1 \
         WHERE workspace_id = $1 AND type = 'agent.run_turn' AND payload->>'turn_id' = $2 \
         RETURNING id",
    )
    .bind(workspace_id)
    .bind(turn_id.to_string())
    .fetch_one(db.pool())
    .await
    .expect("установка max_attempts=1 для задачи agent.run_turn");
    cleanup.track_job(job_id);

    // Выбираем свободный локальный порт метрик для дочернего `berry worker`.
    let metrics_port = {
        let probe = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("выделение эфемерного порта метрик");
        probe.local_addr().expect("local_addr").port()
    };
    let worker_id = format!(
        "sigkill-worker-{}",
        &Uuid::new_v4().simple().to_string()[..8]
    );

    // 4. Запускаем НАСТОЯЩИЙ дочерний процесс OS `berry worker`.
    let child = Command::new(&berry_bin)
        .arg("worker")
        .env("BERRY_DATABASE_URL", &db_url)
        .env("BERRY_MASTER_KEYS", &master_keys)
        .env("BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS", "true")
        .env("BERRY_WORKER_ID", &worker_id)
        .env("BERRY_WORKER_POLL_INTERVAL_SECONDS", "0.1")
        .env("BERRY_WORKER_LEASE_SECONDS", "2")
        .env("BERRY_WORKER_HEARTBEAT_SECONDS", "1")
        .env("BERRY_WORKER_METRICS_HOST", "127.0.0.1")
        .env("BERRY_WORKER_METRICS_PORT", metrics_port.to_string())
        .env("BERRY_LOG_LEVEL", "WARN")
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .expect("запуск реального OS-процесса `berry worker`");
    let mut guard = ChildKillGuard(Some(child));

    // Ждём, пока реальный процесс `berry worker` захватит задачу и возьмёт lease.
    timeout(Duration::from_secs(10), async {
        loop {
            let row: (String, i32, Option<String>) =
                sqlx::query_as("SELECT status, attempts, lease_owner FROM jobs WHERE id = $1")
                    .bind(job_id)
                    .fetch_one(db.pool())
                    .await
                    .expect("чтение jobs");
            if row.0 == "running" && row.1 == 1 && row.2.as_deref() == Some(worker_id.as_str()) {
                return;
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
    })
    .await
    .expect("реальный процесс `berry worker` должен был захватить задачу agent.run_turn");

    // 5. Убиваем реальный OS-процесс жёстким сигналом `SIGKILL` (`child.kill()`).
    let mut running_child = guard.0.take().expect("дочерний процесс активен");
    running_child
        .kill()
        .await
        .expect("отправка реального SIGKILL процессу berry worker");
    let exit_status = running_child
        .wait()
        .await
        .expect("ожидание завершения SIGKILL");
    #[cfg(unix)]
    {
        use std::os::unix::process::ExitStatusExt as _;
        assert_eq!(
            exit_status.signal(),
            Some(9),
            "воркер обязан быть завершён именно сигналом SIGKILL (9)"
        );
    }

    // После SIGKILL задача остаётся в `running` с lease убитого воркера.
    let (status_after_kill, attempts_after_kill, owner_after_kill): (String, i32, Option<String>) =
        sqlx::query_as("SELECT status, attempts, lease_owner FROM jobs WHERE id = $1")
            .bind(job_id)
            .fetch_one(db.pool())
            .await
            .expect("чтение jobs после SIGKILL");
    assert_eq!(status_after_kill, "running");
    assert_eq!(attempts_after_kill, 1);
    assert_eq!(owner_after_kill.as_deref(), Some(worker_id.as_str()));

    // 6. Дожидаемся естественного истечения 2-секундного lease и запускаем recovery/dead-letter sweep.
    tokio::time::sleep(Duration::from_millis(2400)).await;

    let mut recovery_registry = WorkerRegistry::new();
    recovery_registry.register_builtin_handlers();
    let recovery_registry = Arc::new(recovery_registry);
    let settings_arc = Arc::new(settings.clone());

    let claimed_1 = process_next(
        &db,
        Arc::clone(&settings_arc),
        Arc::clone(&recovery_registry),
        "recovery-worker-1",
        &["agent"],
    )
    .await
    .expect("recovery sweep #1");
    assert!(
        !claimed_1,
        "исчерпанная задача после SIGKILL должна уйти в dead_letter, а не захватываться повторно"
    );

    let (dlq_status, dlq_attempts, dlq_err, dlq_owner): (
        String,
        i32,
        Option<String>,
        Option<String>,
    ) = sqlx::query_as("SELECT status, attempts, last_error, lease_owner FROM jobs WHERE id = $1")
        .bind(job_id)
        .fetch_one(db.pool())
        .await
        .expect("чтение статуса dead_letter");
    assert_eq!(dlq_status, "dead_letter");
    assert_eq!(dlq_attempts, 1);
    assert_eq!(
        dlq_err.as_deref(),
        Some("lease_expired_max_attempts_reached")
    );
    assert!(dlq_owner.is_none());

    // Повторный sweep подтверждает отсутствие poison-pill цикла повторного захвата.
    let claimed_2 = process_next(
        &db,
        settings_arc,
        recovery_registry,
        "recovery-worker-2",
        &["agent"],
    )
    .await
    .expect("recovery sweep #2");
    assert!(!claimed_2);
    let attempts_after_second_sweep: i32 =
        sqlx::query_scalar("SELECT attempts FROM jobs WHERE id = $1")
            .bind(job_id)
            .fetch_one(db.pool())
            .await
            .expect("проверка attempts");
    assert_eq!(attempts_after_second_sweep, 1);

    // 7. Существующие `waiting_human` ход, вопрос и подтверждение остались `waiting_human`/`pending` и нетронутыми.
    let w_turn_status: String = sqlx::query_scalar("SELECT status FROM agent_turns WHERE id = $1")
        .bind(waiting_turn_id)
        .fetch_one(db.pool())
        .await
        .expect("проверка статуса waiting_human turn");
    assert_eq!(w_turn_status, TURN_WAITING_HUMAN);

    let q_status: String = sqlx::query_scalar("SELECT status FROM questions WHERE id = $1")
        .bind(waiting_question_id)
        .fetch_one(db.pool())
        .await
        .expect("проверка статуса questions");
    assert_eq!(q_status, "pending");

    let a_status: String = sqlx::query_scalar("SELECT status FROM approvals WHERE id = $1")
        .bind(waiting_approval_id)
        .fetch_one(db.pool())
        .await
        .expect("проверка статуса approvals");
    assert_eq!(a_status, "pending");

    server.stop().await;
    fake_shutdown.cancel();
    let _ = timeout(Duration::from_secs(3), fake_handle).await;
    cleanup.run(&db).await;
}

// ============================================================================
// 10. Alembic `0028` Upgrade Path & `metrics` Retention Class Reversibility
// ============================================================================

fn replace_db_name_in_url(base_url: &str, new_db_name: &str) -> String {
    let mut parsed = reqwest::Url::parse(base_url).expect("валидный URL PostgreSQL");
    parsed.set_path(&format!("/{new_db_name}"));
    parsed.to_string()
}

#[tokio::test]
async fn test_alembic_0028_upgrade_and_metrics_retention_reversibility() {
    let Some(db_url) = integration_database_url() else {
        return;
    };

    let temp_db_name = "berry_test_upgrade_0028";
    let admin_settings = build_test_settings(db_url.clone(), None);
    let admin_db = Database::connect(&admin_settings)
        .await
        .expect("подключение к admin PostgreSQL");

    // Гарантируем чистую временную БД перед тестом.
    let _ = sqlx::query(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity \
         WHERE datname = $1 AND pid <> pg_backend_pid()",
    )
    .bind(temp_db_name)
    .execute(admin_db.pool())
    .await;
    sqlx::query(&format!("DROP DATABASE IF EXISTS {temp_db_name}"))
        .execute(admin_db.pool())
        .await
        .expect("DROP DATABASE IF EXISTS berry_test_upgrade_0028");
    sqlx::query(&format!("CREATE DATABASE {temp_db_name}"))
        .execute(admin_db.pool())
        .await
        .expect("CREATE DATABASE berry_test_upgrade_0028");

    let temp_url = replace_db_name_in_url(&db_url, temp_db_name);
    let temp_settings = build_test_settings(temp_url, None);

    // Выполняем основное тело теста в изолированном async-блоке, чтобы DROP DATABASE выполнился всегда.
    let test_result: CoreResult<()> = async {
        let temp_db = Database::connect(&temp_settings).await?;

        // 1. Накатываем базовую схему `0001_initial_schema.sql` напрямую (без `berry_schema_migrations`)
        //    и имитируем существующую Python/Alembic БД на ревизии `0028_v2_ops_backup_runs`.
        {
            let mut tx = temp_db.pool().begin().await?;
            tx.execute("SET LOCAL statement_timeout = '0'").await?;
            sqlx::raw_sql(MIGRATIONS[0].sql).execute(&mut *tx).await?;
            tx.execute(
                "CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)",
            )
            .await?;
            sqlx::query("INSERT INTO alembic_version (version_num) VALUES ($1)")
                .bind(LEGACY_ALEMBIC_HEAD)
                .execute(&mut *tx)
                .await?;
            tx.commit().await?;
        }
        let _ = temp_db.ensure_event_partitions(1, 3).await?;

        // Проверяем распознавание legacy Alembic 0028 до запуска `berry migrate`.
        let pre_status = temp_db.migration_status().await?;
        assert_eq!(pre_status.current.as_deref(), Some(LEGACY_ALEMBIC_HEAD));
        assert!(pre_status.up_to_date);

        // 2. Вставляем по одному событию в каждый класс удержания (`default`, `audit`, `metrics`).
        let ws_id = Uuid::new_v4();
        let upgrade_ctx = RequestContext::fresh(Actor::system("alembic_0028_seed"), Some(ws_id));
        let (default_ev_id, audit_ev_id, metrics_ev_id) = with_context(upgrade_ctx, async {
            let mut tx = temp_db.pool().begin().await?;
            let ev_default = publish_event(
                &mut tx,
                &PublishInput::new(
                    "task.created",
                    format!("upgrade-default-{}", Uuid::new_v4()),
                    json!({ "title": "Pre-upgrade default event" }),
                )
                .with_workspace_id(ws_id),
            )
            .await?;
            let ev_audit = publish_event(
                &mut tx,
                &PublishInput::new(
                    "identity.login_succeeded",
                    format!("upgrade-audit-{}", Uuid::new_v4()),
                    json!({ "username": "legacy_admin" }),
                ),
            )
            .await?;
            let ev_metrics = publish_event(
                &mut tx,
                &PublishInput::new(
                    "agent.usage_recorded",
                    format!("upgrade-metrics-{}", Uuid::new_v4()),
                    json!({ "input_tokens": 42, "output_tokens": 13 }),
                )
                .with_workspace_id(ws_id),
            )
            .await?;
            tx.commit().await?;
            Ok::<_, AppError>((ev_default.event.id, ev_audit.event.id, ev_metrics.event.id))
        })
        .await?;

        // 3. Выполняем путь обновления `db.run_migrations()` (`berry migrate`).
        let upgraded = temp_db.run_migrations().await?;
        assert!(upgraded.up_to_date, "после апгрейда up_to_date обязан быть true");
        assert_eq!(upgraded.pending_count, 0);

        let post_status = temp_db.migration_status().await?;
        assert!(post_status.up_to_date);
        assert_eq!(post_status.pending_count, 0);

        // Все 3 события всех трёх классов удержания сохранены без потерь.
        let preserved_count: i64 = sqlx::query_scalar(
            "SELECT COUNT(*)::bigint FROM events WHERE id = ANY($1)",
        )
        .bind(vec![default_ev_id, audit_ev_id, metrics_ev_id])
        .fetch_one(temp_db.pool())
        .await?;
        assert_eq!(preserved_count, 3, "все 3 события должны сохраниться после апгрейда");

        // 4. Проверяем триггер `events_append_only`: обычные UPDATE и DELETE на `metrics`-событии отклоняются.
        let upd_res = sqlx::query("UPDATE events SET payload = '{}'::jsonb WHERE id = $1")
            .bind(metrics_ev_id)
            .execute(temp_db.pool())
            .await;
        assert!(
            upd_res.is_err(),
            "триггер events_append_only обязан запрещать обычный UPDATE на events"
        );

        let del_res = sqlx::query("DELETE FROM events WHERE id = $1")
            .bind(metrics_ev_id)
            .execute(temp_db.pool())
            .await;
        assert!(
            del_res.is_err(),
            "триггер events_append_only обязан запрещать обычный DELETE на events"
        );

        // 5. Проверяем обратимость/удаление через `SET LOCAL berry.retention = 'on'`.
        {
            let mut tx = temp_db.pool().begin().await?;
            sqlx::query("SET LOCAL berry.retention = 'on'")
                .execute(&mut *tx)
                .await?;
            let deleted = sqlx::query(
                "DELETE FROM events WHERE id = $1 AND retention_class = 'metrics'",
            )
            .bind(metrics_ev_id)
            .execute(&mut *tx)
            .await?;
            assert_eq!(
                deleted.rows_affected(),
                1,
                "под SET LOCAL berry.retention = 'on' metrics-событие обязано чисто удаляться"
            );
            tx.commit().await?;
        }

        // `metrics`-событие удалено, а `default` и `audit` остались на месте.
        let remaining_ids: Vec<Uuid> =
            sqlx::query_scalar("SELECT id FROM events WHERE id = ANY($1)")
                .bind(vec![default_ev_id, audit_ev_id, metrics_ev_id])
                .fetch_all(temp_db.pool())
                .await?;
        assert_eq!(remaining_ids.len(), 2);
        assert!(remaining_ids.contains(&default_ev_id));
        assert!(remaining_ids.contains(&audit_ev_id));
        assert!(!remaining_ids.contains(&metrics_ev_id));

        temp_db.pool().close().await;
        Ok(())
    }
    .await;

    // Безусловная очистка временной БД.
    let _ = sqlx::query(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity \
         WHERE datname = $1 AND pid <> pg_backend_pid()",
    )
    .bind(temp_db_name)
    .execute(admin_db.pool())
    .await;
    sqlx::query(&format!("DROP DATABASE IF EXISTS {temp_db_name}"))
        .execute(admin_db.pool())
        .await
        .expect("финальный DROP DATABASE IF EXISTS berry_test_upgrade_0028");

    test_result.expect("test_alembic_0028_upgrade_and_metrics_retention_reversibility");
}
