//! Политика тулзов проекта: режимы допуска, правила команд `shell_exec`,
//! пакетное слияние каталога с обнаруженными MCP-тулзами и аудит `tool.policy_updated`.

use std::collections::{HashMap, HashSet};

use berry_agent::{ToolKind, ToolMode, ToolSpec};
use berry_core::{AppError, Result};
use berry_events::{PublishInput, publish_event};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::PgConnection;
use uuid::Uuid;

use crate::catalog::{ToolCategory, core_builtin_specs, tool_category};
use crate::contracts::{CommandRules, EVENT_TOOL_POLICY_UPDATED, evaluate_command_mode};

/// Строка таблицы `project_tool_policies`: переопределение режима тулза и `command_rules`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, sqlx::FromRow)]
pub struct ProjectToolPolicy {
    pub id: Uuid,
    pub project_id: Uuid,
    pub tool_name: String,
    pub mode: String,
    pub command_rules: Option<Value>,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

/// Вычисленная эффективная политика одного тулза проекта.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ToolPolicyDecision {
    pub mode: ToolMode,
    pub command_rules: Option<CommandRules>,
}

/// Элемент сводного каталога тулзов проекта (встроенные + провайдеры + MCP + эффективная политика).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ProjectToolItem {
    pub name: String,
    pub description: String,
    pub kind: ToolKind,
    pub category: ToolCategory,
    pub default_mode: ToolMode,
    pub mode: ToolMode,
    pub approval_mandatory: bool,
    pub requires_sandbox: bool,
    pub read_only: bool,
    pub parameters: Value,
    pub command_rules: Option<CommandRules>,
}

/// Разбирает строковый режим политики тулза (`allowed`, `approval_required`, `disabled`).
pub fn parse_tool_mode(raw: &str) -> Result<ToolMode> {
    match raw {
        "allowed" => Ok(ToolMode::Allowed),
        "approval_required" => Ok(ToolMode::ApprovalRequired),
        "disabled" => Ok(ToolMode::Disabled),
        other => Err(AppError::validation(format!(
            "Недопустимый режим тулза: {other}"
        ))),
    }
}

/// Проверяет, что заданный режим допустим для тулза (`approval_mandatory` запрещает `allowed`).
pub fn ensure_mode_allowed(spec: &ToolSpec, mode: ToolMode) -> Result<()> {
    if spec.approval_mandatory && mode == ToolMode::Allowed {
        return Err(AppError::validation(
            "Тулз с обязательным подтверждением нельзя разрешить без него",
        ));
    }
    Ok(())
}

/// Вычисляет эффективный режим тулза по спецификации и опциональному переопределению проекта.
///
/// Если у спецификации `approval_mandatory == true`, режим `Allowed` принудительно
/// повышается до `ApprovalRequired`.
pub fn resolve_effective_mode(spec: &ToolSpec, override_mode: Option<ToolMode>) -> ToolMode {
    let mode = override_mode.unwrap_or(spec.default_mode);
    if spec.approval_mandatory && mode == ToolMode::Allowed {
        ToolMode::ApprovalRequired
    } else {
        mode
    }
}

/// Вычисляет эффективный режим команды `shell_exec` с учётом `CommandRules`.
pub fn resolve_shell_mode(
    base_mode: ToolMode,
    command: &str,
    rules: Option<&CommandRules>,
) -> ToolMode {
    evaluate_command_mode(base_mode, command, rules)
}

/// Загружает все строки `project_tool_policies` проекта за один SQL-запрос.
pub async fn load_project_policies(
    conn: &mut PgConnection,
    project_id: Uuid,
) -> Result<HashMap<String, ProjectToolPolicy>> {
    let rows: Vec<ProjectToolPolicy> = sqlx::query_as(
        "SELECT id, project_id, tool_name, mode, command_rules, created_at, updated_at \
         FROM project_tool_policies \
         WHERE project_id = $1",
    )
    .bind(project_id)
    .fetch_all(&mut *conn)
    .await?;

    Ok(rows
        .into_iter()
        .map(|row| (row.tool_name.clone(), row))
        .collect())
}

/// Вычисляет политику тулза из уже загруженного кэша `project_tool_policies` без запроса в БД.
pub fn resolve_policy_from_cache(
    spec: &ToolSpec,
    cached: &HashMap<String, ProjectToolPolicy>,
) -> ToolPolicyDecision {
    let row = cached.get(&spec.name);
    let override_mode = row.and_then(|r| parse_tool_mode(&r.mode).ok());
    let mode = resolve_effective_mode(spec, override_mode);
    let command_rules = row.and_then(|r| CommandRules::from_stored_json(r.command_rules.as_ref()));
    ToolPolicyDecision {
        mode,
        command_rules,
    }
}

/// Пакетный расчёт политик для набора спецификаций проекта за один SQL-запрос (без N+1).
pub async fn effective_policies(
    conn: &mut PgConnection,
    project_id: Uuid,
    specs: &[ToolSpec],
) -> Result<HashMap<String, ToolPolicyDecision>> {
    let cached = load_project_policies(conn, project_id).await?;
    let mut decisions = HashMap::with_capacity(specs.len());
    for spec in specs {
        decisions.insert(spec.name.clone(), resolve_policy_from_cache(spec, &cached));
    }
    Ok(decisions)
}

/// Читает спецификации обнаруженных MCP-тулзов проекта из `mcp_servers.discovered_tools`
/// без внешнего сетевого I/O.
pub async fn project_mcp_tool_specs(
    conn: &mut PgConnection,
    project_id: Uuid,
) -> Result<Vec<ToolSpec>> {
    let rows: Vec<(String, Value)> = sqlx::query_as(
        "SELECT name, discovered_tools \
         FROM mcp_servers \
         WHERE project_id = $1 \
         ORDER BY name ASC",
    )
    .bind(project_id)
    .fetch_all(&mut *conn)
    .await?;

    let mut specs = Vec::new();
    let mut seen = HashSet::new();
    for (server_name, discovered) in rows {
        let Some(entries) = discovered.as_array() else {
            continue;
        };
        for entry in entries {
            let Some(obj) = entry.as_object() else {
                continue;
            };
            let name = obj
                .get("name")
                .and_then(Value::as_str)
                .map(str::trim)
                .unwrap_or("");
            if name.is_empty() || !seen.insert(name.to_string()) {
                continue;
            }
            let description = obj
                .get("description")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
                .map(str::to_string)
                .unwrap_or_else(|| format!("Тулз MCP-сервера {server_name}"));
            let parameters = obj
                .get("parameters")
                .filter(|v| v.is_object())
                .cloned()
                .unwrap_or_else(|| json!({"type": "object"}));

            specs.push(ToolSpec {
                name: name.to_string(),
                description,
                parameters,
                kind: ToolKind::Mcp,
                default_mode: ToolMode::ApprovalRequired,
                approval_mandatory: false,
                requires_sandbox: false,
                read_only: false,
            });
        }
    }
    Ok(specs)
}

/// Объединяет базовый каталог, спецификации дополнительных доменных провайдеров и
/// кэшированные MCP-тулзы проекта с пакетным расчётом эффективных политик.
pub async fn list_project_tools(
    conn: &mut PgConnection,
    project_id: Uuid,
    extra_specs: &[ToolSpec],
) -> Result<Vec<ProjectToolItem>> {
    let mut all_specs = Vec::new();
    let mut seen = HashSet::new();

    for spec in core_builtin_specs()
        .into_iter()
        .chain(extra_specs.iter().cloned())
    {
        if seen.insert(spec.name.clone()) {
            all_specs.push(spec);
        }
    }
    for mcp_spec in project_mcp_tool_specs(conn, project_id).await? {
        if seen.insert(mcp_spec.name.clone()) {
            all_specs.push(mcp_spec);
        }
    }

    let decisions = effective_policies(conn, project_id, &all_specs).await?;
    let mut items = Vec::with_capacity(all_specs.len());
    for spec in all_specs {
        let decision = decisions
            .get(&spec.name)
            .cloned()
            .unwrap_or(ToolPolicyDecision {
                mode: resolve_effective_mode(&spec, None),
                command_rules: None,
            });
        let category = tool_category(&spec.name, spec.kind);
        items.push(ProjectToolItem {
            name: spec.name,
            description: spec.description,
            kind: spec.kind,
            category,
            default_mode: spec.default_mode,
            mode: decision.mode,
            approval_mandatory: spec.approval_mandatory,
            requires_sandbox: spec.requires_sandbox,
            read_only: spec.read_only,
            parameters: spec.parameters,
            command_rules: decision.command_rules,
        });
    }
    Ok(items)
}

/// Ищет спецификацию тулза среди встроенных, дополнительных провайдеров и MCP-тулзов проекта.
pub async fn find_project_tool_spec(
    conn: &mut PgConnection,
    project_id: Uuid,
    tool_name: &str,
    extra_specs: &[ToolSpec],
) -> Result<Option<ToolSpec>> {
    if let Some(spec) = core_builtin_specs()
        .into_iter()
        .chain(extra_specs.iter().cloned())
        .find(|s| s.name == tool_name)
    {
        return Ok(Some(spec));
    }
    let mcp_specs = project_mcp_tool_specs(conn, project_id).await?;
    Ok(mcp_specs.into_iter().find(|s| s.name == tool_name))
}

/// Устанавливает политику тулза (`mode` и опционально `command_rules`) в проекте
/// и публикует аудиторское событие `tool.policy_updated`.
///
/// Если `command_rules` равно `Some(rules)`, правила валидируются и перезаписываются
/// (пустые корзины сбрасывают поле в `NULL`). Если `command_rules` равно `None`, при
/// обновлении существующей строки прежние правила сохраняются.
pub async fn set_project_tool_policy(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    spec: &ToolSpec,
    mode: ToolMode,
    command_rules: Option<CommandRules>,
) -> Result<ProjectToolPolicy> {
    ensure_mode_allowed(spec, mode)?;

    let validated_rules_json: Option<Option<Value>> = match command_rules {
        Some(rules) => {
            let normalized = rules.validate()?;
            Some(normalized.map(|r| r.to_json_value()))
        }
        None => None,
    };

    let existing: Option<ProjectToolPolicy> = sqlx::query_as(
        "SELECT id, project_id, tool_name, mode, command_rules, created_at, updated_at \
         FROM project_tool_policies \
         WHERE project_id = $1 AND tool_name = $2",
    )
    .bind(project_id)
    .bind(&spec.name)
    .fetch_optional(&mut *conn)
    .await?;

    let previous_mode = existing
        .as_ref()
        .map(|row| row.mode.clone())
        .unwrap_or_else(|| spec.default_mode.as_str().to_string());

    let now = Utc::now();
    let stored: ProjectToolPolicy = if let Some(row) = existing {
        let next_rules = match validated_rules_json {
            Some(explicit) => explicit,
            None => row.command_rules,
        };
        sqlx::query_as(
            "UPDATE project_tool_policies \
             SET mode = $2, command_rules = $3, updated_at = $4 \
             WHERE id = $1 \
             RETURNING id, project_id, tool_name, mode, command_rules, created_at, updated_at",
        )
        .bind(row.id)
        .bind(mode.as_str())
        .bind(&next_rules)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?
    } else {
        let id = Uuid::new_v4();
        let initial_rules = validated_rules_json.flatten();
        sqlx::query_as(
            "INSERT INTO project_tool_policies (id, project_id, tool_name, mode, command_rules, created_at, updated_at) \
             VALUES ($1, $2, $3, $4, $5, $6, $6) \
             RETURNING id, project_id, tool_name, mode, command_rules, created_at, updated_at",
        )
        .bind(id)
        .bind(project_id)
        .bind(&spec.name)
        .bind(mode.as_str())
        .bind(&initial_rules)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?
    };

    let change_id = Uuid::new_v4();
    let event = PublishInput::new(
        EVENT_TOOL_POLICY_UPDATED,
        format!("tool_policy:{}:updated:{change_id}", stored.id),
        json!({
            "entity_type": "project_tool_policy",
            "entity_id": stored.id.to_string(),
            "project_id": project_id.to_string(),
            "tool_name": spec.name,
            "mode": mode.as_str(),
            "previous_mode": previous_mode,
            "command_rules": stored.command_rules,
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id(project_id);
    let _ = publish_event(conn, &event).await?;

    Ok(stored)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::catalog::git_push_spec;

    #[test]
    fn mandatory_approval_cannot_be_downgraded_to_allowed() {
        let mut protected = git_push_spec();
        protected.approval_mandatory = true;

        assert!(ensure_mode_allowed(&protected, ToolMode::Allowed).is_err());
        assert!(ensure_mode_allowed(&protected, ToolMode::ApprovalRequired).is_ok());
        assert!(ensure_mode_allowed(&protected, ToolMode::Disabled).is_ok());

        assert_eq!(
            resolve_effective_mode(&protected, Some(ToolMode::Allowed)),
            ToolMode::ApprovalRequired
        );
        assert_eq!(
            resolve_effective_mode(&protected, Some(ToolMode::Disabled)),
            ToolMode::Disabled
        );
    }

    #[test]
    fn resolve_shell_mode_applies_rules() {
        let rules = CommandRules {
            allow_patterns: vec!["^ls\\b".to_string()],
            approval_patterns: vec!["^curl\\b".to_string()],
            deny_patterns: vec!["sudo\\b".to_string()],
        };
        assert_eq!(
            resolve_shell_mode(ToolMode::Allowed, "sudo ls", Some(&rules)),
            ToolMode::Disabled
        );
        assert_eq!(
            resolve_shell_mode(ToolMode::Allowed, "curl https://example.com", Some(&rules)),
            ToolMode::ApprovalRequired
        );
        assert_eq!(
            resolve_shell_mode(ToolMode::ApprovalRequired, "ls -la", Some(&rules)),
            ToolMode::Allowed
        );
        assert_eq!(
            resolve_shell_mode(ToolMode::Disabled, "ls -la", Some(&rules)),
            ToolMode::Disabled
        );
    }
}
