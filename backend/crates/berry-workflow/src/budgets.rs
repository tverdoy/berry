//! Бюджеты прогона, лимиты итераций/rework, circuit breaker и атомарный учёт расхода.
//!
//! Гарантии v2:
//! - `record_run_usage` атомарно увеличивает `execution_runs.spent_cost_usd` и `spent_tokens`.
//! - `check_task_budgets` суммирует расход по ВСЕМ `execution_runs` задачи (и сверяет с
//!   `agent_usage`), чтобы перезапуск (`restart`) не мог обойти установленный бюджет.
//! - `check_rework_limit` срабатывает ТОЛЬКО на переходах возврата (`rework`, `human_reject`,
//!   `conflict`): если `rework_count == max_rework` и узел завершился `success`, переход разрешён.
//! - `check_circuit_breaker` отслеживает N подряд завершённых `failed` узлов с идентичным
//!   `error_code`.

use berry_core::{AppError, Result, Settings};
use berry_events::{PublishInput, publish_event};
use berry_observability::metrics;
use chrono::Utc;
use rust_decimal::Decimal;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};
use sqlx::PgConnection;
use uuid::Uuid;

use crate::contracts::{
    ERROR_BUDGET_EXHAUSTED, ERROR_CIRCUIT_BREAKER_OPEN, ERROR_ITERATION_LIMIT_REACHED,
    ERROR_REWORK_LIMIT_REACHED, EVENT_WORKFLOW_BUDGET_CHANGED, EVENT_WORKFLOW_BUDGET_EXHAUSTED,
    EVENT_WORKFLOW_LIMITS_REACHED, EdgeCondition, NodeExecStatus, PlanLimits,
};
use crate::models::{EXECUTION_RUN_COLUMNS, ExecutionRun};

pub const LIMIT_COST_USD: &str = "cost_usd";
pub const LIMIT_TOKENS: &str = "tokens";
pub const LIMIT_MAX_ITERATIONS: &str = "max_iterations";
pub const LIMIT_MAX_REWORK: &str = "max_rework";

pub const LIMIT_KEYS: &[&str] = &[
    LIMIT_COST_USD,
    LIMIT_TOKENS,
    LIMIT_MAX_ITERATIONS,
    LIMIT_MAX_REWORK,
];

/// Суммарный расход стоимости и токенов.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct RunSpend {
    pub cost_usd: Decimal,
    pub tokens: i64,
}

/// Эффективные лимиты прогона (`None` означает снятый потолок).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct EffectiveLimits {
    pub cost_usd: Option<f64>,
    pub tokens: Option<i64>,
    pub max_iterations: Option<i32>,
    pub max_rework: Option<i32>,
}

impl EffectiveLimits {
    /// Сериализует лимиты для хранения в `execution_runs.limits` и API (сохраняя `null`).
    pub fn to_json_value(&self) -> Value {
        json!({
            LIMIT_COST_USD: self.cost_usd,
            LIMIT_TOKENS: self.tokens,
            LIMIT_MAX_ITERATIONS: self.max_iterations,
            LIMIT_MAX_REWORK: self.max_rework,
        })
    }

    /// Сериализует только непустые лимиты для журнала событий (без `null`).
    pub fn to_event_json(&self) -> Value {
        let mut map = Map::new();
        if let Some(v) = self.cost_usd {
            map.insert(LIMIT_COST_USD.to_string(), json!(v));
        }
        if let Some(v) = self.tokens {
            map.insert(LIMIT_TOKENS.to_string(), json!(v));
        }
        if let Some(v) = self.max_iterations {
            map.insert(LIMIT_MAX_ITERATIONS.to_string(), json!(v));
        }
        if let Some(v) = self.max_rework {
            map.insert(LIMIT_MAX_REWORK.to_string(), json!(v));
        }
        Value::Object(map)
    }
}

/// Результат проверки бюджета задачи.
#[derive(Debug, Clone, PartialEq)]
pub struct BudgetCheckResult {
    pub spend: RunSpend,
    pub limits: EffectiveLimits,
    pub exhausted: bool,
    pub reason: Option<&'static str>,
}

/// Результат проверки лимита итераций прогона.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct IterationCheckResult {
    pub iterations: i32,
    pub max_iterations: Option<i32>,
    pub reached: bool,
}

/// Результат проверки лимита rework-переходов.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ReworkCheckResult {
    pub rework_count: i32,
    pub max_rework: Option<i32>,
    pub reached: bool,
}

/// Состояние circuit breaker прогона.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CircuitBreakerStatus {
    pub error_code: Option<String>,
    pub repeats: i32,
    pub threshold: i32,
    pub opened: bool,
}

/// Входные параметры обновления лимитов прогона (`None` = поле не передано, `Some(None)` = снять лимит).
#[derive(Debug, Clone, Default)]
pub struct BudgetUpdateInput {
    pub cost_usd: Option<Option<f64>>,
    pub tokens: Option<Option<i64>>,
    pub max_iterations: Option<Option<i32>>,
    pub max_rework: Option<Option<i32>>,
}

impl BudgetUpdateInput {
    /// Возвращает `true`, если запрос снимает хотя бы один потолок (`null`).
    pub fn has_uncap(&self) -> bool {
        matches!(self.cost_usd, Some(None))
            || matches!(self.tokens, Some(None))
            || matches!(self.max_iterations, Some(None))
            || matches!(self.max_rework, Some(None))
    }
}

/// Лимиты прогона по умолчанию из `Settings`.
pub fn settings_limits(settings: &Settings) -> EffectiveLimits {
    EffectiveLimits {
        cost_usd: Some(settings.workflow_budget_cost_usd),
        tokens: Some(settings.workflow_budget_tokens),
        max_iterations: Some(settings.workflow_max_iterations),
        max_rework: Some(settings.workflow_max_rework),
    }
}

/// Вычисляет эффективные лимиты прогона: план может только снизить лимиты настроек.
pub fn resolve_limits(plan_limits: &PlanLimits, settings: &Settings) -> EffectiveLimits {
    let defaults = settings_limits(settings);
    let cost_usd = match (plan_limits.cost_usd, defaults.cost_usd) {
        (Some(p), Some(d)) if p < d => Some(p),
        (_, d) => d,
    };
    let tokens = match (plan_limits.tokens, defaults.tokens) {
        (Some(p), Some(d)) if p < d => Some(p),
        (_, d) => d,
    };
    let max_iterations = match (plan_limits.max_iterations, defaults.max_iterations) {
        (Some(p), Some(d)) if p < d => Some(p),
        (_, d) => d,
    };
    let max_rework = match (plan_limits.max_rework, defaults.max_rework) {
        (Some(p), Some(d)) if p < d => Some(p),
        (_, d) => d,
    };
    EffectiveLimits {
        cost_usd,
        tokens,
        max_iterations,
        max_rework,
    }
}

/// Читает сохранённые лимиты `ExecutionRun.limits` с учётом явно снятых (`null`) значений.
pub fn effective_run_limits(run: &ExecutionRun, settings: &Settings) -> EffectiveLimits {
    let defaults = settings_limits(settings);
    let Some(obj) = run.limits.as_object() else {
        return defaults;
    };

    let cost_usd = if let Some(val) = obj.get(LIMIT_COST_USD) {
        if val.is_null() {
            None
        } else {
            val.as_f64().or(defaults.cost_usd)
        }
    } else {
        defaults.cost_usd
    };
    let tokens = if let Some(val) = obj.get(LIMIT_TOKENS) {
        if val.is_null() {
            None
        } else {
            val.as_i64().or(defaults.tokens)
        }
    } else {
        defaults.tokens
    };
    let max_iterations = if let Some(val) = obj.get(LIMIT_MAX_ITERATIONS) {
        if val.is_null() {
            None
        } else {
            val.as_i64()
                .and_then(|v| i32::try_from(v).ok())
                .or(defaults.max_iterations)
        }
    } else {
        defaults.max_iterations
    };
    let max_rework = if let Some(val) = obj.get(LIMIT_MAX_REWORK) {
        if val.is_null() {
            None
        } else {
            val.as_i64()
                .and_then(|v| i32::try_from(v).ok())
                .or(defaults.max_rework)
        }
    } else {
        defaults.max_rework
    };

    EffectiveLimits {
        cost_usd,
        tokens,
        max_iterations,
        max_rework,
    }
}

/// Атомарно увеличивает `spent_cost_usd` и `spent_tokens` указанного `ExecutionRun`.
pub async fn record_run_usage(
    conn: &mut PgConnection,
    _task_id: Uuid,
    run_id: Uuid,
    cost_usd: Option<Decimal>,
    tokens: i64,
) -> Result<()> {
    let delta_cost = cost_usd.unwrap_or(Decimal::ZERO).max(Decimal::ZERO);
    let delta_tokens = tokens.max(0);
    if delta_cost.is_zero() && delta_tokens == 0 {
        return Ok(());
    }
    sqlx::query(
        "UPDATE execution_runs \
         SET spent_cost_usd = spent_cost_usd + $2, \
             spent_tokens = spent_tokens + $3, \
             updated_at = $4 \
         WHERE id = $1",
    )
    .bind(run_id)
    .bind(delta_cost)
    .bind(delta_tokens)
    .bind(Utc::now())
    .execute(&mut *conn)
    .await?;
    Ok(())
}

/// Атомарно обновляет расход всех `ExecutionRun`, связанных с `turn_id` (хук `on_usage_recorded`).
pub async fn increment_run_spend_for_turn(
    conn: &mut PgConnection,
    turn_id: Uuid,
    cost_usd: Option<Decimal>,
    tokens: i64,
) -> Result<()> {
    let delta_cost = cost_usd.unwrap_or(Decimal::ZERO).max(Decimal::ZERO);
    let delta_tokens = tokens.max(0);
    if delta_cost.is_zero() && delta_tokens == 0 {
        return Ok(());
    }

    let pairs: Vec<(Uuid, Uuid)> =
        sqlx::query_as("SELECT DISTINCT task_id, run_id FROM node_executions WHERE turn_id = $1")
            .bind(turn_id)
            .fetch_all(&mut *conn)
            .await?;

    for (task_id, run_id) in pairs {
        record_run_usage(conn, task_id, run_id, Some(delta_cost), delta_tokens).await?;
    }
    Ok(())
}

/// Суммирует фактический расход по ВСЕМ `execution_runs` задачи (и записям `agent_usage`),
/// чтобы перезапуски прогона не могли обойти лимит бюджета.
pub async fn compute_task_spend(conn: &mut PgConnection, task_id: Uuid) -> Result<RunSpend> {
    let (runs_cost, runs_tokens): (Decimal, i64) = sqlx::query_as(
        "SELECT COALESCE(SUM(spent_cost_usd), 0)::numeric(14,6), \
                COALESCE(SUM(spent_tokens), 0)::bigint \
         FROM execution_runs \
         WHERE task_id = $1",
    )
    .bind(task_id)
    .fetch_one(&mut *conn)
    .await?;

    let (usage_cost, usage_tokens): (Decimal, i64) = sqlx::query_as(
        "SELECT COALESCE(SUM(u.cost), 0)::numeric(14,6), \
                COALESCE(SUM(u.input_tokens::bigint + u.output_tokens::bigint), 0)::bigint \
         FROM agent_usage AS u \
         JOIN node_executions AS ne ON ne.turn_id = u.turn_id \
         JOIN execution_runs AS er ON er.id = ne.run_id \
         WHERE er.task_id = $1",
    )
    .bind(task_id)
    .fetch_one(&mut *conn)
    .await?;

    Ok(RunSpend {
        cost_usd: runs_cost.max(usage_cost),
        tokens: runs_tokens.max(usage_tokens),
    })
}

/// Чистая оценка бюджета по суммарному расходу и эффективным лимитам.
pub fn evaluate_budget(spend: RunSpend, limits: &EffectiveLimits) -> BudgetCheckResult {
    let mut exhausted = false;
    if let Some(cost_limit) = limits.cost_usd
        && let Ok(limit_dec) = Decimal::try_from(cost_limit)
        && spend.cost_usd >= limit_dec
    {
        exhausted = true;
    }
    if let Some(token_limit) = limits.tokens
        && spend.tokens >= token_limit
    {
        exhausted = true;
    }
    BudgetCheckResult {
        spend,
        limits: limits.clone(),
        exhausted,
        reason: if exhausted {
            Some(ERROR_BUDGET_EXHAUSTED)
        } else {
            None
        },
    }
}

/// Проверяет бюджет задачи, суммируя расход по ВСЕМ `execution_runs` задачи.
pub async fn check_task_budgets(
    conn: &mut PgConnection,
    run: &ExecutionRun,
    settings: &Settings,
) -> Result<BudgetCheckResult> {
    let limits = effective_run_limits(run, settings);
    let spend = compute_task_spend(conn, run.task_id).await?;
    Ok(evaluate_budget(spend, &limits))
}

/// Проверяет лимит итераций прогона (`iterations >= max_iterations`).
pub fn check_iteration_limit(iterations: i32, limits: &EffectiveLimits) -> IterationCheckResult {
    let reached = limits
        .max_iterations
        .is_some_and(|max_iter| iterations >= max_iter);
    IterationCheckResult {
        iterations,
        max_iterations: limits.max_iterations,
        reached,
    }
}

/// Проверяет лимит rework-переходов СТРОГО на переходах `rework | human_reject | conflict`.
///
/// Если `rework_count >= max_rework`, но узел завершился `success` (или `failure`),
/// лимит rework НЕ срабатывает.
pub fn check_rework_limit(
    rework_count: i32,
    outcome: EdgeCondition,
    limits: &EffectiveLimits,
) -> ReworkCheckResult {
    let reached = outcome.is_rework()
        && limits
            .max_rework
            .is_some_and(|max_rw| rework_count >= max_rw);
    ReworkCheckResult {
        rework_count,
        max_rework: limits.max_rework,
        reached,
    }
}

/// Чистая проверка circuit breaker по упорядоченной истории завершённых узлов.
///
/// Срабатывает при `threshold` подряд завершённых `failed`-узлах с одинаковым `error_code`.
pub fn evaluate_circuit_breaker(
    finished_nodes: &[(NodeExecStatus, Option<&str>)],
    threshold: i32,
) -> CircuitBreakerStatus {
    let mut code: Option<String> = None;
    let mut repeats = 0i32;

    for &(status, err_code) in finished_nodes.iter().rev() {
        if status != NodeExecStatus::Failed {
            break;
        }
        let Some(c) = err_code else {
            break;
        };
        match &code {
            None => code = Some(c.to_string()),
            Some(prev) if prev != c => break,
            Some(_) => {}
        }
        repeats += 1;
    }

    CircuitBreakerStatus {
        error_code: code,
        repeats,
        threshold,
        opened: threshold > 0 && repeats >= threshold,
    }
}

/// Проверяет circuit breaker для прогона по таблице `node_executions`.
pub async fn check_circuit_breaker(
    conn: &mut PgConnection,
    run_id: Uuid,
    threshold: i32,
) -> Result<CircuitBreakerStatus> {
    let rows: Vec<(String, Option<String>)> = sqlx::query_as(
        "SELECT status, error_code \
         FROM node_executions \
         WHERE run_id = $1 AND finished_at IS NOT NULL \
         ORDER BY finished_at ASC, created_at ASC, id ASC",
    )
    .bind(run_id)
    .fetch_all(&mut *conn)
    .await?;

    let parsed: Vec<(NodeExecStatus, Option<&str>)> = rows
        .iter()
        .filter_map(|(st, code)| {
            st.parse::<NodeExecStatus>()
                .ok()
                .map(|s| (s, code.as_deref()))
        })
        .collect();
    Ok(evaluate_circuit_breaker(&parsed, threshold))
}

/// Обновляет лимиты бюджета прогона под `FOR UPDATE` и публикует `workflow.budget_changed`.
pub async fn update_run_budget(
    conn: &mut PgConnection,
    settings: &Settings,
    run_id: Uuid,
    update: BudgetUpdateInput,
    changed_by: Option<Uuid>,
) -> Result<ExecutionRun> {
    let select_sql =
        format!("SELECT {EXECUTION_RUN_COLUMNS} FROM execution_runs WHERE id = $1 FOR UPDATE");
    let current: ExecutionRun = sqlx::query_as(&select_sql)
        .bind(run_id)
        .fetch_optional(&mut *conn)
        .await?
        .ok_or_else(|| AppError::not_found("Прогон не найден"))?;

    let previous = effective_run_limits(&current, settings);
    let mut updated = previous.clone();

    if let Some(opt_cost) = update.cost_usd {
        updated.cost_usd = match opt_cost {
            None => None,
            Some(v) => {
                if !v.is_finite() || v <= 0.0 {
                    return Err(AppError::validation(
                        "Лимит cost_usd должен быть положительным числом",
                    ));
                }
                Some(v)
            }
        };
    }
    if let Some(opt_tokens) = update.tokens {
        updated.tokens = match opt_tokens {
            None => None,
            Some(v) => {
                if v < 1 {
                    return Err(AppError::validation(
                        "Лимит tokens должен быть не меньше единицы",
                    ));
                }
                Some(v)
            }
        };
    }
    if let Some(opt_iter) = update.max_iterations {
        updated.max_iterations = match opt_iter {
            None => None,
            Some(v) => {
                if v < 1 {
                    return Err(AppError::validation(
                        "Лимит max_iterations должен быть не меньше единицы",
                    ));
                }
                Some(v)
            }
        };
    }
    if let Some(opt_rw) = update.max_rework {
        updated.max_rework = match opt_rw {
            None => None,
            Some(v) => {
                if v < 1 {
                    return Err(AppError::validation(
                        "Лимит max_rework должен быть не меньше единицы",
                    ));
                }
                Some(v)
            }
        };
    }

    let now = Utc::now();
    let limits_json = updated.to_json_value();
    let update_sql = format!(
        "UPDATE execution_runs \
         SET limits = $2, updated_at = $3 \
         WHERE id = $1 \
         RETURNING {EXECUTION_RUN_COLUMNS}"
    );
    let saved: ExecutionRun = sqlx::query_as(&update_sql)
        .bind(run_id)
        .bind(&limits_json)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    let spend = compute_task_spend(conn, saved.task_id).await?;
    let spend_cost_f64 = decimal_to_f64(spend.cost_usd);
    let ev = PublishInput::new(
        EVENT_WORKFLOW_BUDGET_CHANGED,
        format!("workflow_run:{}:budget:{}", saved.id, Uuid::new_v4()),
        json!({
            "entity_type": "workflow_run",
            "entity_id": saved.id.to_string(),
            "workspace_id": saved.workspace_id.to_string(),
            "project_id": saved.project_id.to_string(),
            "task_id": saved.task_id.to_string(),
            "previous_limits": previous.to_event_json(),
            "limits": updated.to_event_json(),
            "spent_cost_usd": spend_cost_f64,
            "spent_tokens": spend.tokens,
            "changed_by": changed_by.map(|u| u.to_string()),
        }),
    )
    .with_workspace_id(saved.workspace_id)
    .with_project_id(saved.project_id)
    .with_task_id(saved.task_id);
    let _ = publish_event(conn, &ev).await?;

    Ok(saved)
}

/// Публикует доменное событие и метрику остановки прогона по бюджету/лимиту/breaker.
pub async fn publish_stop_event(
    conn: &mut PgConnection,
    settings: &Settings,
    run: &ExecutionRun,
    spend: RunSpend,
    error_code: &str,
) -> Result<()> {
    let limits = effective_run_limits(run, settings);
    match error_code {
        ERROR_BUDGET_EXHAUSTED => {
            let ev = PublishInput::new(
                EVENT_WORKFLOW_BUDGET_EXHAUSTED,
                format!("workflow_run:{}:stop:{error_code}", run.id),
                json!({
                    "entity_type": "workflow_run",
                    "entity_id": run.id.to_string(),
                    "workspace_id": run.workspace_id.to_string(),
                    "project_id": run.project_id.to_string(),
                    "task_id": run.task_id.to_string(),
                    "reason": error_code,
                    "spent_cost_usd": decimal_to_f64(spend.cost_usd),
                    "spent_tokens": spend.tokens,
                    "limits": limits.to_event_json(),
                }),
            )
            .with_workspace_id(run.workspace_id)
            .with_project_id(run.project_id)
            .with_task_id(run.task_id);
            let _ = publish_event(conn, &ev).await?;
        }
        ERROR_ITERATION_LIMIT_REACHED | ERROR_REWORK_LIMIT_REACHED | ERROR_CIRCUIT_BREAKER_OPEN => {
            let ev = PublishInput::new(
                EVENT_WORKFLOW_LIMITS_REACHED,
                format!("workflow_run:{}:stop:{error_code}", run.id),
                json!({
                    "entity_type": "workflow_run",
                    "entity_id": run.id.to_string(),
                    "workspace_id": run.workspace_id.to_string(),
                    "project_id": run.project_id.to_string(),
                    "task_id": run.task_id.to_string(),
                    "reason": error_code,
                    "iterations": run.iterations,
                    "rework_count": run.rework_count,
                    "limits": limits.to_event_json(),
                }),
            )
            .with_workspace_id(run.workspace_id)
            .with_project_id(run.project_id)
            .with_task_id(run.task_id);
            let _ = publish_event(conn, &ev).await?;
        }
        _ => return Ok(()),
    }

    metrics().inc_counter("workflow_budget_exhausted_total", &[("reason", error_code)]);
    Ok(())
}

pub(crate) fn decimal_to_f64(d: Decimal) -> f64 {
    d.to_string().parse::<f64>().unwrap_or(0.0)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::str::FromStr;

    #[test]
    fn rework_limit_applies_only_to_rework_transitions_not_success() {
        let limits = EffectiveLimits {
            cost_usd: Some(5.0),
            tokens: Some(1_000_000),
            max_iterations: Some(50),
            max_rework: Some(2),
        };

        // При rework_count == max_rework: переход success РАЗРЕШЁН, failure РАЗРЕШЁН!
        assert!(!check_rework_limit(2, EdgeCondition::Success, &limits).reached);
        assert!(!check_rework_limit(2, EdgeCondition::Failure, &limits).reached);

        // Возвратные переходы БЛОКИРУЮТСЯ при достижении max_rework.
        assert!(check_rework_limit(2, EdgeCondition::Rework, &limits).reached);
        assert!(check_rework_limit(2, EdgeCondition::HumanReject, &limits).reached);
        assert!(check_rework_limit(2, EdgeCondition::Conflict, &limits).reached);
        assert!(!check_rework_limit(1, EdgeCondition::Rework, &limits).reached);

        // Снятый лимит (None) не срабатывает.
        let uncapped = EffectiveLimits {
            max_rework: None,
            ..limits
        };
        assert!(!check_rework_limit(100, EdgeCondition::Rework, &uncapped).reached);
    }

    #[test]
    fn budget_and_iteration_evaluation_respects_caps_and_uncaps() {
        let limits = EffectiveLimits {
            cost_usd: Some(2.5),
            tokens: Some(10_000),
            max_iterations: Some(5),
            max_rework: Some(3),
        };

        let ok = evaluate_budget(
            RunSpend {
                cost_usd: Decimal::from_str("2.499999").unwrap(),
                tokens: 9_999,
            },
            &limits,
        );
        assert!(!ok.exhausted);
        assert_eq!(ok.reason, None);

        let by_cost = evaluate_budget(
            RunSpend {
                cost_usd: Decimal::from_str("2.500000").unwrap(),
                tokens: 100,
            },
            &limits,
        );
        assert!(by_cost.exhausted);
        assert_eq!(by_cost.reason, Some(ERROR_BUDGET_EXHAUSTED));

        let by_tokens = evaluate_budget(
            RunSpend {
                cost_usd: Decimal::ZERO,
                tokens: 10_000,
            },
            &limits,
        );
        assert!(by_tokens.exhausted);

        let uncapped = EffectiveLimits {
            cost_usd: None,
            tokens: None,
            max_iterations: None,
            max_rework: None,
        };
        assert!(
            !evaluate_budget(
                RunSpend {
                    cost_usd: Decimal::from(999),
                    tokens: 99_999_999,
                },
                &uncapped
            )
            .exhausted
        );

        assert!(!check_iteration_limit(4, &limits).reached);
        assert!(check_iteration_limit(5, &limits).reached);
        assert!(!check_iteration_limit(100, &uncapped).reached);
    }

    #[test]
    fn circuit_breaker_opens_only_on_n_consecutive_identical_failures() {
        // 3 одинаковых подряд -> открыт.
        let s1 = evaluate_circuit_breaker(
            &[
                (NodeExecStatus::Succeeded, None),
                (NodeExecStatus::Failed, Some("provider_timeout")),
                (NodeExecStatus::Failed, Some("provider_timeout")),
                (NodeExecStatus::Failed, Some("provider_timeout")),
            ],
            3,
        );
        assert!(s1.opened);
        assert_eq!(s1.repeats, 3);
        assert_eq!(s1.error_code.as_deref(), Some("provider_timeout"));

        // Разные коды ошибок -> счётчик сбрасывается.
        let s2 = evaluate_circuit_breaker(
            &[
                (NodeExecStatus::Failed, Some("provider_timeout")),
                (NodeExecStatus::Failed, Some("provider_timeout")),
                (NodeExecStatus::Failed, Some("provider_unavailable")),
            ],
            3,
        );
        assert!(!s2.opened);
        assert_eq!(s2.repeats, 1);
        assert_eq!(s2.error_code.as_deref(), Some("provider_unavailable"));

        // Успех в конце сбрасывает breaker.
        let s3 = evaluate_circuit_breaker(
            &[
                (NodeExecStatus::Failed, Some("provider_timeout")),
                (NodeExecStatus::Failed, Some("provider_timeout")),
                (NodeExecStatus::Failed, Some("provider_timeout")),
                (NodeExecStatus::Succeeded, None),
            ],
            3,
        );
        assert!(!s3.opened);
        assert_eq!(s3.repeats, 0);
        assert_eq!(s3.error_code, None);
    }

    #[test]
    fn resolve_limits_only_lowers_settings_defaults() {
        let settings = Settings::default();
        let plan_limits = PlanLimits {
            cost_usd: Some(1.0),
            tokens: Some(settings.workflow_budget_tokens + 500),
            max_iterations: Some(10),
            max_rework: None,
        };
        let eff = resolve_limits(&plan_limits, &settings);
        assert_eq!(eff.cost_usd, Some(1.0));
        assert_eq!(eff.tokens, Some(settings.workflow_budget_tokens));
        assert_eq!(eff.max_iterations, Some(10));
        assert_eq!(eff.max_rework, Some(settings.workflow_max_rework));
    }
}
