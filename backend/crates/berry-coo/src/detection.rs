//! Двухуровневая детекция аномалий и застреваний Engineering Ops (`berry-coo`).
//!
//! - **Уровень 1 (с 1-го дня, абсолютные пороги)** при `baseline < coo_min_samples`:
//!   `failure_cluster`, `rework_spike`, `human_wait_overrun`, `cost_overrun`.
//! - **Уровень 2 (скользящее окно 7д против базового 28д)** при `>= coo_min_samples` в обоих окнах:
//!   `cycle_time_outlier`, `rework_spike`, `human_wait_overrun`, `cost_overrun`.
//! - Плюс `detect_stuck`, преобразующий живые алерты `get_project_board_health` в кандидаты находок.

use std::collections::BTreeMap;

use berry_core::{Result, Settings};
use chrono::{DateTime, Duration, Utc};
use serde_json::{Map, Value, json};
use sqlx::PgConnection;
use uuid::Uuid;

use crate::contracts::{
    FindingKind, FindingSeverity, METRIC_CYCLE_TIME, METRIC_FAILURE_REASON, METRIC_HUMAN_WAIT,
    METRIC_REWORK_RATE, METRIC_TASK_COST, SubjectType,
};
use crate::health::get_project_board_health;
use crate::metrics::{
    MetricsQueryFilter, P50, exact_percentile, read_series, read_task_costs_in_window,
};
use crate::models::MetricSeries;

/// Кандидат находки, сгенерированный правилом детекции.
#[derive(Debug, Clone, PartialEq)]
pub struct DetectedFinding {
    pub kind: FindingKind,
    pub severity: FindingSeverity,
    pub subject_type: SubjectType,
    pub subject_id: String,
    pub task_id: Option<Uuid>,
    pub run_id: Option<Uuid>,
    pub metric_key: Option<String>,
    pub dimension: Option<String>,
    pub observed_value: Option<f64>,
    pub baseline_value: Option<f64>,
    pub threshold: Option<f64>,
    pub evidence: Map<String, Value>,
}

/// Двухуровневые пороги правил детекции из конфигурации `Settings`.
#[derive(Debug, Clone, PartialEq)]
pub struct DetectionThresholds {
    pub stuck_task_seconds: i64,
    pub stuck_run_seconds: i64,
    pub min_samples: i64,
    pub cycle_time_factor: f64,
    pub human_wait_factor: f64,
    pub rework_delta: f64,
    pub cost_factor: f64,
    pub min_cost_floor_usd: f64,
    pub failure_share: f64,
    pub window_days: i64,
    pub baseline_days: i64,
    pub abs_min_samples: i64,
    pub abs_failure_min_count: i64,
    pub abs_rework_share: f64,
    pub abs_task_cost_usd: f64,
    pub abs_human_wait_seconds: i64,
}

impl DetectionThresholds {
    /// Собирает пороги детекции из конфигурации `berry_core::Settings`.
    pub fn from_settings(settings: &Settings) -> Self {
        Self {
            stuck_task_seconds: settings.coo_stuck_task_seconds,
            stuck_run_seconds: settings.coo_stuck_run_seconds,
            min_samples: settings.coo_min_samples,
            cycle_time_factor: settings.coo_cycle_time_factor,
            human_wait_factor: settings.coo_human_wait_factor,
            rework_delta: settings.coo_rework_delta,
            cost_factor: settings.coo_cost_factor,
            min_cost_floor_usd: settings.coo_min_cost_floor_usd,
            failure_share: settings.coo_failure_share,
            window_days: settings.coo_window_days,
            baseline_days: settings.coo_baseline_days,
            abs_min_samples: settings.coo_abs_min_samples,
            abs_failure_min_count: settings.coo_abs_failure_min_count,
            abs_rework_share: settings.coo_abs_rework_share,
            abs_task_cost_usd: settings.coo_abs_task_cost_usd,
            abs_human_wait_seconds: settings.coo_abs_human_wait_seconds,
        }
    }
}

impl Default for DetectionThresholds {
    fn default() -> Self {
        Self::from_settings(&Settings::default())
    }
}

/// Базовые показатели 28-дневного окна проекта по разрезам.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct AnomalyBaseline {
    pub cycle_time_p90: BTreeMap<String, f64>,
    pub cycle_time_samples: BTreeMap<String, i64>,
    pub rework_share: Option<f64>,
    pub rework_samples: i64,
    pub human_wait_median: Option<f64>,
    pub human_wait_samples: i64,
    pub task_cost_median: Option<f64>,
    pub task_cost_samples: i64,
    pub failure_counts: BTreeMap<String, i64>,
    pub failure_total: i64,
}

/// Медиана выборки (`exact_percentile(..., 0.5)`).
pub fn median(values: &[f64]) -> Option<f64> {
    exact_percentile(values, P50)
}

/// Доля по выборке (`sum_value / count`); при `count <= 0` возвращает `None`.
pub fn share(sum_value: f64, count: i64) -> Option<f64> {
    if count <= 0 {
        return None;
    }
    Some(sum_value / (count as f64))
}

/// Порог по множителю к базовому значению.
pub fn threshold_from_factor(baseline_value: f64, factor: f64) -> f64 {
    baseline_value * factor
}

/// Порог по абсолютной прибавке к базовой доле (`rework`).
pub fn threshold_from_delta(baseline_value: f64, delta: f64) -> f64 {
    baseline_value + delta
}

/// Взвешенная медиана `p50` по рядам одной метрики.
pub fn merged_median(series: &[MetricSeries]) -> Option<f64> {
    let mut weighted_values = Vec::new();
    for item in series {
        if let Some(p50) = item.p50
            && item.count > 0
        {
            let repeats = usize::try_from(item.count.min(1000)).unwrap_or(1000);
            weighted_values.extend(std::iter::repeat_n(p50, repeats));
        }
    }
    exact_percentile(&weighted_values, P50)
}

/// Базовое окно проекта: `baseline_days` суток непосредственно перед `window_start`.
pub fn baseline_window(
    window_start: DateTime<Utc>,
    baseline_days: i64,
) -> (DateTime<Utc>, DateTime<Utc>) {
    (window_start - Duration::days(baseline_days), window_start)
}

/// Вычисляет базовые значения 28-дневного окна проекта по рядам метрик и стоимостям задач.
pub fn compute_baseline(
    cycle_time_series: &[MetricSeries],
    rework_series: &[MetricSeries],
    human_wait_series: &[MetricSeries],
    failure_series: &[MetricSeries],
    task_day_costs: &[f64],
) -> AnomalyBaseline {
    let mut cycle_time_p90 = BTreeMap::new();
    let mut cycle_time_samples = BTreeMap::new();
    for item in cycle_time_series {
        if let Some(p90) = item.p90 {
            cycle_time_p90.insert(item.dimension.clone(), p90);
            cycle_time_samples.insert(item.dimension.clone(), item.count);
        }
    }

    let rework = rework_series.iter().find(|item| item.dimension.is_empty());
    let rework_share = rework.and_then(|item| share(item.sum_value, item.count));
    let rework_samples = rework.map_or(0, |item| item.count);

    let mut failure_counts = BTreeMap::new();
    let mut failure_total = 0i64;
    for item in failure_series {
        failure_counts.insert(item.dimension.clone(), item.count);
        failure_total += item.count;
    }

    let positive_costs: Vec<f64> = task_day_costs
        .iter()
        .copied()
        .filter(|&c| c.is_finite() && c > 0.0)
        .collect();

    AnomalyBaseline {
        cycle_time_p90,
        cycle_time_samples,
        rework_share,
        rework_samples,
        human_wait_median: merged_median(human_wait_series),
        human_wait_samples: human_wait_series.iter().map(|i| i.count).sum(),
        task_cost_median: median(&positive_costs),
        task_cost_samples: positive_costs.len() as i64,
        failure_counts,
        failure_total,
    }
}

/// Уровень 2: цикл узла `p90 > baseline_p90 * cycle_time_factor` при `>= min_samples` в обоих окнах.
pub fn evaluate_cycle_time(
    window_series: &[MetricSeries],
    baseline: &AnomalyBaseline,
    min_samples: i64,
    cycle_time_factor: f64,
) -> Vec<DetectedFinding> {
    let mut findings = Vec::new();
    for item in window_series {
        let Some(&baseline_p90) = baseline.cycle_time_p90.get(&item.dimension) else {
            continue;
        };
        let baseline_samples = baseline
            .cycle_time_samples
            .get(&item.dimension)
            .copied()
            .unwrap_or(0);
        let Some(observed_p90) = item.p90 else {
            continue;
        };
        if baseline_p90 <= 0.0 || baseline_samples < min_samples || item.count < min_samples {
            continue;
        }
        let threshold = threshold_from_factor(baseline_p90, cycle_time_factor);
        if observed_p90 <= threshold {
            continue;
        }
        let mut ev = Map::new();
        ev.insert("dimension".to_string(), json!(item.dimension));
        ev.insert("samples".to_string(), json!(item.count));
        ev.insert("baseline_samples".to_string(), json!(baseline_samples));
        findings.push(DetectedFinding {
            kind: FindingKind::CycleTimeOutlier,
            severity: FindingSeverity::Warning,
            subject_type: SubjectType::NodeType,
            subject_id: item.dimension.clone(),
            task_id: None,
            run_id: None,
            metric_key: Some(METRIC_CYCLE_TIME.to_string()),
            dimension: Some(item.dimension.clone()),
            observed_value: Some(observed_p90),
            baseline_value: Some(baseline_p90),
            threshold: Some(threshold),
            evidence: ev,
        });
    }
    findings
}

/// Двухуровневая проверка `rework_spike`: 7д против 28д (Уровень 2) + абсолютный порог 1-го дня (Уровень 1).
#[allow(clippy::too_many_arguments)]
pub fn evaluate_rework(
    window_series: &[MetricSeries],
    baseline: &AnomalyBaseline,
    min_samples: i64,
    rework_delta: f64,
    project_id: Uuid,
    abs_min_samples: Option<i64>,
    abs_rework_share: Option<f64>,
) -> Vec<DetectedFinding> {
    let Some(current) = window_series.iter().find(|item| item.dimension.is_empty()) else {
        return Vec::new();
    };
    if current.count <= 0 {
        return Vec::new();
    }
    let Some(observed) = share(current.sum_value, current.count) else {
        return Vec::new();
    };

    // Уровень 2: сравнение с базой при >= min_samples в ОБОИХ окнах.
    if let Some(base_share) = baseline.rework_share
        && baseline.rework_samples >= min_samples
        && current.count >= min_samples
    {
        let threshold = threshold_from_delta(base_share, rework_delta);
        if observed > threshold {
            let mut ev = Map::new();
            ev.insert("samples".to_string(), json!(current.count));
            ev.insert(
                "baseline_samples".to_string(),
                json!(baseline.rework_samples),
            );
            ev.insert("share".to_string(), json!(observed));
            ev.insert("rule".to_string(), json!("baseline_delta"));
            return vec![DetectedFinding {
                kind: FindingKind::ReworkSpike,
                severity: FindingSeverity::Warning,
                subject_type: SubjectType::Project,
                subject_id: project_id.to_string(),
                task_id: None,
                run_id: None,
                metric_key: Some(METRIC_REWORK_RATE.to_string()),
                dimension: Some("project".to_string()),
                observed_value: Some(observed),
                baseline_value: Some(base_share),
                threshold: Some(threshold),
                evidence: ev,
            }];
        }
        return Vec::new();
    }

    // Уровень 1 (с 1-го дня): абсолютный порог высокого rework при нехватке базовых сэмплов.
    if let (Some(abs_min), Some(abs_share)) = (abs_min_samples, abs_rework_share)
        && current.count >= abs_min
        && observed >= abs_share
    {
        let mut ev = Map::new();
        ev.insert("samples".to_string(), json!(current.count));
        ev.insert(
            "baseline_samples".to_string(),
            json!(baseline.rework_samples),
        );
        ev.insert("share".to_string(), json!(observed));
        ev.insert("rule".to_string(), json!("absolute_day1"));
        return vec![DetectedFinding {
            kind: FindingKind::ReworkSpike,
            severity: FindingSeverity::Warning,
            subject_type: SubjectType::Project,
            subject_id: project_id.to_string(),
            task_id: None,
            run_id: None,
            metric_key: Some(METRIC_REWORK_RATE.to_string()),
            dimension: Some("project".to_string()),
            observed_value: Some(observed),
            baseline_value: baseline.rework_share,
            threshold: Some(abs_share),
            evidence: ev,
        }];
    }

    Vec::new()
}

/// Двухуровневая проверка `human_wait_overrun`: 7д против 28д (Уровень 2) + абсолютный SLA (Уровень 1).
#[allow(clippy::too_many_arguments)]
pub fn evaluate_human_wait(
    window_series: &[MetricSeries],
    baseline: &AnomalyBaseline,
    min_samples: i64,
    human_wait_factor: f64,
    project_id: Uuid,
    abs_min_samples: Option<i64>,
    abs_human_wait_seconds: Option<i64>,
) -> Vec<DetectedFinding> {
    let window_samples: i64 = window_series.iter().map(|i| i.count).sum();
    let Some(observed) = merged_median(window_series) else {
        return Vec::new();
    };
    if window_samples <= 0 {
        return Vec::new();
    }

    if let Some(base_median) = baseline.human_wait_median
        && base_median > 0.0
        && baseline.human_wait_samples >= min_samples
        && window_samples >= min_samples
    {
        let threshold = threshold_from_factor(base_median, human_wait_factor);
        if observed > threshold {
            let mut ev = Map::new();
            ev.insert("samples".to_string(), json!(window_samples));
            ev.insert(
                "baseline_samples".to_string(),
                json!(baseline.human_wait_samples),
            );
            ev.insert("median".to_string(), json!(observed));
            ev.insert("rule".to_string(), json!("baseline_factor"));
            return vec![DetectedFinding {
                kind: FindingKind::HumanWaitOverrun,
                severity: FindingSeverity::Warning,
                subject_type: SubjectType::Project,
                subject_id: project_id.to_string(),
                task_id: None,
                run_id: None,
                metric_key: Some(METRIC_HUMAN_WAIT.to_string()),
                dimension: Some("human_wait".to_string()),
                observed_value: Some(observed),
                baseline_value: Some(base_median),
                threshold: Some(threshold),
                evidence: ev,
            }];
        }
        return Vec::new();
    }

    if let (Some(abs_min), Some(abs_secs)) = (abs_min_samples, abs_human_wait_seconds)
        && window_samples >= abs_min
        && observed > (abs_secs as f64)
    {
        let mut ev = Map::new();
        ev.insert("samples".to_string(), json!(window_samples));
        ev.insert(
            "baseline_samples".to_string(),
            json!(baseline.human_wait_samples),
        );
        ev.insert("median".to_string(), json!(observed));
        ev.insert("rule".to_string(), json!("absolute_day1"));
        return vec![DetectedFinding {
            kind: FindingKind::HumanWaitOverrun,
            severity: FindingSeverity::Warning,
            subject_type: SubjectType::Project,
            subject_id: project_id.to_string(),
            task_id: None,
            run_id: None,
            metric_key: Some(METRIC_HUMAN_WAIT.to_string()),
            dimension: Some("human_wait".to_string()),
            observed_value: Some(observed),
            baseline_value: baseline.human_wait_median,
            threshold: Some(abs_secs as f64),
            evidence: ev,
        }];
    }

    Vec::new()
}

/// Двухуровневая проверка `cost_overrun` по каждой задаче с минимальным долларовым полом.
pub fn evaluate_cost(
    window_task_costs: &BTreeMap<Uuid, f64>,
    baseline: &AnomalyBaseline,
    min_samples: i64,
    cost_factor: f64,
    min_cost_floor_usd: f64,
    abs_task_cost_usd: Option<f64>,
) -> Vec<DetectedFinding> {
    let use_baseline = baseline
        .task_cost_median
        .is_some_and(|m| m > 0.0 && baseline.task_cost_samples >= min_samples);

    let (threshold, rule, baseline_val) =
        if use_baseline && let Some(base_median) = baseline.task_cost_median {
            (
                threshold_from_factor(base_median, cost_factor).max(min_cost_floor_usd),
                "baseline_factor",
                Some(base_median),
            )
        } else if let Some(abs_cost) = abs_task_cost_usd {
            (abs_cost.max(min_cost_floor_usd), "absolute_day1", None)
        } else {
            return Vec::new();
        };

    let mut findings = Vec::new();
    for (&task_id, &cost) in window_task_costs {
        if cost < min_cost_floor_usd || cost <= threshold {
            continue;
        }
        let task_str = task_id.to_string();
        let mut ev = Map::new();
        ev.insert("task_id".to_string(), json!(task_str));
        ev.insert("samples".to_string(), json!(window_task_costs.len()));
        ev.insert(
            "baseline_samples".to_string(),
            json!(baseline.task_cost_samples),
        );
        ev.insert("rule".to_string(), json!(rule));
        findings.push(DetectedFinding {
            kind: FindingKind::CostOverrun,
            severity: FindingSeverity::Warning,
            subject_type: SubjectType::Task,
            subject_id: task_str.clone(),
            task_id: Some(task_id),
            run_id: None,
            metric_key: Some(METRIC_TASK_COST.to_string()),
            dimension: Some(task_str),
            observed_value: Some(cost),
            baseline_value: baseline_val,
            threshold: Some(threshold),
            evidence: ev,
        });
    }
    findings
}

/// Кластеры ошибок (`failure_cluster`): отдельная `critical`-находка на каждый `error_code` в `dimension`.
pub fn evaluate_failures(
    window_series: &[MetricSeries],
    baseline: &AnomalyBaseline,
    min_samples: i64,
    failure_share_threshold: f64,
    project_id: Uuid,
    abs_failure_min_count: Option<i64>,
) -> Vec<DetectedFinding> {
    let total: i64 = window_series.iter().map(|item| item.count).sum();
    if total <= 0 {
        return Vec::new();
    }
    let required_count = abs_failure_min_count.unwrap_or(min_samples);

    let mut ordered: Vec<&MetricSeries> = window_series.iter().collect();
    ordered.sort_by(|a, b| {
        b.count
            .cmp(&a.count)
            .then_with(|| a.dimension.cmp(&b.dimension))
    });

    let mut findings = Vec::new();
    for item in ordered {
        if item.count < required_count {
            continue;
        }
        let current_share = (item.count as f64) / (total as f64);
        if current_share < failure_share_threshold {
            continue;
        }
        let baseline_count = baseline
            .failure_counts
            .get(&item.dimension)
            .copied()
            .unwrap_or(0);
        let baseline_value = if baseline.failure_total > 0 {
            Some((baseline_count as f64) / (baseline.failure_total as f64))
        } else {
            None
        };
        let mut ev = Map::new();
        ev.insert("error_code".to_string(), json!(item.dimension));
        ev.insert("dimension".to_string(), json!(item.dimension));
        ev.insert("failures".to_string(), json!(item.count));
        ev.insert("total_failures".to_string(), json!(total));
        ev.insert("share".to_string(), json!(current_share));

        findings.push(DetectedFinding {
            kind: FindingKind::FailureCluster,
            severity: FindingSeverity::Critical,
            subject_type: SubjectType::Project,
            subject_id: project_id.to_string(),
            task_id: None,
            run_id: None,
            metric_key: Some(METRIC_FAILURE_REASON.to_string()),
            dimension: Some(item.dimension.clone()),
            observed_value: Some(current_share),
            baseline_value,
            threshold: Some(failure_share_threshold),
            evidence: ev,
        });
    }
    findings
}

/// Сворачивает живые сигналы монитора здоровья доски в кандидаты находок (`detect_stuck`).
pub async fn detect_stuck(
    conn: &mut PgConnection,
    settings: &Settings,
    workspace_id: Uuid,
    project_id: Uuid,
    now: Option<DateTime<Utc>>,
    thresholds: Option<&DetectionThresholds>,
) -> Result<Vec<DetectedFinding>> {
    let mut effective_settings = settings.clone();
    if let Some(t) = thresholds {
        effective_settings.coo_stuck_task_seconds = t.stuck_task_seconds;
        effective_settings.coo_stuck_run_seconds = t.stuck_run_seconds;
    }

    let report =
        get_project_board_health(conn, &effective_settings, workspace_id, project_id, now).await?;

    let all_alerts = report
        .stalled_tasks
        .into_iter()
        .chain(report.stalled_runs)
        .chain(report.stalled_imp_triage)
        .chain(report.expired_human_waits)
        .chain(report.expired_leases);

    let mut findings = Vec::new();
    for alert in all_alerts {
        let mut ev = Map::new();
        ev.insert("status".to_string(), json!(alert.status));
        ev.insert("idle_seconds".to_string(), json!(alert.idle_seconds));
        ev.insert("limit_seconds".to_string(), json!(alert.threshold_seconds));
        ev.insert(
            "last_event_at".to_string(),
            match alert.last_event_at {
                Some(ts) => json!(ts.to_rfc3339()),
                None => Value::Null,
            },
        );
        let metric_key = match alert.subject_type {
            SubjectType::Question | SubjectType::Approval => Some(METRIC_HUMAN_WAIT.to_string()),
            _ => None,
        };
        findings.push(DetectedFinding {
            kind: alert.kind,
            severity: alert.severity,
            subject_type: alert.subject_type,
            subject_id: alert.subject_id,
            task_id: alert.task_id,
            run_id: alert.run_id,
            metric_key,
            dimension: Some(alert.subject_type.as_str().to_string()),
            observed_value: Some(alert.idle_seconds),
            baseline_value: None,
            threshold: Some(alert.threshold_seconds),
            evidence: ev,
        });
    }
    Ok(findings)
}

/// Двухуровневая детекция аномалий проекта за окно `[window_start, window_end]` против базового окна.
#[allow(clippy::too_many_arguments)]
pub async fn detect_anomalies(
    conn: &mut PgConnection,
    settings: &Settings,
    workspace_id: Uuid,
    project_id: Uuid,
    window_start: DateTime<Utc>,
    window_end: DateTime<Utc>,
    now: Option<DateTime<Utc>>,
    thresholds: Option<&DetectionThresholds>,
) -> Result<Vec<DetectedFinding>> {
    let moment = now.unwrap_or_else(Utc::now);
    let limits = thresholds
        .cloned()
        .unwrap_or_else(|| DetectionThresholds::from_settings(settings));
    let (base_start, base_end) = baseline_window(window_start, limits.baseline_days);
    let empty_filter = MetricsQueryFilter::default();

    let window_series = read_series(
        conn,
        workspace_id,
        project_id,
        window_start,
        window_end,
        &empty_filter,
        Some(moment),
    )
    .await?;
    let base_series = read_series(
        conn,
        workspace_id,
        project_id,
        base_start,
        base_end,
        &empty_filter,
        Some(moment),
    )
    .await?;
    let window_costs =
        read_task_costs_in_window(conn, workspace_id, project_id, window_start, window_end).await?;
    let base_costs =
        read_task_costs_in_window(conn, workspace_id, project_id, base_start, base_end).await?;

    let by_key = |items: &[MetricSeries], key: &str| -> Vec<MetricSeries> {
        items
            .iter()
            .filter(|i| i.metric_key == key)
            .cloned()
            .collect()
    };

    let base_cost_values: Vec<f64> = base_costs.values().copied().collect();
    let baseline = compute_baseline(
        &by_key(&base_series, METRIC_CYCLE_TIME),
        &by_key(&base_series, METRIC_REWORK_RATE),
        &by_key(&base_series, METRIC_HUMAN_WAIT),
        &by_key(&base_series, METRIC_FAILURE_REASON),
        &base_cost_values,
    );

    let mut out = Vec::new();
    out.extend(evaluate_cycle_time(
        &by_key(&window_series, METRIC_CYCLE_TIME),
        &baseline,
        limits.min_samples,
        limits.cycle_time_factor,
    ));
    out.extend(evaluate_rework(
        &by_key(&window_series, METRIC_REWORK_RATE),
        &baseline,
        limits.min_samples,
        limits.rework_delta,
        project_id,
        Some(limits.abs_min_samples),
        Some(limits.abs_rework_share),
    ));
    out.extend(evaluate_human_wait(
        &by_key(&window_series, METRIC_HUMAN_WAIT),
        &baseline,
        limits.min_samples,
        limits.human_wait_factor,
        project_id,
        Some(limits.abs_min_samples),
        Some(limits.abs_human_wait_seconds),
    ));
    out.extend(evaluate_cost(
        &window_costs,
        &baseline,
        limits.min_samples,
        limits.cost_factor,
        limits.min_cost_floor_usd,
        Some(limits.abs_task_cost_usd),
    ));
    out.extend(evaluate_failures(
        &by_key(&window_series, METRIC_FAILURE_REASON),
        &baseline,
        limits.min_samples,
        limits.failure_share,
        project_id,
        Some(limits.abs_failure_min_count),
    ));

    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::findings::validate_evidence;

    fn series(
        metric_key: &str,
        dimension: &str,
        count: i64,
        sum_value: f64,
        p50: Option<f64>,
        p90: Option<f64>,
    ) -> MetricSeries {
        MetricSeries {
            metric_key: metric_key.to_string(),
            dimension: dimension.to_string(),
            count,
            sum_value,
            mean: if count > 0 {
                Some(sum_value / count as f64)
            } else {
                None
            },
            p50,
            p90,
            histogram: None,
        }
    }

    #[test]
    fn tier1_day1_absolute_thresholds_and_dollar_floor() {
        let proj = Uuid::new_v4();
        let task = Uuid::new_v4();
        let empty = AnomalyBaseline::default();

        // Tier 1: rework_spike (4 samples, 75% >= 50%)
        let rework = evaluate_rework(
            &[series(METRIC_REWORK_RATE, "", 4, 3.0, None, None)],
            &empty,
            10,
            0.15,
            proj,
            Some(4),
            Some(0.5),
        );
        assert_eq!(rework.len(), 1);
        assert_eq!(rework[0].kind, FindingKind::ReworkSpike);
        assert_eq!(rework[0].evidence["rule"], json!("absolute_day1"));
        assert!(validate_evidence(&rework[0].evidence).is_ok());

        // Tier 1: failure_cluster separates dimensions per error_code
        let failures = evaluate_failures(
            &[
                series(
                    METRIC_FAILURE_REASON,
                    "provider_timeout",
                    3,
                    3.0,
                    None,
                    None,
                ),
                series(
                    METRIC_FAILURE_REASON,
                    "sandbox_unavailable",
                    3,
                    3.0,
                    None,
                    None,
                ),
            ],
            &empty,
            10,
            0.4,
            proj,
            Some(3),
        );
        assert_eq!(failures.len(), 2);
        assert_eq!(failures[0].kind, FindingKind::FailureCluster);
        assert_eq!(failures[0].severity, FindingSeverity::Critical);
        for f in &failures {
            assert!(validate_evidence(&f.evidence).is_ok());
        }

        // Tier 1: human_wait_overrun (> 4h with >= 4 samples)
        let wait = evaluate_human_wait(
            &[series(
                METRIC_HUMAN_WAIT,
                "question",
                4,
                80_000.0,
                Some(20_000.0),
                Some(25_000.0),
            )],
            &empty,
            10,
            2.0,
            proj,
            Some(4),
            Some(14_400),
        );
        assert_eq!(wait.len(), 1);
        assert_eq!(wait[0].kind, FindingKind::HumanWaitOverrun);
        assert!(validate_evidence(&wait[0].evidence).is_ok());

        // Tier 1: cost_overrun ($8 > $5)
        let mut costs = BTreeMap::new();
        costs.insert(task, 8.0);
        let cost = evaluate_cost(&costs, &empty, 10, 3.0, 0.5, Some(5.0));
        assert_eq!(cost.len(), 1);
        assert_eq!(cost[0].kind, FindingKind::CostOverrun);
        assert!(validate_evidence(&cost[0].evidence).is_ok());

        // Dollar floor protection: $0.20 task MUST NOT alert even when baseline is $0.05
        let tiny_baseline = AnomalyBaseline {
            task_cost_median: Some(0.05),
            task_cost_samples: 12,
            ..AnomalyBaseline::default()
        };
        let mut tiny_costs = BTreeMap::new();
        tiny_costs.insert(task, 0.20);
        assert!(evaluate_cost(&tiny_costs, &tiny_baseline, 10, 3.0, 0.50, Some(5.0)).is_empty());
    }

    #[test]
    fn tier2_rolling_7d_vs_28d_baseline_suppresses_stationary_noise() {
        let proj = Uuid::new_v4();
        let task = Uuid::new_v4();

        // Cycle time: baseline p90=100s (20 samples), factor=1.5 -> threshold 150s
        let mut baseline = AnomalyBaseline::default();
        baseline.cycle_time_p90.insert("agent".to_string(), 100.0);
        baseline.cycle_time_samples.insert("agent".to_string(), 20);
        baseline.rework_share = Some(0.10);
        baseline.rework_samples = 15;
        baseline.human_wait_median = Some(600.0);
        baseline.human_wait_samples = 12;
        baseline.task_cost_median = Some(1.0);
        baseline.task_cost_samples = 15;

        // Stationary +20% noise (p90=120 <= 150) -> no false positive
        let noisy = [series(
            METRIC_CYCLE_TIME,
            "agent",
            15,
            1500.0,
            Some(95.0),
            Some(120.0),
        )];
        assert!(evaluate_cycle_time(&noisy, &baseline, 10, 1.5).is_empty());

        // Real spike (p90=180 > 150) with >=10 samples in both windows -> finding
        let spike = [series(
            METRIC_CYCLE_TIME,
            "agent",
            15,
            2400.0,
            Some(150.0),
            Some(180.0),
        )];
        let ct = evaluate_cycle_time(&spike, &baseline, 10, 1.5);
        assert_eq!(ct.len(), 1);
        assert_eq!(ct[0].kind, FindingKind::CycleTimeOutlier);
        assert_eq!(ct[0].dimension.as_deref(), Some("agent"));
        assert!((ct[0].threshold.unwrap() - 150.0).abs() < 1e-9);
        assert!(validate_evidence(&ct[0].evidence).is_ok());

        // Insufficient window samples (<10) -> no Tier 2 cycle_time finding
        let small = [series(
            METRIC_CYCLE_TIME,
            "agent",
            5,
            900.0,
            Some(150.0),
            Some(200.0),
        )];
        assert!(evaluate_cycle_time(&small, &baseline, 10, 1.5).is_empty());

        // Tier 2 rework_spike: baseline 0.10 + delta 0.15 = 0.25; observed 0.30 > 0.25
        let rw = evaluate_rework(
            &[series(METRIC_REWORK_RATE, "", 10, 3.0, None, None)],
            &baseline,
            10,
            0.15,
            proj,
            Some(4),
            Some(0.5),
        );
        assert_eq!(rw.len(), 1);
        assert_eq!(rw[0].evidence["rule"], json!("baseline_delta"));

        // Tier 2 human_wait_overrun: baseline 600s * 2.0 = 1200s; observed 1500s > 1200s
        let hw = evaluate_human_wait(
            &[series(
                METRIC_HUMAN_WAIT,
                "question",
                10,
                15_000.0,
                Some(1500.0),
                Some(2000.0),
            )],
            &baseline,
            10,
            2.0,
            proj,
            Some(4),
            Some(14_400),
        );
        assert_eq!(hw.len(), 1);
        assert_eq!(hw[0].evidence["rule"], json!("baseline_factor"));

        // Tier 2 cost_overrun: baseline $1 * 3.0 = $3; task $4 > $3
        let mut costs = BTreeMap::new();
        costs.insert(task, 4.0);
        let co = evaluate_cost(&costs, &baseline, 10, 3.0, 0.5, Some(5.0));
        assert_eq!(co.len(), 1);
        assert_eq!(co[0].evidence["rule"], json!("baseline_factor"));
    }

    #[test]
    fn thresholds_defaults_match_v2_spec() {
        let t = DetectionThresholds::default();
        assert_eq!(t.window_days, 7);
        assert_eq!(t.baseline_days, 28);
        assert_eq!(t.min_samples, 10);
        assert!((t.cycle_time_factor - 1.5).abs() < 1e-9);
        assert!((t.min_cost_floor_usd - 0.5).abs() < 1e-9);
    }

    #[test]
    fn compute_baseline_aggregates_all_dimensions_and_ignores_non_positive_costs() {
        let base = compute_baseline(
            &[series(
                METRIC_CYCLE_TIME,
                "agent",
                12,
                1200.0,
                Some(90.0),
                Some(140.0),
            )],
            &[series(METRIC_REWORK_RATE, "", 10, 2.0, None, None)],
            &[
                series(
                    METRIC_HUMAN_WAIT,
                    "question",
                    6,
                    3600.0,
                    Some(600.0),
                    Some(900.0),
                ),
                series(
                    METRIC_HUMAN_WAIT,
                    "task_acceptance",
                    6,
                    7200.0,
                    Some(1200.0),
                    Some(1500.0),
                ),
            ],
            &[series(
                METRIC_FAILURE_REASON,
                "provider_timeout",
                5,
                5.0,
                None,
                None,
            )],
            &[0.0, -1.0, 1.0, 2.0, 3.0],
        );
        assert_eq!(base.cycle_time_p90.get("agent"), Some(&140.0));
        assert_eq!(base.cycle_time_samples.get("agent"), Some(&12));
        assert!((base.rework_share.unwrap() - 0.2).abs() < 1e-9);
        assert_eq!(base.rework_samples, 10);
        assert!((base.human_wait_median.unwrap() - 900.0).abs() < 1e-9);
        assert_eq!(base.human_wait_samples, 12);
        assert!((base.task_cost_median.unwrap() - 2.0).abs() < 1e-9);
        assert_eq!(base.task_cost_samples, 3);
        assert_eq!(base.failure_counts.get("provider_timeout"), Some(&5));
        assert_eq!(base.failure_total, 5);
    }
}
