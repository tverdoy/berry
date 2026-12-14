//! Сервисы аутентификации, bootstrap, регистрации по приглашению, управления сессиями,
//! паролями, деактивацией пользователей и Personal Access Tokens.

use std::fmt;

use berry_core::{Actor, AppError, Result, Settings};
use chrono::{DateTime, Duration, Utc};
use serde_json::json;
use sqlx::{PgConnection, PgPool};
use uuid::Uuid;

use crate::events::{
    ACCESS_PASSWORD_CHANGED, ACCESS_USER_DEACTIVATED, IDENTITY_BOOTSTRAP_COMPLETED,
    IDENTITY_INVITE_ACCEPTED, IDENTITY_LOGIN_FAILED, IDENTITY_LOGIN_SUCCEEDED, IDENTITY_LOGOUT,
    IDENTITY_SESSION_REVOKED, IDENTITY_TOKEN_ISSUED, IDENTITY_TOKEN_REVOKED, WORKSPACE_CREATED,
    audit_key, publish_audit, publish_in_tx,
};
use crate::models::{
    AuthActor, InviteRecord, InviteStatus, Membership, PatRecord, SessionRecord, User, Workspace,
};
use crate::passwords::{
    hash_password, normalize_username, validate_password_strength, validate_username,
    verify_password, verify_password_or_dummy,
};
use crate::policy::{Action, authorize_superadmin_resource, validate_token_scopes};
use crate::rate_limit::{check_login_rate_limit, record_login_attempt};
use crate::secrets::{PAT_PREFIX, generate_token, hash_token};
use crate::workspaces::insert_workspace_with_owner;

/// Ключ PostgreSQL `pg_advisory_xact_lock`, сериализующий первичную инициализацию установки.
pub const BOOTSTRAP_LOCK_KEY: i64 = 0x6265_7272_7962_6F6F;

/// Минимальный интервал обновления `sessions.last_seen_at` (в секундах).
pub const LAST_SEEN_THROTTLE_SECONDS: i64 = 60;

/// Минимальный интервал обновления `personal_access_tokens.last_used_at` (в секундах).
pub const LAST_USED_THROTTLE_SECONDS: i64 = 60;

/// Результат успешного bootstrap первого администратора установки.
#[derive(Clone)]
pub struct BootstrapResult {
    pub user: User,
    pub workspace: Workspace,
    pub membership: Membership,
    pub session: SessionRecord,
    pub raw_session_token: String,
}

impl fmt::Debug for BootstrapResult {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("BootstrapResult")
            .field("user", &self.user)
            .field("workspace", &self.workspace)
            .field("membership", &self.membership)
            .field("session", &self.session)
            .field("raw_session_token", &"[REDACTED]")
            .finish()
    }
}

/// Результат успешного входа пользователя.
#[derive(Clone)]
pub struct LoginResult {
    pub user: User,
    pub session: SessionRecord,
    pub raw_session_token: String,
}

impl fmt::Debug for LoginResult {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("LoginResult")
            .field("user", &self.user)
            .field("session", &self.session)
            .field("raw_session_token", &"[REDACTED]")
            .finish()
    }
}

/// Результат регистрации нового пользователя по одноразовому приглашению.
#[derive(Clone)]
pub struct RegisterWithInviteResult {
    pub user: User,
    pub membership: Membership,
    pub invite: InviteRecord,
    pub session: SessionRecord,
    pub raw_session_token: String,
}

impl fmt::Debug for RegisterWithInviteResult {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("RegisterWithInviteResult")
            .field("user", &self.user)
            .field("membership", &self.membership)
            .field("invite", &self.invite)
            .field("session", &self.session)
            .field("raw_session_token", &"[REDACTED]")
            .finish()
    }
}

/// Результат смены собственного пароля (с числом отозванных сессий и PAT).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ChangePasswordResult {
    pub sessions_revoked: u64,
    pub tokens_revoked: u64,
}

/// Результат деактивации пользователя суперадминистратором.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DeactivateUserResult {
    pub user_id: Uuid,
    pub username: String,
    pub is_active: bool,
    pub sessions_revoked: u64,
    pub tokens_revoked: u64,
}

/// Выпущенный Personal Access Token с одноразовым сырым значением.
#[derive(Clone)]
pub struct IssuedPat {
    pub token: PatRecord,
    pub raw_token: String,
}

impl fmt::Debug for IssuedPat {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("IssuedPat")
            .field("token", &self.token)
            .field("raw_token", &"[REDACTED]")
            .finish()
    }
}

pub(crate) fn is_unique_violation(err: &sqlx::Error) -> bool {
    matches!(
        err,
        sqlx::Error::Database(db_err) if db_err.code().as_deref() == Some("23505")
    )
}

fn validate_non_empty_name(value: &str, field_label: &str) -> Result<()> {
    let trimmed = value.trim();
    if trimmed.is_empty() || value.chars().count() > 128 {
        return Err(AppError::validation(format!(
            "{field_label} должно содержать от 1 до 128 символов"
        )));
    }
    Ok(())
}

async fn insert_user(
    conn: &mut PgConnection,
    username: &str,
    password: &str,
    is_superadmin: bool,
) -> Result<User> {
    let normalized = validate_username(username)?;
    validate_password_strength(password)?;
    let password_hash = hash_password(password).await?;
    let id = Uuid::new_v4();
    let now = Utc::now();

    let inserted = sqlx::query_as::<_, User>(
        "INSERT INTO users (id, username, password_hash, is_active, is_superadmin, created_at, updated_at) \
         VALUES ($1, $2, $3, true, $4, $5, $5) \
         RETURNING id, username, password_hash, is_active, is_superadmin, created_at, updated_at",
    )
    .bind(id)
    .bind(&normalized)
    .bind(&password_hash)
    .bind(is_superadmin)
    .bind(now)
    .fetch_one(&mut *conn)
    .await;

    match inserted {
        Ok(user) => Ok(user),
        Err(err) if is_unique_violation(&err) => {
            Err(AppError::conflict("Имя пользователя уже занято"))
        }
        Err(err) => Err(err.into()),
    }
}

async fn create_authenticated_session(
    conn: &mut PgConnection,
    settings: &Settings,
    user: &User,
    source: Option<&str>,
    user_agent: Option<&str>,
) -> Result<(SessionRecord, String)> {
    let id = Uuid::new_v4();
    let raw_token = generate_token("");
    let token_hash = hash_token(&raw_token);
    let csrf_token = generate_token("");
    let now = Utc::now();
    let expires_at = now + Duration::seconds(settings.session_ttl_seconds.max(60));
    let resolved_source = source.unwrap_or("api");

    let session: SessionRecord = sqlx::query_as(
        "INSERT INTO sessions \
             (id, user_id, token_hash, csrf_token, ip_address, user_agent, \
              created_at, last_seen_at, expires_at, revoked_at) \
         VALUES ($1, $2, $3, $4, $5, $6, $7, $7, $8, NULL) \
         RETURNING id, user_id, token_hash, csrf_token, ip_address, user_agent, \
                   created_at, last_seen_at, expires_at, revoked_at",
    )
    .bind(id)
    .bind(user.id)
    .bind(&token_hash)
    .bind(&csrf_token)
    .bind(source)
    .bind(user_agent)
    .bind(now)
    .bind(expires_at)
    .fetch_one(&mut *conn)
    .await?;

    publish_in_tx(
        conn,
        IDENTITY_LOGIN_SUCCEEDED,
        audit_key(IDENTITY_LOGIN_SUCCEEDED),
        json!({
            "username": user.username,
            "session_id": session.id.to_string(),
            "source": resolved_source,
        }),
        None,
        None,
        Actor::user(user.id.to_string()),
    )
    .await?;

    Ok((session, raw_token))
}

/// Возвращает `true`, если установка ещё не инициализирована (в таблице `users` нет ни одной записи).
pub async fn bootstrap_status(conn: &mut PgConnection) -> Result<bool> {
    let count: i64 = sqlx::query_scalar("SELECT COUNT(*)::bigint FROM users")
        .fetch_one(&mut *conn)
        .await?;
    Ok(count == 0)
}

/// Выполняет первичную инициализацию установки под `pg_advisory_xact_lock(0x6265727279626F6F)`.
///
/// Первый пользователь получает `is_superadmin = true`, собственный workspace с ролью `owner`,
/// активную браузерную сессию и события `workspace.created`, `identity.bootstrap_completed`,
/// `identity.login_succeeded` в одной транзакции.
pub async fn bootstrap_initial_admin(
    conn: &mut PgConnection,
    settings: &Settings,
    username: &str,
    password: &str,
    workspace_name: &str,
    ip_address: Option<&str>,
    user_agent: Option<&str>,
) -> Result<BootstrapResult> {
    validate_non_empty_name(workspace_name, "Название workspace")?;

    sqlx::query("SELECT pg_advisory_xact_lock($1)")
        .bind(BOOTSTRAP_LOCK_KEY)
        .execute(&mut *conn)
        .await?;

    let existing: i64 = sqlx::query_scalar("SELECT COUNT(*)::bigint FROM users")
        .fetch_one(&mut *conn)
        .await?;
    if existing > 0 {
        return Err(AppError::conflict(
            "Установка уже инициализирована: bootstrap недоступен",
        ));
    }

    let user = insert_user(conn, username, password, true).await?;
    let (workspace, membership) =
        insert_workspace_with_owner(conn, workspace_name, user.id).await?;
    let actor = Actor::user(user.id.to_string());

    publish_in_tx(
        conn,
        WORKSPACE_CREATED,
        format!("workspace:{}:created", workspace.id),
        json!({
            "entity_type": "workspace",
            "entity_id": workspace.id.to_string(),
            "name": workspace.name,
            "slug": workspace.slug,
        }),
        Some(workspace.id),
        None,
        actor.clone(),
    )
    .await?;

    publish_in_tx(
        conn,
        IDENTITY_BOOTSTRAP_COMPLETED,
        format!("bootstrap:{}", user.id),
        json!({
            "entity_type": "user",
            "entity_id": user.id.to_string(),
            "username": user.username,
            "workspace_id": workspace.id.to_string(),
        }),
        Some(workspace.id),
        None,
        actor,
    )
    .await?;

    let (session, raw_session_token) =
        create_authenticated_session(conn, settings, &user, ip_address, user_agent).await?;

    Ok(BootstrapResult {
        user,
        workspace,
        membership,
        session,
        raw_session_token,
    })
}

/// Строка JOIN `personal_access_tokens` + `users` для аутентификации PAT.
#[derive(sqlx::FromRow)]
struct PatAuthRow {
    id: Uuid,
    user_id: Uuid,
    scopes: Vec<String>,
    expires_at: Option<DateTime<Utc>>,
    revoked_at: Option<DateTime<Utc>>,
    last_used_at: Option<DateTime<Utc>>,
    username: String,
    is_active: bool,
    is_superadmin: bool,
}

/// Строка JOIN `sessions` + `users` для аутентификации браузерной сессии.
#[derive(sqlx::FromRow)]
struct SessionAuthRow {
    id: Uuid,
    user_id: Uuid,
    csrf_token: String,
    last_seen_at: DateTime<Utc>,
    expires_at: DateTime<Utc>,
    revoked_at: Option<DateTime<Utc>>,
    username: String,
    is_active: bool,
    is_superadmin: bool,
}

/// Аутентифицирует субъекта по Personal Access Token (`Bearer ber_pat_...`).
///
/// Обновляет `last_used_at` не чаще одного раза в 60 секунд.
pub async fn authenticate_pat(pool: &PgPool, raw_token: &str) -> Result<Option<AuthActor>> {
    let token_hash = hash_token(raw_token);
    let now = Utc::now();

    let row: Option<PatAuthRow> = sqlx::query_as(
        "SELECT t.id, t.user_id, t.scopes, t.expires_at, t.revoked_at, t.last_used_at, \
                u.username, u.is_active, u.is_superadmin \
         FROM personal_access_tokens t \
         JOIN users u ON u.id = t.user_id \
         WHERE t.token_hash = $1",
    )
    .bind(&token_hash)
    .fetch_optional(pool)
    .await?;

    let Some(row) = row else {
        return Ok(None);
    };

    if !row.is_active || row.revoked_at.is_some() || row.expires_at.is_some_and(|exp| exp <= now) {
        return Ok(None);
    }

    if row
        .last_used_at
        .is_none_or(|ts| (now - ts).num_seconds() >= LAST_USED_THROTTLE_SECONDS)
    {
        sqlx::query("UPDATE personal_access_tokens SET last_used_at = $1 WHERE id = $2")
            .bind(now)
            .bind(row.id)
            .execute(pool)
            .await?;
    }

    Ok(Some(AuthActor {
        user_id: row.user_id,
        username: row.username,
        is_superadmin: row.is_superadmin,
        session_id: None,
        csrf_token: None,
        token_id: Some(row.id),
        token_scopes: Some(row.scopes),
    }))
}

/// Аутентифицирует субъекта по токену серверной сессии из `httpOnly`-cookie.
///
/// Обновляет `last_seen_at` не чаще одного раза в 60 секунд.
pub async fn authenticate_session(pool: &PgPool, raw_token: &str) -> Result<Option<AuthActor>> {
    let token_hash = hash_token(raw_token);
    let now = Utc::now();

    let row: Option<SessionAuthRow> = sqlx::query_as(
        "SELECT s.id, s.user_id, s.csrf_token, s.last_seen_at, s.expires_at, s.revoked_at, \
                u.username, u.is_active, u.is_superadmin \
         FROM sessions s \
         JOIN users u ON u.id = s.user_id \
         WHERE s.token_hash = $1",
    )
    .bind(&token_hash)
    .fetch_optional(pool)
    .await?;

    let Some(row) = row else {
        return Ok(None);
    };

    if !row.is_active || row.revoked_at.is_some() || row.expires_at <= now {
        return Ok(None);
    }

    if (now - row.last_seen_at).num_seconds() >= LAST_SEEN_THROTTLE_SECONDS {
        sqlx::query("UPDATE sessions SET last_seen_at = $1 WHERE id = $2")
            .bind(now)
            .bind(row.id)
            .execute(pool)
            .await?;
    }

    Ok(Some(AuthActor {
        user_id: row.user_id,
        username: row.username,
        is_superadmin: row.is_superadmin,
        session_id: Some(row.id),
        csrf_token: Some(row.csrf_token),
        token_id: None,
        token_scopes: None,
    }))
}

/// Выполняет вход по `username` и паролю: проверяет трёхкорзинный rate limit,
/// выравнивает время ответа при отсутствующем/неактивном пользователе, фиксирует
/// попытку в `login_attempts`, создаёт сессию и публикует аудит (`login_succeeded`/`failed`/`blocked`).
pub async fn login(
    pool: &PgPool,
    settings: &Settings,
    username: &str,
    password: &str,
    source: &str,
    user_agent: Option<&str>,
) -> Result<LoginResult> {
    let normalized = normalize_username(username);

    {
        let mut conn = pool.acquire().await?;
        check_login_rate_limit(pool, &mut conn, settings, &normalized, source).await?;
    }

    let user: Option<User> = sqlx::query_as(
        "SELECT id, username, password_hash, is_active, is_superadmin, created_at, updated_at \
         FROM users WHERE username = $1",
    )
    .bind(&normalized)
    .fetch_optional(pool)
    .await?;

    let active_hash = user
        .as_ref()
        .filter(|u| u.is_active)
        .map(|u| u.password_hash.as_str());
    let verified = verify_password_or_dummy(active_hash, password).await?;

    let Some(user) = user.filter(|u| u.is_active && verified) else {
        let mut fail_tx = pool.begin().await?;
        record_login_attempt(&mut fail_tx, &normalized, source, false).await?;
        fail_tx.commit().await?;

        publish_audit(
            pool,
            IDENTITY_LOGIN_FAILED,
            json!({
                "username": normalized,
                "source": source,
                "reason": "invalid_credentials",
            }),
            None,
            Actor::system("auth"),
        )
        .await;

        return Err(AppError::unauthorized(
            "Неверное имя пользователя или пароль",
        ));
    };

    let mut tx = pool.begin().await?;
    record_login_attempt(&mut tx, &normalized, source, true).await?;
    let (session, raw_session_token) =
        create_authenticated_session(&mut tx, settings, &user, Some(source), user_agent).await?;
    tx.commit().await?;

    Ok(LoginResult {
        user,
        session,
        raw_session_token,
    })
}

/// Завершает текущую браузерную сессию и публикует `identity.logout`.
pub async fn logout(conn: &mut PgConnection, actor: &AuthActor) -> Result<()> {
    let Some(session_id) = actor.session_id else {
        return Ok(());
    };
    let now = Utc::now();
    let revoked: Option<(Uuid,)> = sqlx::query_as(
        "UPDATE sessions SET revoked_at = $1 \
         WHERE id = $2 AND revoked_at IS NULL \
         RETURNING id",
    )
    .bind(now)
    .bind(session_id)
    .fetch_optional(&mut *conn)
    .await?;

    if revoked.is_some() {
        publish_in_tx(
            conn,
            IDENTITY_LOGOUT,
            audit_key(IDENTITY_LOGOUT),
            json!({
                "session_id": session_id.to_string(),
            }),
            None,
            None,
            actor.to_core_actor(),
        )
        .await?;
    }

    Ok(())
}

/// Меняет собственный пароль из браузерной сессии, отзывает все остальные сессии
/// и все PAT пользователя, публикует `access.password_changed`.
pub async fn change_password(
    conn: &mut PgConnection,
    actor: &AuthActor,
    current_password: &str,
    new_password: &str,
) -> Result<ChangePasswordResult> {
    if actor.is_token() {
        return Err(AppError::forbidden(
            "Смена пароля доступна только из браузерной сессии",
        ));
    }

    let user: Option<User> = sqlx::query_as(
        "SELECT id, username, password_hash, is_active, is_superadmin, created_at, updated_at \
         FROM users WHERE id = $1",
    )
    .bind(actor.user_id)
    .fetch_optional(&mut *conn)
    .await?;

    let Some(user) = user.filter(|u| u.is_active) else {
        return Err(AppError::unauthorized(
            "Пользователь не найден или деактивирован",
        ));
    };

    if !verify_password(&user.password_hash, current_password).await? {
        return Err(AppError::unauthorized("Текущий пароль указан неверно"));
    }

    validate_password_strength(new_password)?;
    let new_hash = hash_password(new_password).await?;
    let now = Utc::now();

    sqlx::query("UPDATE users SET password_hash = $1, updated_at = $2 WHERE id = $3")
        .bind(&new_hash)
        .bind(now)
        .bind(user.id)
        .execute(&mut *conn)
        .await?;

    let sessions_revoked = sqlx::query(
        "UPDATE sessions SET revoked_at = $1 \
         WHERE user_id = $2 AND revoked_at IS NULL \
           AND ($3::uuid IS NULL OR id <> $3)",
    )
    .bind(now)
    .bind(user.id)
    .bind(actor.session_id)
    .execute(&mut *conn)
    .await?
    .rows_affected();

    let tokens_revoked = sqlx::query(
        "UPDATE personal_access_tokens SET revoked_at = $1 \
         WHERE user_id = $2 AND revoked_at IS NULL",
    )
    .bind(now)
    .bind(user.id)
    .execute(&mut *conn)
    .await?
    .rows_affected();

    publish_in_tx(
        conn,
        ACCESS_PASSWORD_CHANGED,
        audit_key(ACCESS_PASSWORD_CHANGED),
        json!({
            "entity_type": "user",
            "entity_id": user.id.to_string(),
            "sessions_revoked": sessions_revoked,
            "tokens_revoked": tokens_revoked,
        }),
        None,
        None,
        actor.to_core_actor(),
    )
    .await?;

    Ok(ChangePasswordResult {
        sessions_revoked,
        tokens_revoked,
    })
}

/// Отзывает собственную сессию пользователя (запрещено для PAT).
pub async fn revoke_own_session(
    conn: &mut PgConnection,
    actor: &AuthActor,
    session_id: Uuid,
) -> Result<()> {
    if actor.is_token() {
        return Err(AppError::forbidden(
            "Отзыв сессии недоступен для personal access token",
        ));
    }

    let owner_id: Option<Uuid> = sqlx::query_scalar("SELECT user_id FROM sessions WHERE id = $1")
        .bind(session_id)
        .fetch_optional(&mut *conn)
        .await?;
    if owner_id != Some(actor.user_id) {
        return Err(AppError::not_found("Сессия не найдена"));
    }

    let now = Utc::now();
    let revoked: Option<(Uuid,)> = sqlx::query_as(
        "UPDATE sessions SET revoked_at = $1 \
         WHERE id = $2 AND revoked_at IS NULL \
         RETURNING id",
    )
    .bind(now)
    .bind(session_id)
    .fetch_optional(&mut *conn)
    .await?;

    if revoked.is_some() {
        publish_in_tx(
            conn,
            IDENTITY_SESSION_REVOKED,
            audit_key(IDENTITY_SESSION_REVOKED),
            json!({
                "entity_type": "session",
                "entity_id": session_id.to_string(),
                "user_id": actor.user_id.to_string(),
                "reason": "self_revoked",
                "workspace_id": serde_json::Value::Null,
            }),
            None,
            None,
            actor.to_core_actor(),
        )
        .await?;
    }

    Ok(())
}

/// Деактивирует пользователя (строго для `is_superadmin` + скоуп `admin:write`).
///
/// Защищает последнего активного суперадминистратора (HTTP 409), отзывает все сессии и PAT,
/// публикует `access.user_deactivated`.
pub async fn deactivate_user(
    pool: &PgPool,
    conn: &mut PgConnection,
    actor: &AuthActor,
    user_id: Uuid,
) -> Result<DeactivateUserResult> {
    authorize_superadmin_resource(pool, actor, Action::AdminUserManage, "user", Some(user_id))
        .await?;

    let user: Option<User> = sqlx::query_as(
        "SELECT id, username, password_hash, is_active, is_superadmin, created_at, updated_at \
         FROM users WHERE id = $1 FOR UPDATE",
    )
    .bind(user_id)
    .fetch_optional(&mut *conn)
    .await?;

    let Some(user) = user else {
        return Err(AppError::not_found("Пользователь не найден"));
    };

    if user.is_superadmin && user.is_active {
        let active_superadmins: Vec<Uuid> = sqlx::query_scalar(
            "SELECT id FROM users \
             WHERE is_superadmin = true AND is_active = true \
             ORDER BY id ASC \
             FOR UPDATE",
        )
        .fetch_all(&mut *conn)
        .await?;
        if active_superadmins.len() <= 1 {
            return Err(AppError::conflict(
                "Нельзя деактивировать последнего активного суперадминистратора",
            ));
        }
    }

    let now = Utc::now();
    sqlx::query("UPDATE users SET is_active = false, updated_at = $1 WHERE id = $2")
        .bind(now)
        .bind(user.id)
        .execute(&mut *conn)
        .await?;

    let sessions_revoked = sqlx::query(
        "UPDATE sessions SET revoked_at = $1 \
         WHERE user_id = $2 AND revoked_at IS NULL",
    )
    .bind(now)
    .bind(user.id)
    .execute(&mut *conn)
    .await?
    .rows_affected();

    let tokens_revoked = sqlx::query(
        "UPDATE personal_access_tokens SET revoked_at = $1 \
         WHERE user_id = $2 AND revoked_at IS NULL",
    )
    .bind(now)
    .bind(user.id)
    .execute(&mut *conn)
    .await?
    .rows_affected();

    publish_in_tx(
        conn,
        ACCESS_USER_DEACTIVATED,
        audit_key(ACCESS_USER_DEACTIVATED),
        json!({
            "entity_type": "user",
            "entity_id": user.id.to_string(),
            "username": user.username,
            "sessions_revoked": sessions_revoked,
            "tokens_revoked": tokens_revoked,
        }),
        None,
        None,
        actor.to_core_actor(),
    )
    .await?;

    Ok(DeactivateUserResult {
        user_id: user.id,
        username: user.username,
        is_active: false,
        sessions_revoked,
        tokens_revoked,
    })
}

/// Регистрирует нового пользователя по одноразовому приглашению.
///
/// Приглашение забирается атомарным условным `UPDATE ... WHERE used_at IS NULL AND revoked_at IS NULL
/// AND expires_at > $1`, исключая повторное использование при гонке параллельных запросов.
pub async fn register_with_invite(
    conn: &mut PgConnection,
    settings: &Settings,
    invite_token: &str,
    username: &str,
    password: &str,
    ip_address: Option<&str>,
    user_agent: Option<&str>,
) -> Result<RegisterWithInviteResult> {
    if invite_token.trim().is_empty() {
        return Err(AppError::forbidden(
            "Регистрация возможна только по приглашению",
        ));
    }

    let token_hash = hash_token(invite_token);
    let invite: Option<InviteRecord> = sqlx::query_as(
        "SELECT id, workspace_id, role, token_hash, created_by, created_at, \
                expires_at, used_at, used_by, revoked_at \
         FROM invites WHERE token_hash = $1",
    )
    .bind(&token_hash)
    .fetch_optional(&mut *conn)
    .await?;

    let Some(invite) = invite else {
        return Err(AppError::forbidden("Приглашение не найдено"));
    };

    let now = Utc::now();
    match invite.status_at(now) {
        InviteStatus::Used => return Err(AppError::conflict("Приглашение уже использовано")),
        InviteStatus::Revoked => return Err(AppError::conflict("Приглашение отозвано")),
        InviteStatus::Expired => {
            return Err(AppError::validation("Срок действия приглашения истёк"));
        }
        InviteStatus::Pending => {}
    }

    let existing_users: i64 = sqlx::query_scalar("SELECT COUNT(*)::bigint FROM users")
        .fetch_one(&mut *conn)
        .await?;
    if existing_users == 0 {
        return Err(AppError::conflict("Установка не инициализирована"));
    }

    let user = insert_user(conn, username, password, false).await?;

    // Атомарный single-use claim: второй параллельный запрос получит 0 строк и откатит транзакцию.
    let claimed: Option<InviteRecord> = sqlx::query_as(
        "UPDATE invites \
         SET used_at = $1, used_by = $2 \
         WHERE id = $3 \
           AND used_at IS NULL \
           AND revoked_at IS NULL \
           AND expires_at > $1 \
         RETURNING id, workspace_id, role, token_hash, created_by, created_at, \
                   expires_at, used_at, used_by, revoked_at",
    )
    .bind(now)
    .bind(user.id)
    .bind(invite.id)
    .fetch_optional(&mut *conn)
    .await?;

    let Some(claimed_invite) = claimed else {
        return Err(AppError::conflict("Приглашение уже использовано"));
    };

    let membership_id = Uuid::new_v4();
    let membership: Membership = sqlx::query_as(
        "INSERT INTO memberships (id, workspace_id, user_id, role, created_at, updated_at) \
         VALUES ($1, $2, $3, $4, $5, $5) \
         RETURNING id, workspace_id, user_id, role, created_at, updated_at",
    )
    .bind(membership_id)
    .bind(claimed_invite.workspace_id)
    .bind(user.id)
    .bind(&claimed_invite.role)
    .bind(now)
    .fetch_one(&mut *conn)
    .await?;

    publish_in_tx(
        conn,
        IDENTITY_INVITE_ACCEPTED,
        format!("invite:{}:accepted", claimed_invite.id),
        json!({
            "entity_type": "invite",
            "entity_id": claimed_invite.id.to_string(),
            "user_id": user.id.to_string(),
            "role": membership.role,
        }),
        Some(claimed_invite.workspace_id),
        None,
        Actor::user(user.id.to_string()),
    )
    .await?;

    let (session, raw_session_token) =
        create_authenticated_session(conn, settings, &user, ip_address, user_agent).await?;

    Ok(RegisterWithInviteResult {
        user,
        membership,
        invite: claimed_invite,
        session,
        raw_session_token,
    })
}

fn require_cookie_session(actor: &AuthActor) -> Result<()> {
    if actor.is_token() {
        return Err(AppError::forbidden(
            "Управление токенами доступно только из сессии",
        ));
    }
    Ok(())
}

/// Возвращает список Personal Access Tokens текущего пользователя (только из браузерной сессии).
pub async fn list_tokens(conn: &mut PgConnection, actor: &AuthActor) -> Result<Vec<PatRecord>> {
    require_cookie_session(actor)?;
    let rows: Vec<PatRecord> = sqlx::query_as(
        "SELECT id, user_id, name, token_hash, scopes, created_at, expires_at, revoked_at, last_used_at \
         FROM personal_access_tokens \
         WHERE user_id = $1 \
         ORDER BY created_at DESC",
    )
    .bind(actor.user_id)
    .fetch_all(&mut *conn)
    .await?;
    Ok(rows)
}

/// Выпускает новый Personal Access Token с префиксом `ber_pat_` (только из браузерной сессии)
/// и публикует `identity.token_issued`.
pub async fn create_token(
    conn: &mut PgConnection,
    settings: &Settings,
    actor: &AuthActor,
    name: &str,
    scopes: &[String],
    expires_in_seconds: Option<i64>,
) -> Result<IssuedPat> {
    require_cookie_session(actor)?;
    validate_non_empty_name(name, "Имя токена")?;

    let ttl = expires_in_seconds.unwrap_or(settings.pat_default_ttl_seconds);
    if ttl <= 0 || ttl > settings.pat_max_ttl_seconds {
        return Err(AppError::validation(format!(
            "Срок действия токена должен быть от 1 до {} секунд",
            settings.pat_max_ttl_seconds
        )));
    }

    let normalized_scopes = validate_token_scopes(scopes)?;
    let raw_token = generate_token(PAT_PREFIX);
    let token_hash = hash_token(&raw_token);
    let id = Uuid::new_v4();
    let now = Utc::now();
    let expires_at = now + Duration::seconds(ttl);

    let token: PatRecord = sqlx::query_as(
        "INSERT INTO personal_access_tokens \
             (id, user_id, name, token_hash, scopes, created_at, expires_at, revoked_at, last_used_at) \
         VALUES ($1, $2, $3, $4, $5, $6, $7, NULL, NULL) \
         RETURNING id, user_id, name, token_hash, scopes, created_at, expires_at, revoked_at, last_used_at",
    )
    .bind(id)
    .bind(actor.user_id)
    .bind(name)
    .bind(&token_hash)
    .bind(&normalized_scopes)
    .bind(now)
    .bind(expires_at)
    .fetch_one(&mut *conn)
    .await?;

    publish_in_tx(
        conn,
        IDENTITY_TOKEN_ISSUED,
        format!("token:{}:issued", token.id),
        json!({
            "entity_type": "token",
            "entity_id": token.id.to_string(),
            "name": token.name,
            "scopes": token.scopes,
            "expires_at": token.expires_at.map(|ts| ts.to_rfc3339()),
        }),
        None,
        None,
        actor.to_core_actor(),
    )
    .await?;

    Ok(IssuedPat { token, raw_token })
}

/// Отзывает Personal Access Token текущего пользователя и публикует `identity.token_revoked`.
pub async fn revoke_token(
    conn: &mut PgConnection,
    actor: &AuthActor,
    token_id: Uuid,
) -> Result<PatRecord> {
    require_cookie_session(actor)?;

    let existing: Option<PatRecord> = sqlx::query_as(
        "SELECT id, user_id, name, token_hash, scopes, created_at, expires_at, revoked_at, last_used_at \
         FROM personal_access_tokens \
         WHERE id = $1 AND user_id = $2",
    )
    .bind(token_id)
    .bind(actor.user_id)
    .fetch_optional(&mut *conn)
    .await?;

    let Some(mut token) = existing else {
        return Err(AppError::not_found("Токен не найден"));
    };

    if token.revoked_at.is_none() {
        let now = Utc::now();
        token = sqlx::query_as(
            "UPDATE personal_access_tokens SET revoked_at = $1 \
             WHERE id = $2 \
             RETURNING id, user_id, name, token_hash, scopes, created_at, expires_at, revoked_at, last_used_at",
        )
        .bind(now)
        .bind(token.id)
        .fetch_one(&mut *conn)
        .await?;
    }

    publish_in_tx(
        conn,
        IDENTITY_TOKEN_REVOKED,
        format!("token:{}:revoked", token.id),
        json!({
            "entity_type": "token",
            "entity_id": token.id.to_string(),
        }),
        None,
        None,
        actor.to_core_actor(),
    )
    .await?;

    Ok(token)
}
