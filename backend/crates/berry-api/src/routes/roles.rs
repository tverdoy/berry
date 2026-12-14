//! Маршруты профилей агентов (ролей), назначений моделей на роль, навыков проекта и frontend-алиас `/agent-profiles`.

use std::collections::HashMap;

use axum::extract::State;
use axum::routing::{get, put};
use axum::{Json, Router};
use berry_agent::{
    EVENT_MODEL_ASSIGNMENT_UPDATED, MAX_CHAIN_LENGTH, SCOPE_ROLE, find_assignment, get_assignment,
    list_chain, list_chain_with_providers, replace_chain,
};
use berry_core::AppError;
use berry_events::{PublishInput, publish_event};
use berry_identity::{Action, policy::authorize, resolve_project_workspace_id};
use berry_office::{
    CreateProfileInput, CreateSkillInput, ProjectSkill, ResolvedProfile, UpdateProfileInput,
    UpdateSkillInput, create_profile, create_skill, delete_project_profile, delete_skill,
    list_project_profiles, list_project_skills, resolve_profile, role_alias_candidates,
    update_skill, upsert_project_profile,
};
use chrono::{DateTime, Utc};
use http::{HeaderMap, StatusCode};
use serde::{Deserialize, Serialize};
use serde_json::json;
use sqlx::PgConnection;
use uuid::Uuid;

use crate::extractors::{
    ApiJson, ApiPath, ApiQuery, ApiResult, Authenticated, deserialize_double_option, require_csrf,
    with_actor_context,
};
use crate::state::AppState;

/// Подроутер ролей/профилей, их назначений моделей, навыков и frontend-алиаса `/agent-profiles`.
pub fn router() -> Router<AppState> {
    Router::new()
        .route(
            "/projects/{project_id}/roles",
            get(list_roles_handler).post(create_role_handler),
        )
        .route(
            "/projects/{project_id}/roles/{role_key}",
            put(update_role_handler).delete(delete_role_handler),
        )
        .route(
            "/projects/{project_id}/roles/{role_key}/assignment",
            get(get_role_assignment_handler).put(set_role_assignment_handler),
        )
        .route(
            "/projects/{project_id}/skills",
            get(list_skills_handler).post(create_skill_handler),
        )
        .route(
            "/projects/{project_id}/skills/{skill_id}",
            put(update_skill_handler).delete(delete_skill_handler),
        )
        .route(
            "/projects/{project_id}/agent-profiles",
            get(list_agent_profiles_alias_handler),
        )
}

fn default_true() -> bool {
    true
}

#[derive(Debug, Deserialize)]
struct IncludeDisabledQuery {
    #[serde(default)]
    include_disabled: bool,
}

#[derive(Debug, Clone, Serialize)]
struct ModelSummaryItem {
    id: Uuid,
    model_id: String,
    display_name: String,
    provider_name: String,
    enabled: bool,
}

#[derive(Debug, Deserialize)]
struct RoleAssignmentRequest {
    model_ids: Vec<Uuid>,
}

#[derive(Debug, Serialize)]
struct RoleAssignmentResponse {
    scope: &'static str,
    role_key: String,
    project_id: Uuid,
    model_ids: Vec<Uuid>,
    effective_model_ids: Vec<Uuid>,
    effective_models: Vec<ModelSummaryItem>,
    effective_scope: Option<String>,
}

#[derive(Debug, Serialize)]
struct RoleCatalogItem {
    id: Option<Uuid>,
    role_key: String,
    name: String,
    purpose: String,
    instructions: String,
    tool_groups: Vec<String>,
    tool_names: Vec<String>,
    allow_mcp: bool,
    handoff_targets: Vec<String>,
    can_request_acceptance: bool,
    skill_ids: Vec<String>,
    environment_profile: Option<String>,
    is_builtin: bool,
    enabled: bool,
    scope: String,
    effective_model_ids: Vec<Uuid>,
    effective_models: Vec<ModelSummaryItem>,
    effective_scope: Option<String>,
}

#[derive(Debug, Serialize)]
struct AgentProfileAliasItem {
    id: String,
    role_key: String,
    name: String,
    description: String,
    purpose: String,
    instructions: String,
    tool_groups: Vec<String>,
    tool_names: Vec<String>,
    allow_mcp: bool,
    can_request_acceptance: bool,
    skill_ids: Vec<String>,
    environment_profile: Option<String>,
    is_system: bool,
    is_builtin: bool,
    enabled: bool,
    scope: String,
}

#[derive(Debug, Deserialize)]
struct ProfileCreateRequest {
    role_key: String,
    name: String,
    #[serde(default)]
    purpose: String,
    #[serde(default)]
    instructions: String,
    #[serde(default)]
    tool_groups: Vec<String>,
    #[serde(default)]
    tool_names: Vec<String>,
    #[serde(default)]
    allow_mcp: bool,
    #[serde(default)]
    can_request_acceptance: bool,
    #[serde(default)]
    skill_ids: Vec<String>,
    #[serde(default)]
    environment_profile: Option<String>,
    #[serde(default = "default_true")]
    enabled: bool,
}

#[derive(Debug, Deserialize)]
struct ProfileUpdateRequest {
    #[serde(default)]
    name: Option<String>,
    #[serde(default)]
    purpose: Option<String>,
    #[serde(default)]
    instructions: Option<String>,
    #[serde(default)]
    tool_groups: Option<Vec<String>>,
    #[serde(default)]
    tool_names: Option<Vec<String>>,
    #[serde(default)]
    allow_mcp: Option<bool>,
    #[serde(default)]
    can_request_acceptance: Option<bool>,
    #[serde(default)]
    skill_ids: Option<Vec<String>>,
    #[serde(default, deserialize_with = "deserialize_double_option")]
    environment_profile: Option<Option<String>>,
    #[serde(default)]
    enabled: Option<bool>,
}

#[derive(Debug, Serialize)]
struct SkillItemResponse {
    id: Uuid,
    workspace_id: Uuid,
    project_id: Option<Uuid>,
    slug: String,
    name: String,
    description: String,
    content: String,
    enabled: bool,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
}

impl From<ProjectSkill> for SkillItemResponse {
    fn from(s: ProjectSkill) -> Self {
        Self {
            id: s.id,
            workspace_id: s.workspace_id,
            project_id: s.project_id,
            slug: s.slug,
            name: s.name,
            description: s.description,
            content: s.content,
            enabled: s.enabled,
            created_at: s.created_at,
            updated_at: s.updated_at,
        }
    }
}

#[derive(Debug, Deserialize)]
struct SkillCreateRequest {
    slug: String,
    name: String,
    #[serde(default)]
    description: String,
    content: String,
    #[serde(default = "default_true")]
    enabled: bool,
}

#[derive(Debug, Deserialize)]
struct SkillUpdateRequest {
    #[serde(default)]
    name: Option<String>,
    #[serde(default)]
    description: Option<String>,
    #[serde(default)]
    content: Option<String>,
    #[serde(default)]
    enabled: Option<bool>,
}

async fn require_profile(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    role_key: &str,
) -> berry_core::Result<ResolvedProfile> {
    resolve_profile(conn, workspace_id, project_id, role_key)
        .await?
        .ok_or_else(|| AppError::not_found("Роль не найдена"))
}

async fn build_role_assignment_response(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    role_key: &str,
) -> berry_core::Result<RoleAssignmentResponse> {
    let aliases = role_alias_candidates(role_key);
    let own = find_assignment(conn, workspace_id, Some(project_id), Some(role_key)).await?;
    let effective = get_assignment(
        conn,
        workspace_id,
        Some(project_id),
        Some(role_key),
        &aliases,
    )
    .await?;

    let own_ids = match own {
        Some(a) => list_chain(conn, a.id)
            .await?
            .into_iter()
            .map(|m| m.id)
            .collect(),
        None => Vec::new(),
    };
    let (effective_models, effective_scope) = match effective {
        Some(a) => {
            let resolved = list_chain_with_providers(conn, a.id).await?;
            let items = resolved
                .into_iter()
                .map(|r| ModelSummaryItem {
                    id: r.model.id,
                    model_id: r.model.model_id,
                    display_name: r.model.display_name,
                    provider_name: r.provider.name,
                    enabled: r.model.enabled && r.provider.enabled,
                })
                .collect();
            (items, Some(a.scope))
        }
        None => (Vec::new(), None),
    };
    let effective_model_ids = effective_models.iter().map(|m| m.id).collect();

    Ok(RoleAssignmentResponse {
        scope: SCOPE_ROLE,
        role_key: role_key.to_string(),
        project_id,
        model_ids: own_ids,
        effective_model_ids,
        effective_models,
        effective_scope,
    })
}

async fn build_catalog_item(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    profile: ResolvedProfile,
    chains: &mut HashMap<Uuid, Vec<ModelSummaryItem>>,
) -> berry_core::Result<RoleCatalogItem> {
    let aliases = role_alias_candidates(&profile.role_key);
    let assignment = get_assignment(
        conn,
        workspace_id,
        Some(project_id),
        Some(&profile.role_key),
        &aliases,
    )
    .await?;

    let (models, effective_scope) = match assignment {
        None => (Vec::new(), None),
        Some(a) => {
            let items = match chains.entry(a.id) {
                std::collections::hash_map::Entry::Occupied(entry) => entry.get().clone(),
                std::collections::hash_map::Entry::Vacant(entry) => {
                    let resolved = list_chain_with_providers(conn, a.id).await?;
                    let items: Vec<ModelSummaryItem> = resolved
                        .into_iter()
                        .map(|r| ModelSummaryItem {
                            id: r.model.id,
                            model_id: r.model.model_id,
                            display_name: r.model.display_name,
                            provider_name: r.provider.name,
                            enabled: r.model.enabled && r.provider.enabled,
                        })
                        .collect();
                    entry.insert(items.clone());
                    items
                }
            };
            (items, Some(a.scope))
        }
    };
    let effective_model_ids = models.iter().map(|m| m.id).collect();

    Ok(RoleCatalogItem {
        id: profile.id,
        role_key: profile.role_key,
        name: profile.name,
        purpose: profile.purpose,
        instructions: profile.instructions,
        tool_groups: profile.tool_groups,
        tool_names: profile.tool_names.into_iter().collect(),
        allow_mcp: profile.allow_mcp,
        handoff_targets: Vec::new(),
        can_request_acceptance: profile.can_request_acceptance,
        skill_ids: profile.skill_ids,
        environment_profile: profile.environment_profile,
        is_builtin: profile.is_builtin,
        enabled: profile.enabled,
        scope: profile.scope,
        effective_model_ids,
        effective_models: models,
        effective_scope,
    })
}

async fn list_roles_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(project_id): ApiPath<Uuid>,
    ApiQuery(query): ApiQuery<IncludeDisabledQuery>,
) -> ApiResult<Json<Vec<RoleCatalogItem>>> {
    let items = with_actor_context(&actor, None, async {
        let mut conn = state.db.pool().acquire().await?;
        let workspace_id = resolve_project_workspace_id(&mut conn, project_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::RoleRead,
            Some(project_id),
        )
        .await?;
        let profiles =
            list_project_profiles(&mut conn, workspace_id, project_id, query.include_disabled)
                .await?;
        let mut chains = HashMap::new();
        let mut out = Vec::with_capacity(profiles.len());
        for profile in profiles {
            out.push(
                build_catalog_item(&mut conn, workspace_id, project_id, profile, &mut chains)
                    .await?,
            );
        }
        Ok::<_, AppError>(out)
    })
    .await?;
    Ok(Json(items))
}

async fn create_role_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(project_id): ApiPath<Uuid>,
    ApiJson(payload): ApiJson<ProfileCreateRequest>,
) -> ApiResult<(StatusCode, Json<RoleCatalogItem>)> {
    require_csrf(&actor, &headers)?;
    let item = with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let workspace_id = resolve_project_workspace_id(&mut tx, project_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::RoleManage,
            Some(project_id),
        )
        .await?;
        let row = create_profile(
            &mut tx,
            CreateProfileInput {
                workspace_id,
                project_id: Some(project_id),
                role_key: payload.role_key,
                name: payload.name,
                purpose: payload.purpose,
                instructions: payload.instructions,
                tool_groups: payload.tool_groups,
                tool_names: payload.tool_names,
                allow_mcp: payload.allow_mcp,
                can_request_acceptance: payload.can_request_acceptance,
                skill_ids: payload.skill_ids,
                environment_profile: payload.environment_profile,
                enabled: payload.enabled,
            },
        )
        .await?;
        let profiles = list_project_profiles(&mut tx, workspace_id, project_id, true).await?;
        let resolved = profiles
            .into_iter()
            .find(|p| p.role_key == row.role_key)
            .ok_or_else(|| AppError::not_found("Роль не найдена"))?;
        let mut chains = HashMap::new();
        let out =
            build_catalog_item(&mut tx, workspace_id, project_id, resolved, &mut chains).await?;
        tx.commit().await?;
        Ok::<_, AppError>(out)
    })
    .await?;
    Ok((StatusCode::CREATED, Json(item)))
}

async fn update_role_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((project_id, role_key)): ApiPath<(Uuid, String)>,
    ApiJson(payload): ApiJson<ProfileUpdateRequest>,
) -> ApiResult<Json<RoleCatalogItem>> {
    require_csrf(&actor, &headers)?;
    let item = with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let workspace_id = resolve_project_workspace_id(&mut tx, project_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::RoleManage,
            Some(project_id),
        )
        .await?;
        let row = upsert_project_profile(
            &mut tx,
            workspace_id,
            project_id,
            &role_key,
            UpdateProfileInput {
                name: payload.name,
                purpose: payload.purpose,
                instructions: payload.instructions,
                tool_groups: payload.tool_groups,
                tool_names: payload.tool_names,
                allow_mcp: payload.allow_mcp,
                can_request_acceptance: payload.can_request_acceptance,
                skill_ids: payload.skill_ids,
                environment_profile: payload.environment_profile,
                enabled: payload.enabled,
            },
        )
        .await?;
        let profiles = list_project_profiles(&mut tx, workspace_id, project_id, true).await?;
        let resolved = profiles
            .into_iter()
            .find(|p| p.role_key == row.role_key)
            .ok_or_else(|| AppError::not_found("Роль не найдена"))?;
        let mut chains = HashMap::new();
        let out =
            build_catalog_item(&mut tx, workspace_id, project_id, resolved, &mut chains).await?;
        tx.commit().await?;
        Ok::<_, AppError>(out)
    })
    .await?;
    Ok(Json(item))
}

async fn delete_role_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((project_id, role_key)): ApiPath<(Uuid, String)>,
) -> ApiResult<StatusCode> {
    require_csrf(&actor, &headers)?;
    with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let workspace_id = resolve_project_workspace_id(&mut tx, project_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::RoleManage,
            Some(project_id),
        )
        .await?;
        delete_project_profile(&mut tx, workspace_id, project_id, &role_key).await?;
        tx.commit().await?;
        Ok::<(), AppError>(())
    })
    .await?;
    Ok(StatusCode::NO_CONTENT)
}

async fn get_role_assignment_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath((project_id, role_key)): ApiPath<(Uuid, String)>,
) -> ApiResult<Json<RoleAssignmentResponse>> {
    let resp = with_actor_context(&actor, None, async {
        let mut conn = state.db.pool().acquire().await?;
        let workspace_id = resolve_project_workspace_id(&mut conn, project_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::RoleRead,
            Some(project_id),
        )
        .await?;
        let _ = require_profile(&mut conn, workspace_id, project_id, &role_key).await?;
        build_role_assignment_response(&mut conn, workspace_id, project_id, &role_key).await
    })
    .await?;
    Ok(Json(resp))
}

async fn set_role_assignment_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((project_id, role_key)): ApiPath<(Uuid, String)>,
    ApiJson(payload): ApiJson<RoleAssignmentRequest>,
) -> ApiResult<Json<RoleAssignmentResponse>> {
    require_csrf(&actor, &headers)?;
    if payload.model_ids.is_empty() || payload.model_ids.len() > MAX_CHAIN_LENGTH {
        return Err(AppError::validation(format!(
            "Цепочка моделей должна содержать от 1 до {MAX_CHAIN_LENGTH} моделей"
        ))
        .into());
    }
    let resp = with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let workspace_id = resolve_project_workspace_id(&mut tx, project_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::ProviderManage,
            Some(project_id),
        )
        .await?;
        let _ = require_profile(&mut tx, workspace_id, project_id, &role_key).await?;
        let change = replace_chain(
            &mut tx,
            workspace_id,
            Some(project_id),
            &payload.model_ids,
            Some(&role_key),
        )
        .await?;
        let ev = PublishInput::new(
            EVENT_MODEL_ASSIGNMENT_UPDATED,
            format!(
                "model_assignment:{}:updated:{}",
                change.assignment.id,
                Uuid::new_v4()
            ),
            json!({
                "entity_type": "model_assignment",
                "entity_id": change.assignment.id.to_string(),
                "scope": SCOPE_ROLE,
                "project_id": project_id.to_string(),
                "role_key": role_key,
                "previous_model_ids": change.previous_model_ids.iter().map(Uuid::to_string).collect::<Vec<_>>(),
                "new_model_ids": change.new_model_ids.iter().map(Uuid::to_string).collect::<Vec<_>>(),
            }),
        )
        .with_workspace_id(workspace_id)
        .with_project_id(project_id)
        .with_actor(actor.to_core_actor());
        let _ = publish_event(&mut tx, &ev).await?;
        let out = build_role_assignment_response(&mut tx, workspace_id, project_id, &role_key)
            .await?;
        tx.commit().await?;
        Ok::<_, AppError>(out)
    })
    .await?;
    Ok(Json(resp))
}

async fn list_skills_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(project_id): ApiPath<Uuid>,
) -> ApiResult<Json<Vec<SkillItemResponse>>> {
    let skills = with_actor_context(&actor, None, async {
        let mut conn = state.db.pool().acquire().await?;
        let workspace_id = resolve_project_workspace_id(&mut conn, project_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::RoleRead,
            Some(project_id),
        )
        .await?;
        list_project_skills(&mut conn, workspace_id, project_id).await
    })
    .await?;
    Ok(Json(
        skills.into_iter().map(SkillItemResponse::from).collect(),
    ))
}

async fn create_skill_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(project_id): ApiPath<Uuid>,
    ApiJson(payload): ApiJson<SkillCreateRequest>,
) -> ApiResult<(StatusCode, Json<SkillItemResponse>)> {
    require_csrf(&actor, &headers)?;
    let skill = with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let workspace_id = resolve_project_workspace_id(&mut tx, project_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::RoleManage,
            Some(project_id),
        )
        .await?;
        let created = create_skill(
            &mut tx,
            CreateSkillInput {
                workspace_id,
                project_id: Some(project_id),
                slug: payload.slug,
                name: payload.name,
                description: payload.description,
                content: payload.content,
                enabled: payload.enabled,
            },
        )
        .await?;
        tx.commit().await?;
        Ok::<_, AppError>(created)
    })
    .await?;
    Ok((StatusCode::CREATED, Json(SkillItemResponse::from(skill))))
}

async fn update_skill_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((project_id, skill_id)): ApiPath<(Uuid, Uuid)>,
    ApiJson(payload): ApiJson<SkillUpdateRequest>,
) -> ApiResult<Json<SkillItemResponse>> {
    require_csrf(&actor, &headers)?;
    let skill = with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let workspace_id = resolve_project_workspace_id(&mut tx, project_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::RoleManage,
            Some(project_id),
        )
        .await?;
        let updated = update_skill(
            &mut tx,
            workspace_id,
            Some(project_id),
            skill_id,
            UpdateSkillInput {
                name: payload.name,
                description: payload.description,
                content: payload.content,
                enabled: payload.enabled,
            },
        )
        .await?;
        tx.commit().await?;
        Ok::<_, AppError>(updated)
    })
    .await?;
    Ok(Json(SkillItemResponse::from(skill)))
}

async fn delete_skill_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath((project_id, skill_id)): ApiPath<(Uuid, Uuid)>,
) -> ApiResult<StatusCode> {
    require_csrf(&actor, &headers)?;
    with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let workspace_id = resolve_project_workspace_id(&mut tx, project_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::RoleManage,
            Some(project_id),
        )
        .await?;
        delete_skill(&mut tx, workspace_id, Some(project_id), skill_id).await?;
        tx.commit().await?;
        Ok::<(), AppError>(())
    })
    .await?;
    Ok(StatusCode::NO_CONTENT)
}

async fn list_agent_profiles_alias_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(project_id): ApiPath<Uuid>,
    ApiQuery(query): ApiQuery<IncludeDisabledQuery>,
) -> ApiResult<Json<Vec<AgentProfileAliasItem>>> {
    let profiles = with_actor_context(&actor, None, async {
        let mut conn = state.db.pool().acquire().await?;
        let workspace_id = resolve_project_workspace_id(&mut conn, project_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::RoleRead,
            Some(project_id),
        )
        .await?;
        list_project_profiles(&mut conn, workspace_id, project_id, query.include_disabled).await
    })
    .await?;

    let items = profiles
        .into_iter()
        .map(|p| {
            let id =
                p.id.map(|u| u.to_string())
                    .unwrap_or_else(|| p.role_key.clone());
            AgentProfileAliasItem {
                id,
                role_key: p.role_key,
                name: p.name,
                description: p.purpose.clone(),
                purpose: p.purpose,
                instructions: p.instructions,
                tool_groups: p.tool_groups,
                tool_names: p.tool_names.into_iter().collect(),
                allow_mcp: p.allow_mcp,
                can_request_acceptance: p.can_request_acceptance,
                skill_ids: p.skill_ids,
                environment_profile: p.environment_profile,
                is_system: p.is_builtin,
                is_builtin: p.is_builtin,
                enabled: p.enabled,
                scope: p.scope,
            }
        })
        .collect();
    Ok(Json(items))
}
