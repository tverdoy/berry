//! Сервисы tenancy: workspaces, участники, приглашения, проекты, участники закрытых проектов
//! и административное управление сессиями workspace.

use std::fmt;
use std::sync::OnceLock;

use berry_core::{AppError, Result, Settings};
use chrono::{DateTime, Duration, Utc};
use regex::Regex;
use serde_json::json;
use sqlx::{PgConnection, PgPool};
use uuid::Uuid;

use crate::auth::is_unique_violation;
use crate::events::{
    IDENTITY_ACCESS_DENIED, IDENTITY_INVITE_ISSUED, IDENTITY_INVITE_REVOKED,
    IDENTITY_MEMBERSHIP_REMOVED, IDENTITY_ROLE_CHANGED, IDENTITY_SESSION_REVOKED, PROJECT_CREATED,
    PROJECT_DELETED, PROJECT_MEMBER_ADDED, PROJECT_MEMBER_REMOVED, PROJECT_UPDATED,
    WORKSPACE_CREATED, WORKSPACE_DELETED, WORKSPACE_UPDATED, audit_key, publish_audit,
    publish_in_tx,
};
use crate::models::{
    AuthActor, InviteRecord, MemberWithUser, Membership, Project, ProjectMemberWithUser,
    PublicInviteInfo, Workspace, WorkspaceSessionRecord, WorkspaceWithRole,
};
use crate::policy::{
    Action, authorize, authorize_token_scope_resource, authorize_with_project, fetch_membership,
};
use crate::roles::{ProjectVisibility, Role};
use crate::secrets::{generate_token, hash_token};

static SLUG_NON_ALNUM_REGEX: OnceLock<Regex> = OnceLock::new();

fn slug_regex() -> &'static Regex {
    SLUG_NON_ALNUM_REGEX.get_or_init(|| {
        Regex::new(r"[^a-z0-9]+").expect("статический regex нормализации slug корректен")
    })
}

/// Выпущенное одноразовое приглашение с сырым токеном (показывается один раз).
#[derive(Clone)]
pub struct IssuedInvite {
    pub invite: InviteRecord,
    pub raw_token: String,
    pub invite_path: String,
}

impl fmt::Debug for IssuedInvite {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("IssuedInvite")
            .field("invite", &self.invite)
            .field("raw_token", &"[REDACTED]")
            .field("invite_path", &"[REDACTED]")
            .finish()
    }
}

/// Преобразует произвольное имя workspace в URL-безопасный slug (до 64 ASCII-символов).
pub fn make_slug(name: &str) -> String {
    let lower = name.trim().to_lowercase();
    let replaced = slug_regex().replace_all(&lower, "-");
    let trimmed = replaced.trim_matches('-');
    if trimmed.is_empty() {
        "workspace".to_string()
    } else {
        trimmed[..trimmed.len().min(64)].to_string()
    }
}

async fn unique_slug(conn: &mut PgConnection, base: &str) -> Result<String> {
    let mut slug = base.to_string();
    let mut counter: u64 = 1;
    loop {
        let exists: Option<(Uuid,)> = sqlx::query_as("SELECT id FROM workspaces WHERE slug = $1")
            .bind(&slug)
            .fetch_optional(&mut *conn)
            .await?;
        if exists.is_none() {
            return Ok(slug);
        }
        counter += 1;
        let prefix = &base[..base.len().min(60)];
        slug = format!("{prefix}-{counter}");
    }
}

fn validate_entity_name(value: &str, label: &str) -> Result<()> {
    if value.trim().is_empty() || value.chars().count() > 128 {
        return Err(AppError::validation(format!(
            "{label} должно содержать от 1 до 128 символов"
        )));
    }
    Ok(())
}

/// Внутреннее создание workspace и членства `owner` (используется и при bootstrap, и при API).
pub(crate) async fn insert_workspace_with_owner(
    conn: &mut PgConnection,
    name: &str,
    created_by: Uuid,
) -> Result<(Workspace, Membership)> {
    let slug = unique_slug(conn, &make_slug(name)).await?;
    let ws_id = Uuid::new_v4();
    let mem_id = Uuid::new_v4();
    let now = Utc::now();

    let workspace: Workspace = sqlx::query_as(
        "INSERT INTO workspaces (id, name, slug, created_by, created_at, updated_at) \
         VALUES ($1, $2, $3, $4, $5, $5) \
         RETURNING id, name, slug, created_by, created_at, updated_at",
    )
    .bind(ws_id)
    .bind(name)
    .bind(&slug)
    .bind(created_by)
    .bind(now)
    .fetch_one(&mut *conn)
    .await?;

    let membership: Membership = sqlx::query_as(
        "INSERT INTO memberships (id, workspace_id, user_id, role, created_at, updated_at) \
         VALUES ($1, $2, $3, $4, $5, $5) \
         RETURNING id, workspace_id, user_id, role, created_at, updated_at",
    )
    .bind(mem_id)
    .bind(workspace.id)
    .bind(created_by)
    .bind(Role::Owner.as_str())
    .bind(now)
    .fetch_one(&mut *conn)
    .await?;

    Ok((workspace, membership))
}

// ============================================================================
// Workspaces CRUD
// ============================================================================

#[derive(sqlx::FromRow)]
struct WorkspaceMembershipRow {
    id: Uuid,
    name: String,
    slug: String,
    created_by: Option<Uuid>,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
    role: String,
}

#[derive(sqlx::FromRow)]
struct PublicInviteRow {
    workspace_name: String,
    role: String,
    expires_at: DateTime<Utc>,
    used_at: Option<DateTime<Utc>>,
    revoked_at: Option<DateTime<Utc>>,
}

/// Возвращает список workspaces, в которых состоит пользователь (без проверки PAT-скоупа — для `/auth/me`).
pub async fn list_workspaces_for_user_id(
    conn: &mut PgConnection,
    user_id: Uuid,
) -> Result<Vec<WorkspaceWithRole>> {
    let rows: Vec<WorkspaceMembershipRow> = sqlx::query_as(
        "SELECT w.id, w.name, w.slug, w.created_by, w.created_at, w.updated_at, m.role \
         FROM workspaces w \
         JOIN memberships m ON m.workspace_id = w.id \
         WHERE m.user_id = $1 \
         ORDER BY w.name ASC",
    )
    .bind(user_id)
    .fetch_all(&mut *conn)
    .await?;

    let mut out = Vec::with_capacity(rows.len());
    for row in rows {
        let role: Role = row.role.parse()?;
        out.push(WorkspaceWithRole {
            workspace: Workspace {
                id: row.id,
                name: row.name,
                slug: row.slug,
                created_by: row.created_by,
                created_at: row.created_at,
                updated_at: row.updated_at,
            },
            role,
        });
    }
    Ok(out)
}

/// Возвращает список workspaces текущего субъекта (проверяя PAT-скоуп `workspaces:read`).
pub async fn list_user_workspaces(
    pool: &PgPool,
    conn: &mut PgConnection,
    actor: &AuthActor,
) -> Result<Vec<WorkspaceWithRole>> {
    authorize_token_scope_resource(pool, actor, Action::WorkspaceRead, "workspace", None).await?;
    list_workspaces_for_user_id(conn, actor.user_id).await
}

/// Создаёт новый workspace: создатель получает роль `owner` (без повышения до `is_superadmin`)
/// и публикует событие `workspace.created`.
pub async fn create_workspace(
    pool: &PgPool,
    conn: &mut PgConnection,
    actor: &AuthActor,
    name: &str,
) -> Result<WorkspaceWithRole> {
    authorize_token_scope_resource(pool, actor, Action::WorkspaceCreate, "workspace", None).await?;
    validate_entity_name(name, "Название workspace")?;

    let (workspace, _) = insert_workspace_with_owner(conn, name, actor.user_id).await?;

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
        actor.to_core_actor(),
    )
    .await?;

    Ok(WorkspaceWithRole {
        workspace,
        role: Role::Owner,
    })
}

/// Возвращает workspace по `workspace_id` с проверкой членства и PAT-скоупа.
pub async fn get_workspace(
    pool: &PgPool,
    conn: &mut PgConnection,
    actor: &AuthActor,
    workspace_id: Uuid,
) -> Result<WorkspaceWithRole> {
    let decision = authorize(pool, conn, actor, workspace_id, Action::WorkspaceRead, None).await?;
    let workspace: Workspace = sqlx::query_as(
        "SELECT id, name, slug, created_by, created_at, updated_at \
         FROM workspaces WHERE id = $1",
    )
    .bind(workspace_id)
    .fetch_optional(&mut *conn)
    .await?
    .ok_or_else(|| AppError::not_found("Workspace не найден"))?;

    Ok(WorkspaceWithRole {
        workspace,
        role: decision.role,
    })
}

/// Обновляет название workspace (требуется `owner`/`admin`) и публикует `workspace.updated`.
pub async fn update_workspace(
    pool: &PgPool,
    conn: &mut PgConnection,
    actor: &AuthActor,
    workspace_id: Uuid,
    name: &str,
) -> Result<WorkspaceWithRole> {
    let decision = authorize(
        pool,
        conn,
        actor,
        workspace_id,
        Action::WorkspaceUpdate,
        None,
    )
    .await?;
    validate_entity_name(name, "Название workspace")?;

    let now = Utc::now();
    let workspace: Workspace = sqlx::query_as(
        "UPDATE workspaces SET name = $1, updated_at = $2 \
         WHERE id = $3 \
         RETURNING id, name, slug, created_by, created_at, updated_at",
    )
    .bind(name)
    .bind(now)
    .bind(workspace_id)
    .fetch_optional(&mut *conn)
    .await?
    .ok_or_else(|| AppError::not_found("Workspace не найден"))?;

    publish_in_tx(
        conn,
        WORKSPACE_UPDATED,
        format!("workspace:{}:updated:{}", workspace.id, Uuid::new_v4()),
        json!({
            "entity_type": "workspace",
            "entity_id": workspace.id.to_string(),
            "name": workspace.name,
        }),
        Some(workspace.id),
        None,
        actor.to_core_actor(),
    )
    .await?;

    Ok(WorkspaceWithRole {
        workspace,
        role: decision.role,
    })
}

/// Удаляет workspace (доступно строго `owner`) и публикует `workspace.deleted`.
pub async fn delete_workspace(
    pool: &PgPool,
    conn: &mut PgConnection,
    actor: &AuthActor,
    workspace_id: Uuid,
) -> Result<()> {
    let _ = authorize(
        pool,
        conn,
        actor,
        workspace_id,
        Action::WorkspaceDelete,
        None,
    )
    .await?;

    let workspace: Workspace = sqlx::query_as(
        "SELECT id, name, slug, created_by, created_at, updated_at \
         FROM workspaces WHERE id = $1",
    )
    .bind(workspace_id)
    .fetch_optional(&mut *conn)
    .await?
    .ok_or_else(|| AppError::not_found("Workspace не найден"))?;

    publish_in_tx(
        conn,
        WORKSPACE_DELETED,
        format!("workspace:{}:deleted", workspace.id),
        json!({
            "entity_type": "workspace",
            "entity_id": workspace.id.to_string(),
            "name": workspace.name,
        }),
        Some(workspace.id),
        None,
        actor.to_core_actor(),
    )
    .await?;

    sqlx::query("DELETE FROM workspaces WHERE id = $1")
        .bind(workspace.id)
        .execute(&mut *conn)
        .await?;

    Ok(())
}

// ============================================================================
// Members CRUD
// ============================================================================

/// Возвращает список участников workspace, отсортированный по `username`.
pub async fn list_members(
    pool: &PgPool,
    conn: &mut PgConnection,
    actor: &AuthActor,
    workspace_id: Uuid,
) -> Result<Vec<MemberWithUser>> {
    let _ = authorize(pool, conn, actor, workspace_id, Action::MemberRead, None).await?;
    let rows: Vec<MemberWithUser> = sqlx::query_as(
        "SELECT m.id AS membership_id, m.workspace_id, m.user_id, u.username, \
                m.role, u.is_active, m.created_at AS joined_at \
         FROM memberships m \
         JOIN users u ON u.id = m.user_id \
         WHERE m.workspace_id = $1 \
         ORDER BY u.username ASC",
    )
    .bind(workspace_id)
    .fetch_all(&mut *conn)
    .await?;
    Ok(rows)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct OwnerGuardDenial {
    reason: &'static str,
    message: &'static str,
}

fn check_owner_role_change_guard(
    actor_role: Role,
    previous_role: Role,
    new_role: Role,
) -> Option<OwnerGuardDenial> {
    if new_role == Role::Owner && actor_role != Role::Owner {
        return Some(OwnerGuardDenial {
            reason: "cannot_assign_owner_role",
            message: "Назначить владельца может только владелец workspace",
        });
    }
    if previous_role == Role::Owner && actor_role != Role::Owner {
        return Some(OwnerGuardDenial {
            reason: "cannot_modify_owner_role",
            message: "Изменить роль владельца может только владелец workspace",
        });
    }
    None
}

fn check_owner_removal_guard(actor_role: Role, target_role: Role) -> Option<OwnerGuardDenial> {
    if target_role == Role::Owner && actor_role != Role::Owner {
        return Some(OwnerGuardDenial {
            reason: "cannot_remove_owner",
            message: "Удалить владельца может только владелец workspace",
        });
    }
    None
}

fn check_owner_invite_guard(actor_role: Role, invite_role: Role) -> Option<OwnerGuardDenial> {
    if invite_role == Role::Owner && actor_role != Role::Owner {
        return Some(OwnerGuardDenial {
            reason: "cannot_invite_owner",
            message: "Пригласить владельца может только владелец workspace",
        });
    }
    None
}

fn owner_denial_payload(
    action: Action,
    resource_type: &str,
    resource_id: Uuid,
    reason: &str,
    actor_role: Role,
) -> serde_json::Value {
    json!({
        "action": action.as_str(),
        "resource_type": resource_type,
        "resource_id": resource_id.to_string(),
        "reason": reason,
        "role": actor_role.as_str(),
    })
}

/// Изменяет роль участника workspace.
///
/// Назначить или изменить роль `owner` может только `owner`; понизить последнего `owner` нельзя (409).
/// Публикует событие `identity.role_changed`.
pub async fn update_member_role(
    pool: &PgPool,
    conn: &mut PgConnection,
    actor: &AuthActor,
    workspace_id: Uuid,
    target_user_id: Uuid,
    new_role: Role,
) -> Result<MemberWithUser> {
    let decision = authorize(
        pool,
        conn,
        actor,
        workspace_id,
        Action::MemberUpdateRole,
        None,
    )
    .await?;

    let membership: Membership = sqlx::query_as(
        "SELECT id, workspace_id, user_id, role, created_at, updated_at \
         FROM memberships \
         WHERE workspace_id = $1 AND user_id = $2 \
         FOR UPDATE",
    )
    .bind(workspace_id)
    .bind(target_user_id)
    .fetch_optional(&mut *conn)
    .await?
    .ok_or_else(|| AppError::not_found("Участник не найден"))?;

    let previous_role = membership.parsed_role()?;
    if let Some(denial) = check_owner_role_change_guard(decision.role, previous_role, new_role) {
        publish_audit(
            pool,
            IDENTITY_ACCESS_DENIED,
            owner_denial_payload(
                Action::MemberUpdateRole,
                "membership",
                membership.id,
                denial.reason,
                decision.role,
            ),
            Some(workspace_id),
            actor.to_core_actor(),
        )
        .await;
        return Err(AppError::forbidden(denial.message));
    }
    if previous_role == Role::Owner && new_role != Role::Owner {
        let owners: Vec<Uuid> = sqlx::query_scalar(
            "SELECT id FROM memberships \
             WHERE workspace_id = $1 AND role = 'owner' \
             ORDER BY id ASC \
             FOR UPDATE",
        )
        .bind(workspace_id)
        .fetch_all(&mut *conn)
        .await?;
        if owners.len() <= 1 {
            return Err(AppError::conflict(
                "Нельзя понизить последнего владельца workspace",
            ));
        }
    }

    let now = Utc::now();
    sqlx::query("UPDATE memberships SET role = $1, updated_at = $2 WHERE id = $3")
        .bind(new_role.as_str())
        .bind(now)
        .bind(membership.id)
        .execute(&mut *conn)
        .await?;

    publish_in_tx(
        conn,
        IDENTITY_ROLE_CHANGED,
        audit_key(IDENTITY_ROLE_CHANGED),
        json!({
            "entity_type": "membership",
            "entity_id": membership.id.to_string(),
            "user_id": target_user_id.to_string(),
            "previous_role": previous_role.as_str(),
            "new_role": new_role.as_str(),
        }),
        Some(workspace_id),
        None,
        actor.to_core_actor(),
    )
    .await?;

    let user_row: Option<(String, bool)> =
        sqlx::query_as("SELECT username, is_active FROM users WHERE id = $1")
            .bind(target_user_id)
            .fetch_optional(&mut *conn)
            .await?;
    let (username, is_active) = user_row.unwrap_or_else(|| (String::new(), false));

    Ok(MemberWithUser {
        membership_id: membership.id,
        workspace_id,
        user_id: target_user_id,
        username,
        role: new_role.as_str().to_string(),
        is_active,
        joined_at: membership.created_at,
    })
}

/// Удаляет участника workspace и очищает все его доступы `project_members` в этом workspace.
///
/// Удалить `owner` может только `owner`, последнего `owner` удалить нельзя (409).
/// Публикует `identity.membership_removed`.
pub async fn remove_member(
    pool: &PgPool,
    conn: &mut PgConnection,
    actor: &AuthActor,
    workspace_id: Uuid,
    target_user_id: Uuid,
) -> Result<()> {
    let decision = authorize(pool, conn, actor, workspace_id, Action::MemberRemove, None).await?;

    let membership: Membership = sqlx::query_as(
        "SELECT id, workspace_id, user_id, role, created_at, updated_at \
         FROM memberships \
         WHERE workspace_id = $1 AND user_id = $2 \
         FOR UPDATE",
    )
    .bind(workspace_id)
    .bind(target_user_id)
    .fetch_optional(&mut *conn)
    .await?
    .ok_or_else(|| AppError::not_found("Участник не найден"))?;

    let role = membership.parsed_role()?;
    if let Some(denial) = check_owner_removal_guard(decision.role, role) {
        publish_audit(
            pool,
            IDENTITY_ACCESS_DENIED,
            owner_denial_payload(
                Action::MemberRemove,
                "membership",
                membership.id,
                denial.reason,
                decision.role,
            ),
            Some(workspace_id),
            actor.to_core_actor(),
        )
        .await;
        return Err(AppError::forbidden(denial.message));
    }
    if role == Role::Owner {
        let owners: Vec<Uuid> = sqlx::query_scalar(
            "SELECT id FROM memberships \
             WHERE workspace_id = $1 AND role = 'owner' \
             ORDER BY id ASC \
             FOR UPDATE",
        )
        .bind(workspace_id)
        .fetch_all(&mut *conn)
        .await?;
        if owners.len() <= 1 {
            return Err(AppError::conflict(
                "Нельзя удалить последнего владельца workspace",
            ));
        }
    }

    sqlx::query(
        "DELETE FROM project_members \
         WHERE user_id = $1 \
           AND project_id IN (SELECT id FROM projects WHERE workspace_id = $2)",
    )
    .bind(target_user_id)
    .bind(workspace_id)
    .execute(&mut *conn)
    .await?;

    sqlx::query("DELETE FROM memberships WHERE id = $1")
        .bind(membership.id)
        .execute(&mut *conn)
        .await?;

    publish_in_tx(
        conn,
        IDENTITY_MEMBERSHIP_REMOVED,
        audit_key(IDENTITY_MEMBERSHIP_REMOVED),
        json!({
            "entity_type": "membership",
            "entity_id": membership.id.to_string(),
            "user_id": target_user_id.to_string(),
            "role": membership.role,
        }),
        Some(workspace_id),
        None,
        actor.to_core_actor(),
    )
    .await?;

    Ok(())
}

// ============================================================================
// Invites CRUD
// ============================================================================

/// Выпускает одноразовое приглашение в workspace и публикует `identity.invite_issued`.
pub async fn create_invite(
    pool: &PgPool,
    conn: &mut PgConnection,
    settings: &Settings,
    actor: &AuthActor,
    workspace_id: Uuid,
    role: Role,
    ttl_seconds: Option<i64>,
) -> Result<IssuedInvite> {
    let decision = authorize(pool, conn, actor, workspace_id, Action::MemberInvite, None).await?;
    if let Some(denial) = check_owner_invite_guard(decision.role, role) {
        publish_audit(
            pool,
            IDENTITY_ACCESS_DENIED,
            owner_denial_payload(
                Action::MemberInvite,
                "invite",
                workspace_id,
                denial.reason,
                decision.role,
            ),
            Some(workspace_id),
            actor.to_core_actor(),
        )
        .await;
        return Err(AppError::forbidden(denial.message));
    }

    let ttl = ttl_seconds.unwrap_or(settings.invite_ttl_seconds);
    if ttl <= 0 {
        return Err(AppError::validation(
            "Срок действия приглашения должен быть положительным",
        ));
    }

    let raw_token = generate_token("");
    let token_hash = hash_token(&raw_token);
    let id = Uuid::new_v4();
    let now = Utc::now();
    let expires_at = now + Duration::seconds(ttl);

    let invite: InviteRecord = sqlx::query_as(
        "INSERT INTO invites \
             (id, workspace_id, role, token_hash, created_by, created_at, \
              expires_at, used_at, used_by, revoked_at) \
         VALUES ($1, $2, $3, $4, $5, $6, $7, NULL, NULL, NULL) \
         RETURNING id, workspace_id, role, token_hash, created_by, created_at, \
                   expires_at, used_at, used_by, revoked_at",
    )
    .bind(id)
    .bind(workspace_id)
    .bind(role.as_str())
    .bind(&token_hash)
    .bind(actor.user_id)
    .bind(now)
    .bind(expires_at)
    .fetch_one(&mut *conn)
    .await?;

    publish_in_tx(
        conn,
        IDENTITY_INVITE_ISSUED,
        format!("invite:{}:issued", invite.id),
        json!({
            "entity_type": "invite",
            "entity_id": invite.id.to_string(),
            "role": invite.role,
            "expires_at": invite.expires_at.to_rfc3339(),
        }),
        Some(workspace_id),
        None,
        actor.to_core_actor(),
    )
    .await?;

    let invite_path = format!("/invite/{raw_token}");
    Ok(IssuedInvite {
        invite,
        raw_token,
        invite_path,
    })
}

/// Возвращает список приглашений workspace (требуется `Action::MemberInvite`).
pub async fn list_invites(
    pool: &PgPool,
    conn: &mut PgConnection,
    actor: &AuthActor,
    workspace_id: Uuid,
) -> Result<Vec<InviteRecord>> {
    let _ = authorize(pool, conn, actor, workspace_id, Action::MemberInvite, None).await?;
    let rows: Vec<InviteRecord> = sqlx::query_as(
        "SELECT id, workspace_id, role, token_hash, created_by, created_at, \
                expires_at, used_at, used_by, revoked_at \
         FROM invites \
         WHERE workspace_id = $1 \
         ORDER BY created_at DESC",
    )
    .bind(workspace_id)
    .fetch_all(&mut *conn)
    .await?;
    Ok(rows)
}

/// Возвращает публичную информацию о приглашении по сырому токену (для экрана регистрации).
pub async fn get_public_invite(
    conn: &mut PgConnection,
    raw_token: &str,
) -> Result<PublicInviteInfo> {
    let token_hash = hash_token(raw_token);
    let row: Option<PublicInviteRow> = sqlx::query_as(
        "SELECT w.name AS workspace_name, i.role, i.expires_at, i.used_at, i.revoked_at \
         FROM invites i \
         JOIN workspaces w ON w.id = i.workspace_id \
         WHERE i.token_hash = $1",
    )
    .bind(&token_hash)
    .fetch_optional(&mut *conn)
    .await?;

    let Some(row) = row else {
        return Err(AppError::not_found("Приглашение не найдено"));
    };

    let now = Utc::now();
    let status = if row.used_at.is_some() {
        crate::models::InviteStatus::Used
    } else if row.revoked_at.is_some() {
        crate::models::InviteStatus::Revoked
    } else if row.expires_at <= now {
        crate::models::InviteStatus::Expired
    } else {
        crate::models::InviteStatus::Pending
    };

    Ok(PublicInviteInfo {
        workspace_name: row.workspace_name,
        role: row.role,
        expires_at: row.expires_at,
        status,
    })
}

/// Отзывает активное приглашение в workspace и публикует `identity.invite_revoked`.
pub async fn revoke_invite(
    pool: &PgPool,
    conn: &mut PgConnection,
    actor: &AuthActor,
    workspace_id: Uuid,
    invite_id: Uuid,
) -> Result<InviteRecord> {
    let _ = authorize(pool, conn, actor, workspace_id, Action::MemberInvite, None).await?;

    let exists: Option<(Uuid,)> =
        sqlx::query_as("SELECT id FROM invites WHERE id = $1 AND workspace_id = $2")
            .bind(invite_id)
            .bind(workspace_id)
            .fetch_optional(&mut *conn)
            .await?;
    if exists.is_none() {
        return Err(AppError::not_found("Приглашение не найдено"));
    }

    let now = Utc::now();
    let revoked: Option<InviteRecord> = sqlx::query_as(
        "UPDATE invites \
         SET revoked_at = $1 \
         WHERE id = $2 AND workspace_id = $3 \
           AND used_at IS NULL AND revoked_at IS NULL AND expires_at > $1 \
         RETURNING id, workspace_id, role, token_hash, created_by, created_at, \
                   expires_at, used_at, used_by, revoked_at",
    )
    .bind(now)
    .bind(invite_id)
    .bind(workspace_id)
    .fetch_optional(&mut *conn)
    .await?;

    let Some(invite) = revoked else {
        return Err(AppError::conflict(
            "Приглашение уже использовано, отозвано или просрочено",
        ));
    };

    publish_in_tx(
        conn,
        IDENTITY_INVITE_REVOKED,
        format!("invite:{}:revoked", invite.id),
        json!({
            "entity_type": "invite",
            "entity_id": invite.id.to_string(),
        }),
        Some(workspace_id),
        None,
        actor.to_core_actor(),
    )
    .await?;

    Ok(invite)
}

// ============================================================================
// Projects & Project Members CRUD
// ============================================================================

/// Возвращает `workspace_id`, которому принадлежит проект (или 404, если проект не найден).
pub async fn resolve_project_workspace_id(
    conn: &mut PgConnection,
    project_id: Uuid,
) -> Result<Uuid> {
    let ws: Option<Uuid> = sqlx::query_scalar("SELECT workspace_id FROM projects WHERE id = $1")
        .bind(project_id)
        .fetch_optional(&mut *conn)
        .await?;
    ws.ok_or_else(|| AppError::not_found("Проект не найден"))
}

/// Возвращает проекты workspace, видимые субъекту с учётом `visibility = 'restricted'`.
pub async fn list_visible_projects(
    pool: &PgPool,
    conn: &mut PgConnection,
    actor: &AuthActor,
    workspace_id: Uuid,
) -> Result<Vec<Project>> {
    let decision = authorize(pool, conn, actor, workspace_id, Action::ProjectRead, None).await?;
    let rows: Vec<Project> = if decision.role.is_manager() {
        sqlx::query_as(
            "SELECT id, workspace_id, name, visibility, allow_member_acceptance, \
                    created_by, created_at, updated_at \
             FROM projects \
             WHERE workspace_id = $1 \
             ORDER BY name ASC",
        )
        .bind(workspace_id)
        .fetch_all(&mut *conn)
        .await?
    } else {
        sqlx::query_as(
            "SELECT id, workspace_id, name, visibility, allow_member_acceptance, \
                    created_by, created_at, updated_at \
             FROM projects \
             WHERE workspace_id = $1 \
               AND (visibility = 'workspace' \
                    OR id IN (SELECT project_id FROM project_members WHERE user_id = $2)) \
             ORDER BY name ASC",
        )
        .bind(workspace_id)
        .bind(actor.user_id)
        .fetch_all(&mut *conn)
        .await?
    };
    Ok(rows)
}

/// Создаёт проект в workspace и публикует `project.created`.
pub async fn create_project(
    pool: &PgPool,
    conn: &mut PgConnection,
    actor: &AuthActor,
    workspace_id: Uuid,
    name: &str,
    visibility: ProjectVisibility,
    allow_member_acceptance: bool,
) -> Result<Project> {
    let _ = authorize(pool, conn, actor, workspace_id, Action::ProjectCreate, None).await?;
    validate_entity_name(name, "Название проекта")?;

    let id = Uuid::new_v4();
    let now = Utc::now();
    let inserted = sqlx::query_as::<_, Project>(
        "INSERT INTO projects \
             (id, workspace_id, name, visibility, allow_member_acceptance, \
              created_by, created_at, updated_at) \
         VALUES ($1, $2, $3, $4, $5, $6, $7, $7) \
         RETURNING id, workspace_id, name, visibility, allow_member_acceptance, \
                   created_by, created_at, updated_at",
    )
    .bind(id)
    .bind(workspace_id)
    .bind(name)
    .bind(visibility.as_str())
    .bind(allow_member_acceptance)
    .bind(actor.user_id)
    .bind(now)
    .fetch_one(&mut *conn)
    .await;

    let project = match inserted {
        Ok(p) => p,
        Err(err) if is_unique_violation(&err) => {
            return Err(AppError::conflict("Проект с таким именем уже существует"));
        }
        Err(err) => return Err(err.into()),
    };

    publish_in_tx(
        conn,
        PROJECT_CREATED,
        format!("project:{}:created", project.id),
        json!({
            "entity_type": "project",
            "entity_id": project.id.to_string(),
            "name": project.name,
            "visibility": project.visibility,
        }),
        Some(workspace_id),
        Some(project.id),
        actor.to_core_actor(),
    )
    .await?;

    Ok(project)
}

/// Возвращает проект workspace, проверяя права и видимость `restricted`.
pub async fn get_project(
    pool: &PgPool,
    conn: &mut PgConnection,
    actor: &AuthActor,
    workspace_id: Uuid,
    project_id: Uuid,
) -> Result<Project> {
    let (_, project) = authorize_with_project(
        pool,
        conn,
        actor,
        workspace_id,
        Action::ProjectRead,
        Some(project_id),
    )
    .await?;
    project.ok_or_else(|| AppError::not_found("Проект не найден"))
}

/// Обновляет параметры проекта и публикует `project.updated`.
#[allow(clippy::too_many_arguments)]
pub async fn update_project(
    pool: &PgPool,
    conn: &mut PgConnection,
    actor: &AuthActor,
    workspace_id: Uuid,
    project_id: Uuid,
    name: &str,
    visibility: ProjectVisibility,
    allow_member_acceptance: Option<bool>,
) -> Result<Project> {
    let (_, current) = authorize_with_project(
        pool,
        conn,
        actor,
        workspace_id,
        Action::ProjectUpdate,
        Some(project_id),
    )
    .await?;
    let current = current.ok_or_else(|| AppError::not_found("Проект не найден"))?;
    validate_entity_name(name, "Название проекта")?;

    let next_acceptance = allow_member_acceptance.unwrap_or(current.allow_member_acceptance);
    let now = Utc::now();

    let updated = sqlx::query_as::<_, Project>(
        "UPDATE projects \
         SET name = $1, visibility = $2, allow_member_acceptance = $3, updated_at = $4 \
         WHERE id = $5 AND workspace_id = $6 \
         RETURNING id, workspace_id, name, visibility, allow_member_acceptance, \
                   created_by, created_at, updated_at",
    )
    .bind(name)
    .bind(visibility.as_str())
    .bind(next_acceptance)
    .bind(now)
    .bind(project_id)
    .bind(workspace_id)
    .fetch_one(&mut *conn)
    .await;

    let project = match updated {
        Ok(p) => p,
        Err(err) if is_unique_violation(&err) => {
            return Err(AppError::conflict("Проект с таким именем уже существует"));
        }
        Err(err) => return Err(err.into()),
    };

    publish_in_tx(
        conn,
        PROJECT_UPDATED,
        format!("project:{}:updated:{}", project.id, Uuid::new_v4()),
        json!({
            "entity_type": "project",
            "entity_id": project.id.to_string(),
            "name": project.name,
            "visibility": project.visibility,
        }),
        Some(workspace_id),
        Some(project.id),
        actor.to_core_actor(),
    )
    .await?;

    Ok(project)
}

/// Удаляет проект workspace и публикует `project.deleted`.
pub async fn delete_project(
    pool: &PgPool,
    conn: &mut PgConnection,
    actor: &AuthActor,
    workspace_id: Uuid,
    project_id: Uuid,
) -> Result<()> {
    let (_, current) = authorize_with_project(
        pool,
        conn,
        actor,
        workspace_id,
        Action::ProjectDelete,
        Some(project_id),
    )
    .await?;
    let current = current.ok_or_else(|| AppError::not_found("Проект не найден"))?;

    publish_in_tx(
        conn,
        PROJECT_DELETED,
        format!("project:{}:deleted", current.id),
        json!({
            "entity_type": "project",
            "entity_id": current.id.to_string(),
            "name": current.name,
        }),
        Some(workspace_id),
        Some(current.id),
        actor.to_core_actor(),
    )
    .await?;

    sqlx::query("DELETE FROM projects WHERE id = $1 AND workspace_id = $2")
        .bind(project_id)
        .bind(workspace_id)
        .execute(&mut *conn)
        .await?;

    Ok(())
}

/// Возвращает список явных участников закрытого проекта.
pub async fn list_project_members(
    pool: &PgPool,
    conn: &mut PgConnection,
    actor: &AuthActor,
    workspace_id: Uuid,
    project_id: Uuid,
) -> Result<Vec<ProjectMemberWithUser>> {
    let _ = authorize(
        pool,
        conn,
        actor,
        workspace_id,
        Action::ProjectRead,
        Some(project_id),
    )
    .await?;

    let rows: Vec<ProjectMemberWithUser> = sqlx::query_as(
        "SELECT pm.project_id, pm.user_id, u.username, pm.created_at AS added_at \
         FROM project_members pm \
         JOIN users u ON u.id = pm.user_id \
         WHERE pm.project_id = $1 \
         ORDER BY u.username ASC",
    )
    .bind(project_id)
    .fetch_all(&mut *conn)
    .await?;
    Ok(rows)
}

/// Добавляет участника workspace в закрытый проект и публикует `project.member_added`.
pub async fn add_project_member(
    pool: &PgPool,
    conn: &mut PgConnection,
    actor: &AuthActor,
    workspace_id: Uuid,
    project_id: Uuid,
    user_id: Uuid,
) -> Result<ProjectMemberWithUser> {
    let _ = authorize(
        pool,
        conn,
        actor,
        workspace_id,
        Action::ProjectMemberManage,
        Some(project_id),
    )
    .await?;

    if fetch_membership(conn, workspace_id, user_id)
        .await?
        .is_none()
    {
        return Err(AppError::not_found("Участник workspace не найден"));
    }

    let username: String = sqlx::query_scalar("SELECT username FROM users WHERE id = $1")
        .bind(user_id)
        .fetch_optional(&mut *conn)
        .await?
        .ok_or_else(|| AppError::not_found("Пользователь не найден"))?;

    let now = Utc::now();
    sqlx::query(
        "INSERT INTO project_members (project_id, user_id, created_at) \
         VALUES ($1, $2, $3) \
         ON CONFLICT (project_id, user_id) DO NOTHING",
    )
    .bind(project_id)
    .bind(user_id)
    .bind(now)
    .execute(&mut *conn)
    .await?;

    let added_at: DateTime<Utc> = sqlx::query_scalar(
        "SELECT created_at FROM project_members WHERE project_id = $1 AND user_id = $2",
    )
    .bind(project_id)
    .bind(user_id)
    .fetch_one(&mut *conn)
    .await?;

    publish_in_tx(
        conn,
        PROJECT_MEMBER_ADDED,
        audit_key(PROJECT_MEMBER_ADDED),
        json!({
            "entity_type": "project_member",
            "entity_id": format!("{project_id}:{user_id}"),
            "project_id": project_id.to_string(),
            "user_id": user_id.to_string(),
        }),
        Some(workspace_id),
        Some(project_id),
        actor.to_core_actor(),
    )
    .await?;

    Ok(ProjectMemberWithUser {
        project_id,
        user_id,
        username,
        added_at,
    })
}

/// Удаляет явный доступ участника к закрытому проекту и публикует `project.member_removed`.
pub async fn remove_project_member(
    pool: &PgPool,
    conn: &mut PgConnection,
    actor: &AuthActor,
    workspace_id: Uuid,
    project_id: Uuid,
    user_id: Uuid,
) -> Result<()> {
    let _ = authorize(
        pool,
        conn,
        actor,
        workspace_id,
        Action::ProjectMemberManage,
        Some(project_id),
    )
    .await?;

    let deleted: Option<(Uuid,)> = sqlx::query_as(
        "DELETE FROM project_members \
         WHERE project_id = $1 AND user_id = $2 \
         RETURNING project_id",
    )
    .bind(project_id)
    .bind(user_id)
    .fetch_optional(&mut *conn)
    .await?;

    if deleted.is_none() {
        return Err(AppError::not_found("Участник проекта не найден"));
    }

    publish_in_tx(
        conn,
        PROJECT_MEMBER_REMOVED,
        audit_key(PROJECT_MEMBER_REMOVED),
        json!({
            "entity_type": "project_member",
            "entity_id": format!("{project_id}:{user_id}"),
            "project_id": project_id.to_string(),
            "user_id": user_id.to_string(),
        }),
        Some(workspace_id),
        Some(project_id),
        actor.to_core_actor(),
    )
    .await?;

    Ok(())
}

// ============================================================================
// Admin Workspace Sessions Management
// ============================================================================

/// Возвращает список активных сессий всех участников workspace (требуется `Action::SessionRead`).
pub async fn list_workspace_sessions(
    pool: &PgPool,
    conn: &mut PgConnection,
    actor: &AuthActor,
    workspace_id: Uuid,
) -> Result<Vec<WorkspaceSessionRecord>> {
    let _ = authorize(pool, conn, actor, workspace_id, Action::SessionRead, None).await?;
    let now = Utc::now();

    let rows: Vec<WorkspaceSessionRecord> = sqlx::query_as(
        "SELECT s.id, s.user_id, u.username, s.ip_address, s.user_agent, \
                s.created_at, s.last_seen_at, s.expires_at \
         FROM sessions s \
         JOIN memberships m ON m.user_id = s.user_id \
         JOIN users u ON u.id = s.user_id \
         WHERE m.workspace_id = $1 \
           AND s.revoked_at IS NULL \
           AND s.expires_at > $2 \
         ORDER BY s.created_at DESC",
    )
    .bind(workspace_id)
    .bind(now)
    .fetch_all(&mut *conn)
    .await?;
    Ok(rows)
}

/// Администратор отзывает сессию участника своего workspace.
///
/// `admin` не может отозвать сессию `owner` (возвращается HTTP 403 + аудит `identity.access_denied`
/// с причиной `cannot_revoke_owner_session`). Успешный отзыв публикует глобальное событие
/// `identity.session_revoked`.
pub async fn revoke_workspace_session(
    pool: &PgPool,
    conn: &mut PgConnection,
    actor: &AuthActor,
    workspace_id: Uuid,
    session_id: Uuid,
) -> Result<()> {
    let decision = authorize(pool, conn, actor, workspace_id, Action::SessionRevoke, None).await?;

    let target_user_id: Option<Uuid> =
        sqlx::query_scalar("SELECT user_id FROM sessions WHERE id = $1")
            .bind(session_id)
            .fetch_optional(&mut *conn)
            .await?;
    let Some(target_user_id) = target_user_id else {
        return Err(AppError::not_found("Сессия не найдена"));
    };

    let Some(target_membership) = fetch_membership(conn, workspace_id, target_user_id).await?
    else {
        return Err(AppError::not_found("Сессия не найдена"));
    };

    if target_membership.role == Role::Owner.as_str() && decision.role != Role::Owner {
        publish_audit(
            pool,
            IDENTITY_ACCESS_DENIED,
            json!({
                "action": Action::SessionRevoke.as_str(),
                "resource_type": "session",
                "resource_id": session_id.to_string(),
                "reason": "cannot_revoke_owner_session",
                "role": decision.role.as_str(),
            }),
            Some(workspace_id),
            actor.to_core_actor(),
        )
        .await;
        return Err(AppError::forbidden(
            "Администратор не может отзывать сессии владельца workspace",
        ));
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
        // Глобальное событие аудита (workspace_id = None), чтобы его видели субъект
        // и суперадминистраторы, а не все участники workspace (включая viewer).
        publish_in_tx(
            conn,
            IDENTITY_SESSION_REVOKED,
            audit_key(IDENTITY_SESSION_REVOKED),
            json!({
                "entity_type": "session",
                "entity_id": session_id.to_string(),
                "user_id": target_user_id.to_string(),
                "reason": "admin_revoked",
                "workspace_id": workspace_id.to_string(),
            }),
            None,
            None,
            actor.to_core_actor(),
        )
        .await?;
    }

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn make_slug_normalizes_and_falls_back_cleanly() {
        assert_eq!(make_slug("My Team Workspace!"), "my-team-workspace");
        assert_eq!(make_slug("  ---Alpha 42---  "), "alpha-42");
        assert_eq!(make_slug("Основной workspace"), "workspace");
        assert_eq!(make_slug("Кириллица!!!"), "workspace");
        let long = "a".repeat(100);
        assert_eq!(make_slug(&long).len(), 64);
    }

    #[test]
    fn admin_vs_owner_guards_deny_with_403_and_structured_audit_payload() {
        let resource_id = Uuid::new_v4();

        // Admin не может повысить до Owner, понизить Owner, удалить Owner или пригласить Owner.
        let promote = check_owner_role_change_guard(Role::Admin, Role::Member, Role::Owner)
            .expect("admin cannot promote to owner");
        assert_eq!(promote.reason, "cannot_assign_owner_role");
        assert_eq!(AppError::forbidden(promote.message).status.as_u16(), 403);
        let promote_payload = owner_denial_payload(
            Action::MemberUpdateRole,
            "membership",
            resource_id,
            promote.reason,
            Role::Admin,
        );
        assert_eq!(promote_payload["action"], "member.update_role");
        assert_eq!(promote_payload["reason"], "cannot_assign_owner_role");
        assert_eq!(promote_payload["role"], "admin");

        let demote = check_owner_role_change_guard(Role::Admin, Role::Owner, Role::Admin)
            .expect("admin cannot demote owner");
        assert_eq!(demote.reason, "cannot_modify_owner_role");
        assert_eq!(AppError::forbidden(demote.message).status.as_u16(), 403);

        let remove =
            check_owner_removal_guard(Role::Admin, Role::Owner).expect("admin cannot remove owner");
        assert_eq!(remove.reason, "cannot_remove_owner");
        assert_eq!(AppError::forbidden(remove.message).status.as_u16(), 403);

        let invite =
            check_owner_invite_guard(Role::Admin, Role::Owner).expect("admin cannot invite owner");
        assert_eq!(invite.reason, "cannot_invite_owner");
        assert_eq!(AppError::forbidden(invite.message).status.as_u16(), 403);
        let invite_payload = owner_denial_payload(
            Action::MemberInvite,
            "invite",
            resource_id,
            invite.reason,
            Role::Admin,
        );
        assert_eq!(invite_payload["action"], "member.invite");
        assert_eq!(invite_payload["resource_type"], "invite");
        assert_eq!(invite_payload["reason"], "cannot_invite_owner");

        // Owner проходит все проверки; Admin может управлять non-owner ролями.
        assert!(check_owner_role_change_guard(Role::Owner, Role::Member, Role::Owner).is_none());
        assert!(check_owner_role_change_guard(Role::Owner, Role::Owner, Role::Admin).is_none());
        assert!(check_owner_role_change_guard(Role::Admin, Role::Member, Role::Admin).is_none());
        assert!(check_owner_removal_guard(Role::Owner, Role::Owner).is_none());
        assert!(check_owner_removal_guard(Role::Admin, Role::Member).is_none());
        assert!(check_owner_invite_guard(Role::Owner, Role::Owner).is_none());
        assert!(check_owner_invite_guard(Role::Admin, Role::Member).is_none());
    }
}
