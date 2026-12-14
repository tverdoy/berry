//! Стартовый комплект из 4 встроенных DAG-плейбуков (`quick_fix`, `feature_delivery`,
//! `parallel_fullstack`, `code_review`), обёртка одиночной роли (`single_role_plan_definition`)
//! и БД-CRUD `playbook_templates` с публикацией событий `playbook.*`.

use std::collections::{BTreeMap, HashSet};
use std::sync::{LazyLock, Once};

use berry_core::{AppError, Result, Settings};
use berry_events::{
    EventDefinition, PublishInput, RetentionClass, WorkspaceScope, global_registry, publish_event,
};
use chrono::Utc;
use regex::Regex;
use serde_json::{Value, json};
use sqlx::PgConnection;
use uuid::Uuid;

use crate::contracts::{
    EVENT_PLAYBOOK_CREATED, EVENT_PLAYBOOK_DELETED, EVENT_PLAYBOOK_UPDATED, PlanDefinition,
    PlanLimits, PlanNode,
};
use crate::models::{PLAYBOOK_COLUMNS, PlaybookTemplate, ResolvedPlaybook};
use crate::validation::{invalid_plan_error, validate_plan_raw};

pub const PLAYBOOK_QUICK_FIX: &str = "quick_fix";
pub const PLAYBOOK_FEATURE_DELIVERY: &str = "feature_delivery";
pub const PLAYBOOK_PARALLEL_FULLSTACK: &str = "parallel_fullstack";
pub const PLAYBOOK_CODE_REVIEW: &str = "code_review";

/// Все 4 канонических встроенных плейбука в порядке отображения.
pub const BUILTIN_PLAYBOOK_SLUGS: &[&str] = &[
    PLAYBOOK_QUICK_FIX,
    PLAYBOOK_FEATURE_DELIVERY,
    PLAYBOOK_PARALLEL_FULLSTACK,
    PLAYBOOK_CODE_REVIEW,
];

static PLAYBOOK_SLUG_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[a-z][a-z0-9_-]{0,63}$").expect("valid playbook slug regex"));

static NODE_KEY_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[a-z][a-z0-9_]*$").expect("valid node key regex"));

static REGISTER_PLAYBOOK_EVENTS: Once = Once::new();

/// Идемпотентно регистрирует события `playbook.created`, `playbook.updated`, `playbook.deleted`.
pub fn ensure_playbook_events_registered() {
    REGISTER_PLAYBOOK_EVENTS.call_once(|| {
        let reg = global_registry();
        for event_type in [
            EVENT_PLAYBOOK_CREATED,
            EVENT_PLAYBOOK_UPDATED,
            EVENT_PLAYBOOK_DELETED,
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

/// Проверяет формат slug плейбука (`^[a-z][a-z0-9_-]{0,63}$`).
pub fn validate_playbook_slug(slug: &str) -> Result<String> {
    let cleaned = slug.trim();
    if !PLAYBOOK_SLUG_RE.is_match(cleaned) {
        return Err(AppError::validation(
            "Slug плейбука должен начинаться с латинской буквы и содержать до 64 символов",
        ));
    }
    Ok(cleaned.to_string())
}

/// Возвращает один из 4 встроенных DAG-плейбуков по `slug`.
pub fn builtin_playbook(slug: &str) -> Option<ResolvedPlaybook> {
    let pb = match slug {
        PLAYBOOK_QUICK_FIX => ResolvedPlaybook {
            id: None,
            slug: PLAYBOOK_QUICK_FIX.to_string(),
            name: "Quick Fix".to_string(),
            description:
                "Быстрое исправление: реализация инженером, ревью и приёмка без планировщика."
                    .to_string(),
            definition: json!({
                "start": "implement",
                "nodes": [
                    {"key": "implement", "type": "agent", "role": "engineer", "title": "Реализация"},
                    {"key": "review", "type": "agent", "role": "reviewer", "title": "Ревью изменений"},
                    {"key": "accept", "type": "human_approval", "title": "Приёмка результата"}
                ],
                "edges": [
                    {"from_key": "implement", "to_key": "review", "condition": "success"},
                    {"from_key": "review", "to_key": "accept", "condition": "success"},
                    {"from_key": "review", "to_key": "implement", "condition": "rework"},
                    {"from_key": "accept", "to_key": "implement", "condition": "human_reject"}
                ],
                "limits": {}
            }),
            is_builtin: true,
            enabled: true,
            scope: "builtin".to_string(),
        },
        PLAYBOOK_FEATURE_DELIVERY => ResolvedPlaybook {
            id: None,
            slug: PLAYBOOK_FEATURE_DELIVERY.to_string(),
            name: "Feature Delivery".to_string(),
            description: "Полный цикл фичи: спецификация, реализация, ревью, QA и приёмка."
                .to_string(),
            definition: json!({
                "start": "plan",
                "nodes": [
                    {"key": "plan", "type": "agent", "role": "planner", "title": "Спецификация и план"},
                    {"key": "implement", "type": "agent", "role": "engineer", "title": "Реализация"},
                    {"key": "review", "type": "agent", "role": "reviewer", "title": "Код-ревью"},
                    {"key": "qa", "type": "agent", "role": "qa_e2e", "title": "Проверка QA"},
                    {"key": "accept", "type": "human_approval", "title": "Приёмка результата"}
                ],
                "edges": [
                    {"from_key": "plan", "to_key": "implement", "condition": "success"},
                    {"from_key": "implement", "to_key": "review", "condition": "success"},
                    {"from_key": "review", "to_key": "qa", "condition": "success"},
                    {"from_key": "review", "to_key": "implement", "condition": "rework"},
                    {"from_key": "qa", "to_key": "accept", "condition": "success"},
                    {"from_key": "qa", "to_key": "implement", "condition": "rework"},
                    {"from_key": "accept", "to_key": "implement", "condition": "human_reject"}
                ],
                "limits": {}
            }),
            is_builtin: true,
            enabled: true,
            scope: "builtin".to_string(),
        },
        PLAYBOOK_PARALLEL_FULLSTACK => ResolvedPlaybook {
            id: None,
            slug: PLAYBOOK_PARALLEL_FULLSTACK.to_string(),
            name: "Parallel Fullstack".to_string(),
            description: "Параллельная разработка backend и frontend веток с join, merge и ревью."
                .to_string(),
            definition: json!({
                "start": "plan",
                "nodes": [
                    {"key": "plan", "type": "agent", "role": "planner", "title": "Декомпозиция"},
                    {
                        "key": "fanout",
                        "type": "parallel_fanout",
                        "title": "Параллельный старт веток",
                        "branches": ["backend_work", "frontend_work"]
                    },
                    {
                        "key": "backend_work",
                        "type": "agent",
                        "role": "engineer",
                        "title": "Реализация backend"
                    },
                    {
                        "key": "frontend_work",
                        "type": "agent",
                        "role": "engineer",
                        "title": "Реализация frontend"
                    },
                    {
                        "key": "join_branches",
                        "type": "join",
                        "title": "Синхронизация веток",
                        "mode": "all_succeeded",
                        "fanout_key": "fanout"
                    },
                    {"key": "merge_branches", "type": "merge", "title": "Слияние веток"},
                    {
                        "key": "resolve_conflicts",
                        "type": "agent",
                        "role": "engineer",
                        "title": "Разрешение конфликтов"
                    },
                    {"key": "review", "type": "agent", "role": "reviewer", "title": "Итоговое ревью"},
                    {"key": "accept", "type": "human_approval", "title": "Приёмка результата"}
                ],
                "edges": [
                    {"from_key": "plan", "to_key": "fanout", "condition": "success"},
                    {"from_key": "backend_work", "to_key": "join_branches", "condition": "success"},
                    {"from_key": "frontend_work", "to_key": "join_branches", "condition": "success"},
                    {"from_key": "join_branches", "to_key": "merge_branches", "condition": "success"},
                    {"from_key": "join_branches", "to_key": "plan", "condition": "rework"},
                    {"from_key": "merge_branches", "to_key": "review", "condition": "success"},
                    {
                        "from_key": "merge_branches",
                        "to_key": "resolve_conflicts",
                        "condition": "conflict"
                    },
                    {"from_key": "resolve_conflicts", "to_key": "review", "condition": "success"},
                    {"from_key": "review", "to_key": "accept", "condition": "success"},
                    {"from_key": "review", "to_key": "fanout", "condition": "rework"},
                    {"from_key": "accept", "to_key": "fanout", "condition": "human_reject"}
                ],
                "limits": {}
            }),
            is_builtin: true,
            enabled: true,
            scope: "builtin".to_string(),
        },
        PLAYBOOK_CODE_REVIEW => ResolvedPlaybook {
            id: None,
            slug: PLAYBOOK_CODE_REVIEW.to_string(),
            name: "Code Review".to_string(),
            description: "Независимое read-only ревью кода без обязательной приёмки человеком."
                .to_string(),
            definition: json!({
                "start": "review",
                "nodes": [
                    {"key": "review", "type": "agent", "role": "reviewer", "title": "Ревью кода"}
                ],
                "edges": [],
                "limits": {}
            }),
            is_builtin: true,
            enabled: true,
            scope: "builtin".to_string(),
        },
        _ => return None,
    };
    Some(pb)
}

/// Возвращает все 4 встроенных DAG-плейбука в каноническом порядке.
pub fn builtin_playbooks() -> Vec<ResolvedPlaybook> {
    BUILTIN_PLAYBOOK_SLUGS
        .iter()
        .filter_map(|slug| builtin_playbook(slug))
        .collect()
}

/// Оборачивает одиночный запуск профиля агента в валидный 1-узловой DAG-план.
pub fn single_role_plan_definition(role_key: &str, title: Option<&str>) -> PlanDefinition {
    let node_key = if NODE_KEY_RE.is_match(role_key) && role_key.len() <= 64 {
        role_key.to_string()
    } else {
        "step".to_string()
    };
    let node_title = title
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string)
        .unwrap_or_else(|| format!("Выполнение ({role_key})"));
    PlanDefinition {
        start: node_key.clone(),
        nodes: vec![PlanNode::Agent {
            key: node_key,
            title: node_title,
            role: role_key.to_string(),
            instructions: None,
            output_schema: None,
            max_attempts: None,
            max_retries: None,
        }],
        edges: Vec::new(),
        limits: PlanLimits::default(),
    }
}

/// Преобразует запись БД `PlaybookTemplate` в `ResolvedPlaybook`.
pub fn resolved_from_row(row: &PlaybookTemplate) -> ResolvedPlaybook {
    ResolvedPlaybook {
        id: Some(row.id),
        slug: row.slug.clone(),
        name: row.name.clone(),
        description: row.description.clone(),
        definition: row.definition.clone(),
        is_builtin: row.is_builtin,
        enabled: row.enabled,
        scope: if row.project_id.is_some() {
            "project".to_string()
        } else {
            "workspace".to_string()
        },
    }
}

/// Каталог эффективных плейбуков проекта: встроенные + переопределения workspace/project.
pub async fn list_project_playbooks(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    include_disabled: bool,
) -> Result<Vec<ResolvedPlaybook>> {
    let sql = format!(
        "SELECT {PLAYBOOK_COLUMNS} FROM playbook_templates \
         WHERE workspace_id = $1 AND (project_id IS NULL OR project_id = $2)"
    );
    let mut rows: Vec<PlaybookTemplate> = sqlx::query_as(&sql)
        .bind(workspace_id)
        .bind(project_id)
        .fetch_all(&mut *conn)
        .await?;

    let mut merged: BTreeMap<String, ResolvedPlaybook> = builtin_playbooks()
        .into_iter()
        .map(|pb| (pb.slug.clone(), pb))
        .collect();

    // Workspace-записи сначала, project-записи перекрывают их.
    rows.sort_by(|a, b| {
        a.project_id
            .is_some()
            .cmp(&b.project_id.is_some())
            .then_with(|| a.slug.cmp(&b.slug))
    });
    for row in &rows {
        merged.insert(row.slug.clone(), resolved_from_row(row));
    }

    let mut ordered = Vec::with_capacity(merged.len());
    for &slug in BUILTIN_PLAYBOOK_SLUGS {
        if let Some(pb) = merged.remove(slug)
            && (include_disabled || pb.enabled)
        {
            ordered.push(pb);
        }
    }
    for (_, pb) in merged {
        if include_disabled || pb.enabled {
            ordered.push(pb);
        }
    }
    Ok(ordered)
}

/// Ищет эффективный плейбук проекта по `slug` (`project DB -> workspace DB -> builtin`).
pub async fn resolve_playbook(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    slug: &str,
) -> Result<Option<ResolvedPlaybook>> {
    let sql = format!(
        "SELECT {PLAYBOOK_COLUMNS} FROM playbook_templates \
         WHERE workspace_id = $1 \
           AND (project_id IS NULL OR project_id = $2) \
           AND slug = $3"
    );
    let rows: Vec<PlaybookTemplate> = sqlx::query_as(&sql)
        .bind(workspace_id)
        .bind(project_id)
        .bind(slug)
        .fetch_all(&mut *conn)
        .await?;

    for is_project in [true, false] {
        if let Some(row) = rows.iter().find(|r| r.project_id.is_some() == is_project) {
            return Ok(if row.enabled {
                Some(resolved_from_row(row))
            } else {
                None
            });
        }
    }
    Ok(builtin_playbook(slug))
}

/// Входные параметры создания шаблона плейбука.
#[derive(Debug, Clone)]
pub struct CreatePlaybookInput {
    pub workspace_id: Uuid,
    pub project_id: Option<Uuid>,
    pub slug: String,
    pub name: String,
    pub description: String,
    pub definition: Value,
    pub known_roles: HashSet<String>,
    pub enabled: bool,
}

/// Входные параметры частичного обновления/переопределения плейбука проекта.
#[derive(Debug, Clone, Default)]
pub struct UpdatePlaybookInput {
    pub name: Option<String>,
    pub description: Option<String>,
    pub definition: Option<Value>,
    pub enabled: Option<bool>,
}

/// Создаёт пользовательский шаблон плейбука с предварительной валидацией DAG и публикует
/// событие `playbook.created`.
pub async fn create_playbook(
    conn: &mut PgConnection,
    settings: &Settings,
    input: CreatePlaybookInput,
) -> Result<PlaybookTemplate> {
    let clean_slug = validate_playbook_slug(&input.slug)?;
    let clean_name = input.name.trim();
    if clean_name.is_empty() {
        return Err(AppError::validation(
            "Название плейбука не может быть пустым",
        ));
    }

    let validation = validate_plan_raw(&input.definition, &input.known_roles, false, settings);
    let Some(parsed) = validation.plan else {
        return Err(invalid_plan_error(&validation.problems));
    };
    if !validation.problems.is_empty() {
        return Err(invalid_plan_error(&validation.problems));
    }

    let normalized_def = serde_json::to_value(&parsed)?;
    let is_builtin = BUILTIN_PLAYBOOK_SLUGS.contains(&clean_slug.as_str());
    let id = Uuid::new_v4();
    let now = Utc::now();

    let sql = format!(
        "INSERT INTO playbook_templates ( \
            id, workspace_id, project_id, slug, name, description, definition, \
            is_builtin, enabled, created_at, updated_at \
         ) \
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $10) \
         RETURNING {PLAYBOOK_COLUMNS}"
    );
    let res: std::result::Result<PlaybookTemplate, sqlx::Error> = sqlx::query_as(&sql)
        .bind(id)
        .bind(input.workspace_id)
        .bind(input.project_id)
        .bind(&clean_slug)
        .bind(clean_name)
        .bind(input.description.trim())
        .bind(&normalized_def)
        .bind(is_builtin)
        .bind(input.enabled)
        .bind(now)
        .fetch_one(&mut *conn)
        .await;

    let row = match res {
        Ok(r) => r,
        Err(sqlx::Error::Database(db)) if db.code().as_deref() == Some("23505") => {
            return Err(AppError::conflict(format!(
                "Плейбук со slug {clean_slug} уже существует"
            )));
        }
        Err(err) => return Err(AppError::from(err)),
    };

    ensure_playbook_events_registered();
    let ev = PublishInput::new(
        EVENT_PLAYBOOK_CREATED,
        format!("playbook:{}:created", row.id),
        json!({
            "entity_type": "playbook_template",
            "entity_id": row.id.to_string(),
            "workspace_id": row.workspace_id.to_string(),
            "project_id": row.project_id.map(|p| p.to_string()),
            "slug": row.slug,
            "is_builtin": row.is_builtin,
            "enabled": row.enabled,
            "node_count": parsed.nodes.len(),
            "edge_count": parsed.edges.len(),
        }),
    )
    .with_workspace_id(row.workspace_id)
    .with_project_id_opt(row.project_id);
    let _ = publish_event(conn, &ev).await?;

    Ok(row)
}

/// Обновляет или создаёт проектное переопределение плейбука (`FOR UPDATE`) и публикует
/// событие `playbook.updated` (или `playbook.created` при первичном переопределении).
pub async fn upsert_project_playbook(
    conn: &mut PgConnection,
    settings: &Settings,
    workspace_id: Uuid,
    project_id: Uuid,
    slug: &str,
    known_roles: HashSet<String>,
    input: UpdatePlaybookInput,
) -> Result<PlaybookTemplate> {
    let clean_slug = validate_playbook_slug(slug)?;
    let select_sql = format!(
        "SELECT {PLAYBOOK_COLUMNS} FROM playbook_templates \
         WHERE workspace_id = $1 AND project_id = $2 AND slug = $3 \
         FOR UPDATE"
    );
    let existing: Option<PlaybookTemplate> = sqlx::query_as(&select_sql)
        .bind(workspace_id)
        .bind(project_id)
        .bind(&clean_slug)
        .fetch_optional(&mut *conn)
        .await?;

    let Some(row) = existing else {
        let base = resolve_playbook(conn, workspace_id, project_id, &clean_slug)
            .await?
            .ok_or_else(|| AppError::not_found(format!("Плейбук {clean_slug} не найден")))?;
        return create_playbook(
            conn,
            settings,
            CreatePlaybookInput {
                workspace_id,
                project_id: Some(project_id),
                slug: clean_slug,
                name: input.name.unwrap_or(base.name),
                description: input.description.unwrap_or(base.description),
                definition: input.definition.unwrap_or(base.definition),
                known_roles,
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
                    "Название плейбука не может быть пустым",
                ));
            }
            trimmed.to_string()
        }
        None => row.name,
    };
    let next_desc = input
        .description
        .map(|s| s.trim().to_string())
        .unwrap_or(row.description);
    let (next_def, node_count, edge_count) = match input.definition {
        Some(raw) => {
            let validation = validate_plan_raw(&raw, &known_roles, false, settings);
            let Some(parsed) = validation.plan else {
                return Err(invalid_plan_error(&validation.problems));
            };
            if !validation.problems.is_empty() {
                return Err(invalid_plan_error(&validation.problems));
            }
            let n_cnt = parsed.nodes.len();
            let e_cnt = parsed.edges.len();
            (serde_json::to_value(&parsed)?, n_cnt, e_cnt)
        }
        None => {
            let n_cnt = row
                .definition
                .get("nodes")
                .and_then(Value::as_array)
                .map_or(0, Vec::len);
            let e_cnt = row
                .definition
                .get("edges")
                .and_then(Value::as_array)
                .map_or(0, Vec::len);
            (row.definition, n_cnt, e_cnt)
        }
    };
    let next_enabled = input.enabled.unwrap_or(row.enabled);
    let now = Utc::now();

    let update_sql = format!(
        "UPDATE playbook_templates \
         SET name = $2, description = $3, definition = $4, enabled = $5, updated_at = $6 \
         WHERE id = $1 \
         RETURNING {PLAYBOOK_COLUMNS}"
    );
    let updated: PlaybookTemplate = sqlx::query_as(&update_sql)
        .bind(row.id)
        .bind(&next_name)
        .bind(&next_desc)
        .bind(&next_def)
        .bind(next_enabled)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    ensure_playbook_events_registered();
    let ev = PublishInput::new(
        EVENT_PLAYBOOK_UPDATED,
        format!("playbook:{}:updated:{}", updated.id, Uuid::new_v4()),
        json!({
            "entity_type": "playbook_template",
            "entity_id": updated.id.to_string(),
            "workspace_id": workspace_id.to_string(),
            "project_id": project_id.to_string(),
            "slug": updated.slug,
            "is_builtin": updated.is_builtin,
            "enabled": updated.enabled,
            "node_count": node_count,
            "edge_count": edge_count,
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id(project_id);
    let _ = publish_event(conn, &ev).await?;

    Ok(updated)
}

/// Удаляет пользовательский плейбук или проектное переопределение встроенного (`playbook.deleted`).
pub async fn delete_project_playbook(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    slug: &str,
) -> Result<()> {
    let clean_slug = validate_playbook_slug(slug)?;
    let deleted_id: Option<Uuid> = sqlx::query_scalar(
        "DELETE FROM playbook_templates \
         WHERE workspace_id = $1 AND project_id = $2 AND slug = $3 \
         RETURNING id",
    )
    .bind(workspace_id)
    .bind(project_id)
    .bind(&clean_slug)
    .fetch_optional(&mut *conn)
    .await?;

    let Some(id) = deleted_id else {
        return Err(AppError::not_found(format!(
            "Проектный плейбук {clean_slug} не найден"
        )));
    };

    ensure_playbook_events_registered();
    let ev = PublishInput::new(
        EVENT_PLAYBOOK_DELETED,
        format!("playbook:{id}:deleted"),
        json!({
            "entity_type": "playbook_template",
            "entity_id": id.to_string(),
            "workspace_id": workspace_id.to_string(),
            "project_id": project_id.to_string(),
            "slug": clean_slug,
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id(project_id);
    let _ = publish_event(conn, &ev).await?;

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use berry_office::CANONICAL_ROLE_KEYS;

    #[test]
    fn all_four_builtin_playbooks_pass_dag_validation() {
        let settings = Settings::default();
        let roles: HashSet<String> = CANONICAL_ROLE_KEYS
            .iter()
            .map(|s| (*s).to_string())
            .collect();

        let playbooks = builtin_playbooks();
        assert_eq!(playbooks.len(), 4);
        for pb in playbooks {
            let res = validate_plan_raw(&pb.definition, &roles, false, &settings);
            assert!(
                res.is_valid(),
                "builtin playbook {} failed validation: {:?}",
                pb.slug,
                res.problems
            );
        }

        // Одиночный план роли также валиден.
        let single = single_role_plan_definition("engineer", None);
        let single_val = serde_json::to_value(&single).unwrap();
        let single_res = validate_plan_raw(&single_val, &roles, false, &settings);
        assert!(
            single_res.is_valid(),
            "single role plan failed: {:?}",
            single_res.problems
        );
    }

    #[test]
    fn playbook_slug_validation_enforces_regex() {
        assert_eq!(validate_playbook_slug("quick_fix").unwrap(), "quick_fix");
        assert_eq!(
            validate_playbook_slug("my-custom_1").unwrap(),
            "my-custom_1"
        );
        assert!(validate_playbook_slug("1invalid").is_err());
        assert!(validate_playbook_slug("Upper").is_err());
        assert!(validate_playbook_slug("").is_err());
    }
}
