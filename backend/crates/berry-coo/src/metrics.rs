//! Чтение метрик Engineering Ops (`coo_observations`): точные `percentile_cont(0.5/0.9)` с 1-го дня.
//!
//! Поддерживает 6 метрик:
//! - `cycle_time` (по `node_type`),
//! - `step_cycle_time` (по `role_key`),
//! - `rework_rate` (без отменённых узлов),
//! - `human_wait` (по `wait_kind`),
//! - `task_cost` (полная стоимость задачи + разрез по `model_id`),
//! - `failure_reason` (уровень узлов, без отменённых узлов).

use std::collections::BTreeMap;

use berry_agent::SESSION_KIND_ROLE;
use berry_core::{AppError, Result, Settings};
use berry_events::ProjectionLag;
use chrono::{DateTime, Duration, Utc};
use sqlx::{PgConnection, Postgres, QueryBuilder};
use uuid::Uuid;

use crate::contracts::{
    Consistency, METRIC_CYCLE_TIME, METRIC_FAILURE_REASON, METRIC_HUMAN_WAIT, METRIC_KEYS,
    METRIC_REWORK_RATE, METRIC_STEP_CYCLE_TIME, METRIC_TASK_COST, OBS_KIND_HUMAN_WAIT,
    OBS_KIND_NODE, OBS_KIND_RUN, OBS_KIND_USAGE,
};
use crate::models::{CooMetricsResponse, MetricSeries};
use crate::projection::{REWORK_OUTCOMES, bucket_start, project_freshness};

/// Максимальное окно запроса метрик (сутки).
pub const MAX_WINDOW_DAYS: i64 = 90;

/// Источник расчёта стоимости задачи: завершённые прогоны `coo_observations`.
pub const COST_SOURCE_RUN: &str = "run";
/// Источник расчёта стоимости задачи: фолбэк по `agent_usage` ролевых сессий.
pub const COST_SOURCE_AGENT_USAGE: &str = "agent_usage";

/// Квантиль медианы `p50`.
pub const P50: f64 = 0.5;
/// Квантиль 90-го перцентиля `p90`.
pub const P90: f64 = 0.9;

/// Строка SQL-агрегата `(dimension, count, sum, p50, p90)`.
type PercentileSeriesRow = (String, i64, f64, Option<f64>, Option<f64>);

/// Фильтры выборки метрик проекта.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct MetricsQueryFilter {
    pub metric_key: Option<String>,
    pub dimension: Option<String>,
    pub role_key: Option<String>,
    pub node_key: Option<String>,
    pub model_id: Option<String>,
    pub error_code: Option<String>,
}

/// Полная стоимость задачи и источник расчёта (`run` | `agent_usage`).
#[derive(Debug, Clone, PartialEq)]
pub struct TaskCost {
    pub task_id: Uuid,
    pub cost_usd: f64,
    pub source: &'static str,
    pub runs: i64,
}

/// Окно из `days` закрытых суток: конец — начало текущих суток UTC.
pub fn closed_window(days: i64, now: Option<DateTime<Utc>>) -> (DateTime<Utc>, DateTime<Utc>) {
    let end = bucket_start(now.unwrap_or_else(Utc::now));
    (end - Duration::days(days), end)
}

/// Скользящее окно `[now - days, now]`: метрики доступны с 1-го дня.
pub fn rolling_window(days: i64, now: Option<DateTime<Utc>>) -> (DateTime<Utc>, DateTime<Utc>) {
    let end = now.unwrap_or_else(Utc::now);
    (end - Duration::days(days), end)
}

/// Точный линейно-интерполированный квантиль (эквивалент PostgreSQL `percentile_cont`).
pub fn exact_percentile(values: &[f64], quantile: f64) -> Option<f64> {
    if values.is_empty() {
        return None;
    }
    let mut ordered: Vec<f64> = values.iter().copied().filter(|v| v.is_finite()).collect();
    if ordered.is_empty() {
        return None;
    }
    ordered.sort_by(f64::total_cmp);
    let n = ordered.len();
    if n == 1 {
        return Some(ordered[0]);
    }
    let q = quantile.clamp(0.0, 1.0);
    let pos = q * ((n - 1) as f64);
    let lo = pos.floor() as usize;
    let hi = pos.ceil() as usize;
    if lo == hi {
        return Some(ordered[lo]);
    }
    let weight = pos - (lo as f64);
    Some(ordered[lo] + (ordered[hi] - ordered[lo]) * weight)
}

/// Точная свежесть проекции метрик для целевого workspace/проекта.
pub async fn metrics_freshness(
    conn: &mut PgConnection,
    workspace_id: Option<Uuid>,
    project_id: Option<Uuid>,
) -> Result<ProjectionLag> {
    project_freshness(conn, workspace_id, project_id).await
}

/// Высокоуровневый запрос метрик проекта за `days` (`1..=90`) с точной свежестью проекции.
pub async fn get_project_metrics(
    conn: &mut PgConnection,
    settings: &Settings,
    workspace_id: Uuid,
    project_id: Uuid,
    days: Option<i64>,
    filter: &MetricsQueryFilter,
    now: Option<DateTime<Utc>>,
) -> Result<CooMetricsResponse> {
    let window_days = days.unwrap_or(settings.coo_window_days);
    if !(1..=MAX_WINDOW_DAYS).contains(&window_days) {
        return Err(AppError::validation(format!(
            "Параметр days должен быть в диапазоне 1..={MAX_WINDOW_DAYS}"
        )));
    }
    if let Some(ref mk) = filter.metric_key
        && !METRIC_KEYS.contains(&mk.as_str())
    {
        return Err(AppError::validation(format!(
            "metric_key должна быть одной из: {}",
            METRIC_KEYS.join(", ")
        )));
    }

    let moment = now.unwrap_or_else(Utc::now);
    let (window_start, window_end) = rolling_window(window_days, Some(moment));
    let series = read_series(
        conn,
        workspace_id,
        project_id,
        window_start,
        window_end,
        filter,
        Some(moment),
    )
    .await?;
    let freshness = metrics_freshness(conn, Some(workspace_id), Some(project_id)).await?;

    Ok(CooMetricsResponse {
        project_id,
        window_start,
        window_end,
        consistency: if freshness.eventual {
            Consistency::Eventual
        } else {
            Consistency::Current
        },
        lag_events: freshness.lag_events,
        base_seq: freshness.last_cursor.seq,
        series,
    })
}

/// Читает точные агрегаты и `percentile_cont(0.5/0.9)` по `coo_observations` за окно.
pub async fn read_series(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    window_start: DateTime<Utc>,
    window_end: DateTime<Utc>,
    filter: &MetricsQueryFilter,
    now: Option<DateTime<Utc>>,
) -> Result<Vec<MetricSeries>> {
    let upper = match now {
        Some(n) => window_end.min(n),
        None => window_end,
    };
    if upper <= window_start {
        return Ok(Vec::new());
    }

    let keys: Vec<&str> = match filter.metric_key.as_deref() {
        Some(mk) => {
            if !METRIC_KEYS.contains(&mk) {
                return Err(AppError::validation(format!(
                    "metric_key должна быть одной из: {}",
                    METRIC_KEYS.join(", ")
                )));
            }
            vec![mk]
        }
        None => METRIC_KEYS.to_vec(),
    };

    let mut results = Vec::new();
    for key in keys {
        match key {
            METRIC_CYCLE_TIME => {
                results.extend(
                    read_node_cycle_time(
                        conn,
                        workspace_id,
                        project_id,
                        window_start,
                        upper,
                        filter,
                    )
                    .await?,
                );
            }
            METRIC_STEP_CYCLE_TIME => {
                results.extend(
                    read_role_cycle_time(
                        conn,
                        workspace_id,
                        project_id,
                        window_start,
                        upper,
                        filter,
                    )
                    .await?,
                );
            }
            METRIC_REWORK_RATE => {
                results.extend(
                    read_rework_rate(conn, workspace_id, project_id, window_start, upper, filter)
                        .await?,
                );
            }
            METRIC_HUMAN_WAIT => {
                results.extend(
                    read_human_wait(conn, workspace_id, project_id, window_start, upper, filter)
                        .await?,
                );
            }
            METRIC_TASK_COST => {
                results.extend(
                    read_task_cost_series(
                        conn,
                        workspace_id,
                        project_id,
                        window_start,
                        upper,
                        filter,
                    )
                    .await?,
                );
            }
            METRIC_FAILURE_REASON => {
                results.extend(
                    read_failure_reasons(
                        conn,
                        workspace_id,
                        project_id,
                        window_start,
                        upper,
                        filter,
                    )
                    .await?,
                );
            }
            _ => {}
        }
    }

    results.sort_by(|a, b| (&a.metric_key, &a.dimension).cmp(&(&b.metric_key, &b.dimension)));
    Ok(results)
}

async fn read_node_cycle_time(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    window_start: DateTime<Utc>,
    window_end: DateTime<Utc>,
    filter: &MetricsQueryFilter,
) -> Result<Vec<MetricSeries>> {
    let mut qb: QueryBuilder<'_, Postgres> = QueryBuilder::new(
        "SELECT COALESCE(node_type, node_key, 'agent') AS dim, \
                COUNT(*)::bigint AS cnt, \
                COALESCE(SUM(active_duration_ms::double precision / 1000.0), 0.0)::double precision AS total, \
                percentile_cont(0.5) WITHIN GROUP (ORDER BY active_duration_ms::double precision / 1000.0)::double precision AS p50, \
                percentile_cont(0.9) WITHIN GROUP (ORDER BY active_duration_ms::double precision / 1000.0)::double precision AS p90 \
         FROM coo_observations \
         WHERE workspace_id = ",
    );
    qb.push_bind(workspace_id);
    qb.push(" AND project_id = ");
    qb.push_bind(project_id);
    qb.push(" AND kind = ");
    qb.push_bind(OBS_KIND_NODE);
    qb.push(" AND occurred_at >= ");
    qb.push_bind(window_start);
    qb.push(" AND occurred_at < ");
    qb.push_bind(window_end);
    qb.push(" AND active_duration_ms IS NOT NULL");

    if let Some(ref dim) = filter.dimension {
        qb.push(" AND COALESCE(node_type, node_key, 'agent') = ");
        qb.push_bind(dim.as_str());
    }
    if let Some(ref role) = filter.role_key {
        qb.push(" AND role_key = ");
        qb.push_bind(role.as_str());
    }
    if let Some(ref node) = filter.node_key {
        qb.push(" AND node_key = ");
        qb.push_bind(node.as_str());
    }
    if let Some(ref model) = filter.model_id {
        qb.push(" AND model_id = ");
        qb.push_bind(model.as_str());
    }
    qb.push(" GROUP BY COALESCE(node_type, node_key, 'agent')");

    let rows: Vec<PercentileSeriesRow> = qb.build_query_as().fetch_all(&mut *conn).await?;

    Ok(rows
        .into_iter()
        .filter(|(_, cnt, _, _, _)| *cnt > 0)
        .map(|(dim, cnt, total, p50, p90)| MetricSeries {
            metric_key: METRIC_CYCLE_TIME.to_string(),
            dimension: dim,
            count: cnt,
            sum_value: total,
            mean: Some(total / (cnt as f64)),
            p50,
            p90,
            histogram: None,
        })
        .collect())
}

async fn read_role_cycle_time(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    window_start: DateTime<Utc>,
    window_end: DateTime<Utc>,
    filter: &MetricsQueryFilter,
) -> Result<Vec<MetricSeries>> {
    let mut qb: QueryBuilder<'_, Postgres> = QueryBuilder::new(
        "SELECT role_key AS dim, \
                COUNT(*)::bigint AS cnt, \
                COALESCE(SUM(active_duration_ms::double precision / 1000.0), 0.0)::double precision AS total, \
                percentile_cont(0.5) WITHIN GROUP (ORDER BY active_duration_ms::double precision / 1000.0)::double precision AS p50, \
                percentile_cont(0.9) WITHIN GROUP (ORDER BY active_duration_ms::double precision / 1000.0)::double precision AS p90 \
         FROM coo_observations \
         WHERE workspace_id = ",
    );
    qb.push_bind(workspace_id);
    qb.push(" AND project_id = ");
    qb.push_bind(project_id);
    qb.push(" AND kind = ");
    qb.push_bind(OBS_KIND_NODE);
    qb.push(" AND occurred_at >= ");
    qb.push_bind(window_start);
    qb.push(" AND occurred_at < ");
    qb.push_bind(window_end);
    qb.push(" AND role_key IS NOT NULL AND active_duration_ms IS NOT NULL");

    if let Some(ref dim) = filter.dimension {
        qb.push(" AND role_key = ");
        qb.push_bind(dim.as_str());
    }
    if let Some(ref role) = filter.role_key {
        qb.push(" AND role_key = ");
        qb.push_bind(role.as_str());
    }
    if let Some(ref node) = filter.node_key {
        qb.push(" AND node_key = ");
        qb.push_bind(node.as_str());
    }
    qb.push(" GROUP BY role_key");

    let rows: Vec<PercentileSeriesRow> = qb.build_query_as().fetch_all(&mut *conn).await?;

    Ok(rows
        .into_iter()
        .filter(|(_, cnt, _, _, _)| *cnt > 0)
        .map(|(dim, cnt, total, p50, p90)| MetricSeries {
            metric_key: METRIC_STEP_CYCLE_TIME.to_string(),
            dimension: dim,
            count: cnt,
            sum_value: total,
            mean: Some(total / (cnt as f64)),
            p50,
            p90,
            histogram: None,
        })
        .collect())
}

async fn read_rework_rate(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    window_start: DateTime<Utc>,
    window_end: DateTime<Utc>,
    filter: &MetricsQueryFilter,
) -> Result<Vec<MetricSeries>> {
    if let Some(ref dim) = filter.dimension
        && !dim.is_empty()
    {
        return Ok(Vec::new());
    }

    let rework_outcomes: Vec<String> = REWORK_OUTCOMES.iter().map(|s| (*s).to_string()).collect();
    let mut qb: QueryBuilder<'_, Postgres> = QueryBuilder::new(
        "SELECT COUNT(*)::bigint AS cnt, \
                COALESCE(SUM(CASE WHEN outcome = ANY(",
    );
    qb.push_bind(rework_outcomes);
    qb.push(
        ") THEN 1.0 ELSE 0.0 END), 0.0)::double precision AS rework_sum \
         FROM coo_observations \
         WHERE workspace_id = ",
    );
    qb.push_bind(workspace_id);
    qb.push(" AND project_id = ");
    qb.push_bind(project_id);
    qb.push(" AND kind = ");
    qb.push_bind(OBS_KIND_NODE);
    qb.push(" AND occurred_at >= ");
    qb.push_bind(window_start);
    qb.push(" AND occurred_at < ");
    qb.push_bind(window_end);
    // Отменённые узлы не участвуют в знаменателе rework.
    qb.push(" AND COALESCE(outcome, '') <> 'cancelled'");

    if let Some(ref role) = filter.role_key {
        qb.push(" AND role_key = ");
        qb.push_bind(role.as_str());
    }
    if let Some(ref node) = filter.node_key {
        qb.push(" AND node_key = ");
        qb.push_bind(node.as_str());
    }

    let (cnt, total): (i64, f64) = qb.build_query_as().fetch_one(&mut *conn).await?;
    if cnt <= 0 {
        return Ok(Vec::new());
    }

    Ok(vec![MetricSeries {
        metric_key: METRIC_REWORK_RATE.to_string(),
        dimension: String::new(),
        count: cnt,
        sum_value: total,
        mean: Some(total / (cnt as f64)),
        p50: None,
        p90: None,
        histogram: None,
    }])
}

async fn read_human_wait(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    window_start: DateTime<Utc>,
    window_end: DateTime<Utc>,
    filter: &MetricsQueryFilter,
) -> Result<Vec<MetricSeries>> {
    let mut qb: QueryBuilder<'_, Postgres> = QueryBuilder::new(
        "SELECT COALESCE(wait_kind, 'question') AS dim, \
                COUNT(*)::bigint AS cnt, \
                COALESCE(SUM(active_duration_ms::double precision / 1000.0), 0.0)::double precision AS total, \
                percentile_cont(0.5) WITHIN GROUP (ORDER BY active_duration_ms::double precision / 1000.0)::double precision AS p50, \
                percentile_cont(0.9) WITHIN GROUP (ORDER BY active_duration_ms::double precision / 1000.0)::double precision AS p90 \
         FROM coo_observations \
         WHERE workspace_id = ",
    );
    qb.push_bind(workspace_id);
    qb.push(" AND project_id = ");
    qb.push_bind(project_id);
    qb.push(" AND kind = ");
    qb.push_bind(OBS_KIND_HUMAN_WAIT);
    qb.push(" AND occurred_at >= ");
    qb.push_bind(window_start);
    qb.push(" AND occurred_at < ");
    qb.push_bind(window_end);
    qb.push(" AND active_duration_ms IS NOT NULL");

    if let Some(ref dim) = filter.dimension {
        qb.push(" AND COALESCE(wait_kind, 'question') = ");
        qb.push_bind(dim.as_str());
    }
    qb.push(" GROUP BY COALESCE(wait_kind, 'question')");

    let rows: Vec<PercentileSeriesRow> = qb.build_query_as().fetch_all(&mut *conn).await?;

    Ok(rows
        .into_iter()
        .filter(|(_, cnt, _, _, _)| *cnt > 0)
        .map(|(dim, cnt, total, p50, p90)| MetricSeries {
            metric_key: METRIC_HUMAN_WAIT.to_string(),
            dimension: dim,
            count: cnt,
            sum_value: total,
            mean: Some(total / (cnt as f64)),
            p50,
            p90,
            histogram: None,
        })
        .collect())
}

async fn read_task_cost_series(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    window_start: DateTime<Utc>,
    window_end: DateTime<Utc>,
    filter: &MetricsQueryFilter,
) -> Result<Vec<MetricSeries>> {
    let mut series = Vec::new();

    // Полная стоимость каждой задачи окна без деления по полуночи UTC (`dimension = ""`).
    if filter.model_id.is_none() && filter.dimension.as_deref().is_none_or(str::is_empty) {
        let (cnt, total, p50, p90): (i64, f64, Option<f64>, Option<f64>) = sqlx::query_as(
            "SELECT COUNT(*)::bigint AS cnt, \
                    COALESCE(SUM(t.task_cost), 0.0)::double precision AS total, \
                    percentile_cont(0.5) WITHIN GROUP (ORDER BY t.task_cost)::double precision AS p50, \
                    percentile_cont(0.9) WITHIN GROUP (ORDER BY t.task_cost)::double precision AS p90 \
             FROM ( \
                 SELECT task_id, COALESCE(SUM(cost_usd), 0.0)::double precision AS task_cost \
                 FROM coo_observations \
                 WHERE workspace_id = $1 \
                   AND project_id = $2 \
                   AND kind = $3 \
                   AND occurred_at >= $4 \
                   AND occurred_at < $5 \
                   AND task_id IS NOT NULL \
                   AND cost_usd IS NOT NULL \
                 GROUP BY task_id \
             ) AS t",
        )
        .bind(workspace_id)
        .bind(project_id)
        .bind(OBS_KIND_RUN)
        .bind(window_start)
        .bind(window_end)
        .fetch_one(&mut *conn)
        .await?;

        if cnt > 0 {
            series.push(MetricSeries {
                metric_key: METRIC_TASK_COST.to_string(),
                dimension: String::new(),
                count: cnt,
                sum_value: total,
                mean: Some(total / (cnt as f64)),
                p50,
                p90,
                histogram: None,
            });
        }
    }

    // Разрез стоимости по моделям (`agent.usage_recorded`).
    if filter.dimension.as_deref() != Some("") {
        let mut qb: QueryBuilder<'_, Postgres> = QueryBuilder::new(
            "SELECT model_id AS dim, \
                    COUNT(*)::bigint AS cnt, \
                    COALESCE(SUM(cost_usd), 0.0)::double precision AS total, \
                    percentile_cont(0.5) WITHIN GROUP (ORDER BY cost_usd)::double precision AS p50, \
                    percentile_cont(0.9) WITHIN GROUP (ORDER BY cost_usd)::double precision AS p90 \
             FROM coo_observations \
             WHERE workspace_id = ",
        );
        qb.push_bind(workspace_id);
        qb.push(" AND project_id = ");
        qb.push_bind(project_id);
        qb.push(" AND kind = ");
        qb.push_bind(OBS_KIND_USAGE);
        qb.push(" AND occurred_at >= ");
        qb.push_bind(window_start);
        qb.push(" AND occurred_at < ");
        qb.push_bind(window_end);
        qb.push(" AND model_id IS NOT NULL AND cost_usd IS NOT NULL");

        if let Some(ref dim) = filter.dimension
            && !dim.is_empty()
        {
            qb.push(" AND model_id = ");
            qb.push_bind(dim.as_str());
        }
        if let Some(ref model) = filter.model_id {
            qb.push(" AND model_id = ");
            qb.push_bind(model.as_str());
        }
        qb.push(" GROUP BY model_id");

        let rows: Vec<PercentileSeriesRow> = qb.build_query_as().fetch_all(&mut *conn).await?;

        for (dim, cnt, total, p50, p90) in rows {
            if cnt > 0 {
                series.push(MetricSeries {
                    metric_key: METRIC_TASK_COST.to_string(),
                    dimension: dim,
                    count: cnt,
                    sum_value: total,
                    mean: Some(total / (cnt as f64)),
                    p50,
                    p90,
                    histogram: None,
                });
            }
        }
    }

    Ok(series)
}

async fn read_failure_reasons(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    window_start: DateTime<Utc>,
    window_end: DateTime<Utc>,
    filter: &MetricsQueryFilter,
) -> Result<Vec<MetricSeries>> {
    // Отказы считаются строго по узлам (`OBS_KIND_NODE`), без двойного счёта на уровне run
    // и без включения отмен (`outcome = 'cancelled'`).
    let mut qb: QueryBuilder<'_, Postgres> = QueryBuilder::new(
        "SELECT error_code AS dim, COUNT(*)::bigint AS cnt \
         FROM coo_observations \
         WHERE workspace_id = ",
    );
    qb.push_bind(workspace_id);
    qb.push(" AND project_id = ");
    qb.push_bind(project_id);
    qb.push(" AND kind = ");
    qb.push_bind(OBS_KIND_NODE);
    qb.push(" AND occurred_at >= ");
    qb.push_bind(window_start);
    qb.push(" AND occurred_at < ");
    qb.push_bind(window_end);
    qb.push(" AND error_code IS NOT NULL AND COALESCE(outcome, '') <> 'cancelled'");

    if let Some(ref dim) = filter.dimension {
        qb.push(" AND error_code = ");
        qb.push_bind(dim.as_str());
    }
    if let Some(ref role) = filter.role_key {
        qb.push(" AND role_key = ");
        qb.push_bind(role.as_str());
    }
    if let Some(ref node) = filter.node_key {
        qb.push(" AND node_key = ");
        qb.push_bind(node.as_str());
    }
    if let Some(ref err) = filter.error_code {
        qb.push(" AND error_code = ");
        qb.push_bind(err.as_str());
    }
    qb.push(" GROUP BY error_code");

    let rows: Vec<(String, i64)> = qb.build_query_as().fetch_all(&mut *conn).await?;

    Ok(rows
        .into_iter()
        .filter(|(_, cnt)| *cnt > 0)
        .map(|(dim, cnt)| MetricSeries {
            metric_key: METRIC_FAILURE_REASON.to_string(),
            dimension: dim,
            count: cnt,
            sum_value: cnt as f64,
            mean: Some(1.0),
            p50: None,
            p90: None,
            histogram: None,
        })
        .collect())
}

/// Полная стоимость каждой задачи окна без деления по полуночи и без двойного счёта `run_id`.
pub async fn read_task_costs_in_window(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    window_start: DateTime<Utc>,
    window_end: DateTime<Utc>,
) -> Result<BTreeMap<Uuid, f64>> {
    let run_rows: Vec<(Uuid, f64)> = sqlx::query_as(
        "SELECT t.task_id, COALESCE(SUM(t.run_cost), 0.0)::double precision AS total \
         FROM ( \
             SELECT task_id, run_id, MAX(cost_usd)::double precision AS run_cost \
             FROM coo_observations \
             WHERE workspace_id = $1 \
               AND project_id = $2 \
               AND kind = $3 \
               AND occurred_at >= $4 \
               AND occurred_at < $5 \
               AND task_id IS NOT NULL \
               AND cost_usd IS NOT NULL \
             GROUP BY task_id, run_id \
         ) AS t \
         GROUP BY t.task_id",
    )
    .bind(workspace_id)
    .bind(project_id)
    .bind(OBS_KIND_RUN)
    .bind(window_start)
    .bind(window_end)
    .fetch_all(&mut *conn)
    .await?;

    let mut costs = BTreeMap::new();
    for (task_id, total) in run_rows {
        if total > 0.0 {
            costs.insert(task_id, total);
        }
    }
    if !costs.is_empty() {
        return Ok(costs);
    }

    // Фолбэк для задач без завершённого прогона: расход из `agent.usage_recorded`.
    let usage_rows: Vec<(Uuid, f64)> = sqlx::query_as(
        "SELECT task_id, COALESCE(SUM(cost_usd), 0.0)::double precision AS total \
         FROM coo_observations \
         WHERE workspace_id = $1 \
           AND project_id = $2 \
           AND kind = $3 \
           AND occurred_at >= $4 \
           AND occurred_at < $5 \
           AND task_id IS NOT NULL \
           AND cost_usd IS NOT NULL \
         GROUP BY task_id",
    )
    .bind(workspace_id)
    .bind(project_id)
    .bind(OBS_KIND_USAGE)
    .bind(window_start)
    .bind(window_end)
    .fetch_all(&mut *conn)
    .await?;

    for (task_id, total) in usage_rows {
        if total > 0.0 {
            costs.insert(task_id, total);
        }
    }
    Ok(costs)
}

/// Полная стоимость задачи целиком (без деления по полуночи и без удвоения на одном прогоне).
pub async fn task_cost(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    task_id: Uuid,
) -> Result<TaskCost> {
    let (runs, total): (i64, f64) = sqlx::query_as(
        "SELECT COUNT(*)::bigint AS runs, \
                COALESCE(SUM(t.run_cost), 0.0)::double precision AS total \
         FROM ( \
             SELECT run_id, MAX(cost_usd)::double precision AS run_cost \
             FROM coo_observations \
             WHERE workspace_id = $1 \
               AND task_id = $2 \
               AND kind = $3 \
               AND cost_usd IS NOT NULL \
             GROUP BY run_id \
         ) AS t",
    )
    .bind(workspace_id)
    .bind(task_id)
    .bind(OBS_KIND_RUN)
    .fetch_one(&mut *conn)
    .await?;

    if runs > 0 {
        return Ok(TaskCost {
            task_id,
            cost_usd: total,
            source: COST_SOURCE_RUN,
            runs,
        });
    }

    let usage_total: f64 = sqlx::query_scalar(
        "SELECT COALESCE(SUM(u.cost), 0)::double precision \
         FROM agent_usage u \
         JOIN agent_sessions s ON s.id = u.session_id \
         WHERE s.workspace_id = $1 \
           AND s.task_id = $2 \
           AND s.kind = $3",
    )
    .bind(workspace_id)
    .bind(task_id)
    .bind(SESSION_KIND_ROLE)
    .fetch_one(&mut *conn)
    .await?;

    Ok(TaskCost {
        task_id,
        cost_usd: usage_total,
        source: COST_SOURCE_AGENT_USAGE,
        runs: 0,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn exact_percentile_matches_postgresql_percentile_cont() {
        assert_eq!(exact_percentile(&[], 0.5), None);
        assert!((exact_percentile(&[42.0], 0.9).unwrap() - 42.0).abs() < 1e-9);
        assert!(
            (exact_percentile(&[50.0, 10.0, 40.0, 20.0, 30.0], P50).unwrap() - 30.0).abs() < 1e-9
        );
        assert!(
            (exact_percentile(&[10.0, 20.0, 30.0, 40.0, 50.0], P90).unwrap() - 46.0).abs() < 1e-9
        );
    }

    #[test]
    fn rolling_and_closed_windows_compute_exact_bounds() {
        let now = DateTime::parse_from_rfc3339("2026-12-10T15:30:00Z")
            .unwrap()
            .with_timezone(&Utc);
        let (r_start, r_end) = rolling_window(7, Some(now));
        assert_eq!(r_end, now);
        assert_eq!(r_end - r_start, Duration::days(7));

        let (c_start, c_end) = closed_window(7, Some(now));
        assert_eq!(c_end.to_rfc3339(), "2026-12-10T00:00:00+00:00");
        assert_eq!(c_end - c_start, Duration::days(7));
    }
}
