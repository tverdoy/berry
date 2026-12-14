//! Назначения fallback-цепочек моделей (`workspace`, `project`, `role`) и разрешение цепочки.
//!
//! Приоритет разрешения `resolve_chain`:
//! `role` -> `fallback_role_keys` -> `project` -> `workspace`.
//! В итоговую цепочку попадают только включённые модели включённых провайдеров.

use std::collections::{BTreeMap, HashSet};

use berry_core::{AppError, Result};
use chrono::Utc;
use serde_json::Value;
use sqlx::{PgConnection, Row, postgres::PgRow};
use uuid::Uuid;

use crate::models::{
    MAX_CHAIN_LENGTH, ModelAssignment, ModelProvider, ProviderModel, ResolvedModel, SCOPE_PROJECT,
    SCOPE_ROLE, SCOPE_WORKSPACE,
};

const ASSIGNMENT_COLUMNS: &str =
    "id, workspace_id, project_id, scope, role_key, created_at, updated_at";

const PROVIDER_MODEL_COLUMNS_PREFIXED: &str = "pm.id AS pm_id, pm.provider_id AS pm_provider_id, \
    pm.model_id AS pm_model_id, pm.display_name AS pm_display_name, \
    pm.supports_streaming AS pm_supports_streaming, pm.supports_tools AS pm_supports_tools, \
    pm.supports_images AS pm_supports_images, pm.supports_prompt_caching AS pm_supports_prompt_caching, \
    pm.supports_extended_thinking AS pm_supports_extended_thinking, \
    pm.supports_stream_options AS pm_supports_stream_options, \
    pm.supports_temperature AS pm_supports_temperature, pm.max_tokens_param AS pm_max_tokens_param, \
    pm.context_window AS pm_context_window, pm.max_output_tokens AS pm_max_output_tokens, \
    pm.input_price_per_million AS pm_input_price_per_million, \
    pm.output_price_per_million AS pm_output_price_per_million, \
    pm.cached_price_per_million AS pm_cached_price_per_million, \
    pm.cache_creation_price_per_million AS pm_cache_creation_price_per_million, \
    pm.reasoning_price_per_million AS pm_reasoning_price_per_million, \
    pm.currency AS pm_currency, pm.enabled AS pm_enabled, \
    pm.created_at AS pm_created_at, pm.updated_at AS pm_updated_at";

const MODEL_PROVIDER_COLUMNS_PREFIXED: &str = "mp.id AS mp_id, mp.workspace_id AS mp_workspace_id, \
    mp.name AS mp_name, mp.type AS mp_type, mp.base_url AS mp_base_url, \
    mp.encrypted_key AS mp_encrypted_key, mp.key_mask AS mp_key_mask, \
    mp.encrypted_proxy_url AS mp_encrypted_proxy_url, mp.proxy_url_mask AS mp_proxy_url_mask, \
    mp.extra_headers AS mp_extra_headers, mp.enabled AS mp_enabled, \
    mp.created_at AS mp_created_at, mp.updated_at AS mp_updated_at";

/// Результат обновления цепочки назначения: запись назначения, прежняя и новая цепочки.
#[derive(Debug, Clone)]
pub struct AssignmentChange {
    pub assignment: ModelAssignment,
    pub previous_model_ids: Vec<Uuid>,
    pub new_model_ids: Vec<Uuid>,
}

/// Проверяет корректность списка моделей в цепочке (от 1 до 5 уникальных идентификаторов).
pub fn validate_chain_ids(model_ids: &[Uuid]) -> Result<()> {
    if model_ids.is_empty() {
        return Err(AppError::validation(
            "Цепочка моделей должна содержать хотя бы одну модель",
        ));
    }
    if model_ids.len() > MAX_CHAIN_LENGTH {
        return Err(AppError::validation(format!(
            "Цепочка моделей не может быть длиннее {MAX_CHAIN_LENGTH}"
        )));
    }
    let unique: HashSet<Uuid> = model_ids.iter().copied().collect();
    if unique.len() != model_ids.len() {
        return Err(AppError::validation(
            "Модель не может повторяться в цепочке",
        ));
    }
    Ok(())
}

/// Определяет каноническую область назначения (`workspace`, `project`, `role`).
pub fn scope_of(project_id: Option<Uuid>, role_key: Option<&str>) -> Result<&'static str> {
    if role_key.is_some() {
        if project_id.is_none() {
            return Err(AppError::validation("Назначение роли требует проекта"));
        }
        return Ok(SCOPE_ROLE);
    }
    Ok(if project_id.is_some() {
        SCOPE_PROJECT
    } else {
        SCOPE_WORKSPACE
    })
}

/// Ищет назначение ровно для указанной области (`role`, `project` или `workspace`) без fallback.
pub async fn find_assignment(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Option<Uuid>,
    role_key: Option<&str>,
) -> Result<Option<ModelAssignment>> {
    if let Some(rk) = role_key {
        let Some(pid) = project_id else {
            return Err(AppError::validation("Назначение роли требует проекта"));
        };
        let sql = format!(
            "SELECT {ASSIGNMENT_COLUMNS} FROM model_assignments \
             WHERE workspace_id = $1 AND project_id = $2 AND role_key = $3"
        );
        let row: Option<ModelAssignment> = sqlx::query_as(&sql)
            .bind(workspace_id)
            .bind(pid)
            .bind(rk)
            .fetch_optional(&mut *conn)
            .await?;
        return Ok(row);
    }

    if let Some(pid) = project_id {
        let sql = format!(
            "SELECT {ASSIGNMENT_COLUMNS} FROM model_assignments \
             WHERE workspace_id = $1 AND project_id = $2 AND role_key IS NULL"
        );
        let row: Option<ModelAssignment> = sqlx::query_as(&sql)
            .bind(workspace_id)
            .bind(pid)
            .fetch_optional(&mut *conn)
            .await?;
        return Ok(row);
    }

    let sql = format!(
        "SELECT {ASSIGNMENT_COLUMNS} FROM model_assignments \
         WHERE workspace_id = $1 AND project_id IS NULL AND role_key IS NULL"
    );
    let row: Option<ModelAssignment> = sqlx::query_as(&sql)
        .bind(workspace_id)
        .fetch_optional(&mut *conn)
        .await?;
    Ok(row)
}

/// Ищет эффективное назначение с приоритетом: `role` -> `fallback_role_keys` -> `project` -> `workspace`.
pub async fn get_assignment(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Option<Uuid>,
    role_key: Option<&str>,
    fallback_role_keys: &[String],
) -> Result<Option<ModelAssignment>> {
    if let Some(rk) = role_key
        && let Some(found) = find_assignment(conn, workspace_id, project_id, Some(rk)).await?
    {
        return Ok(Some(found));
    }

    for fallback in fallback_role_keys {
        if role_key == Some(fallback.as_str()) {
            continue;
        }
        if let Some(found) =
            find_assignment(conn, workspace_id, project_id, Some(fallback.as_str())).await?
        {
            return Ok(Some(found));
        }
    }

    if let Some(pid) = project_id
        && let Some(found) = find_assignment(conn, workspace_id, Some(pid), None).await?
    {
        return Ok(Some(found));
    }

    find_assignment(conn, workspace_id, None, None).await
}

/// Возвращает все модели назначения в заданном порядке (включая отключённые).
pub async fn list_chain(
    conn: &mut PgConnection,
    assignment_id: Uuid,
) -> Result<Vec<ProviderModel>> {
    let rows: Vec<ProviderModel> = sqlx::query_as(
        "SELECT pm.id, pm.provider_id, pm.model_id, pm.display_name, \
                pm.supports_streaming, pm.supports_tools, pm.supports_images, \
                pm.supports_prompt_caching, pm.supports_extended_thinking, \
                pm.supports_stream_options, pm.supports_temperature, pm.max_tokens_param, \
                pm.context_window, pm.max_output_tokens, pm.input_price_per_million, \
                pm.output_price_per_million, pm.cached_price_per_million, \
                pm.cache_creation_price_per_million, pm.reasoning_price_per_million, \
                pm.currency, pm.enabled, pm.created_at, pm.updated_at \
         FROM provider_models pm \
         JOIN model_assignment_targets t ON t.model_id = pm.id \
         WHERE t.assignment_id = $1 \
         ORDER BY t.\"position\" ASC",
    )
    .bind(assignment_id)
    .fetch_all(&mut *conn)
    .await?;
    Ok(rows)
}

/// Возвращает модели назначения вместе с провайдерами в заданном порядке (включая отключённые).
pub async fn list_chain_with_providers(
    conn: &mut PgConnection,
    assignment_id: Uuid,
) -> Result<Vec<ResolvedModel>> {
    let sql = format!(
        "SELECT {PROVIDER_MODEL_COLUMNS_PREFIXED}, {MODEL_PROVIDER_COLUMNS_PREFIXED} \
         FROM provider_models pm \
         JOIN model_assignment_targets t ON t.model_id = pm.id \
         JOIN model_providers mp ON mp.id = pm.provider_id \
         WHERE t.assignment_id = $1 \
         ORDER BY t.\"position\" ASC"
    );
    let rows = sqlx::query(&sql)
        .bind(assignment_id)
        .fetch_all(&mut *conn)
        .await?;
    rows.iter().map(decode_resolved_model).collect()
}

/// Заменяет fallback-цепочку назначения в указанной области (`workspace`, `project` или `role`).
pub async fn replace_chain(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Option<Uuid>,
    model_ids: &[Uuid],
    role_key: Option<&str>,
) -> Result<AssignmentChange> {
    let scope = scope_of(project_id, role_key)?;
    validate_chain_ids(model_ids)?;

    // Проверяем, что все модели принадлежат данному workspace.
    let valid_count: i64 = sqlx::query_scalar(
        "SELECT COUNT(*)::bigint \
         FROM provider_models pm \
         JOIN model_providers mp ON mp.id = pm.provider_id \
         WHERE mp.workspace_id = $1 AND pm.id = ANY($2)",
    )
    .bind(workspace_id)
    .bind(model_ids)
    .fetch_one(&mut *conn)
    .await?;

    if valid_count as usize != model_ids.len() {
        return Err(AppError::validation(
            "Не все модели цепочки принадлежат workspace",
        ));
    }

    let now = Utc::now();
    let assignment: ModelAssignment =
        match find_assignment(conn, workspace_id, project_id, role_key).await? {
            Some(existing) => {
                let sql = format!(
                    "UPDATE model_assignments SET updated_at = $2 WHERE id = $1 \
                 RETURNING {ASSIGNMENT_COLUMNS}"
                );
                sqlx::query_as(&sql)
                    .bind(existing.id)
                    .bind(now)
                    .fetch_one(&mut *conn)
                    .await?
            }
            None => {
                let id = Uuid::new_v4();
                let sql = format!(
                    "INSERT INTO model_assignments ( \
                    id, workspace_id, project_id, scope, role_key, created_at, updated_at \
                 ) \
                 VALUES ($1, $2, $3, $4, $5, $6, $6) \
                 RETURNING {ASSIGNMENT_COLUMNS}"
                );
                sqlx::query_as(&sql)
                    .bind(id)
                    .bind(workspace_id)
                    .bind(project_id)
                    .bind(scope)
                    .bind(role_key)
                    .bind(now)
                    .fetch_one(&mut *conn)
                    .await?
            }
        };

    let previous_model_ids: Vec<Uuid> = list_chain(conn, assignment.id)
        .await?
        .into_iter()
        .map(|m| m.id)
        .collect();

    sqlx::query("DELETE FROM model_assignment_targets WHERE assignment_id = $1")
        .bind(assignment.id)
        .execute(&mut *conn)
        .await?;

    for (idx, model_id) in model_ids.iter().enumerate() {
        let position = (idx + 1) as i32;
        sqlx::query(
            "INSERT INTO model_assignment_targets (assignment_id, \"position\", model_id) \
             VALUES ($1, $2, $3)",
        )
        .bind(assignment.id)
        .bind(position)
        .bind(*model_id)
        .execute(&mut *conn)
        .await?;
    }

    Ok(AssignmentChange {
        assignment,
        previous_model_ids,
        new_model_ids: model_ids.to_vec(),
    })
}

/// Удаляет назначение конкретной области (например, сброс переопределения роли или проекта).
pub async fn delete_assignment(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Option<Uuid>,
    role_key: Option<&str>,
) -> Result<Option<AssignmentChange>> {
    let Some(existing) = find_assignment(conn, workspace_id, project_id, role_key).await? else {
        return Ok(None);
    };
    let previous_model_ids: Vec<Uuid> = list_chain(conn, existing.id)
        .await?
        .into_iter()
        .map(|m| m.id)
        .collect();

    sqlx::query("DELETE FROM model_assignments WHERE id = $1")
        .bind(existing.id)
        .execute(&mut *conn)
        .await?;

    Ok(Some(AssignmentChange {
        assignment: existing,
        previous_model_ids,
        new_model_ids: Vec::new(),
    }))
}

/// Разрешает эффективную цепочку включённых моделей включённых провайдеров.
///
/// Приоритет: `role_key` -> `fallback_role_keys` -> `project_id` -> `workspace_id`.
pub async fn resolve_chain(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Option<Uuid>,
    role_key: Option<&str>,
    fallback_role_keys: &[String],
) -> Result<Vec<ResolvedModel>> {
    let Some(assignment) =
        get_assignment(conn, workspace_id, project_id, role_key, fallback_role_keys).await?
    else {
        return Ok(Vec::new());
    };

    let sql = format!(
        "SELECT {PROVIDER_MODEL_COLUMNS_PREFIXED}, {MODEL_PROVIDER_COLUMNS_PREFIXED} \
         FROM provider_models pm \
         JOIN model_assignment_targets t ON t.model_id = pm.id \
         JOIN model_providers mp ON mp.id = pm.provider_id \
         WHERE t.assignment_id = $1 \
           AND pm.enabled = true \
           AND mp.enabled = true \
         ORDER BY t.\"position\" ASC"
    );
    let rows = sqlx::query(&sql)
        .bind(assignment.id)
        .fetch_all(&mut *conn)
        .await?;
    rows.iter().map(decode_resolved_model).collect()
}

fn decode_resolved_model(row: &PgRow) -> Result<ResolvedModel> {
    let extra_headers_val: Value = row.try_get("mp_extra_headers")?;
    let extra_headers: BTreeMap<String, String> =
        serde_json::from_value(extra_headers_val).unwrap_or_default();

    let model = ProviderModel {
        id: row.try_get("pm_id")?,
        provider_id: row.try_get("pm_provider_id")?,
        model_id: row.try_get("pm_model_id")?,
        display_name: row.try_get("pm_display_name")?,
        supports_streaming: row.try_get("pm_supports_streaming")?,
        supports_tools: row.try_get("pm_supports_tools")?,
        supports_images: row.try_get("pm_supports_images")?,
        supports_prompt_caching: row.try_get("pm_supports_prompt_caching")?,
        supports_extended_thinking: row.try_get("pm_supports_extended_thinking")?,
        supports_stream_options: row.try_get("pm_supports_stream_options")?,
        supports_temperature: row.try_get("pm_supports_temperature")?,
        max_tokens_param: row.try_get("pm_max_tokens_param")?,
        context_window: row.try_get("pm_context_window")?,
        max_output_tokens: row.try_get("pm_max_output_tokens")?,
        input_price_per_million: row.try_get("pm_input_price_per_million")?,
        output_price_per_million: row.try_get("pm_output_price_per_million")?,
        cached_price_per_million: row.try_get("pm_cached_price_per_million")?,
        cache_creation_price_per_million: row.try_get("pm_cache_creation_price_per_million")?,
        reasoning_price_per_million: row.try_get("pm_reasoning_price_per_million")?,
        currency: row.try_get("pm_currency")?,
        enabled: row.try_get("pm_enabled")?,
        created_at: row.try_get("pm_created_at")?,
        updated_at: row.try_get("pm_updated_at")?,
    };

    let provider = ModelProvider {
        id: row.try_get("mp_id")?,
        workspace_id: row.try_get("mp_workspace_id")?,
        name: row.try_get("mp_name")?,
        provider_type: row.try_get("mp_type")?,
        base_url: row.try_get("mp_base_url")?,
        encrypted_key: row.try_get("mp_encrypted_key")?,
        key_mask: row.try_get("mp_key_mask")?,
        encrypted_proxy_url: row.try_get("mp_encrypted_proxy_url")?,
        proxy_url_mask: row.try_get("mp_proxy_url_mask")?,
        extra_headers,
        enabled: row.try_get("mp_enabled")?,
        created_at: row.try_get("mp_created_at")?,
        updated_at: row.try_get("mp_updated_at")?,
    };

    Ok(ResolvedModel { model, provider })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validates_chain_length_uniqueness_and_scopes() {
        assert!(validate_chain_ids(&[]).is_err());

        let m1 = Uuid::new_v4();
        let m2 = Uuid::new_v4();
        assert!(validate_chain_ids(&[m1, m2]).is_ok());
        assert!(validate_chain_ids(&[m1, m1]).is_err());

        let too_many: Vec<Uuid> = (0..6).map(|_| Uuid::new_v4()).collect();
        assert!(validate_chain_ids(&too_many).is_err());

        assert_eq!(scope_of(None, None).unwrap(), SCOPE_WORKSPACE);
        assert_eq!(scope_of(Some(Uuid::new_v4()), None).unwrap(), SCOPE_PROJECT);
        assert_eq!(
            scope_of(Some(Uuid::new_v4()), Some("developer")).unwrap(),
            SCOPE_ROLE
        );
        assert!(scope_of(None, Some("developer")).is_err());
    }
}
