//! БД-реестр профилей агентов (`AgentProfile`), навыков (`ProjectSkill`), публикация
//! событий `profile.*` / `role.*` / `skill.*`, подгрузка правил репозитория (`AGENTS.md`,
//! `CLAUDE.md`, `.berry/rules.md` <= 16 KiB) и сборка отредактированного системного промпта
//! и `berry_agent::RoleContext`.

use std::collections::{BTreeMap, BTreeSet, HashSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::{LazyLock, Once};
use std::time::Duration;

use berry_agent::{ASSISTANT_MODE_PAIR, AgentSession, RoleContext};
use berry_core::redaction::redact_str_with_secrets;
use berry_core::{AppError, MASK, Result, Settings, is_sensitive_key};
use berry_events::{
    EventDefinition, PublishInput, RetentionClass, WorkspaceScope, global_registry, publish_event,
};
use chrono::Utc;
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};
use sqlx::PgConnection;
use tokio::process::Command;
use uuid::Uuid;

use crate::artifacts::list_task_artifacts;
use crate::contracts::{
    EVENT_PROFILE_CREATED, EVENT_PROFILE_DELETED, EVENT_PROFILE_UPDATED, EVENT_ROLE_UPDATED,
    EVENT_SKILL_CREATED, EVENT_SKILL_DELETED, EVENT_SKILL_UPDATED, QUESTION_ANSWERED,
};
use crate::models::{AgentProfile, ProjectSkill};
use crate::roles::{
    CANONICAL_ROLE_KEYS, OFFICE_TOOL_REQUEST_ACCEPTANCE, ROLE_COORDINATOR, builtin_tool_groups,
    canonical_role_key, get_builtin_role, is_valid_tool_group, pair_mode_role_definition,
    resolve_tool_names, role_alias_candidates,
};

/// Файлы правил репозитория, автоматически подгружаемые в системный промпт агентов.
pub const REPO_RULE_FILES: &[&str] = &["AGENTS.md", "CLAUDE.md", ".berry/rules.md"];
/// Максимальный размер одного файла правил репозитория (16 KiB).
pub const MAX_REPO_RULE_FILE_BYTES: usize = 16_384;
/// Заголовок задачи по умолчанию, если в сессии нет привязанной задачи.
pub const DEFAULT_TASK_TITLE: &str = "Задача офиса";

static ROLE_KEY_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[a-z][a-z0-9_]{0,31}$").expect("valid role_key regex"));

static SKILL_SLUG_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[a-z][a-z0-9_-]{0,63}$").expect("valid skill slug regex"));

static REGISTER_EVENTS_ONCE: Once = Once::new();

const PROFILE_COLUMNS: &str = "id, workspace_id, project_id, role_key, name, purpose, \
    instructions, tool_groups, tool_names, allow_mcp, can_request_acceptance, skill_ids, \
    environment_profile, is_builtin, enabled, created_at, updated_at";

const SKILL_COLUMNS: &str = "id, workspace_id, project_id, slug, name, description, content, \
    enabled, created_at, updated_at";

/// Идемпотентно регистрирует определения событий `profile.*`, `role.*` и `skill.*`
/// в глобальном реестре `berry-events`.
pub fn ensure_profile_events_registered() {
    REGISTER_EVENTS_ONCE.call_once(|| {
        let reg = global_registry();
        for event_type in [
            EVENT_PROFILE_CREATED,
            EVENT_PROFILE_UPDATED,
            EVENT_PROFILE_DELETED,
            EVENT_ROLE_UPDATED,
            EVENT_SKILL_CREATED,
            EVENT_SKILL_UPDATED,
            EVENT_SKILL_DELETED,
        ] {
            reg.register_if_absent(EventDefinition::new(
                event_type,
                1,
                WorkspaceScope::Required,
                RetentionClass::Audit,
            ));
        }
    });
}

/// Эффективный профиль агента с раскрытым множеством тулзов и источником (`builtin`/`workspace`/`project`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ResolvedProfile {
    pub id: Option<Uuid>,
    pub role_key: String,
    pub name: String,
    pub purpose: String,
    pub instructions: String,
    pub tool_groups: Vec<String>,
    pub tool_names: BTreeSet<String>,
    pub explicit_tool_names: Vec<String>,
    pub allow_mcp: bool,
    pub can_request_acceptance: bool,
    pub skill_ids: Vec<String>,
    pub environment_profile: Option<String>,
    pub is_builtin: bool,
    pub enabled: bool,
    pub scope: String,
}

impl ResolvedProfile {
    /// Строит синтетический встроенный профиль по каноническому или legacy-ключу.
    pub fn from_builtin(role_key: &str) -> Option<Self> {
        let canonical = canonical_role_key(role_key);
        let def = get_builtin_role(canonical).or_else(|| get_builtin_role(role_key))?;
        let groups: Vec<String> = builtin_tool_groups(canonical)
            .iter()
            .map(|s| (*s).to_string())
            .collect();
        let all_tools = def.tool_names();
        let group_tools = resolve_tool_names(&groups, &[] as &[&str]);
        let explicit_tool_names: Vec<String> =
            all_tools.difference(&group_tools).cloned().collect();
        Some(Self {
            id: None,
            role_key: def.role_key.to_string(),
            name: def.name.to_string(),
            purpose: def.purpose.to_string(),
            instructions: def.instructions.to_string(),
            tool_groups: groups,
            tool_names: all_tools,
            explicit_tool_names,
            allow_mcp: def.allow_mcp,
            can_request_acceptance: def.can_request_acceptance,
            skill_ids: Vec::new(),
            environment_profile: None,
            is_builtin: true,
            enabled: true,
            scope: "builtin".to_string(),
        })
    }

    /// Преобразует запись БД `AgentProfile` в `ResolvedProfile`.
    pub fn from_row(row: &AgentProfile) -> Self {
        let tools = resolve_tool_names(&row.tool_groups, &row.tool_names);
        Self {
            id: Some(row.id),
            role_key: row.role_key.clone(),
            name: row.name.clone(),
            purpose: row.purpose.clone(),
            instructions: row.instructions.clone(),
            tool_groups: row.tool_groups.clone(),
            tool_names: tools,
            explicit_tool_names: row.tool_names.clone(),
            allow_mcp: row.allow_mcp,
            can_request_acceptance: row.can_request_acceptance,
            skill_ids: row.skill_ids.clone(),
            environment_profile: row.environment_profile.clone(),
            is_builtin: row.is_builtin,
            enabled: row.enabled,
            scope: if row.project_id.is_some() {
                "project".to_string()
            } else {
                "workspace".to_string()
            },
        }
    }
}

/// Проверяет формат ключа профиля (`^[a-z][a-z0-9_]{0,31}$`).
pub fn validate_role_key(role_key: &str) -> Result<String> {
    let cleaned = role_key.trim();
    if !ROLE_KEY_RE.is_match(cleaned) {
        return Err(AppError::validation(
            "Ключ профиля должен начинаться с латинской буквы и содержать до 32 символов [a-z0-9_]",
        ));
    }
    Ok(cleaned.to_string())
}

/// Проверяет формат slug навыка (`^[a-z][a-z0-9_-]{0,63}$`).
pub fn validate_skill_slug(slug: &str) -> Result<String> {
    let cleaned = slug.trim();
    if !SKILL_SLUG_RE.is_match(cleaned) {
        return Err(AppError::validation(
            "Slug навыка должен начинаться с латинской буквы и содержать до 64 символов [a-z0-9_-]",
        ));
    }
    Ok(cleaned.to_string())
}

/// Проверяет список групп тулзов по 9 каноническим `TOOL_GROUPS` (убирает дубликаты).
pub fn validate_tool_groups(groups: &[String]) -> Result<Vec<String>> {
    let mut cleaned = Vec::with_capacity(groups.len());
    for item in groups {
        let name = item.trim();
        if !is_valid_tool_group(name) {
            return Err(AppError::validation(format!(
                "Неизвестная группа тулзов: {name}"
            )));
        }
        if !cleaned.iter().any(|existing: &String| existing == name) {
            cleaned.push(name.to_string());
        }
    }
    Ok(cleaned)
}

fn clean_explicit_tool_names(tool_names: &[String]) -> Vec<String> {
    let set: BTreeSet<String> = tool_names
        .iter()
        .map(|s| s.trim())
        .filter(|s| !s.is_empty())
        .map(str::to_string)
        .collect();
    set.into_iter().collect()
}

/// Разрешает приоритет профилей: `project DB -> workspace DB -> synthetic builtin`.
///
/// Возвращает `None`, если профиль отключён в БД или неизвестен.
pub fn resolve_profile_precedence(
    rows: &[AgentProfile],
    role_key: &str,
) -> Option<ResolvedProfile> {
    let candidates = role_alias_candidates(role_key);
    for is_project in [true, false] {
        for candidate in &candidates {
            if let Some(row) = rows
                .iter()
                .find(|r| (r.project_id.is_some() == is_project) && r.role_key == *candidate)
            {
                return if row.enabled {
                    Some(ResolvedProfile::from_row(row))
                } else {
                    None
                };
            }
        }
    }
    ResolvedProfile::from_builtin(role_key)
}

/// Каталог эффективных профилей проекта: встроенные + переопределения workspace/project.
pub async fn list_project_profiles(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    include_disabled: bool,
) -> Result<Vec<ResolvedProfile>> {
    let sql = format!(
        "SELECT {PROFILE_COLUMNS} FROM agent_profiles \
         WHERE workspace_id = $1 AND (project_id IS NULL OR project_id = $2)"
    );
    let mut rows: Vec<AgentProfile> = sqlx::query_as(&sql)
        .bind(workspace_id)
        .bind(project_id)
        .fetch_all(&mut *conn)
        .await?;

    let mut merged: BTreeMap<String, ResolvedProfile> = BTreeMap::new();
    for &key in CANONICAL_ROLE_KEYS {
        if let Some(builtin) = ResolvedProfile::from_builtin(key) {
            merged.insert(key.to_string(), builtin);
        }
    }
    // Сначала workspace-записи, затем project-записи перекрывают их.
    rows.sort_by(|a, b| {
        a.project_id
            .is_some()
            .cmp(&b.project_id.is_some())
            .then_with(|| a.role_key.cmp(&b.role_key))
    });
    for row in &rows {
        merged.insert(row.role_key.clone(), ResolvedProfile::from_row(row));
    }

    let mut ordered = Vec::with_capacity(merged.len());
    for &key in CANONICAL_ROLE_KEYS {
        if let Some(profile) = merged.remove(key)
            && (include_disabled || profile.enabled)
        {
            ordered.push(profile);
        }
    }
    for (_, profile) in merged {
        if include_disabled || profile.enabled {
            ordered.push(profile);
        }
    }
    Ok(ordered)
}

/// Ищет эффективный профиль роли по приоритету `project DB -> workspace DB -> builtin`.
pub async fn resolve_profile(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    role_key: &str,
) -> Result<Option<ResolvedProfile>> {
    let candidates = role_alias_candidates(role_key);
    let sql = format!(
        "SELECT {PROFILE_COLUMNS} FROM agent_profiles \
         WHERE workspace_id = $1 \
           AND (project_id IS NULL OR project_id = $2) \
           AND role_key = ANY($3)"
    );
    let rows: Vec<AgentProfile> = sqlx::query_as(&sql)
        .bind(workspace_id)
        .bind(project_id)
        .bind(&candidates)
        .fetch_all(&mut *conn)
        .await?;

    Ok(resolve_profile_precedence(&rows, role_key))
}

/// Множество допустимых ключей профилей проекта (встроенные, псевдонимы и кастомные).
pub async fn known_profile_keys(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
) -> Result<HashSet<String>> {
    let profiles = list_project_profiles(conn, workspace_id, project_id, false).await?;
    let mut keys: HashSet<String> = profiles.into_iter().map(|p| p.role_key).collect();
    for &alias in crate::roles::ALL_ROLE_KEYS {
        if keys.contains(canonical_role_key(alias)) {
            keys.insert(alias.to_string());
        }
    }
    Ok(keys)
}

/// Входные параметры создания профиля агента.
#[derive(Debug, Clone)]
pub struct CreateProfileInput {
    pub workspace_id: Uuid,
    pub project_id: Option<Uuid>,
    pub role_key: String,
    pub name: String,
    pub purpose: String,
    pub instructions: String,
    pub tool_groups: Vec<String>,
    pub tool_names: Vec<String>,
    pub allow_mcp: bool,
    pub can_request_acceptance: bool,
    pub skill_ids: Vec<String>,
    pub environment_profile: Option<String>,
    pub enabled: bool,
}

/// Входные параметры частичного обновления/переопределения профиля агента.
#[derive(Debug, Clone, Default)]
pub struct UpdateProfileInput {
    pub name: Option<String>,
    pub purpose: Option<String>,
    pub instructions: Option<String>,
    pub tool_groups: Option<Vec<String>>,
    pub tool_names: Option<Vec<String>>,
    pub allow_mcp: Option<bool>,
    pub can_request_acceptance: Option<bool>,
    pub skill_ids: Option<Vec<String>>,
    pub environment_profile: Option<Option<String>>,
    pub enabled: Option<bool>,
}

/// Создаёт пользовательский или переопределённый профиль агента в БД и публикует `profile.created`.
pub async fn create_profile(
    conn: &mut PgConnection,
    input: CreateProfileInput,
) -> Result<AgentProfile> {
    let key = validate_role_key(&input.role_key)?;
    let clean_name = input.name.trim();
    if clean_name.is_empty() {
        return Err(AppError::validation(
            "Название профиля не может быть пустым",
        ));
    }
    let groups = validate_tool_groups(&input.tool_groups)?;
    let names = clean_explicit_tool_names(&input.tool_names);
    let env_profile = input
        .environment_profile
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string);
    let is_builtin = CANONICAL_ROLE_KEYS.contains(&key.as_str());
    let id = Uuid::new_v4();
    let now = Utc::now();

    let sql = format!(
        "INSERT INTO agent_profiles ( \
            id, workspace_id, project_id, role_key, name, purpose, instructions, \
            tool_groups, tool_names, allow_mcp, can_request_acceptance, skill_ids, \
            environment_profile, is_builtin, enabled, created_at, updated_at \
         ) \
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $16) \
         RETURNING {PROFILE_COLUMNS}"
    );
    let res: std::result::Result<AgentProfile, sqlx::Error> = sqlx::query_as(&sql)
        .bind(id)
        .bind(input.workspace_id)
        .bind(input.project_id)
        .bind(&key)
        .bind(clean_name)
        .bind(input.purpose.trim())
        .bind(input.instructions.trim())
        .bind(sqlx::types::Json(&groups))
        .bind(sqlx::types::Json(&names))
        .bind(input.allow_mcp)
        .bind(input.can_request_acceptance)
        .bind(sqlx::types::Json(&input.skill_ids))
        .bind(&env_profile)
        .bind(is_builtin)
        .bind(input.enabled)
        .bind(now)
        .fetch_one(&mut *conn)
        .await;

    let row = match res {
        Ok(r) => r,
        Err(sqlx::Error::Database(db)) if db.code().as_deref() == Some("23505") => {
            return Err(AppError::conflict(format!(
                "Профиль с ключом {key} уже существует в этой области"
            )));
        }
        Err(err) => return Err(AppError::from(err)),
    };

    ensure_profile_events_registered();
    let ev = PublishInput::new(
        EVENT_PROFILE_CREATED,
        format!("profile:{}:created", row.id),
        json!({
            "entity_type": "agent_profile",
            "entity_id": row.id.to_string(),
            "workspace_id": row.workspace_id.to_string(),
            "project_id": row.project_id.map(|p| p.to_string()),
            "role_key": row.role_key,
            "is_builtin": row.is_builtin,
            "enabled": row.enabled,
            "tool_groups_count": row.tool_groups.len(),
            "skills_count": row.skill_ids.len(),
        }),
    )
    .with_workspace_id(row.workspace_id)
    .with_project_id_opt(row.project_id);
    let _ = publish_event(conn, &ev).await?;

    Ok(row)
}

/// Обновляет или создаёт проектное переопределение профиля агента (`FOR UPDATE`) и публикует
/// `profile.updated` и `role.updated`.
pub async fn upsert_project_profile(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    role_key: &str,
    input: UpdateProfileInput,
) -> Result<AgentProfile> {
    let key = validate_role_key(role_key)?;
    let select_sql = format!(
        "SELECT {PROFILE_COLUMNS} FROM agent_profiles \
         WHERE workspace_id = $1 AND project_id = $2 AND role_key = $3 \
         FOR UPDATE"
    );
    let existing: Option<AgentProfile> = sqlx::query_as(&select_sql)
        .bind(workspace_id)
        .bind(project_id)
        .bind(&key)
        .fetch_optional(&mut *conn)
        .await?;

    let Some(row) = existing else {
        let base = resolve_profile(conn, workspace_id, project_id, &key)
            .await?
            .ok_or_else(|| AppError::not_found(format!("Профиль {key} не найден")))?;
        let env_profile = match input.environment_profile {
            Some(v) => v,
            None => base.environment_profile,
        };
        return create_profile(
            conn,
            CreateProfileInput {
                workspace_id,
                project_id: Some(project_id),
                role_key: key,
                name: input.name.unwrap_or(base.name),
                purpose: input.purpose.unwrap_or(base.purpose),
                instructions: input.instructions.unwrap_or(base.instructions),
                tool_groups: input.tool_groups.unwrap_or(base.tool_groups),
                tool_names: input.tool_names.unwrap_or(base.explicit_tool_names),
                allow_mcp: input.allow_mcp.unwrap_or(base.allow_mcp),
                can_request_acceptance: input
                    .can_request_acceptance
                    .unwrap_or(base.can_request_acceptance),
                skill_ids: input.skill_ids.unwrap_or(base.skill_ids),
                environment_profile: env_profile,
                enabled: input.enabled.unwrap_or(base.enabled),
            },
        )
        .await;
    };

    let next_name = match input.name {
        Some(n) => {
            let trimmed = n.trim();
            if trimmed.is_empty() {
                return Err(AppError::validation(
                    "Название профиля не может быть пустым",
                ));
            }
            trimmed.to_string()
        }
        None => row.name,
    };
    let next_purpose = input
        .purpose
        .map(|s| s.trim().to_string())
        .unwrap_or(row.purpose);
    let next_instructions = input
        .instructions
        .map(|s| s.trim().to_string())
        .unwrap_or(row.instructions);
    let next_groups = match input.tool_groups {
        Some(g) => validate_tool_groups(&g)?,
        None => row.tool_groups,
    };
    let next_names = match input.tool_names {
        Some(n) => clean_explicit_tool_names(&n),
        None => row.tool_names,
    };
    let next_allow_mcp = input.allow_mcp.unwrap_or(row.allow_mcp);
    let next_can_accept = input
        .can_request_acceptance
        .unwrap_or(row.can_request_acceptance);
    let next_skills = input.skill_ids.unwrap_or(row.skill_ids);
    let next_env = match input.environment_profile {
        Some(opt) => opt
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_string),
        None => row.environment_profile,
    };
    let next_enabled = input.enabled.unwrap_or(row.enabled);
    let now = Utc::now();

    let update_sql = format!(
        "UPDATE agent_profiles \
         SET name = $2, purpose = $3, instructions = $4, tool_groups = $5, tool_names = $6, \
             allow_mcp = $7, can_request_acceptance = $8, skill_ids = $9, \
             environment_profile = $10, enabled = $11, updated_at = $12 \
         WHERE id = $1 \
         RETURNING {PROFILE_COLUMNS}"
    );
    let updated: AgentProfile = sqlx::query_as(&update_sql)
        .bind(row.id)
        .bind(&next_name)
        .bind(&next_purpose)
        .bind(&next_instructions)
        .bind(sqlx::types::Json(&next_groups))
        .bind(sqlx::types::Json(&next_names))
        .bind(next_allow_mcp)
        .bind(next_can_accept)
        .bind(sqlx::types::Json(&next_skills))
        .bind(&next_env)
        .bind(next_enabled)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    ensure_profile_events_registered();
    let suffix = Uuid::new_v4();
    let payload = json!({
        "entity_type": "agent_profile",
        "entity_id": updated.id.to_string(),
        "workspace_id": workspace_id.to_string(),
        "project_id": project_id.to_string(),
        "role_key": updated.role_key,
        "enabled": updated.enabled,
        "tool_groups_count": updated.tool_groups.len(),
        "skills_count": updated.skill_ids.len(),
    });
    let ev_profile = PublishInput::new(
        EVENT_PROFILE_UPDATED,
        format!("profile:{}:updated:{suffix}", updated.id),
        payload.clone(),
    )
    .with_workspace_id(workspace_id)
    .with_project_id(project_id);
    let _ = publish_event(conn, &ev_profile).await?;

    let ev_role = PublishInput::new(
        EVENT_ROLE_UPDATED,
        format!("role:{}:{}:updated:{suffix}", project_id, updated.role_key),
        payload,
    )
    .with_workspace_id(workspace_id)
    .with_project_id(project_id);
    let _ = publish_event(conn, &ev_role).await?;

    Ok(updated)
}

/// Удаляет пользовательский профиль или проектное переопределение встроенного (`profile.deleted`).
pub async fn delete_project_profile(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    role_key: &str,
) -> Result<()> {
    let key = validate_role_key(role_key)?;
    let deleted_id: Option<Uuid> = sqlx::query_scalar(
        "DELETE FROM agent_profiles \
         WHERE workspace_id = $1 AND project_id = $2 AND role_key = $3 \
         RETURNING id",
    )
    .bind(workspace_id)
    .bind(project_id)
    .bind(&key)
    .fetch_optional(&mut *conn)
    .await?;

    let Some(id) = deleted_id else {
        return Err(AppError::not_found(format!(
            "Проектный профиль {key} не найден"
        )));
    };

    ensure_profile_events_registered();
    let ev = PublishInput::new(
        EVENT_PROFILE_DELETED,
        format!("profile:{id}:deleted"),
        json!({
            "entity_type": "agent_profile",
            "entity_id": id.to_string(),
            "workspace_id": workspace_id.to_string(),
            "project_id": project_id.to_string(),
            "role_key": key,
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id(project_id);
    let _ = publish_event(conn, &ev).await?;

    Ok(())
}

// --- CRUD навыков (`project_skills`) ---

/// Входные параметры создания навыка агентов.
#[derive(Debug, Clone)]
pub struct CreateSkillInput {
    pub workspace_id: Uuid,
    pub project_id: Option<Uuid>,
    pub slug: String,
    pub name: String,
    pub description: String,
    pub content: String,
    pub enabled: bool,
}

/// Входные параметры обновления навыка агентов.
#[derive(Debug, Clone, Default)]
pub struct UpdateSkillInput {
    pub name: Option<String>,
    pub description: Option<String>,
    pub content: Option<String>,
    pub enabled: Option<bool>,
}

/// Возвращает навыки workspace и проекта (проектные перекрывают одноимённые по `slug`).
pub async fn list_project_skills(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
) -> Result<Vec<ProjectSkill>> {
    let sql = format!(
        "SELECT {SKILL_COLUMNS} FROM project_skills \
         WHERE workspace_id = $1 AND (project_id IS NULL OR project_id = $2) \
         ORDER BY slug ASC, created_at ASC"
    );
    let mut rows: Vec<ProjectSkill> = sqlx::query_as(&sql)
        .bind(workspace_id)
        .bind(project_id)
        .fetch_all(&mut *conn)
        .await?;

    rows.sort_by(|a, b| {
        a.project_id
            .is_some()
            .cmp(&b.project_id.is_some())
            .then_with(|| a.slug.cmp(&b.slug))
    });
    let mut by_slug: BTreeMap<String, ProjectSkill> = BTreeMap::new();
    for row in rows {
        by_slug.insert(row.slug.clone(), row);
    }
    Ok(by_slug.into_values().collect())
}

/// Загружает включённые навыки профиля по их строковым UUID.
pub async fn load_skills_by_ids(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    skill_ids: &[String],
) -> Result<Vec<ProjectSkill>> {
    let parsed: Vec<Uuid> = skill_ids
        .iter()
        .filter_map(|raw| Uuid::parse_str(raw.trim()).ok())
        .collect();
    if parsed.is_empty() {
        return Ok(Vec::new());
    }
    let sql = format!(
        "SELECT {SKILL_COLUMNS} FROM project_skills \
         WHERE workspace_id = $1 AND id = ANY($2) AND enabled = true \
         ORDER BY slug ASC"
    );
    let rows: Vec<ProjectSkill> = sqlx::query_as(&sql)
        .bind(workspace_id)
        .bind(&parsed)
        .fetch_all(&mut *conn)
        .await?;
    Ok(rows)
}

/// Создаёт навык в БД и публикует `skill.created`.
pub async fn create_skill(
    conn: &mut PgConnection,
    input: CreateSkillInput,
) -> Result<ProjectSkill> {
    let clean_slug = validate_skill_slug(&input.slug)?;
    let clean_name = input.name.trim();
    let clean_content = input.content.trim();
    if clean_name.is_empty() || clean_content.is_empty() {
        return Err(AppError::validation(
            "Название и содержимое навыка обязательны",
        ));
    }

    let id = Uuid::new_v4();
    let now = Utc::now();
    let sql = format!(
        "INSERT INTO project_skills ( \
            id, workspace_id, project_id, slug, name, description, content, enabled, \
            created_at, updated_at \
         ) \
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $9) \
         RETURNING {SKILL_COLUMNS}"
    );
    let res: std::result::Result<ProjectSkill, sqlx::Error> = sqlx::query_as(&sql)
        .bind(id)
        .bind(input.workspace_id)
        .bind(input.project_id)
        .bind(&clean_slug)
        .bind(clean_name)
        .bind(input.description.trim())
        .bind(clean_content)
        .bind(input.enabled)
        .bind(now)
        .fetch_one(&mut *conn)
        .await;

    let row = match res {
        Ok(r) => r,
        Err(sqlx::Error::Database(db)) if db.code().as_deref() == Some("23505") => {
            return Err(AppError::conflict(format!(
                "Навык со slug {clean_slug} уже существует"
            )));
        }
        Err(err) => return Err(AppError::from(err)),
    };

    ensure_profile_events_registered();
    let ev = PublishInput::new(
        EVENT_SKILL_CREATED,
        format!("skill:{}:created", row.id),
        json!({
            "entity_type": "project_skill",
            "entity_id": row.id.to_string(),
            "workspace_id": row.workspace_id.to_string(),
            "project_id": row.project_id.map(|p| p.to_string()),
            "slug": row.slug,
            "enabled": row.enabled,
            "content_length": row.content.chars().count(),
        }),
    )
    .with_workspace_id(row.workspace_id)
    .with_project_id_opt(row.project_id);
    let _ = publish_event(conn, &ev).await?;

    Ok(row)
}

/// Обновляет навык workspace или конкретного проекта (`FOR UPDATE`) и публикует `skill.updated`.
///
/// При `project_id = Some(pid)` изменяет только проектный навык `project_id = pid`;
/// при `project_id = None` — только навык уровня workspace (`project_id IS NULL`).
pub async fn update_skill(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Option<Uuid>,
    skill_id: Uuid,
    input: UpdateSkillInput,
) -> Result<ProjectSkill> {
    let row: ProjectSkill = if let Some(pid) = project_id {
        let select_sql = format!(
            "SELECT {SKILL_COLUMNS} FROM project_skills \
             WHERE id = $1 AND workspace_id = $2 AND project_id = $3 \
             FOR UPDATE"
        );
        sqlx::query_as(&select_sql)
            .bind(skill_id)
            .bind(workspace_id)
            .bind(pid)
            .fetch_optional(&mut *conn)
            .await?
    } else {
        let select_sql = format!(
            "SELECT {SKILL_COLUMNS} FROM project_skills \
             WHERE id = $1 AND workspace_id = $2 AND project_id IS NULL \
             FOR UPDATE"
        );
        sqlx::query_as(&select_sql)
            .bind(skill_id)
            .bind(workspace_id)
            .fetch_optional(&mut *conn)
            .await?
    }
    .ok_or_else(|| AppError::not_found("Навык не найден"))?;

    let next_name = match input.name {
        Some(n) => {
            let trimmed = n.trim();
            if trimmed.is_empty() {
                return Err(AppError::validation("Название навыка не может быть пустым"));
            }
            trimmed.to_string()
        }
        None => row.name,
    };
    let next_description = input
        .description
        .map(|s| s.trim().to_string())
        .unwrap_or(row.description);
    let next_content = match input.content {
        Some(c) => {
            let trimmed = c.trim();
            if trimmed.is_empty() {
                return Err(AppError::validation(
                    "Содержимое навыка не может быть пустым",
                ));
            }
            trimmed.to_string()
        }
        None => row.content,
    };
    let next_enabled = input.enabled.unwrap_or(row.enabled);
    let now = Utc::now();

    let update_sql = format!(
        "UPDATE project_skills \
         SET name = $2, description = $3, content = $4, enabled = $5, updated_at = $6 \
         WHERE id = $1 \
         RETURNING {SKILL_COLUMNS}"
    );
    let updated: ProjectSkill = sqlx::query_as(&update_sql)
        .bind(row.id)
        .bind(&next_name)
        .bind(&next_description)
        .bind(&next_content)
        .bind(next_enabled)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    ensure_profile_events_registered();
    let ev = PublishInput::new(
        EVENT_SKILL_UPDATED,
        format!("skill:{}:updated:{}", updated.id, Uuid::new_v4()),
        json!({
            "entity_type": "project_skill",
            "entity_id": updated.id.to_string(),
            "workspace_id": workspace_id.to_string(),
            "project_id": updated.project_id.map(|p| p.to_string()),
            "slug": updated.slug,
            "enabled": updated.enabled,
            "content_length": updated.content.chars().count(),
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id_opt(updated.project_id);
    let _ = publish_event(conn, &ev).await?;

    Ok(updated)
}

/// Удаляет навык workspace или конкретного проекта и публикует `skill.deleted`.
///
/// При `project_id = Some(pid)` удаляет только проектный навык `project_id = pid`;
/// при `project_id = None` — только навык уровня workspace (`project_id IS NULL`).
pub async fn delete_skill(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Option<Uuid>,
    skill_id: Uuid,
) -> Result<()> {
    let deleted: Option<(Uuid, Option<Uuid>, String)> = if let Some(pid) = project_id {
        sqlx::query_as(
            "DELETE FROM project_skills \
             WHERE id = $1 AND workspace_id = $2 AND project_id = $3 \
             RETURNING id, project_id, slug",
        )
        .bind(skill_id)
        .bind(workspace_id)
        .bind(pid)
        .fetch_optional(&mut *conn)
        .await?
    } else {
        sqlx::query_as(
            "DELETE FROM project_skills \
             WHERE id = $1 AND workspace_id = $2 AND project_id IS NULL \
             RETURNING id, project_id, slug",
        )
        .bind(skill_id)
        .bind(workspace_id)
        .fetch_optional(&mut *conn)
        .await?
    };

    let Some((id, project_id, slug)) = deleted else {
        return Err(AppError::not_found("Навык не найден"));
    };

    ensure_profile_events_registered();
    let ev = PublishInput::new(
        EVENT_SKILL_DELETED,
        format!("skill:{id}:deleted"),
        json!({
            "entity_type": "project_skill",
            "entity_id": id.to_string(),
            "workspace_id": workspace_id.to_string(),
            "project_id": project_id.map(|p| p.to_string()),
            "slug": slug,
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id_opt(project_id);
    let _ = publish_event(conn, &ev).await?;

    Ok(())
}

// --- Сборка системного промпта, подгрузка правил репо и `build_role_context` ---

/// Навык для включения в системный промпт.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SkillContext {
    pub name: String,
    pub content: String,
}

/// Контекст текущего узла DAG для системного промпта роли.
#[derive(Debug, Clone, PartialEq)]
pub struct GraphNodeContext {
    pub node_key: String,
    pub allowed_outcomes: Vec<String>,
    pub output_schema: Option<Value>,
    pub node_instructions: Option<String>,
    pub git_branch: Option<String>,
}

/// Входной handoff шага/узла для системного промпта.
#[derive(Debug, Clone, PartialEq)]
pub struct HandoffInput {
    pub from_role: String,
    pub to_role: String,
    pub summary: String,
    pub payload: Map<String, Value>,
}

/// Краткий контекст артефакта задачи для системного промпта.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ArtifactContext {
    pub kind: String,
    pub title: String,
    pub content: Option<String>,
    pub url: Option<String>,
}

/// Ответ человека на вопрос по задаче для системного промпта.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct QuestionAnswer {
    pub question: String,
    pub answer: String,
}

/// Входные данные для чистой сборки системного промпта роли/ассистента.
#[derive(Debug, Clone, Default)]
pub struct SystemPromptInput {
    pub role_name: String,
    pub instructions: String,
    pub task_title: Option<String>,
    pub task_description: String,
    pub handoff: Option<HandoffInput>,
    pub artifacts: Vec<ArtifactContext>,
    pub question_answers: Vec<QuestionAnswer>,
    pub skills: Vec<SkillContext>,
    pub repo_rules: Option<String>,
    pub graph_context: Option<GraphNodeContext>,
    pub available_tools: Vec<String>,
    pub secrets: Vec<String>,
}

/// Разделяет входной `input_payload` узла/шага на сводку (`_summary`/`summary`) и данные.
pub fn split_handoff_input(raw: Option<&Value>) -> (String, Map<String, Value>) {
    let Some(obj) = raw.and_then(Value::as_object) else {
        return (String::new(), Map::new());
    };
    let mut data = obj.clone();
    let summary = if let Some(Value::String(s)) = data.remove("_summary") {
        s
    } else if let Some(Value::String(s)) = data.get("summary") {
        s.clone()
    } else {
        String::new()
    };
    (summary, data)
}

/// Читает файлы правил репозитория (`AGENTS.md`, `CLAUDE.md`, `.berry/rules.md`, до 16 KiB каждый)
/// из локальной директории рабочей копии с защитой от выхода за пределы корня.
pub fn load_repo_rules_from_dir(workspace_dir: &Path) -> String {
    let Ok(root) = fs::canonicalize(workspace_dir) else {
        return String::new();
    };
    if !root.is_dir() {
        return String::new();
    }
    let mut sections = Vec::new();
    for &rel_path in REPO_RULE_FILES {
        let candidate = root.join(rel_path);
        let Ok(resolved) = fs::canonicalize(&candidate) else {
            continue;
        };
        if !resolved.starts_with(&root) || !resolved.is_file() {
            continue;
        }
        let Ok(bytes) = fs::read(&resolved) else {
            continue;
        };
        let slice = if bytes.len() > MAX_REPO_RULE_FILE_BYTES {
            &bytes[..MAX_REPO_RULE_FILE_BYTES]
        } else {
            &bytes
        };
        let text = String::from_utf8_lossy(slice).trim().to_string();
        if !text.is_empty() {
            sections.push(format!("### {rel_path}\n{text}"));
        }
    }
    sections.join("\n\n")
}

async fn read_git_blob(mirror_dir: &Path, git_ref: &str, rel_path: &str) -> String {
    let mut cmd = Command::new("git");
    cmd.arg("-c")
        .arg("core.hooksPath=/dev/null")
        .arg("-c")
        .arg("core.fsmonitor=false")
        .arg("-c")
        .arg("protocol.ext.allow=never")
        .arg("-c")
        .arg("protocol.git.allow=never")
        .arg("-c")
        .arg("protocol.ssh.allow=never")
        .arg("-c")
        .arg("protocol.file.allow=never")
        .arg("--git-dir")
        .arg(mirror_dir)
        .arg("show")
        .arg(format!("{git_ref}:{rel_path}"));

    let Ok(Ok(output)) = tokio::time::timeout(Duration::from_secs(5), cmd.output()).await else {
        return String::new();
    };
    if !output.status.success() || output.stdout.is_empty() {
        return String::new();
    }
    let slice = if output.stdout.len() > MAX_REPO_RULE_FILE_BYTES {
        &output.stdout[..MAX_REPO_RULE_FILE_BYTES]
    } else {
        &output.stdout
    };
    String::from_utf8_lossy(slice).trim().to_string()
}

/// Определяет путь bare-зеркала проекта: сначала `<sandbox_root>/repos/<pid>.git`,
/// затем legacy-путь `<sandbox_root>/mirrors/<pid>.git`.
pub fn resolve_project_mirror_dir(sandbox_root: &Path, project_id: Uuid) -> Option<PathBuf> {
    let primary = sandbox_root.join("repos").join(format!("{project_id}.git"));
    if primary.is_dir() {
        return Some(primary);
    }
    let legacy = sandbox_root
        .join("mirrors")
        .join(format!("{project_id}.git"));
    if legacy.is_dir() {
        return Some(legacy);
    }
    None
}

/// Загружает правила репозитория из рабочей копии или bare-зеркала проекта
/// (`<sandbox_root>/repos/<pid>.git`, с fallback на `mirrors/<pid>.git`).
pub async fn load_repo_rules_for_project(
    settings: &Settings,
    project_id: Uuid,
    git_branch: Option<&str>,
    workspace_dir: Option<&Path>,
) -> String {
    if let Some(dir) = workspace_dir {
        let dir_owned = dir.to_path_buf();
        let from_dir = tokio::task::spawn_blocking(move || load_repo_rules_from_dir(&dir_owned))
            .await
            .unwrap_or_default();
        if !from_dir.is_empty() {
            return from_dir;
        }
    }

    let Some(mirror_dir) =
        resolve_project_mirror_dir(Path::new(&settings.sandbox_root), project_id)
    else {
        return String::new();
    };

    let target_ref = git_branch
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or("HEAD");
    let mut sections = Vec::new();
    for &rel_path in REPO_RULE_FILES {
        let mut content = read_git_blob(&mirror_dir, target_ref, rel_path).await;
        if content.is_empty() && target_ref != "HEAD" {
            content = read_git_blob(&mirror_dir, "HEAD", rel_path).await;
        }
        if !content.is_empty() {
            sections.push(format!("### {rel_path}\n{content}"));
        }
    }
    sections.join("\n\n")
}

fn mask_text(text: &str, secrets: &[String]) -> String {
    redact_str_with_secrets(text, secrets)
}

fn mask_json_value(value: &Value, secrets: &[String]) -> Value {
    match value {
        Value::String(s) => Value::String(mask_text(s, secrets)),
        Value::Array(items) => Value::Array(
            items
                .iter()
                .map(|item| mask_json_value(item, secrets))
                .collect(),
        ),
        Value::Object(map) => Value::Object(mask_json_map(map, secrets)),
        other => other.clone(),
    }
}

fn mask_json_map(map: &Map<String, Value>, secrets: &[String]) -> Map<String, Value> {
    let mut sorted = BTreeMap::new();
    for (k, v) in map {
        let masked = if is_sensitive_key(k) {
            Value::String(MASK.to_string())
        } else {
            mask_json_value(v, secrets)
        };
        sorted.insert(k.clone(), masked);
    }
    sorted.into_iter().collect()
}

/// Собирает системный промпт роли/ассистента с обязательной редакцией секретов во всех секциях.
pub fn build_system_prompt(input: &SystemPromptInput) -> String {
    let mut blocks = Vec::new();
    blocks.push(format!("Роль: {}.", input.role_name.trim()));
    let instr = mask_text(input.instructions.trim(), &input.secrets);
    if !instr.is_empty() {
        blocks.push(instr);
    }

    if !input.available_tools.is_empty() {
        let sorted: BTreeSet<&str> = input.available_tools.iter().map(String::as_str).collect();
        let joined: Vec<&str> = sorted.into_iter().collect();
        blocks.push(format!("Доступные тулзы: {}.", joined.join(", ")));
    }

    if !input.skills.is_empty() {
        let mut lines = vec!["Навыки профиля:".to_string()];
        for skill in &input.skills {
            lines.push(format!(
                "## {}",
                mask_text(skill.name.trim(), &input.secrets)
            ));
            lines.push(mask_text(skill.content.trim(), &input.secrets));
        }
        blocks.push(lines.join("\n"));
    }

    if let Some(rules) = input
        .repo_rules
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        blocks.push(format!(
            "Правила репозитория:\n{}",
            mask_text(rules, &input.secrets)
        ));
    }

    if let Some(raw_title) = input.task_title.as_deref() {
        let title = mask_text(raw_title.trim(), &input.secrets);
        if !title.is_empty() {
            let mut lines = vec![format!("Задача: {title}")];
            let desc = mask_text(input.task_description.trim(), &input.secrets);
            if !desc.is_empty() {
                lines.push(format!("Описание: {desc}"));
            }
            blocks.push(lines.join("\n"));
        }
    }

    if let Some(ctx) = &input.graph_context {
        let mut lines = vec![
            "Контекст графа выполнения:".to_string(),
            format!("Текущий узел: {}", ctx.node_key),
        ];
        if let Some(branch) = ctx
            .git_branch
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            lines.push(format!("Рабочая ветка git: {branch}"));
        }
        if ctx.allowed_outcomes.is_empty() {
            lines.push(
                "Узел терминальный: вызови handoff с исходом success или failure.".to_string(),
            );
        } else {
            lines.push(format!(
                "Допустимые исходы handoff: {}",
                ctx.allowed_outcomes.join(", ")
            ));
        }
        if let Some(node_instr) = ctx
            .node_instructions
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            lines.push(format!(
                "Инструкция узла: {}",
                mask_text(node_instr, &input.secrets)
            ));
        }
        if let Some(schema) = &ctx.output_schema {
            lines.push("Обязательная JSON Schema для поля details в handoff:".to_string());
            if let Ok(pretty) = serde_json::to_string_pretty(schema) {
                lines.push(pretty);
            }
        }
        blocks.push(lines.join("\n"));
    }

    if let Some(handoff) = &input.handoff {
        let mut lines = vec!["Входной handoff:".to_string()];
        if !handoff.from_role.trim().is_empty() {
            lines.push(format!("От роли: {}", handoff.from_role.trim()));
        }
        lines.push(format!("Получатель: {}", handoff.to_role.trim()));
        let summary = mask_text(handoff.summary.trim(), &input.secrets);
        if !summary.is_empty() {
            lines.push(format!("Сводка: {summary}"));
        }
        let masked_payload = mask_json_map(&handoff.payload, &input.secrets);
        if !masked_payload.is_empty() {
            if let Some(comment) = masked_payload
                .get("comment")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
            {
                lines.push(format!("Комментарий человека при доработке: {comment}"));
            }
            lines.push("Payload:".to_string());
            if let Ok(pretty) = serde_json::to_string_pretty(&Value::Object(masked_payload)) {
                lines.push(pretty);
            }
        }
        blocks.push(lines.join("\n"));
    }

    if !input.artifacts.is_empty() {
        let mut lines = vec!["Артефакты задачи:".to_string()];
        for art in &input.artifacts {
            lines.push(format!(
                "- {}: {}",
                art.kind,
                mask_text(art.title.trim(), &input.secrets)
            ));
            if let Some(content) = art
                .content
                .as_deref()
                .map(str::trim)
                .filter(|s| !s.is_empty())
            {
                lines.push(format!(
                    "  Содержимое: {}",
                    mask_text(content, &input.secrets)
                ));
            }
            if let Some(url) = art.url.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
                lines.push(format!("  Ссылка: {}", mask_text(url, &input.secrets)));
            }
        }
        blocks.push(lines.join("\n"));
    }

    if !input.question_answers.is_empty() {
        let mut lines = vec!["Ответы на вопросы по задаче:".to_string()];
        for qa in &input.question_answers {
            lines.push(format!(
                "- Вопрос: {}",
                mask_text(qa.question.trim(), &input.secrets)
            ));
            lines.push(format!(
                "  Ответ: {}",
                mask_text(qa.answer.trim(), &input.secrets)
            ));
        }
        blocks.push(lines.join("\n"));
    }

    blocks.join("\n\n")
}

/// Дополнительные параметры сборки `berry_agent::RoleContext` для хода.
#[derive(Debug, Clone, Default)]
pub struct RoleContextBuildOptions {
    pub in_workflow_run: bool,
    pub node_execution_id: Option<Uuid>,
    pub graph_context: Option<GraphNodeContext>,
    pub allowed_outcomes: Vec<String>,
    pub output_schema: Option<Value>,
    pub secrets: Vec<String>,
    pub workspace_dir: Option<PathBuf>,
}

/// Разрешает профиль сессии (основная `coordinator`/`pair` или роль из БД/builtin),
/// загружает навыки, правила репозитория, задачу, handoff, артефакты и ответы на вопросы,
/// и собирает готовый `berry_agent::RoleContext` с отредактированным системным промптом.
pub async fn build_role_context(
    conn: &mut PgConnection,
    agent_session: &AgentSession,
    settings: &Settings,
    options: RoleContextBuildOptions,
) -> Result<RoleContext> {
    let git_branch = options
        .graph_context
        .as_ref()
        .and_then(|g| g.git_branch.as_deref());
    let repo_rules = load_repo_rules_for_project(
        settings,
        agent_session.project_id,
        git_branch,
        options.workspace_dir.as_deref(),
    )
    .await;
    let repo_rules_opt = if repo_rules.is_empty() {
        None
    } else {
        Some(repo_rules)
    };

    let mut excluded_tools = Vec::new();
    if options.in_workflow_run {
        excluded_tools.push(OFFICE_TOOL_REQUEST_ACCEPTANCE.to_string());
    }

    // Основная сессия без `role_key`: `Direct Pair Mode` или `Coordinator`.
    if agent_session.role_key.is_none() {
        if agent_session.assistant_mode == ASSISTANT_MODE_PAIR {
            let pair = pair_mode_role_definition();
            let tool_list: Vec<String> = pair.tool_names().into_iter().collect();
            let prompt = build_system_prompt(&SystemPromptInput {
                role_name: pair.name.to_string(),
                instructions: pair.instructions.to_string(),
                repo_rules: repo_rules_opt,
                available_tools: tool_list.clone(),
                secrets: options.secrets,
                ..SystemPromptInput::default()
            });
            return Ok(RoleContext {
                role_key: Some(ROLE_COORDINATOR.to_string()),
                fallback_role_keys: vec!["ceo".to_string()],
                system_prompt: Some(prompt),
                allowed_tool_names: Some(tool_list),
                excluded_tools,
                allow_mcp: pair.allow_mcp,
                in_workflow_run: options.in_workflow_run,
                node_execution_id: options
                    .node_execution_id
                    .or(agent_session.node_execution_id),
                allowed_outcomes: options.allowed_outcomes,
                output_schema: options.output_schema,
            });
        }

        let profile = resolve_profile(
            conn,
            agent_session.workspace_id,
            agent_session.project_id,
            ROLE_COORDINATOR,
        )
        .await?
        .or_else(|| ResolvedProfile::from_builtin(ROLE_COORDINATOR))
        .ok_or_else(|| AppError::internal("Встроенный профиль coordinator отсутствует"))?;

        let skills =
            load_skill_contexts(conn, agent_session.workspace_id, &profile.skill_ids).await?;
        let tool_list: Vec<String> = profile.tool_names.iter().cloned().collect();
        let prompt = build_system_prompt(&SystemPromptInput {
            role_name: profile.name.clone(),
            instructions: profile.instructions.clone(),
            skills,
            repo_rules: repo_rules_opt,
            available_tools: tool_list.clone(),
            secrets: options.secrets,
            ..SystemPromptInput::default()
        });
        return Ok(RoleContext {
            role_key: Some(profile.role_key.clone()),
            fallback_role_keys: role_alias_candidates(&profile.role_key)
                .into_iter()
                .filter(|k| k != &profile.role_key)
                .collect(),
            system_prompt: Some(prompt),
            allowed_tool_names: Some(tool_list),
            excluded_tools,
            allow_mcp: profile.allow_mcp,
            in_workflow_run: options.in_workflow_run,
            node_execution_id: options
                .node_execution_id
                .or(agent_session.node_execution_id),
            allowed_outcomes: options.allowed_outcomes,
            output_schema: options.output_schema,
        });
    }

    let role_key = agent_session
        .role_key
        .as_deref()
        .unwrap_or(ROLE_COORDINATOR);
    let Some(profile) = resolve_profile(
        conn,
        agent_session.workspace_id,
        agent_session.project_id,
        role_key,
    )
    .await?
    else {
        tracing::warn!(role_key = %role_key, "office.role_unknown");
        return Ok(RoleContext {
            role_key: Some(role_key.to_string()),
            fallback_role_keys: role_alias_candidates(role_key)
                .into_iter()
                .filter(|k| k != role_key)
                .collect(),
            excluded_tools,
            in_workflow_run: options.in_workflow_run,
            node_execution_id: options
                .node_execution_id
                .or(agent_session.node_execution_id),
            allowed_outcomes: options.allowed_outcomes,
            output_schema: options.output_schema,
            ..RoleContext::default()
        });
    };

    let skills = load_skill_contexts(conn, agent_session.workspace_id, &profile.skill_ids).await?;
    let (task_title, task_description, artifacts, question_answers) =
        load_task_prompt_data(conn, agent_session.workspace_id, agent_session.task_id).await?;
    let handoff = load_handoff_input(conn, agent_session).await?;
    let tool_list: Vec<String> = profile
        .tool_names
        .iter()
        .filter(|t| !excluded_tools.contains(t))
        .cloned()
        .collect();

    let prompt = build_system_prompt(&SystemPromptInput {
        role_name: profile.name.clone(),
        instructions: profile.instructions.clone(),
        task_title: Some(task_title),
        task_description,
        handoff,
        artifacts,
        question_answers,
        skills,
        repo_rules: repo_rules_opt,
        graph_context: options.graph_context,
        available_tools: tool_list.clone(),
        secrets: options.secrets,
    });

    let fallbacks: Vec<String> = role_alias_candidates(&profile.role_key)
        .into_iter()
        .filter(|k| k != &profile.role_key)
        .collect();

    Ok(RoleContext {
        role_key: Some(profile.role_key),
        fallback_role_keys: fallbacks,
        system_prompt: Some(prompt),
        allowed_tool_names: Some(tool_list),
        excluded_tools,
        allow_mcp: profile.allow_mcp,
        in_workflow_run: options.in_workflow_run,
        node_execution_id: options
            .node_execution_id
            .or(agent_session.node_execution_id),
        allowed_outcomes: options.allowed_outcomes,
        output_schema: options.output_schema,
    })
}

async fn load_skill_contexts(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    skill_ids: &[String],
) -> Result<Vec<SkillContext>> {
    let rows = load_skills_by_ids(conn, workspace_id, skill_ids).await?;
    Ok(rows
        .into_iter()
        .map(|row| SkillContext {
            name: row.name,
            content: row.content,
        })
        .collect())
}

async fn load_task_prompt_data(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    task_id: Option<Uuid>,
) -> Result<(String, String, Vec<ArtifactContext>, Vec<QuestionAnswer>)> {
    let Some(tid) = task_id else {
        return Ok((
            DEFAULT_TASK_TITLE.to_string(),
            String::new(),
            Vec::new(),
            Vec::new(),
        ));
    };

    let task_row: Option<(String, String)> =
        sqlx::query_as("SELECT title, description FROM tasks WHERE id = $1 AND workspace_id = $2")
            .bind(tid)
            .bind(workspace_id)
            .fetch_optional(&mut *conn)
            .await?;

    let Some((title, description)) = task_row else {
        return Ok((
            DEFAULT_TASK_TITLE.to_string(),
            String::new(),
            Vec::new(),
            Vec::new(),
        ));
    };

    let artifacts = list_task_artifacts(conn, workspace_id, tid)
        .await?
        .into_iter()
        .map(|a| ArtifactContext {
            kind: a.kind.as_str().to_string(),
            title: a.title,
            content: a.content,
            url: a.url,
        })
        .collect();

    let qa_rows: Vec<(String, Option<String>)> = sqlx::query_as(
        "SELECT question, answer FROM questions \
         WHERE task_id = $1 AND status = $2 \
         ORDER BY asked_at ASC",
    )
    .bind(tid)
    .bind(QUESTION_ANSWERED)
    .fetch_all(&mut *conn)
    .await?;

    let answers = qa_rows
        .into_iter()
        .map(|(q, a)| QuestionAnswer {
            question: q,
            answer: a.unwrap_or_default(),
        })
        .collect();

    Ok((title, description, artifacts, answers))
}

async fn load_handoff_input(
    conn: &mut PgConnection,
    agent_session: &AgentSession,
) -> Result<Option<HandoffInput>> {
    if let Some(exec_id) = agent_session.node_execution_id {
        let row: Option<(Option<String>, Option<String>, Value)> = sqlx::query_as(
            "SELECT from_role, role_key, input_payload FROM node_executions WHERE id = $1",
        )
        .bind(exec_id)
        .fetch_optional(&mut *conn)
        .await?;

        if let Some((from_role, role_key, raw_payload)) = row {
            let (summary, payload) = split_handoff_input(Some(&raw_payload));
            let from = from_role.unwrap_or_default();
            if from.is_empty() && summary.is_empty() && payload.is_empty() {
                return Ok(None);
            }
            return Ok(Some(HandoffInput {
                from_role: from,
                to_role: role_key
                    .or_else(|| agent_session.role_key.clone())
                    .unwrap_or_default(),
                summary,
                payload,
            }));
        }
    }

    if let Some(step_id) = agent_session.step_id {
        let row: Option<(Option<String>, String, Value)> = sqlx::query_as(
            "SELECT from_role, role_key, input_payload FROM task_steps WHERE id = $1",
        )
        .bind(step_id)
        .fetch_optional(&mut *conn)
        .await?;

        if let Some((from_role, role_key, raw_payload)) = row {
            let (summary, payload) = split_handoff_input(Some(&raw_payload));
            let from = from_role.unwrap_or_default();
            if from.is_empty() && summary.is_empty() && payload.is_empty() {
                return Ok(None);
            }
            return Ok(Some(HandoffInput {
                from_role: from,
                to_role: role_key,
                summary,
                payload,
            }));
        }
    }

    Ok(None)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::roles::{ROLE_ENGINEER, TOOL_GROUP_REPO_READ};

    #[test]
    fn validates_role_key_and_skill_slug_regexes() {
        assert_eq!(validate_role_key("engineer").unwrap(), "engineer");
        assert_eq!(validate_role_key("qa_e2e").unwrap(), "qa_e2e");
        assert_eq!(validate_role_key("a").unwrap(), "a");
        assert_eq!(
            validate_role_key(&format!("a{}", "0".repeat(31)))
                .unwrap()
                .len(),
            32
        );

        assert!(validate_role_key("").is_err());
        assert!(validate_role_key("1invalid").is_err());
        assert!(validate_role_key("Upper").is_err());
        assert!(validate_role_key("bad-dash").is_err());
        assert!(validate_role_key(&format!("a{}", "0".repeat(32))).is_err());

        assert_eq!(
            validate_skill_slug("rust-style_v2").unwrap(),
            "rust-style_v2"
        );
        assert!(validate_skill_slug("").is_err());
        assert!(validate_skill_slug("9skill").is_err());
        assert!(validate_skill_slug("BadSlug").is_err());
        assert!(validate_skill_slug(&format!("a{}", "b".repeat(64))).is_err());
    }

    #[test]
    fn resolves_profile_precedence_project_over_workspace_over_builtin() {
        let ws = Uuid::new_v4();
        let proj = Uuid::new_v4();
        let now = Utc::now();

        let ws_row = AgentProfile {
            id: Uuid::new_v4(),
            workspace_id: ws,
            project_id: None,
            role_key: ROLE_ENGINEER.to_string(),
            name: "WS Engineer".to_string(),
            purpose: "ws".to_string(),
            instructions: "ws instr".to_string(),
            tool_groups: vec![TOOL_GROUP_REPO_READ.to_string()],
            tool_names: vec![],
            allow_mcp: false,
            can_request_acceptance: false,
            skill_ids: vec![],
            environment_profile: None,
            is_builtin: true,
            enabled: true,
            created_at: now,
            updated_at: now,
        };
        let proj_row = AgentProfile {
            id: Uuid::new_v4(),
            workspace_id: ws,
            project_id: Some(proj),
            role_key: ROLE_ENGINEER.to_string(),
            name: "Project Engineer".to_string(),
            purpose: "proj".to_string(),
            instructions: "proj instr".to_string(),
            tool_groups: vec![TOOL_GROUP_REPO_READ.to_string()],
            tool_names: vec!["shell_exec".to_string()],
            allow_mcp: true,
            can_request_acceptance: false,
            skill_ids: vec![],
            environment_profile: None,
            is_builtin: true,
            enabled: true,
            created_at: now,
            updated_at: now,
        };

        // 1. Нет строк в БД -> builtin (включая legacy alias developer -> engineer).
        let b = resolve_profile_precedence(&[], "developer").unwrap();
        assert_eq!(b.scope, "builtin");
        assert_eq!(b.role_key, "engineer");

        // 2. Только workspace -> workspace.
        let w = resolve_profile_precedence(std::slice::from_ref(&ws_row), "developer").unwrap();
        assert_eq!(w.scope, "workspace");
        assert_eq!(w.name, "WS Engineer");

        // 3. Project + workspace -> project побеждает.
        let p = resolve_profile_precedence(&[ws_row, proj_row.clone()], "engineer").unwrap();
        assert_eq!(p.scope, "project");
        assert_eq!(p.name, "Project Engineer");
        assert!(p.tool_names.contains("shell_exec"));

        // 4. Отключённый профиль в проекте скрывает роль (возвращает None).
        let mut disabled = proj_row;
        disabled.enabled = false;
        assert!(resolve_profile_precedence(&[disabled], "engineer").is_none());
    }

    #[test]
    fn loads_repo_rules_up_to_16kib_and_redacts_system_prompt() {
        let dir = tempfile::tempdir().unwrap();
        fs::write(dir.path().join("AGENTS.md"), "Rule one").unwrap();
        fs::create_dir_all(dir.path().join(".berry")).unwrap();
        let big = "x".repeat(MAX_REPO_RULE_FILE_BYTES + 2048);
        fs::write(dir.path().join(".berry/rules.md"), &big).unwrap();

        let rules = load_repo_rules_from_dir(dir.path());
        assert!(rules.contains("### AGENTS.md\nRule one"));
        assert!(rules.contains("### .berry/rules.md\n"));
        // Содержимое .berry/rules.md усечено до 16 KiB.
        assert!(rules.len() < MAX_REPO_RULE_FILE_BYTES + 256);

        let mut payload = Map::new();
        payload.insert("api_key".to_string(), json!("super-secret-value-123"));
        payload.insert(
            "note".to_string(),
            json!("Use Bearer abcdefgh12345678 and MY_PROJECT_SECRET_999"),
        );

        let prompt = build_system_prompt(&SystemPromptInput {
            role_name: "Инженер".to_string(),
            instructions: "Работай с токеном sk-proj-1234567890abcdefghij аккуратно.".to_string(),
            task_title: Some("Fix MY_PROJECT_SECRET_999 leak".to_string()),
            task_description: "Check postgres://user:pass123@host/db".to_string(),
            handoff: Some(HandoffInput {
                from_role: "planner".to_string(),
                to_role: "engineer".to_string(),
                summary: "Сводка с ghp_1234567890123456789012345".to_string(),
                payload,
            }),
            artifacts: vec![ArtifactContext {
                kind: "spec".to_string(),
                title: "Spec".to_string(),
                content: Some("Secret MY_PROJECT_SECRET_999".to_string()),
                url: None,
            }],
            question_answers: vec![QuestionAnswer {
                question: "Какой ключ?".to_string(),
                answer: "Не используй MY_PROJECT_SECRET_999".to_string(),
            }],
            skills: vec![SkillContext {
                name: "Rust".to_string(),
                content: "No unwrap".to_string(),
            }],
            repo_rules: Some(rules),
            graph_context: Some(GraphNodeContext {
                node_key: "implement".to_string(),
                allowed_outcomes: vec!["success".to_string(), "failure".to_string()],
                output_schema: Some(json!({"type": "object"})),
                node_instructions: Some("Не палить MY_PROJECT_SECRET_999".to_string()),
                git_branch: Some("berry/task-12345678".to_string()),
            }),
            available_tools: vec!["read_file".to_string(), "edit_file".to_string()],
            secrets: vec!["MY_PROJECT_SECRET_999".to_string()],
        });

        assert!(!prompt.contains("MY_PROJECT_SECRET_999"));
        assert!(!prompt.contains("super-secret-value-123"));
        assert!(!prompt.contains("sk-proj-1234567890abcdefghij"));
        assert!(!prompt.contains("ghp_1234567890123456789012345"));
        assert!(!prompt.contains("pass123"));
        assert!(prompt.contains(MASK));
        assert!(prompt.contains("Текущий узел: implement"));
        assert!(prompt.contains("Рабочая ветка git: berry/task-12345678"));
        assert!(prompt.contains("Навыки профиля:"));
        assert!(prompt.contains("Правила репозитория:"));
    }

    #[test]
    fn registers_profile_role_and_skill_events_and_splits_handoff() {
        ensure_profile_events_registered();
        let reg = global_registry();
        for event_type in [
            EVENT_PROFILE_CREATED,
            EVENT_PROFILE_UPDATED,
            EVENT_PROFILE_DELETED,
            EVENT_ROLE_UPDATED,
            EVENT_SKILL_CREATED,
            EVENT_SKILL_UPDATED,
            EVENT_SKILL_DELETED,
        ] {
            let def = reg.get_latest(event_type).expect("event registered");
            assert_eq!(def.retention_class, RetentionClass::Audit);
            assert_eq!(def.workspace_scope, WorkspaceScope::Required);
        }

        let (summary, payload) = split_handoff_input(Some(&json!({
            "_summary": "Done",
            "files": ["a.rs"]
        })));
        assert_eq!(summary, "Done");
        assert!(!payload.contains_key("_summary"));
        assert_eq!(payload["files"], json!(["a.rs"]));

        let groups = validate_tool_groups(&[
            "repo_read".to_string(),
            "repo_read".to_string(),
            "shell".to_string(),
        ])
        .unwrap();
        assert_eq!(groups, vec!["repo_read", "shell"]);
        assert!(validate_tool_groups(&["nonexistent".to_string()]).is_err());
    }

    #[test]
    fn resolve_project_mirror_dir_prefers_repos_over_legacy_mirrors() {
        let tmp = tempfile::tempdir().unwrap();
        let pid = Uuid::new_v4();
        assert_eq!(resolve_project_mirror_dir(tmp.path(), pid), None);

        let legacy = tmp.path().join("mirrors").join(format!("{pid}.git"));
        fs::create_dir_all(&legacy).unwrap();
        assert_eq!(
            resolve_project_mirror_dir(tmp.path(), pid).as_deref(),
            Some(legacy.as_path())
        );

        let primary = tmp.path().join("repos").join(format!("{pid}.git"));
        fs::create_dir_all(&primary).unwrap();
        assert_eq!(
            resolve_project_mirror_dir(tmp.path(), pid).as_deref(),
            Some(primary.as_path())
        );
    }

    #[tokio::test]
    async fn load_repo_rules_reads_from_repos_bare_mirror() {
        let tmp = tempfile::tempdir().unwrap();
        let pid = Uuid::new_v4();
        let src = tmp.path().join("src");
        fs::create_dir_all(&src).unwrap();
        fs::write(src.join("AGENTS.md"), "Primary repo rule").unwrap();

        let status = std::process::Command::new("git")
            .args(["init", "-q", "-b", "main"])
            .current_dir(&src)
            .status()
            .unwrap();
        assert!(status.success());
        let status = std::process::Command::new("git")
            .args([
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "add",
                "AGENTS.md",
            ])
            .current_dir(&src)
            .status()
            .unwrap();
        assert!(status.success());
        let status = std::process::Command::new("git")
            .args([
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-q",
                "-m",
                "init",
            ])
            .current_dir(&src)
            .status()
            .unwrap();
        assert!(status.success());

        let bare = tmp.path().join("repos").join(format!("{pid}.git"));
        fs::create_dir_all(bare.parent().unwrap()).unwrap();
        let status = std::process::Command::new("git")
            .args([
                "clone",
                "-q",
                "--bare",
                src.to_str().unwrap(),
                bare.to_str().unwrap(),
            ])
            .status()
            .unwrap();
        assert!(status.success());

        let settings = Settings {
            sandbox_root: tmp.path().to_string_lossy().into_owned(),
            ..Default::default()
        };
        let rules = load_repo_rules_for_project(&settings, pid, Some("main"), None).await;
        assert!(rules.contains("### AGENTS.md\nPrimary repo rule"));
    }
}
