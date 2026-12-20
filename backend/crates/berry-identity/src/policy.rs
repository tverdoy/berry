//! Policy-слой RBAC, области прав PAT, `restricted`-проекты, область событий,
//! расчёт получателей уведомлений и проверка CSRF.

use std::collections::{BTreeSet, HashSet};
use std::fmt;
use std::str::FromStr;

use berry_core::{AppError, Result};
use berry_events::EventScope;
use chrono::Utc;
use serde::{Deserialize, Serialize};
use serde_json::json;
use sqlx::{PgConnection, PgPool};
use uuid::Uuid;

use crate::events::{IDENTITY_ACCESS_DENIED, publish_audit_for_project};
use crate::models::{AuthActor, Membership, Project};
use crate::roles::{ProjectVisibility, Role};
use crate::secrets::constant_time_eq;

/// Все RBAC-действия платформы `berry` (полный паритет с `app/identity/policy.py`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum Action {
    #[serde(rename = "workspace.read")]
    WorkspaceRead,
    #[serde(rename = "workspace.create")]
    WorkspaceCreate,
    #[serde(rename = "workspace.update")]
    WorkspaceUpdate,
    #[serde(rename = "workspace.delete")]
    WorkspaceDelete,
    #[serde(rename = "member.read")]
    MemberRead,
    #[serde(rename = "member.invite")]
    MemberInvite,
    #[serde(rename = "member.update_role")]
    MemberUpdateRole,
    #[serde(rename = "member.remove")]
    MemberRemove,
    #[serde(rename = "session.read")]
    SessionRead,
    #[serde(rename = "session.revoke")]
    SessionRevoke,
    #[serde(rename = "project.read")]
    ProjectRead,
    #[serde(rename = "project.create")]
    ProjectCreate,
    #[serde(rename = "project.update")]
    ProjectUpdate,
    #[serde(rename = "project.delete")]
    ProjectDelete,
    #[serde(rename = "project_member.manage")]
    ProjectMemberManage,
    #[serde(rename = "task.create")]
    TaskCreate,
    #[serde(rename = "events.read")]
    EventsRead,
    #[serde(rename = "provider.read")]
    ProviderRead,
    #[serde(rename = "provider.manage")]
    ProviderManage,
    #[serde(rename = "agent_session.read")]
    AgentSessionRead,
    #[serde(rename = "agent_session.write")]
    AgentSessionWrite,
    #[serde(rename = "tool.read")]
    ToolRead,
    #[serde(rename = "tool.manage")]
    ToolManage,
    #[serde(rename = "approval.read")]
    ApprovalRead,
    #[serde(rename = "approval.decide")]
    ApprovalDecide,
    #[serde(rename = "approval.decide_tool")]
    ApprovalDecideTool,
    #[serde(rename = "approval.decide_plan")]
    ApprovalDecidePlan,
    #[serde(rename = "approval.decide_acceptance")]
    ApprovalDecideAcceptance,
    #[serde(rename = "repository.read")]
    RepositoryRead,
    #[serde(rename = "repository.manage")]
    RepositoryManage,
    #[serde(rename = "mcp.read")]
    McpRead,
    #[serde(rename = "mcp.manage")]
    McpManage,
    #[serde(rename = "environment.read")]
    EnvironmentRead,
    #[serde(rename = "environment.manage")]
    EnvironmentManage,
    #[serde(rename = "task.read")]
    TaskRead,
    #[serde(rename = "task.write")]
    TaskWrite,
    #[serde(rename = "question.read")]
    QuestionRead,
    #[serde(rename = "question.answer")]
    QuestionAnswer,
    #[serde(rename = "role.read")]
    RoleRead,
    #[serde(rename = "role.manage")]
    RoleManage,
    #[serde(rename = "artifact.read")]
    ArtifactRead,
    #[serde(rename = "artifact.write")]
    ArtifactWrite,
    #[serde(rename = "notification.read")]
    NotificationRead,
    #[serde(rename = "notification.write")]
    NotificationWrite,
    #[serde(rename = "workflow.read")]
    WorkflowRead,
    #[serde(rename = "workflow.write")]
    WorkflowWrite,
    #[serde(rename = "workflow.budget_uncap")]
    WorkflowBudgetUncap,
    #[serde(rename = "coo.read")]
    CooRead,
    #[serde(rename = "coo.run")]
    CooRun,
    #[serde(rename = "imp.read")]
    ImpRead,
    #[serde(rename = "imp.triage")]
    ImpTriage,
    #[serde(rename = "surface.read")]
    SurfaceRead,
    #[serde(rename = "diagnostics.read")]
    DiagnosticsRead,
    #[serde(rename = "admin.user_manage")]
    AdminUserManage,
}

impl Action {
    /// Полный перечень всех 54 RBAC-действий.
    pub const ALL: [Self; 54] = [
        Self::WorkspaceRead,
        Self::WorkspaceCreate,
        Self::WorkspaceUpdate,
        Self::WorkspaceDelete,
        Self::MemberRead,
        Self::MemberInvite,
        Self::MemberUpdateRole,
        Self::MemberRemove,
        Self::SessionRead,
        Self::SessionRevoke,
        Self::ProjectRead,
        Self::ProjectCreate,
        Self::ProjectUpdate,
        Self::ProjectDelete,
        Self::ProjectMemberManage,
        Self::TaskCreate,
        Self::EventsRead,
        Self::ProviderRead,
        Self::ProviderManage,
        Self::AgentSessionRead,
        Self::AgentSessionWrite,
        Self::ToolRead,
        Self::ToolManage,
        Self::ApprovalRead,
        Self::ApprovalDecide,
        Self::ApprovalDecideTool,
        Self::ApprovalDecidePlan,
        Self::ApprovalDecideAcceptance,
        Self::RepositoryRead,
        Self::RepositoryManage,
        Self::McpRead,
        Self::McpManage,
        Self::EnvironmentRead,
        Self::EnvironmentManage,
        Self::TaskRead,
        Self::TaskWrite,
        Self::QuestionRead,
        Self::QuestionAnswer,
        Self::RoleRead,
        Self::RoleManage,
        Self::ArtifactRead,
        Self::ArtifactWrite,
        Self::NotificationRead,
        Self::NotificationWrite,
        Self::WorkflowRead,
        Self::WorkflowWrite,
        Self::WorkflowBudgetUncap,
        Self::CooRead,
        Self::CooRun,
        Self::ImpRead,
        Self::ImpTriage,
        Self::SurfaceRead,
        Self::DiagnosticsRead,
        Self::AdminUserManage,
    ];

    /// Каноническое строковое имя действия.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::WorkspaceRead => "workspace.read",
            Self::WorkspaceCreate => "workspace.create",
            Self::WorkspaceUpdate => "workspace.update",
            Self::WorkspaceDelete => "workspace.delete",
            Self::MemberRead => "member.read",
            Self::MemberInvite => "member.invite",
            Self::MemberUpdateRole => "member.update_role",
            Self::MemberRemove => "member.remove",
            Self::SessionRead => "session.read",
            Self::SessionRevoke => "session.revoke",
            Self::ProjectRead => "project.read",
            Self::ProjectCreate => "project.create",
            Self::ProjectUpdate => "project.update",
            Self::ProjectDelete => "project.delete",
            Self::ProjectMemberManage => "project_member.manage",
            Self::TaskCreate => "task.create",
            Self::EventsRead => "events.read",
            Self::ProviderRead => "provider.read",
            Self::ProviderManage => "provider.manage",
            Self::AgentSessionRead => "agent_session.read",
            Self::AgentSessionWrite => "agent_session.write",
            Self::ToolRead => "tool.read",
            Self::ToolManage => "tool.manage",
            Self::ApprovalRead => "approval.read",
            Self::ApprovalDecide => "approval.decide",
            Self::ApprovalDecideTool => "approval.decide_tool",
            Self::ApprovalDecidePlan => "approval.decide_plan",
            Self::ApprovalDecideAcceptance => "approval.decide_acceptance",
            Self::RepositoryRead => "repository.read",
            Self::RepositoryManage => "repository.manage",
            Self::McpRead => "mcp.read",
            Self::McpManage => "mcp.manage",
            Self::EnvironmentRead => "environment.read",
            Self::EnvironmentManage => "environment.manage",
            Self::TaskRead => "task.read",
            Self::TaskWrite => "task.write",
            Self::QuestionRead => "question.read",
            Self::QuestionAnswer => "question.answer",
            Self::RoleRead => "role.read",
            Self::RoleManage => "role.manage",
            Self::ArtifactRead => "artifact.read",
            Self::ArtifactWrite => "artifact.write",
            Self::NotificationRead => "notification.read",
            Self::NotificationWrite => "notification.write",
            Self::WorkflowRead => "workflow.read",
            Self::WorkflowWrite => "workflow.write",
            Self::WorkflowBudgetUncap => "workflow.budget_uncap",
            Self::CooRead => "coo.read",
            Self::CooRun => "coo.run",
            Self::ImpRead => "imp.read",
            Self::ImpTriage => "imp.triage",
            Self::SurfaceRead => "surface.read",
            Self::DiagnosticsRead => "diagnostics.read",
            Self::AdminUserManage => "admin.user_manage",
        }
    }

    /// Область прав Personal Access Token, требуемая для данного действия.
    pub const fn required_scope(self) -> &'static str {
        match self {
            Self::WorkspaceRead => "workspaces:read",
            Self::WorkspaceCreate | Self::WorkspaceUpdate | Self::WorkspaceDelete => {
                "workspaces:write"
            }
            Self::MemberRead => "members:read",
            Self::MemberInvite | Self::MemberUpdateRole | Self::MemberRemove => "members:write",
            Self::SessionRead => "sessions:read",
            Self::SessionRevoke => "sessions:write",
            Self::ProjectRead => "projects:read",
            Self::ProjectCreate
            | Self::ProjectUpdate
            | Self::ProjectDelete
            | Self::ProjectMemberManage => "projects:write",
            Self::TaskRead => "tasks:read",
            Self::TaskCreate | Self::TaskWrite => "tasks:write",
            Self::EventsRead => "events:read",
            Self::ProviderRead => "providers:read",
            Self::ProviderManage => "providers:write",
            Self::AgentSessionRead => "agent_sessions:read",
            Self::AgentSessionWrite => "agent_sessions:write",
            Self::ToolRead => "tools:read",
            Self::ToolManage => "tools:write",
            Self::ApprovalRead => "approvals:read",
            Self::ApprovalDecide
            | Self::ApprovalDecideTool
            | Self::ApprovalDecidePlan
            | Self::ApprovalDecideAcceptance => "approvals:write",
            Self::RepositoryRead => "repositories:read",
            Self::RepositoryManage => "repositories:write",
            Self::McpRead => "mcp:read",
            Self::McpManage => "mcp:write",
            Self::EnvironmentRead => "environments:read",
            Self::EnvironmentManage => "environments:write",
            Self::QuestionRead => "questions:read",
            Self::QuestionAnswer => "questions:write",
            Self::RoleRead => "roles:read",
            Self::RoleManage => "roles:write",
            Self::ArtifactRead => "artifacts:read",
            Self::ArtifactWrite => "artifacts:write",
            Self::NotificationRead => "notifications:read",
            Self::NotificationWrite => "notifications:write",
            Self::WorkflowRead => "workflows:read",
            Self::WorkflowWrite | Self::WorkflowBudgetUncap => "workflows:write",
            Self::CooRead => "coo:read",
            Self::CooRun => "coo:write",
            Self::ImpRead => "imp:read",
            Self::ImpTriage => "imp:write",
            Self::SurfaceRead => "surfaces:read",
            Self::DiagnosticsRead => "diagnostics:read",
            Self::AdminUserManage => "admin:write",
        }
    }

    /// Проверяет базовую матрицу прав роли (без учёта `allow_member_acceptance` проекта).
    pub const fn allows_role(self, role: Role) -> bool {
        match self {
            // Доступно всем ролям workspace (включая viewer).
            Self::WorkspaceRead
            | Self::WorkspaceCreate
            | Self::MemberRead
            | Self::ProjectRead
            | Self::EventsRead
            | Self::ProviderRead
            | Self::AgentSessionRead
            | Self::ToolRead
            | Self::ApprovalRead
            | Self::RepositoryRead
            | Self::McpRead
            | Self::EnvironmentRead
            | Self::TaskRead
            | Self::QuestionRead
            | Self::RoleRead
            | Self::ArtifactRead
            | Self::NotificationRead
            | Self::NotificationWrite
            | Self::WorkflowRead
            | Self::CooRead
            | Self::ImpRead
            | Self::SurfaceRead => true,

            // Рабочие операции: owner, admin, member.
            Self::TaskCreate
            | Self::AgentSessionWrite
            | Self::TaskWrite
            | Self::QuestionAnswer
            | Self::ArtifactWrite
            | Self::WorkflowWrite => matches!(role, Role::Owner | Role::Admin | Role::Member),

            // Управляющие операции: owner, admin.
            Self::WorkspaceUpdate
            | Self::MemberInvite
            | Self::MemberUpdateRole
            | Self::MemberRemove
            | Self::SessionRead
            | Self::SessionRevoke
            | Self::ProjectCreate
            | Self::ProjectUpdate
            | Self::ProjectDelete
            | Self::ProjectMemberManage
            | Self::ProviderManage
            | Self::ToolManage
            | Self::ApprovalDecide
            | Self::ApprovalDecideTool
            | Self::ApprovalDecidePlan
            | Self::ApprovalDecideAcceptance
            | Self::RepositoryManage
            | Self::McpManage
            | Self::EnvironmentManage
            | Self::RoleManage
            | Self::WorkflowBudgetUncap
            | Self::CooRun
            | Self::ImpTriage => matches!(role, Role::Owner | Role::Admin),

            // Исключительно владелец workspace.
            Self::WorkspaceDelete => matches!(role, Role::Owner),

            // Системные действия суперадминистратора: через обычную роль workspace не выдаются.
            Self::DiagnosticsRead | Self::AdminUserManage => false,
        }
    }

    /// Разбирает строковое имя действия.
    pub fn parse(value: &str) -> Option<Self> {
        match value {
            "workspace.read" => Some(Self::WorkspaceRead),
            "workspace.create" => Some(Self::WorkspaceCreate),
            "workspace.update" => Some(Self::WorkspaceUpdate),
            "workspace.delete" => Some(Self::WorkspaceDelete),
            "member.read" => Some(Self::MemberRead),
            "member.invite" => Some(Self::MemberInvite),
            "member.update_role" => Some(Self::MemberUpdateRole),
            "member.remove" => Some(Self::MemberRemove),
            "session.read" => Some(Self::SessionRead),
            "session.revoke" => Some(Self::SessionRevoke),
            "project.read" => Some(Self::ProjectRead),
            "project.create" => Some(Self::ProjectCreate),
            "project.update" => Some(Self::ProjectUpdate),
            "project.delete" => Some(Self::ProjectDelete),
            "project_member.manage" => Some(Self::ProjectMemberManage),
            "task.create" => Some(Self::TaskCreate),
            "events.read" => Some(Self::EventsRead),
            "provider.read" => Some(Self::ProviderRead),
            "provider.manage" => Some(Self::ProviderManage),
            "agent_session.read" => Some(Self::AgentSessionRead),
            "agent_session.write" => Some(Self::AgentSessionWrite),
            "tool.read" => Some(Self::ToolRead),
            "tool.manage" => Some(Self::ToolManage),
            "approval.read" => Some(Self::ApprovalRead),
            "approval.decide" => Some(Self::ApprovalDecide),
            "approval.decide_tool" => Some(Self::ApprovalDecideTool),
            "approval.decide_plan" => Some(Self::ApprovalDecidePlan),
            "approval.decide_acceptance" => Some(Self::ApprovalDecideAcceptance),
            "repository.read" => Some(Self::RepositoryRead),
            "repository.manage" => Some(Self::RepositoryManage),
            "mcp.read" => Some(Self::McpRead),
            "mcp.manage" => Some(Self::McpManage),
            "environment.read" => Some(Self::EnvironmentRead),
            "environment.manage" => Some(Self::EnvironmentManage),
            "task.read" => Some(Self::TaskRead),
            "task.write" => Some(Self::TaskWrite),
            "question.read" => Some(Self::QuestionRead),
            "question.answer" => Some(Self::QuestionAnswer),
            "role.read" => Some(Self::RoleRead),
            "role.manage" => Some(Self::RoleManage),
            "artifact.read" => Some(Self::ArtifactRead),
            "artifact.write" => Some(Self::ArtifactWrite),
            "notification.read" => Some(Self::NotificationRead),
            "notification.write" => Some(Self::NotificationWrite),
            "workflow.read" => Some(Self::WorkflowRead),
            "workflow.write" => Some(Self::WorkflowWrite),
            "workflow.budget_uncap" => Some(Self::WorkflowBudgetUncap),
            "coo.read" => Some(Self::CooRead),
            "coo.run" => Some(Self::CooRun),
            "imp.read" => Some(Self::ImpRead),
            "imp.triage" => Some(Self::ImpTriage),
            "surface.read" => Some(Self::SurfaceRead),
            "diagnostics.read" => Some(Self::DiagnosticsRead),
            "admin.user_manage" => Some(Self::AdminUserManage),
            _ => None,
        }
    }
}

impl fmt::Display for Action {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for Action {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        Self::parse(s)
            .ok_or_else(|| AppError::validation(format!("Неизвестное действие политики: {s}")))
    }
}

/// Все допустимые области прав Personal Access Token (42 уникальных скоупа, отсортированы).
pub const ALL_TOKEN_SCOPES: &[&str] = &[
    "admin:write",
    "agent_sessions:read",
    "agent_sessions:write",
    "approvals:read",
    "approvals:write",
    "artifacts:read",
    "artifacts:write",
    "coo:read",
    "coo:write",
    "diagnostics:read",
    "environments:read",
    "environments:write",
    "events:read",
    "imp:read",
    "imp:write",
    "mcp:read",
    "mcp:write",
    "members:read",
    "members:write",
    "notifications:read",
    "notifications:write",
    "projects:read",
    "projects:write",
    "providers:read",
    "providers:write",
    "questions:read",
    "questions:write",
    "repositories:read",
    "repositories:write",
    "roles:read",
    "roles:write",
    "sessions:read",
    "sessions:write",
    "surfaces:read",
    "tasks:read",
    "tasks:write",
    "tools:read",
    "tools:write",
    "workflows:read",
    "workflows:write",
    "workspaces:read",
    "workspaces:write",
];

/// Проверяет, входит ли строка в белый список допустимых областей PAT.
pub fn is_valid_scope(scope: &str) -> bool {
    ALL_TOKEN_SCOPES.binary_search(&scope).is_ok()
}

/// Валидирует, дедуплицирует и сортирует список областей PAT.
pub fn validate_token_scopes(scopes: &[String]) -> Result<Vec<String>> {
    let mut unknown = BTreeSet::new();
    let mut valid = BTreeSet::new();
    for scope in scopes {
        if is_valid_scope(scope) {
            valid.insert(scope.clone());
        } else {
            unknown.insert(scope.clone());
        }
    }
    if !unknown.is_empty() {
        let unknown_list: Vec<String> = unknown.into_iter().collect();
        return Err(AppError::validation(format!(
            "Неизвестные области прав: {}",
            unknown_list.join(", ")
        ))
        .with_details(json!({
            "unknown_scopes": unknown_list,
            "allowed": ALL_TOKEN_SCOPES,
        })));
    }
    Ok(valid.into_iter().collect())
}

/// Проверяет, разрешает ли базовая матрица прав действие для роли.
pub const fn role_allows(role: Role, action: Action) -> bool {
    action.allows_role(role)
}

/// Проверяет, разрешает ли набор областей PAT выполнение действия.
///
/// Для браузерной сессии (`scopes == None`) всегда возвращает `true`.
pub fn scope_allows(scopes: Option<&[String]>, action: Action) -> bool {
    match scopes {
        None => true,
        Some(list) => {
            let required = action.required_scope();
            list.iter().any(|s| s == required)
        }
    }
}

/// Подтверждение успешной авторизации субъекта на действие в workspace (и опциональном проекте).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AuthorizationDecision {
    pub workspace_id: Uuid,
    pub project_id: Option<Uuid>,
    pub role: Role,
}

/// Проверяет CSRF-токен для изменяющих запросов cookie-сессий.
///
/// Для запросов с PAT проверка пропускается (браузер не отправляет Bearer автоматически).
pub fn verify_csrf(actor: &AuthActor, header_token: Option<&str>) -> Result<()> {
    if actor.is_token() {
        return Ok(());
    }
    let Some(provided) = header_token.filter(|t| !t.is_empty()) else {
        return Err(AppError::forbidden("Недействительный CSRF-токен"));
    };
    let Some(expected) = actor.csrf_token.as_deref().filter(|t| !t.is_empty()) else {
        return Err(AppError::forbidden("Недействительный CSRF-токен"));
    };
    if !constant_time_eq(provided, expected) {
        return Err(AppError::forbidden("Недействительный CSRF-токен"));
    }
    Ok(())
}

/// Внутренняя загрузка членства пользователя в workspace.
pub(crate) async fn fetch_membership(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    user_id: Uuid,
) -> Result<Option<Membership>> {
    let row: Option<Membership> = sqlx::query_as(
        "SELECT id, workspace_id, user_id, role, created_at, updated_at \
         FROM memberships \
         WHERE workspace_id = $1 AND user_id = $2",
    )
    .bind(workspace_id)
    .bind(user_id)
    .fetch_optional(&mut *conn)
    .await?;
    Ok(row)
}

/// Внутренняя проверка доступности проекта субъекту с учётом `visibility = 'restricted'`.
pub(crate) async fn fetch_project_for_actor(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    user_id: Uuid,
    role: Role,
) -> Result<Option<Project>> {
    let project: Option<Project> = sqlx::query_as(
        "SELECT id, workspace_id, name, visibility, allow_member_acceptance, \
                created_by, created_at, updated_at \
         FROM projects \
         WHERE id = $1 AND workspace_id = $2",
    )
    .bind(project_id)
    .bind(workspace_id)
    .fetch_optional(&mut *conn)
    .await?;

    let Some(project) = project else {
        return Ok(None);
    };

    if !project.is_restricted() || role.is_manager() {
        return Ok(Some(project));
    }

    let granted: Option<(Uuid,)> = sqlx::query_as(
        "SELECT project_id FROM project_members WHERE project_id = $1 AND user_id = $2",
    )
    .bind(project_id)
    .bind(user_id)
    .fetch_optional(&mut *conn)
    .await?;

    Ok(granted.map(|_| project))
}

struct DenyAudit<'a> {
    action: Action,
    resource_type: &'a str,
    resource_id: Option<Uuid>,
    reason: &'a str,
    workspace_id: Option<Uuid>,
    project_id: Option<Uuid>,
    role: Option<Role>,
}

fn deny_audit_payload(audit: &DenyAudit<'_>) -> serde_json::Value {
    json!({
        "action": audit.action.as_str(),
        "resource_type": audit.resource_type,
        "resource_id": audit.resource_id.map(|id| id.to_string()),
        "reason": audit.reason,
        "role": audit.role.map(Role::as_str),
    })
}

#[cfg(test)]
fn build_deny_audit_input(actor: &AuthActor, audit: &DenyAudit<'_>) -> berry_events::PublishInput {
    crate::events::build_publish_input(
        IDENTITY_ACCESS_DENIED,
        crate::events::audit_key(IDENTITY_ACCESS_DENIED),
        deny_audit_payload(audit),
        audit.workspace_id,
        audit.project_id,
        actor.to_core_actor(),
    )
}

async fn deny_audited(
    pool: &PgPool,
    actor: &AuthActor,
    audit: DenyAudit<'_>,
    error: AppError,
) -> AppError {
    publish_audit_for_project(
        pool,
        IDENTITY_ACCESS_DENIED,
        deny_audit_payload(&audit),
        audit.workspace_id,
        audit.project_id,
        actor.to_core_actor(),
    )
    .await;
    error
}

/// Внутренняя авторизация, возвращающая и [`AuthorizationDecision`], и загруженный [`Project`].
pub(crate) async fn authorize_with_project(
    pool: &PgPool,
    conn: &mut PgConnection,
    actor: &AuthActor,
    workspace_id: Uuid,
    action: Action,
    project_id: Option<Uuid>,
) -> Result<(AuthorizationDecision, Option<Project>)> {
    let membership = fetch_membership(conn, workspace_id, actor.user_id).await?;
    let Some(membership) = membership else {
        return Err(deny_audited(
            pool,
            actor,
            DenyAudit {
                action,
                resource_type: "workspace",
                resource_id: Some(workspace_id),
                reason: "not_a_member",
                workspace_id: None,
                project_id: None,
                role: None,
            },
            AppError::not_found("Workspace не найден"),
        )
        .await);
    };

    let role = membership.parsed_role()?;
    let mut resolved_project: Option<Project> = None;

    if let Some(pid) = project_id {
        let project = fetch_project_for_actor(conn, workspace_id, pid, actor.user_id, role).await?;
        let Some(project) = project else {
            return Err(deny_audited(
                pool,
                actor,
                DenyAudit {
                    action,
                    resource_type: "project",
                    resource_id: Some(pid),
                    reason: "project_not_accessible",
                    workspace_id: Some(workspace_id),
                    project_id: Some(pid),
                    role: Some(role),
                },
                AppError::not_found("Проект не найден"),
            )
            .await);
        };
        resolved_project = Some(project);
    }

    let mut allowed = role_allows(role, action);
    if !allowed
        && action == Action::ApprovalDecideAcceptance
        && role == Role::Member
        && resolved_project
            .as_ref()
            .is_some_and(|p| p.allow_member_acceptance)
    {
        allowed = true;
    }

    let (res_type, res_id) = match project_id {
        Some(pid) => ("project", Some(pid)),
        None => ("workspace", Some(workspace_id)),
    };

    if !allowed {
        return Err(deny_audited(
            pool,
            actor,
            DenyAudit {
                action,
                resource_type: res_type,
                resource_id: res_id,
                reason: "insufficient_role",
                workspace_id: Some(workspace_id),
                project_id,
                role: Some(role),
            },
            AppError::forbidden("Недостаточно прав для действия"),
        )
        .await);
    }

    if !scope_allows(actor.token_scopes.as_deref(), action) {
        return Err(deny_audited(
            pool,
            actor,
            DenyAudit {
                action,
                resource_type: res_type,
                resource_id: res_id,
                reason: "missing_token_scope",
                workspace_id: Some(workspace_id),
                project_id,
                role: Some(role),
            },
            AppError::forbidden("Токен не покрывает область прав действия"),
        )
        .await);
    }

    Ok((
        AuthorizationDecision {
            workspace_id,
            project_id,
            role,
        },
        resolved_project,
    ))
}

/// Проверяет права субъекта на действие в workspace и опциональном проекте.
///
/// - Отсутствие членства в workspace -> HTTP 404 + аудит `identity.access_denied` (`not_a_member`).
/// - Закрытый `restricted`-проект без роли `owner`/`admin` и без записи в `project_members` ->
///   HTTP 404 + аудит `identity.access_denied` (`project_not_accessible`).
/// - Недостаточная роль (с учётом исключения `ApprovalDecideAcceptance` + `allow_member_acceptance`) ->
///   HTTP 403 + аудит `identity.access_denied` (`insufficient_role`).
/// - Отсутствие требуемого скоупа PAT -> HTTP 403 + аудит `identity.access_denied` (`missing_token_scope`).
pub async fn authorize(
    pool: &PgPool,
    conn: &mut PgConnection,
    actor: &AuthActor,
    workspace_id: Uuid,
    action: Action,
    project_id: Option<Uuid>,
) -> Result<AuthorizationDecision> {
    let (decision, _) =
        authorize_with_project(pool, conn, actor, workspace_id, action, project_id).await?;
    Ok(decision)
}

/// Проверяет статус суперадминистратора установки и область PAT (с аудитом отказа).
pub async fn authorize_superadmin(pool: &PgPool, actor: &AuthActor, action: Action) -> Result<()> {
    authorize_superadmin_resource(pool, actor, action, "system", None).await
}

/// Проверяет статус суперадминистратора и область PAT для конкретного системного ресурса.
pub async fn authorize_superadmin_resource(
    pool: &PgPool,
    actor: &AuthActor,
    action: Action,
    resource_type: &str,
    resource_id: Option<Uuid>,
) -> Result<()> {
    if !actor.is_superadmin {
        return Err(deny_audited(
            pool,
            actor,
            DenyAudit {
                action,
                resource_type,
                resource_id,
                reason: "not_superadmin",
                workspace_id: None,
                project_id: None,
                role: None,
            },
            AppError::forbidden("Действие доступно только суперадминистратору установки"),
        )
        .await);
    }
    if !scope_allows(actor.token_scopes.as_deref(), action) {
        return Err(deny_audited(
            pool,
            actor,
            DenyAudit {
                action,
                resource_type,
                resource_id,
                reason: "missing_token_scope",
                workspace_id: None,
                project_id: None,
                role: None,
            },
            AppError::forbidden("Токен не покрывает область прав действия"),
        )
        .await);
    }
    Ok(())
}

/// Проверяет область PAT для глобальных маршрутов вне конкретного workspace (с аудитом отказа).
pub async fn authorize_token_scope(pool: &PgPool, actor: &AuthActor, action: Action) -> Result<()> {
    authorize_token_scope_resource(pool, actor, action, "global", None).await
}

/// Проверяет область PAT для глобальных маршрутов с указанием ресурса для аудита.
pub async fn authorize_token_scope_resource(
    pool: &PgPool,
    actor: &AuthActor,
    action: Action,
    resource_type: &str,
    resource_id: Option<Uuid>,
) -> Result<()> {
    if !scope_allows(actor.token_scopes.as_deref(), action) {
        return Err(deny_audited(
            pool,
            actor,
            DenyAudit {
                action,
                resource_type,
                resource_id,
                reason: "missing_token_scope",
                workspace_id: None,
                project_id: None,
                role: None,
            },
            AppError::forbidden("Токен не покрывает область прав действия"),
        )
        .await);
    }
    Ok(())
}

/// Возвращает идентификаторы проектов workspace, видимых пользователю.
///
/// - Для менеджеров (`owner`/`admin`) возвращает `Ok(None)` — видны все проекты, включая `restricted`.
/// - Для `member`/`viewer` возвращает `Ok(Some(ids))` — открытые проекты + явные гранты `project_members`.
pub async fn visible_project_ids(
    conn: &mut PgConnection,
    user_id: Uuid,
    workspace_id: Uuid,
    role: Role,
) -> Result<Option<Vec<Uuid>>> {
    if role.is_manager() {
        return Ok(None);
    }
    let ids: Vec<Uuid> = sqlx::query_scalar(
        "SELECT id \
         FROM projects \
         WHERE workspace_id = $1 \
           AND (visibility = 'workspace' \
                OR id IN (SELECT project_id FROM project_members WHERE user_id = $2)) \
         ORDER BY name ASC",
    )
    .bind(workspace_id)
    .bind(user_id)
    .fetch_all(&mut *conn)
    .await?;
    Ok(Some(ids))
}

async fn resolve_project_ws(conn: &mut PgConnection, project_id: Uuid) -> Result<Uuid> {
    let ws: Option<Uuid> = sqlx::query_scalar("SELECT workspace_id FROM projects WHERE id = $1")
        .bind(project_id)
        .fetch_optional(&mut *conn)
        .await?;
    ws.ok_or_else(|| AppError::not_found("Проект не найден"))
}

/// Строит [`berry_events::EventScope`] для чтения журнала событий с учётом tenancy,
/// `restricted`-проектов, флага `is_superadmin` и персональных уведомлений.
///
/// Для HTTP-эндпоинтов, требующих записи `identity.access_denied` при отказе, используйте
/// [`build_event_scope_audited`].
pub async fn build_event_scope(
    conn: &mut PgConnection,
    actor: &AuthActor,
    workspace_filter: Option<Uuid>,
    project_filter: Option<Uuid>,
) -> Result<EventScope> {
    if let Some(pid) = project_filter {
        let target_ws = match workspace_filter {
            Some(ws) => ws,
            None => resolve_project_ws(conn, pid).await?,
        };
        let membership = fetch_membership(conn, target_ws, actor.user_id)
            .await?
            .ok_or_else(|| AppError::not_found("Workspace не найден"))?;
        let role = membership.parsed_role()?;
        let project = fetch_project_for_actor(conn, target_ws, pid, actor.user_id, role).await?;
        if project.is_none() {
            return Err(AppError::not_found("Проект не найден"));
        }
        if !role_allows(role, Action::EventsRead) {
            return Err(AppError::forbidden("Недостаточно прав для действия"));
        }
        if !scope_allows(actor.token_scopes.as_deref(), Action::EventsRead) {
            return Err(AppError::forbidden(
                "Токен не покрывает область прав действия",
            ));
        }
        return Ok(EventScope {
            workspace_ids: HashSet::from([target_ws]),
            manager_workspace_ids: HashSet::new(),
            visible_project_ids: Some(HashSet::from([pid])),
            include_all_global: false,
            global_actor_ids: HashSet::new(),
            actor_user_id: Some(actor.user_id),
        });
    }

    if let Some(ws_id) = workspace_filter {
        let membership = fetch_membership(conn, ws_id, actor.user_id)
            .await?
            .ok_or_else(|| AppError::not_found("Workspace не найден"))?;
        let role = membership.parsed_role()?;
        if !role_allows(role, Action::EventsRead) {
            return Err(AppError::forbidden("Недостаточно прав для действия"));
        }
        if !scope_allows(actor.token_scopes.as_deref(), Action::EventsRead) {
            return Err(AppError::forbidden(
                "Токен не покрывает область прав действия",
            ));
        }
        return build_single_workspace_scope(conn, actor.user_id, ws_id, role).await;
    }

    if !scope_allows(actor.token_scopes.as_deref(), Action::EventsRead) {
        return Err(AppError::forbidden(
            "Токен не покрывает область прав действия",
        ));
    }

    build_all_workspaces_scope(conn, actor.user_id, actor.is_superadmin).await
}

/// Строит [`berry_events::EventScope`] с полным аудитом отказов (`identity.access_denied`).
pub async fn build_event_scope_audited(
    pool: &PgPool,
    conn: &mut PgConnection,
    actor: &AuthActor,
    workspace_filter: Option<Uuid>,
    project_filter: Option<Uuid>,
) -> Result<EventScope> {
    if let Some(pid) = project_filter {
        let target_ws = match workspace_filter {
            Some(ws) => ws,
            None => resolve_project_ws(conn, pid).await?,
        };
        let _ = authorize(pool, conn, actor, target_ws, Action::EventsRead, Some(pid)).await?;
        return Ok(EventScope {
            workspace_ids: HashSet::from([target_ws]),
            manager_workspace_ids: HashSet::new(),
            visible_project_ids: Some(HashSet::from([pid])),
            include_all_global: false,
            global_actor_ids: HashSet::new(),
            actor_user_id: Some(actor.user_id),
        });
    }

    if let Some(ws_id) = workspace_filter {
        let decision = authorize(pool, conn, actor, ws_id, Action::EventsRead, None).await?;
        return build_single_workspace_scope(conn, actor.user_id, ws_id, decision.role).await;
    }

    authorize_token_scope_resource(pool, actor, Action::EventsRead, "events", None).await?;
    build_all_workspaces_scope(conn, actor.user_id, actor.is_superadmin).await
}

/// Тихо перепроверяет действительность пользователя, сессии/PAT и актуальный [`EventScope`]
/// для живого SSE-потока. Возвращает `Ok(None)`, если доступ утрачен или отозван.
pub async fn refresh_event_scope_silent(
    conn: &mut PgConnection,
    actor: &AuthActor,
    workspace_filter: Option<Uuid>,
    project_filter: Option<Uuid>,
) -> Result<Option<EventScope>> {
    let now = Utc::now();

    let user_row: Option<(bool, bool)> =
        sqlx::query_as("SELECT is_active, is_superadmin FROM users WHERE id = $1")
            .bind(actor.user_id)
            .fetch_optional(&mut *conn)
            .await?;
    let Some((is_active, is_superadmin)) = user_row else {
        return Ok(None);
    };
    if !is_active {
        return Ok(None);
    }

    if let Some(session_id) = actor.session_id {
        let valid: Option<(Uuid,)> = sqlx::query_as(
            "SELECT id FROM sessions \
             WHERE id = $1 AND revoked_at IS NULL AND expires_at > $2",
        )
        .bind(session_id)
        .bind(now)
        .fetch_optional(&mut *conn)
        .await?;
        if valid.is_none() {
            return Ok(None);
        }
    }

    if let Some(token_id) = actor.token_id {
        let valid: Option<(Uuid,)> = sqlx::query_as(
            "SELECT id FROM personal_access_tokens \
             WHERE id = $1 AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at > $2)",
        )
        .bind(token_id)
        .bind(now)
        .fetch_optional(&mut *conn)
        .await?;
        if valid.is_none() {
            return Ok(None);
        }
    }

    if !scope_allows(actor.token_scopes.as_deref(), Action::EventsRead) {
        return Ok(None);
    }

    if let Some(pid) = project_filter {
        let target_ws = match workspace_filter {
            Some(ws) => ws,
            None => {
                let Some(ws) = sqlx::query_scalar::<_, Uuid>(
                    "SELECT workspace_id FROM projects WHERE id = $1",
                )
                .bind(pid)
                .fetch_optional(&mut *conn)
                .await?
                else {
                    return Ok(None);
                };
                ws
            }
        };
        let Some(membership) = fetch_membership(conn, target_ws, actor.user_id).await? else {
            return Ok(None);
        };
        let role = membership.parsed_role()?;
        if !role_allows(role, Action::EventsRead) {
            return Ok(None);
        }
        let project = fetch_project_for_actor(conn, target_ws, pid, actor.user_id, role).await?;
        if project.is_none() {
            return Ok(None);
        }
        return Ok(Some(EventScope {
            workspace_ids: HashSet::from([target_ws]),
            manager_workspace_ids: HashSet::new(),
            visible_project_ids: Some(HashSet::from([pid])),
            include_all_global: false,
            global_actor_ids: HashSet::new(),
            actor_user_id: Some(actor.user_id),
        }));
    }

    if let Some(ws_id) = workspace_filter {
        let Some(membership) = fetch_membership(conn, ws_id, actor.user_id).await? else {
            return Ok(None);
        };
        let role = membership.parsed_role()?;
        if !role_allows(role, Action::EventsRead) {
            return Ok(None);
        }
        return Ok(Some(
            build_single_workspace_scope(conn, actor.user_id, ws_id, role).await?,
        ));
    }

    Ok(Some(
        build_all_workspaces_scope(conn, actor.user_id, is_superadmin).await?,
    ))
}

async fn build_single_workspace_scope(
    conn: &mut PgConnection,
    user_id: Uuid,
    workspace_id: Uuid,
    role: Role,
) -> Result<EventScope> {
    if role.is_manager() {
        return Ok(EventScope {
            workspace_ids: HashSet::from([workspace_id]),
            manager_workspace_ids: HashSet::from([workspace_id]),
            visible_project_ids: None,
            include_all_global: false,
            global_actor_ids: HashSet::new(),
            actor_user_id: Some(user_id),
        });
    }
    let visible = visible_project_ids(conn, user_id, workspace_id, role)
        .await?
        .unwrap_or_default()
        .into_iter()
        .collect();
    Ok(EventScope {
        workspace_ids: HashSet::from([workspace_id]),
        manager_workspace_ids: HashSet::new(),
        visible_project_ids: Some(visible),
        include_all_global: false,
        global_actor_ids: HashSet::new(),
        actor_user_id: Some(user_id),
    })
}

async fn build_all_workspaces_scope(
    conn: &mut PgConnection,
    user_id: Uuid,
    is_superadmin: bool,
) -> Result<EventScope> {
    let rows: Vec<(Uuid, String)> =
        sqlx::query_as("SELECT workspace_id, role FROM memberships WHERE user_id = $1")
            .bind(user_id)
            .fetch_all(&mut *conn)
            .await?;

    let mut all_ws = HashSet::with_capacity(rows.len());
    let mut manager_ws = HashSet::new();
    let mut visible_projects = HashSet::new();

    for (ws_id, raw_role) in rows {
        let role: Role = raw_role.parse()?;
        all_ws.insert(ws_id);
        if role.is_manager() {
            manager_ws.insert(ws_id);
        } else if let Some(ids) = visible_project_ids(conn, user_id, ws_id, role).await? {
            visible_projects.extend(ids);
        }
    }

    Ok(EventScope {
        workspace_ids: all_ws,
        manager_workspace_ids: manager_ws,
        visible_project_ids: Some(visible_projects),
        include_all_global: is_superadmin,
        global_actor_ids: HashSet::from([user_id.to_string()]),
        actor_user_id: Some(user_id),
    })
}

/// Возвращает детерминированно отсортированный список `user_id` получателей уведомления
/// в workspace (и опциональном проекте), имеющих право на указанное [`Action`].
///
/// Учитывает `visibility = 'restricted'` (только `owner`/`admin` и явные участники `project_members`)
/// и правило `Action::ApprovalDecideAcceptance` + `project.allow_member_acceptance`.
pub async fn project_recipients(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Option<Uuid>,
    action: Action,
) -> Result<Vec<Uuid>> {
    let project: Option<Project> = match project_id {
        Some(pid) => {
            let row: Option<Project> = sqlx::query_as(
                "SELECT id, workspace_id, name, visibility, allow_member_acceptance, \
                        created_by, created_at, updated_at \
                 FROM projects \
                 WHERE id = $1 AND workspace_id = $2",
            )
            .bind(pid)
            .bind(workspace_id)
            .fetch_optional(&mut *conn)
            .await?;
            let Some(found) = row else {
                return Ok(Vec::new());
            };
            Some(found)
        }
        None => None,
    };

    let memberships: Vec<(Uuid, String)> =
        sqlx::query_as("SELECT user_id, role FROM memberships WHERE workspace_id = $1")
            .bind(workspace_id)
            .fetch_all(&mut *conn)
            .await?;

    let is_restricted = project.as_ref().is_some_and(Project::is_restricted);
    let allow_member_acceptance = project.as_ref().is_some_and(|p| p.allow_member_acceptance);

    let granted: HashSet<Uuid> = if is_restricted && let Some(pid) = project_id {
        sqlx::query_scalar("SELECT user_id FROM project_members WHERE project_id = $1")
            .bind(pid)
            .fetch_all(&mut *conn)
            .await?
            .into_iter()
            .collect()
    } else {
        HashSet::new()
    };

    let mut recipients = Vec::new();
    for (user_id, raw_role) in memberships {
        let role: Role = raw_role.parse()?;
        if is_restricted && !role.is_manager() && !granted.contains(&user_id) {
            continue;
        }
        let mut allowed = role_allows(role, action);
        if !allowed
            && action == Action::ApprovalDecideAcceptance
            && role == Role::Member
            && allow_member_acceptance
        {
            allowed = true;
        }
        if allowed {
            recipients.push(user_id);
        }
    }

    recipients.sort_by_key(Uuid::to_string);
    Ok(recipients)
}

/// Внутренний хелпер проверки видимости `ProjectVisibility` (используется в модульных тестах).
#[allow(dead_code)]
pub(crate) const fn is_restricted_visibility(visibility: ProjectVisibility) -> bool {
    matches!(visibility, ProjectVisibility::Restricted)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn action_enum_roundtrip_and_scope_catalog_consistency() {
        assert_eq!(Action::ALL.len(), 54);
        let mut names = BTreeSet::new();
        let mut derived_scopes = BTreeSet::new();

        for action in Action::ALL {
            assert!(
                names.insert(action.as_str()),
                "дубликат имени {}",
                action.as_str()
            );
            assert_eq!(Action::from_str(action.as_str()).expect("parse"), action);
            assert_eq!(action.to_string(), action.as_str());
            let scope = action.required_scope();
            assert!(
                is_valid_scope(scope),
                "скоуп {scope} отсутствует в ALL_TOKEN_SCOPES"
            );
            derived_scopes.insert(scope);
        }

        let catalog: Vec<&str> = derived_scopes.into_iter().collect();
        assert_eq!(ALL_TOKEN_SCOPES, catalog.as_slice());
        assert_eq!(ALL_TOKEN_SCOPES.len(), 42);
        assert!(!is_valid_scope("unknown:scope"));
    }

    #[test]
    fn rbac_role_matrix_matches_specification() {
        let read_actions = [
            Action::WorkspaceRead,
            Action::MemberRead,
            Action::ProjectRead,
            Action::EventsRead,
            Action::ProviderRead,
            Action::AgentSessionRead,
            Action::ToolRead,
            Action::ApprovalRead,
            Action::RepositoryRead,
            Action::McpRead,
            Action::EnvironmentRead,
            Action::TaskRead,
            Action::QuestionRead,
            Action::RoleRead,
            Action::ArtifactRead,
            Action::NotificationRead,
            Action::WorkflowRead,
            Action::CooRead,
            Action::ImpRead,
            Action::SurfaceRead,
        ];
        let viewer_write = [Action::NotificationWrite, Action::WorkspaceCreate];
        let member_write = [
            Action::TaskCreate,
            Action::AgentSessionWrite,
            Action::TaskWrite,
            Action::QuestionAnswer,
            Action::ArtifactWrite,
            Action::WorkflowWrite,
        ];
        let superadmin_only = [Action::DiagnosticsRead, Action::AdminUserManage];

        for action in Action::ALL {
            if superadmin_only.contains(&action) {
                for role in Role::ALL {
                    assert!(
                        !role_allows(role, action),
                        "{role} не должен иметь {action}"
                    );
                }
            } else if action == Action::WorkspaceDelete {
                assert!(role_allows(Role::Owner, action));
                assert!(!role_allows(Role::Admin, action));
                assert!(!role_allows(Role::Member, action));
                assert!(!role_allows(Role::Viewer, action));
            } else if read_actions.contains(&action) || viewer_write.contains(&action) {
                for role in Role::ALL {
                    assert!(role_allows(role, action), "{role} должен иметь {action}");
                }
            } else if member_write.contains(&action) {
                assert!(role_allows(Role::Owner, action));
                assert!(role_allows(Role::Admin, action));
                assert!(role_allows(Role::Member, action));
                assert!(!role_allows(Role::Viewer, action));
            } else {
                // Управляющие действия: owner и admin.
                assert!(role_allows(Role::Owner, action), "Owner -> {action}");
                assert!(role_allows(Role::Admin, action), "Admin -> {action}");
                assert!(!role_allows(Role::Member, action), "Member !-> {action}");
                assert!(!role_allows(Role::Viewer, action), "Viewer !-> {action}");
            }
        }
    }

    #[test]
    fn pat_scope_enforcement_and_validation() {
        assert!(scope_allows(None, Action::AdminUserManage));
        assert!(scope_allows(
            Some(&["tasks:write".to_string()]),
            Action::TaskCreate
        ));
        assert!(!scope_allows(
            Some(&["tasks:read".to_string()]),
            Action::TaskWrite
        ));
        assert!(!scope_allows(
            Some(&["surfaces:read".to_string()]),
            Action::EventsRead
        ));
        assert!(!scope_allows(Some(&[]), Action::WorkspaceRead));

        let normalized = validate_token_scopes(&[
            "tasks:write".to_string(),
            "tasks:read".to_string(),
            "tasks:write".to_string(),
        ])
        .expect("valid scopes");
        assert_eq!(normalized, vec!["tasks:read", "tasks:write"]);

        let err = validate_token_scopes(&["bad:scope".to_string()]).expect_err("unknown scope");
        assert_eq!(err.status.as_u16(), 400);
        assert_eq!(err.details["unknown_scopes"], json!(["bad:scope"]));
    }

    #[test]
    fn csrf_verification_rules() {
        let session_actor = AuthActor {
            user_id: Uuid::new_v4(),
            username: "alice".to_string(),
            is_superadmin: false,
            session_id: Some(Uuid::new_v4()),
            csrf_token: Some("expected-csrf-token".to_string()),
            token_id: None,
            token_scopes: None,
        };
        assert!(verify_csrf(&session_actor, Some("expected-csrf-token")).is_ok());
        assert_eq!(
            verify_csrf(&session_actor, Some("wrong-token"))
                .expect_err("mismatch")
                .status
                .as_u16(),
            403
        );
        assert_eq!(
            verify_csrf(&session_actor, None)
                .expect_err("missing header")
                .status
                .as_u16(),
            403
        );
        assert_eq!(
            verify_csrf(&session_actor, Some(""))
                .expect_err("empty header")
                .status
                .as_u16(),
            403
        );

        let pat_actor = AuthActor {
            user_id: Uuid::new_v4(),
            username: "bot".to_string(),
            is_superadmin: false,
            session_id: None,
            csrf_token: None,
            token_id: Some(Uuid::new_v4()),
            token_scopes: Some(vec!["workspaces:read".to_string()]),
        };
        // PAT-запросы не подвержены CSRF.
        assert!(verify_csrf(&pat_actor, None).is_ok());
        assert!(verify_csrf(&pat_actor, Some("ignored")).is_ok());
    }

    #[test]
    fn restricted_project_access_denied_audit_is_hidden_from_non_members_and_visible_to_managers() {
        let ws = Uuid::new_v4();
        let open_proj = Uuid::new_v4();
        let restricted_proj = Uuid::new_v4();
        let probing_member_id = Uuid::new_v4();
        let other_member_id = Uuid::new_v4();
        let admin_id = Uuid::new_v4();

        let probing_actor = AuthActor {
            user_id: probing_member_id,
            username: "member1".to_string(),
            is_superadmin: false,
            session_id: Some(Uuid::new_v4()),
            csrf_token: Some("csrf".to_string()),
            token_id: None,
            token_scopes: None,
        };

        let input = build_deny_audit_input(
            &probing_actor,
            &DenyAudit {
                action: Action::ProjectRead,
                resource_type: "project",
                resource_id: Some(restricted_proj),
                reason: "project_not_accessible",
                workspace_id: Some(ws),
                project_id: Some(restricted_proj),
                role: Some(Role::Member),
            },
        );
        assert_eq!(input.workspace_id, Some(ws));
        assert_eq!(input.project_id, Some(restricted_proj));

        let now = Utc::now();
        let record = berry_events::EventRecord {
            id: Uuid::new_v4(),
            seq: 1,
            txid: 10,
            occurred_at: now,
            workspace_id: input.workspace_id,
            project_id: input.project_id,
            task_id: None,
            actor_type: "user".to_string(),
            actor_id: Some(probing_member_id.to_string()),
            event_type: input.event_type,
            schema_version: 1,
            correlation_id: "corr".to_string(),
            idempotency_key: input.idempotency_key,
            retention_class: berry_events::RetentionClass::Audit,
            payload: input.payload,
            created_at: now,
        };

        // Обычный участник (включая самого инициатора и любого другого non-member) НЕ видит событие.
        for uid in [probing_member_id, other_member_id] {
            let member_scope = EventScope {
                workspace_ids: HashSet::from([ws]),
                manager_workspace_ids: HashSet::new(),
                visible_project_ids: Some(HashSet::from([open_proj])),
                include_all_global: false,
                global_actor_ids: HashSet::from([uid.to_string()]),
                actor_user_id: Some(uid),
            };
            assert!(
                !member_scope.allows_event(&record),
                "non-member must NEVER see restricted project denial audit"
            );
        }

        // Менеджер workspace (`owner`/`admin`) видит событие аудита безопасности.
        let manager_scope = EventScope {
            workspace_ids: HashSet::from([ws]),
            manager_workspace_ids: HashSet::from([ws]),
            visible_project_ids: None,
            include_all_global: false,
            global_actor_ids: HashSet::from([admin_id.to_string()]),
            actor_user_id: Some(admin_id),
        };
        assert!(manager_scope.allows_event(&record));
    }
}
