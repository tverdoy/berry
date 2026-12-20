//! Доменные модели идентификации, tenancy и аутентифицированного субъекта (`AuthActor`).

use std::fmt;

use berry_core::{Actor, Result};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use sqlx::FromRow;
use uuid::Uuid;

use crate::roles::{ProjectVisibility, Role};

/// Запись пользователя в таблице `users`.
///
/// Поле `password_hash` исключено из сериализации и скрывается в `Debug`.
#[derive(Clone, PartialEq, Eq, Serialize, Deserialize, FromRow)]
pub struct User {
    pub id: Uuid,
    pub username: String,
    #[serde(skip_serializing)]
    pub password_hash: String,
    pub is_active: bool,
    pub is_superadmin: bool,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

impl fmt::Debug for User {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("User")
            .field("id", &self.id)
            .field("username", &self.username)
            .field("password_hash", &"[REDACTED]")
            .field("is_active", &self.is_active)
            .field("is_superadmin", &self.is_superadmin)
            .field("created_at", &self.created_at)
            .field("updated_at", &self.updated_at)
            .finish()
    }
}

/// Рабочее пространство (`workspaces`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, FromRow)]
pub struct Workspace {
    pub id: Uuid,
    pub name: String,
    pub slug: String,
    pub created_by: Option<Uuid>,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

/// Рабочее пространство вместе с ролью текущего участника.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct WorkspaceWithRole {
    pub workspace: Workspace,
    pub role: Role,
}

/// Членство пользователя в workspace (`memberships`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, FromRow)]
pub struct Membership {
    pub id: Uuid,
    pub workspace_id: Uuid,
    pub user_id: Uuid,
    pub role: String,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

impl Membership {
    /// Преобразует строковую колонку `role` в типизированный [`Role`].
    pub fn parsed_role(&self) -> Result<Role> {
        self.role.parse()
    }
}

/// Участник workspace с данными пользователя (для списков и ответов API).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, FromRow)]
pub struct MemberWithUser {
    pub membership_id: Uuid,
    pub workspace_id: Uuid,
    pub user_id: Uuid,
    pub username: String,
    pub role: String,
    pub is_active: bool,
    pub joined_at: DateTime<Utc>,
}

/// Проект внутри workspace (`projects`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, FromRow)]
pub struct Project {
    pub id: Uuid,
    pub workspace_id: Uuid,
    pub name: String,
    pub visibility: String,
    pub allow_member_acceptance: bool,
    pub created_by: Option<Uuid>,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

impl Project {
    /// Возвращает типизированную видимость проекта.
    pub fn parsed_visibility(&self) -> Result<ProjectVisibility> {
        self.visibility.parse()
    }

    /// Возвращает `true`, если проект имеет ограниченную видимость `restricted`.
    pub fn is_restricted(&self) -> bool {
        self.visibility == ProjectVisibility::Restricted.as_str()
    }
}

/// Явное право доступа участника к закрытому проекту (`project_members`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, FromRow)]
pub struct ProjectMember {
    pub project_id: Uuid,
    pub user_id: Uuid,
    pub created_at: DateTime<Utc>,
}

/// Запись участника проекта с именем пользователя.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, FromRow)]
pub struct ProjectMemberWithUser {
    pub project_id: Uuid,
    pub user_id: Uuid,
    pub username: String,
    pub added_at: DateTime<Utc>,
}

/// Серверная браузерная сессия (`sessions`).
///
/// Хеш токена и CSRF-токен скрыты в `Debug` и не сериализуются по умолчанию.
#[derive(Clone, PartialEq, Eq, Serialize, Deserialize, FromRow)]
pub struct SessionRecord {
    pub id: Uuid,
    pub user_id: Uuid,
    #[serde(skip_serializing)]
    pub token_hash: String,
    #[serde(skip_serializing)]
    pub csrf_token: String,
    pub ip_address: Option<String>,
    pub user_agent: Option<String>,
    pub created_at: DateTime<Utc>,
    pub last_seen_at: DateTime<Utc>,
    pub expires_at: DateTime<Utc>,
    pub revoked_at: Option<DateTime<Utc>>,
}

impl fmt::Debug for SessionRecord {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("SessionRecord")
            .field("id", &self.id)
            .field("user_id", &self.user_id)
            .field("token_hash", &"[REDACTED]")
            .field("csrf_token", &"[REDACTED]")
            .field("ip_address", &self.ip_address)
            .field("user_agent", &self.user_agent)
            .field("created_at", &self.created_at)
            .field("last_seen_at", &self.last_seen_at)
            .field("expires_at", &self.expires_at)
            .field("revoked_at", &self.revoked_at)
            .finish()
    }
}

/// Активная сессия участника workspace с именем пользователя (для административного списка).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, FromRow)]
pub struct WorkspaceSessionRecord {
    pub id: Uuid,
    pub user_id: Uuid,
    pub username: String,
    pub ip_address: Option<String>,
    pub user_agent: Option<String>,
    pub created_at: DateTime<Utc>,
    pub last_seen_at: DateTime<Utc>,
    pub expires_at: DateTime<Utc>,
}

/// Вычисляемый статус одноразового приглашения.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum InviteStatus {
    Pending,
    Used,
    Revoked,
    Expired,
}

impl InviteStatus {
    /// Строковое представление статуса приглашения.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Pending => "pending",
            Self::Used => "used",
            Self::Revoked => "revoked",
            Self::Expired => "expired",
        }
    }
}

impl fmt::Display for InviteStatus {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

/// Приглашение в workspace (`invites`).
#[derive(Clone, PartialEq, Eq, Serialize, Deserialize, FromRow)]
pub struct InviteRecord {
    pub id: Uuid,
    pub workspace_id: Uuid,
    pub role: String,
    #[serde(skip_serializing)]
    pub token_hash: String,
    pub created_by: Option<Uuid>,
    pub created_at: DateTime<Utc>,
    pub expires_at: DateTime<Utc>,
    pub used_at: Option<DateTime<Utc>>,
    pub used_by: Option<Uuid>,
    pub revoked_at: Option<DateTime<Utc>>,
}

impl InviteRecord {
    /// Вычисляет статус приглашения на заданный момент времени.
    pub fn status_at(&self, now: DateTime<Utc>) -> InviteStatus {
        if self.used_at.is_some() {
            InviteStatus::Used
        } else if self.revoked_at.is_some() {
            InviteStatus::Revoked
        } else if self.expires_at <= now {
            InviteStatus::Expired
        } else {
            InviteStatus::Pending
        }
    }

    /// Вычисляет текущий статус приглашения.
    pub fn status(&self) -> InviteStatus {
        self.status_at(Utc::now())
    }
}

impl fmt::Debug for InviteRecord {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("InviteRecord")
            .field("id", &self.id)
            .field("workspace_id", &self.workspace_id)
            .field("role", &self.role)
            .field("token_hash", &"[REDACTED]")
            .field("created_by", &self.created_by)
            .field("created_at", &self.created_at)
            .field("expires_at", &self.expires_at)
            .field("used_at", &self.used_at)
            .field("used_by", &self.used_by)
            .field("revoked_at", &self.revoked_at)
            .finish()
    }
}

/// Публичные метаданные приглашения для экрана регистрации.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PublicInviteInfo {
    pub workspace_name: String,
    pub role: String,
    pub expires_at: DateTime<Utc>,
    pub status: InviteStatus,
}

/// Запись Personal Access Token (`personal_access_tokens`).
#[derive(Clone, PartialEq, Eq, Serialize, Deserialize, FromRow)]
pub struct PatRecord {
    pub id: Uuid,
    pub user_id: Uuid,
    pub name: String,
    #[serde(skip_serializing)]
    pub token_hash: String,
    pub scopes: Vec<String>,
    pub created_at: DateTime<Utc>,
    pub expires_at: Option<DateTime<Utc>>,
    pub revoked_at: Option<DateTime<Utc>>,
    pub last_used_at: Option<DateTime<Utc>>,
}

impl fmt::Debug for PatRecord {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("PatRecord")
            .field("id", &self.id)
            .field("user_id", &self.user_id)
            .field("name", &self.name)
            .field("token_hash", &"[REDACTED]")
            .field("scopes", &self.scopes)
            .field("created_at", &self.created_at)
            .field("expires_at", &self.expires_at)
            .field("revoked_at", &self.revoked_at)
            .field("last_used_at", &self.last_used_at)
            .finish()
    }
}

/// Аутентифицированный субъект HTTP-запроса (cookie-сессия или PAT).
#[derive(Clone, PartialEq, Eq)]
pub struct AuthActor {
    pub user_id: Uuid,
    pub username: String,
    pub is_superadmin: bool,
    pub session_id: Option<Uuid>,
    pub csrf_token: Option<String>,
    pub token_id: Option<Uuid>,
    pub token_scopes: Option<Vec<String>>,
}

impl AuthActor {
    /// Возвращает `true`, если субъект аутентифицирован через Personal Access Token.
    pub fn is_token(&self) -> bool {
        self.token_scopes.is_some()
    }

    /// Преобразует субъекта в базовый [`berry_core::Actor`] для журнала событий и контекста.
    pub fn to_core_actor(&self) -> Actor {
        Actor::user(self.user_id.to_string())
    }
}

impl fmt::Debug for AuthActor {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("AuthActor")
            .field("user_id", &self.user_id)
            .field("username", &self.username)
            .field("is_superadmin", &self.is_superadmin)
            .field("session_id", &self.session_id)
            .field(
                "csrf_token",
                &self.csrf_token.as_ref().map(|_| "[REDACTED]"),
            )
            .field("token_id", &self.token_id)
            .field("token_scopes", &self.token_scopes)
            .finish()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use berry_core::ActorType;
    use chrono::Duration;

    #[test]
    fn auth_actor_token_detection_core_actor_and_debug_redaction() {
        let uid = Uuid::new_v4();
        let sess_actor = AuthActor {
            user_id: uid,
            username: "alice".to_string(),
            is_superadmin: true,
            session_id: Some(Uuid::new_v4()),
            csrf_token: Some("super-secret-csrf".to_string()),
            token_id: None,
            token_scopes: None,
        };
        assert!(!sess_actor.is_token());
        let core = sess_actor.to_core_actor();
        assert_eq!(core.actor_type, ActorType::User);
        assert_eq!(core.id, uid.to_string());
        let dbg = format!("{sess_actor:?}");
        assert!(!dbg.contains("super-secret-csrf"));
        assert!(dbg.contains("[REDACTED]"));

        let pat_actor = AuthActor {
            user_id: uid,
            username: "alice".to_string(),
            is_superadmin: false,
            session_id: None,
            csrf_token: None,
            token_id: Some(Uuid::new_v4()),
            token_scopes: Some(vec!["workspaces:read".to_string()]),
        };
        assert!(pat_actor.is_token());
    }

    #[test]
    fn invite_status_transitions() {
        let now = Utc::now();
        let mut invite = InviteRecord {
            id: Uuid::new_v4(),
            workspace_id: Uuid::new_v4(),
            role: "member".to_string(),
            token_hash: "secret-token-hash".to_string(),
            created_by: None,
            created_at: now - Duration::hours(1),
            expires_at: now + Duration::hours(1),
            used_at: None,
            used_by: None,
            revoked_at: None,
        };
        assert_eq!(invite.status_at(now), InviteStatus::Pending);
        assert!(!format!("{invite:?}").contains("secret-token-hash"));

        invite.expires_at = now - Duration::seconds(1);
        assert_eq!(invite.status_at(now), InviteStatus::Expired);

        invite.revoked_at = Some(now);
        assert_eq!(invite.status_at(now), InviteStatus::Revoked);

        invite.used_at = Some(now);
        assert_eq!(invite.status_at(now), InviteStatus::Used);
    }
}
