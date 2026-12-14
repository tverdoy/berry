//! Создание предложений улучшения (IMP): проверка `finding_ids`/`analysis_id`, защита от лага
//! (`projection_lagged`), cooldown отклонённых тем (`imp_cooldown_active`), системная сборка
//! доказательств и снимка `metric_snapshot_before`, публикация `imp.created` и уведомления
//! `imp_proposed` через `RecipientResolver`.

use std::collections::HashSet;

use berry_core::{AppError, Result, Settings};
use berry_events::{PublishInput, publish_event};
use berry_observability::metrics;
use berry_office::{
    FanoutNotificationInput, NotificationKind, RecipientResolver, fanout_notifications,
};
use chrono::{DateTime, Utc};
use serde_json::{Map, Value, json};
use sqlx::{Connection, PgConnection};
use uuid::Uuid;

use crate::contracts::{
    CONSISTENCY_EVENTUAL, CooError, EVENT_IMP_CREATED, EVIDENCE_FINDING_KEYS, EVIDENCE_METRIC_KEYS,
    EVIDENCE_TOP_KEYS, EVIDENCE_WINDOW_KEYS, FindingSeverity, IMP_ALLOWED_EVIDENCE_KEYS,
    IMP_CATEGORIES, IMP_PROPOSED, METRIC_FAILURE_REASON,
};
use crate::metrics::{MetricsQueryFilter, read_series};
use crate::models::{
    COO_ANALYSIS_COLUMNS, COO_FINDING_COLUMNS, CooAnalysis, CooFinding, IMPROVEMENT_COLUMNS,
    Improvement, MetricSeries,
};

/// Максимальная длина названия предложения улучшения (`improvements.title`).
pub const MAX_IMP_TITLE_LENGTH: usize = 500;
/// Максимальная длина ключа дедупликации (`improvements.dedup_key`).
pub const MAX_DEDUP_KEY_LENGTH: usize = 255;

/// Входные параметры создания предложения улучшения (`create_improvement`).
#[derive(Debug, Clone)]
pub struct CreateImprovementInput {
    pub workspace_id: Uuid,
    pub project_id: Uuid,
    pub title: String,
    pub summary: String,
    pub problem: String,
    pub finding_ids: Vec<String>,
    pub analysis_id: Option<Uuid>,
    pub category: Option<String>,
    pub proposed_change: Option<String>,
    pub dedup_key: Option<String>,
    pub task_id: Option<Uuid>,
    pub created_by_session_id: Option<Uuid>,
    pub created_by_user_id: Option<Uuid>,
    pub evidence: Option<Value>,
    pub now: Option<DateTime<Utc>>,
}

fn check_evidence_keys_recursive(value: &Value) -> Result<()> {
    match value {
        Value::Object(map) => {
            for (k, v) in map {
                if !IMP_ALLOWED_EVIDENCE_KEYS.contains(&k.as_str()) {
                    return Err(CooError::InvalidEvidence(format!(
                        "Поле доказательств '{k}' недопустимо: в доказательствах только \
                         идентификаторы, числа, пороги, окно, base_seq и consistency"
                    ))
                    .into());
                }
                check_evidence_keys_recursive(v)?;
            }
            Ok(())
        }
        Value::Array(items) => {
            for item in items {
                check_evidence_keys_recursive(item)?;
            }
            Ok(())
        }
        Value::Null | Value::Bool(_) | Value::Number(_) | Value::String(_) => Ok(()),
    }
}

fn check_section(value: &Value, allowed: &[&str], section: &str) -> Result<()> {
    let Some(obj) = value.as_object() else {
        return Err(CooError::InvalidEvidence(format!(
            "Поля раздела \"{section}\" доказательств недопустимы: ожидается JSON-объект"
        ))
        .into());
    };
    for key in obj.keys() {
        if !allowed.contains(&key.as_str()) {
            return Err(CooError::InvalidEvidence(format!(
                "Поле '{key}' недопустимо в разделе \"{section}\" доказательств"
            ))
            .into());
        }
    }
    Ok(())
}

/// Строго проверяет структуру доказательств предложения улучшения (`improvements.evidence`):
/// только разрешённые разделы, числа, идентификаторы и коды без произвольных текстов и секретов.
pub fn validate_improvement_evidence(evidence: &Value) -> Result<Value> {
    let Some(top) = evidence.as_object() else {
        return Err(CooError::InvalidEvidence(
            "Доказательства должны быть JSON-объектом".to_string(),
        )
        .into());
    };
    check_evidence_keys_recursive(evidence)?;
    for key in top.keys() {
        if !EVIDENCE_TOP_KEYS.contains(&key.as_str()) {
            return Err(CooError::InvalidEvidence(format!(
                "Поле '{key}' недопустимо на верхнем уровне доказательств"
            ))
            .into());
        }
    }
    if let Some(window) = top.get("window")
        && !window.is_null()
    {
        check_section(window, EVIDENCE_WINDOW_KEYS, "window")?;
    }
    if let Some(findings) = top.get("findings")
        && !findings.is_null()
    {
        let Some(arr) = findings.as_array() else {
            return Err(CooError::InvalidEvidence(
                "Раздел \"findings\" доказательств должен быть списком".to_string(),
            )
            .into());
        };
        for item in arr {
            check_section(item, EVIDENCE_FINDING_KEYS, "findings")?;
        }
    }
    if let Some(metrics_val) = top.get("metrics")
        && !metrics_val.is_null()
    {
        let Some(arr) = metrics_val.as_array() else {
            return Err(CooError::InvalidEvidence(
                "Раздел \"metrics\" доказательств должен быть списком".to_string(),
            )
            .into());
        };
        for item in arr {
            check_section(item, EVIDENCE_METRIC_KEYS, "metrics")?;
        }
    }
    Ok(evidence.clone())
}

/// Вычисляет максимальный уровень серьёзности среди списка находок (`Info` для пустого списка).
pub fn max_severity(findings: &[CooFinding]) -> FindingSeverity {
    findings
        .iter()
        .map(|f| f.severity)
        .max()
        .unwrap_or(FindingSeverity::Info)
}

fn finding_evidence_value(finding: &CooFinding) -> Value {
    let mut map = Map::new();
    map.insert("finding_id".to_string(), json!(finding.id.to_string()));
    map.insert("kind".to_string(), json!(finding.kind.as_str()));
    map.insert("severity".to_string(), json!(finding.severity.as_str()));
    map.insert(
        "subject_type".to_string(),
        json!(finding.subject_type.as_str()),
    );
    map.insert("subject_id".to_string(), json!(finding.subject_id));
    map.insert(
        "task_id".to_string(),
        match finding.task_id {
            Some(id) => json!(id.to_string()),
            None => Value::Null,
        },
    );
    map.insert(
        "run_id".to_string(),
        match finding.run_id {
            Some(id) => json!(id.to_string()),
            None => Value::Null,
        },
    );
    map.insert("metric_key".to_string(), json!(finding.metric_key));
    map.insert("observed_value".to_string(), json!(finding.observed_value));
    map.insert("baseline_value".to_string(), json!(finding.baseline_value));
    map.insert("threshold".to_string(), json!(finding.threshold));
    map.insert("tentative".to_string(), json!(finding.tentative));
    if let Some(ref dim) = finding.dimension {
        map.insert("dimension".to_string(), json!(dim));
    }
    Value::Object(map)
}

fn metric_evidence_value(series: &MetricSeries) -> Value {
    json!({
        "metric_key": series.metric_key,
        "dimension": series.dimension,
        "count": series.count,
        "sum_value": series.sum_value,
        "mean": series.mean,
        "p50": series.p50,
        "p90": series.p90,
    })
}

/// Системная сборка доказательств предложения из находок, анализа и рядов метрик.
pub fn compose_evidence(
    findings: &[CooFinding],
    analysis: Option<&CooAnalysis>,
    series: &[MetricSeries],
) -> Result<Value> {
    let window = analysis.map(|a| {
        json!({
            "start": a.window_start.to_rfc3339(),
            "end": a.window_end.to_rfc3339(),
        })
    });
    let evidence = json!({
        "analysis_id": analysis.map(|a| a.id.to_string()),
        "window": window,
        "base_seq": analysis.and_then(|a| a.base_seq),
        "consistency": analysis.and_then(|a| a.consistency.clone()),
        "findings_count": findings.len(),
        "severity": max_severity(findings).as_str(),
        "findings": findings.iter().map(finding_evidence_value).collect::<Vec<_>>(),
        "metrics": series.iter().map(metric_evidence_value).collect::<Vec<_>>(),
    });
    validate_improvement_evidence(&evidence)
}

/// Выбирает релевантные ряды метрики без двойного счёта (`exact dimension > aggregate "" > all`).
pub fn select_matching_series(
    series: &[MetricSeries],
    metric_key: Option<&str>,
    dimension: Option<&str>,
) -> Vec<MetricSeries> {
    let Some(mk) = metric_key else {
        return Vec::new();
    };
    let same_key: Vec<MetricSeries> = series
        .iter()
        .filter(|item| item.metric_key == mk)
        .cloned()
        .collect();
    if same_key.is_empty() {
        return Vec::new();
    }
    if let Some(dim) = dimension
        && !dim.is_empty()
        && dim != mk
    {
        let exact: Vec<MetricSeries> = same_key
            .iter()
            .filter(|item| item.dimension == dim)
            .cloned()
            .collect();
        if !exact.is_empty() {
            return exact;
        }
    }
    let totals: Vec<MetricSeries> = same_key
        .iter()
        .filter(|item| item.dimension.is_empty())
        .cloned()
        .collect();
    if !totals.is_empty() {
        return totals;
    }
    same_key
}

/// Извлекает целевое значение метрики и суммарное число сэмплов по выбранным рядам.
pub fn extract_metric_value(
    matched: &[MetricSeries],
    metric_key: Option<&str>,
) -> (Option<f64>, i64) {
    let samples: i64 = matched.iter().map(|i| i.count).sum();
    if metric_key == Some(METRIC_FAILURE_REASON) {
        return (Some(samples as f64), samples);
    }
    let Some(first) = matched.first() else {
        return (None, 0);
    };
    if let Some(p90) = first.p90 {
        return (Some(p90), samples);
    }
    if let Some(p50) = first.p50 {
        return (Some(p50), samples);
    }
    if let Some(mean) = first.mean {
        return (Some(mean), samples);
    }
    (None, samples)
}

/// Строит компактный снимок целевой метрики до/после внедрения для замкнутой проверки эффекта.
pub fn build_metric_snapshot(
    findings: &[CooFinding],
    series: &[MetricSeries],
    captured_at: DateTime<Utc>,
) -> Value {
    let primary = findings.iter().find(|f| f.metric_key.is_some());
    let metric_key = primary.and_then(|f| f.metric_key.as_deref());
    let dimension = primary.and_then(|f| f.dimension.as_deref());
    let mut observed = primary.and_then(|f| f.observed_value);

    let matched = select_matching_series(series, metric_key, dimension);
    let (extracted, sample_count) = extract_metric_value(&matched, metric_key);
    let first = matched.first();
    if observed.is_none() {
        observed = extracted;
    }

    json!({
        "captured_at": captured_at.to_rfc3339(),
        "metric_key": metric_key,
        "dimension": dimension,
        "observed_value": observed,
        "p50": first.and_then(|s| s.p50),
        "p90": first.and_then(|s| s.p90),
        "mean": first.and_then(|s| s.mean),
        "samples": sample_count,
    })
}

/// Разбирает и дедуплицирует список строковых UUID находок с сохранением порядка.
pub fn parse_finding_ids(raw_ids: &[String]) -> Result<Vec<Uuid>> {
    let mut unique = Vec::with_capacity(raw_ids.len());
    let mut seen = HashSet::with_capacity(raw_ids.len());
    for raw in raw_ids {
        let parsed = Uuid::parse_str(raw.trim()).map_err(|_| {
            CooError::InvalidFindings("Некорректный идентификатор находки".to_string())
        })?;
        if seen.insert(parsed) {
            unique.push(parsed);
        }
    }
    Ok(unique)
}

/// Вычисляет стабильный `dedup_key` для предотвращения повтора отклонённых предложений в cooldown.
pub fn compute_dedup_key(
    explicit_dedup_key: Option<&str>,
    category: Option<&str>,
    findings: &[CooFinding],
) -> Option<String> {
    if let Some(raw) = explicit_dedup_key {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            return Some(trimmed.chars().take(MAX_DEDUP_KEY_LENGTH).collect());
        }
    }
    let primary = findings.first()?;
    let parts = [
        category.unwrap_or("general"),
        primary.kind.as_str(),
        primary.metric_key.as_deref().unwrap_or("none"),
        primary
            .dimension
            .as_deref()
            .unwrap_or(primary.subject_id.as_str()),
    ];
    let joined = parts.join(":");
    Some(joined.chars().take(MAX_DEDUP_KEY_LENGTH).collect())
}

/// Загружает и валидирует находки предложения: все должны существовать, принадлежать одному
/// проекту, одному анализу и (если задан) `expected_analysis_id`.
pub async fn load_findings(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    finding_ids: &[Uuid],
    expected_analysis_id: Option<Uuid>,
) -> Result<Vec<CooFinding>> {
    if finding_ids.is_empty() {
        return Err(CooError::InvalidFindings(
            "Предложение улучшения создаётся по находкам анализа".to_string(),
        )
        .into());
    }

    let sql = format!("SELECT {COO_FINDING_COLUMNS} FROM coo_findings WHERE id = ANY($1)");
    let mut rows: Vec<CooFinding> = sqlx::query_as(&sql)
        .bind(finding_ids)
        .fetch_all(&mut *conn)
        .await?;

    if rows.len() != finding_ids.len() {
        return Err(CooError::InvalidFindings("Находка не найдена".to_string()).into());
    }

    for row in &rows {
        if row.workspace_id != workspace_id || row.project_id != project_id {
            return Err(CooError::InvalidFindings(
                "Находка принадлежит другому проекту".to_string(),
            )
            .into());
        }
    }

    let first_analysis = rows[0].analysis_id;
    if rows.iter().any(|r| r.analysis_id != first_analysis) {
        return Err(
            CooError::InvalidFindings("Находки относятся к разным анализам".to_string()).into(),
        );
    }
    if let Some(expected) = expected_analysis_id
        && first_analysis != expected
    {
        return Err(CooError::InvalidFindings(
            "Находки не принадлежат указанному анализу".to_string(),
        )
        .into());
    }

    rows.sort_by_key(|r| r.id.to_string());
    Ok(rows)
}

/// Создаёт доказательное предложение улучшения (`improvements`), проверяя лимит находок,
/// отставание проекции (`409 projection_lagged`), активный cooldown (`409 imp_cooldown_active`),
/// дубль открытой темы (`409 imp_already_open`), публикует `imp.created` и рассылает уведомления
/// `imp_proposed` через `RecipientResolver`.
pub async fn create_improvement(
    conn: &mut PgConnection,
    settings: &Settings,
    recipients: Option<&dyn RecipientResolver>,
    input: CreateImprovementInput,
) -> Result<Improvement> {
    let moment = input.now.unwrap_or_else(Utc::now);
    let clean_title = input.title.trim();
    let clean_summary = input.summary.trim();
    let clean_problem = input.problem.trim();
    let clean_proposed_change = input
        .proposed_change
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string);

    if clean_title.is_empty() || clean_summary.is_empty() || clean_problem.is_empty() {
        return Err(CooError::InvalidArguments(
            "Название, сводка и описание проблемы обязательны".to_string(),
        )
        .into());
    }
    if clean_title.chars().count() > MAX_IMP_TITLE_LENGTH {
        return Err(CooError::InvalidArguments(format!(
            "Название предложения длиннее {MAX_IMP_TITLE_LENGTH} символов"
        ))
        .into());
    }
    let clean_category = match input
        .category
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        Some(cat) => {
            if !IMP_CATEGORIES.contains(&cat) {
                return Err(CooError::InvalidArguments(format!(
                    "Категория должна быть одной из: {}",
                    IMP_CATEGORIES.join(", ")
                ))
                .into());
            }
            Some(cat.to_string())
        }
        None => None,
    };

    let ids = parse_finding_ids(&input.finding_ids)?;
    let max_findings = settings.coo_max_findings_per_imp;
    if ids.len() > max_findings {
        return Err(CooError::TooManyFindings(format!(
            "Число находок превышает предел {max_findings} на одно предложение"
        ))
        .into());
    }

    let mut expected_analysis_id = input.analysis_id;
    if expected_analysis_id.is_none()
        && let Some(session_id) = input.created_by_session_id
    {
        let found: Option<Uuid> = sqlx::query_scalar(
            "SELECT id FROM coo_analyses \
             WHERE session_id = $1 \
             ORDER BY started_at DESC \
             LIMIT 1",
        )
        .bind(session_id)
        .fetch_optional(&mut *conn)
        .await?;
        if found.is_some() {
            expected_analysis_id = found;
        }
    }

    let findings = load_findings(
        conn,
        input.workspace_id,
        input.project_id,
        &ids,
        expected_analysis_id,
    )
    .await?;

    let analysis_sql = format!("SELECT {COO_ANALYSIS_COLUMNS} FROM coo_analyses WHERE id = $1");
    let analysis: CooAnalysis = sqlx::query_as(&analysis_sql)
        .bind(findings[0].analysis_id)
        .fetch_optional(&mut *conn)
        .await?
        .ok_or_else(|| CooError::InvalidFindings("Анализ находки не найден".to_string()))?;

    // Блок генерации IMP при отстающей проекции (`eventual` + `tentative`-находки).
    if analysis.consistency.as_deref() == Some(CONSISTENCY_EVENTUAL)
        && findings.iter().any(|f| f.tentative)
    {
        return Err(CooError::ProjectionLagged(
            "Генерация предложений заблокирована из-за отставания проекции метрик".to_string(),
        )
        .into());
    }

    let resolved_dedup_key = compute_dedup_key(
        input.dedup_key.as_deref(),
        clean_category.as_deref(),
        &findings,
    );
    if let Some(ref dk) = resolved_dedup_key {
        let active_cooldown: Option<Uuid> = sqlx::query_scalar(
            "SELECT id FROM improvements \
             WHERE project_id = $1 \
               AND dedup_key = $2 \
               AND cooldown_until IS NOT NULL \
               AND cooldown_until > $3 \
             LIMIT 1",
        )
        .bind(input.project_id)
        .bind(dk)
        .bind(moment)
        .fetch_optional(&mut *conn)
        .await?;
        if active_cooldown.is_some() {
            return Err(CooError::ImpCooldownActive(
                "Аналогичное предложение было недавно отклонено и находится в периоде cooldown"
                    .to_string(),
            )
            .into());
        }
    }

    let series = read_series(
        conn,
        input.workspace_id,
        input.project_id,
        analysis.window_start,
        analysis.window_end,
        &MetricsQueryFilter::default(),
        Some(moment),
    )
    .await?;

    let resolved_evidence = match input.evidence {
        Some(ref custom) => validate_improvement_evidence(custom)?,
        None => compose_evidence(&findings, Some(&analysis), &series)?,
    };
    let snapshot_before = build_metric_snapshot(&findings, &series, moment);
    let severity = max_severity(&findings);
    let finding_id_strings: Vec<String> = ids.iter().map(Uuid::to_string).collect();
    let imp_id = Uuid::new_v4();

    let insert_sql = format!(
        "INSERT INTO improvements ( \
            id, workspace_id, project_id, title, summary, problem, category, proposed_change, \
            dedup_key, metric_snapshot_before, status, severity, finding_ids, evidence, \
            task_id, created_by_session_id, created_by_user_id, created_at, updated_at \
         ) \
         VALUES ( \
            $1, $2, $3, $4, $5, $6, $7, $8, \
            $9, $10, $11, $12, $13, $14, \
            $15, $16, $17, $18, $18 \
         ) \
         RETURNING {IMPROVEMENT_COLUMNS}"
    );

    let mut sp = conn.begin().await?;
    let inserted: std::result::Result<Improvement, sqlx::Error> = sqlx::query_as(&insert_sql)
        .bind(imp_id)
        .bind(input.workspace_id)
        .bind(input.project_id)
        .bind(clean_title)
        .bind(clean_summary)
        .bind(clean_problem)
        .bind(&clean_category)
        .bind(&clean_proposed_change)
        .bind(&resolved_dedup_key)
        .bind(&snapshot_before)
        .bind(IMP_PROPOSED)
        .bind(severity.as_str())
        .bind(sqlx::types::Json(&finding_id_strings))
        .bind(&resolved_evidence)
        .bind(input.task_id)
        .bind(input.created_by_session_id)
        .bind(input.created_by_user_id)
        .bind(moment)
        .fetch_one(&mut *sp)
        .await;

    let improvement = match inserted {
        Ok(row) => {
            sp.commit().await?;
            row
        }
        Err(err) => {
            let _ = sp.rollback().await;
            let is_unique = matches!(
                &err,
                sqlx::Error::Database(db) if db.code().as_deref() == Some("23505")
            );
            if is_unique {
                return Err(CooError::ImpAlreadyOpen(
                    "По этой теме уже есть открытое предложение улучшения".to_string(),
                )
                .into());
            }
            return Err(AppError::from(err));
        }
    };

    let ev = PublishInput::new(
        EVENT_IMP_CREATED,
        format!("imp:{}:created", improvement.id),
        json!({
            "entity_type": "improvement",
            "entity_id": improvement.id.to_string(),
            "workspace_id": input.workspace_id.to_string(),
            "project_id": input.project_id.to_string(),
            "analysis_id": analysis.id.to_string(),
            "status": improvement.status.as_str(),
            "severity": improvement.severity.as_str(),
            "findings_count": findings.len(),
            "consistency": analysis.consistency,
            "base_seq": analysis.base_seq,
            "title_length": clean_title.chars().count(),
        }),
    )
    .with_workspace_id(input.workspace_id)
    .with_project_id(input.project_id)
    .with_task_id_opt(input.task_id);
    let _ = publish_event(conn, &ev).await?;

    match recipients {
        Some(resolver) => {
            let _ = fanout_notifications(
                conn,
                resolver,
                FanoutNotificationInput {
                    workspace_id: input.workspace_id,
                    project_id: Some(input.project_id),
                    kind: NotificationKind::ImpProposed,
                    task_id: input.task_id,
                    question_id: None,
                    approval_id: None,
                    imp_id: Some(improvement.id),
                    actor: None,
                },
            )
            .await?;
        }
        None => {
            tracing::warn!(
                kind = NotificationKind::ImpProposed.as_str(),
                imp_id = %improvement.id,
                workspace_id = %input.workspace_id,
                "coo.notification_resolver_missing"
            );
        }
    }

    metrics().inc_counter(
        "coo_improvements_total",
        &[("status", improvement.status.as_str())],
    );

    Ok(improvement)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::contracts::{
        ERROR_INVALID_EVIDENCE, ERROR_INVALID_FINDINGS, FindingKind, FindingStatus, SubjectType,
    };

    fn sample_finding(
        kind: FindingKind,
        severity: FindingSeverity,
        metric_key: Option<&str>,
        dimension: Option<&str>,
        observed_value: Option<f64>,
    ) -> CooFinding {
        CooFinding {
            id: Uuid::new_v4(),
            workspace_id: Uuid::new_v4(),
            project_id: Uuid::new_v4(),
            analysis_id: Uuid::new_v4(),
            kind,
            severity,
            status: FindingStatus::Open,
            subject_type: SubjectType::Project,
            subject_id: "proj-1".to_string(),
            task_id: None,
            run_id: None,
            metric_key: metric_key.map(str::to_string),
            dimension: dimension.map(str::to_string),
            observed_value,
            baseline_value: Some(10.0),
            threshold: Some(15.0),
            evidence: json!({}),
            tentative: false,
            detected_at: Utc::now(),
        }
    }

    #[test]
    fn dedup_key_computation_uses_explicit_or_canonical_finding_tuple() {
        let f = sample_finding(
            FindingKind::FailureCluster,
            FindingSeverity::Critical,
            Some("failure_reason"),
            Some("provider_timeout"),
            Some(0.6),
        );

        assert_eq!(
            compute_dedup_key(
                Some("  custom-key  "),
                Some("model"),
                std::slice::from_ref(&f)
            ),
            Some("custom-key".to_string())
        );
        assert_eq!(
            compute_dedup_key(None, Some("model"), std::slice::from_ref(&f)),
            Some("model:failure_cluster:failure_reason:provider_timeout".to_string())
        );
        assert_eq!(
            compute_dedup_key(Some("   "), None, std::slice::from_ref(&f)),
            Some("general:failure_cluster:failure_reason:provider_timeout".to_string())
        );
        assert_eq!(compute_dedup_key(None, Some("model"), &[]), None);
    }

    #[test]
    fn metric_snapshot_and_series_selection_prefer_exact_dimension_and_handle_zero_failures() {
        let f = sample_finding(
            FindingKind::FailureCluster,
            FindingSeverity::Critical,
            Some("failure_reason"),
            Some("provider_timeout"),
            Some(0.6),
        );
        let series = vec![
            MetricSeries {
                metric_key: "failure_reason".to_string(),
                dimension: "provider_timeout".to_string(),
                count: 6,
                sum_value: 6.0,
                mean: Some(1.0),
                p50: None,
                p90: None,
                histogram: None,
            },
            MetricSeries {
                metric_key: "failure_reason".to_string(),
                dimension: "other_error".to_string(),
                count: 4,
                sum_value: 4.0,
                mean: Some(1.0),
                p50: None,
                p90: None,
                histogram: None,
            },
        ];

        let matched =
            select_matching_series(&series, Some("failure_reason"), Some("provider_timeout"));
        assert_eq!(matched.len(), 1);
        assert_eq!(matched[0].dimension, "provider_timeout");
        assert_eq!(
            extract_metric_value(&matched, Some("failure_reason")),
            (Some(6.0), 6)
        );

        // 0 failures after fix -> extracted value is 0.0 (improvement)
        assert_eq!(
            extract_metric_value(&[], Some("failure_reason")),
            (Some(0.0), 0)
        );

        let snap = build_metric_snapshot(&[f], &series, Utc::now());
        assert_eq!(snap["metric_key"], json!("failure_reason"));
        assert_eq!(snap["dimension"], json!("provider_timeout"));
        assert_eq!(snap["observed_value"], json!(0.6));
        assert_eq!(snap["samples"], json!(6));
    }

    #[test]
    fn improvement_evidence_validation_enforces_section_allowlists() {
        let f = sample_finding(
            FindingKind::CycleTimeOutlier,
            FindingSeverity::Warning,
            Some("cycle_time"),
            Some("agent"),
            Some(180.0),
        );
        let composed = compose_evidence(&[f], None, &[]).expect("system evidence");
        assert_eq!(
            validate_improvement_evidence(&composed).expect("re-validate"),
            composed
        );

        // Text field at top level rejected
        let err = validate_improvement_evidence(&json!({"summary": "free text"})).unwrap_err();
        assert_eq!(err.code, ERROR_INVALID_EVIDENCE);

        // Metric numeric field outside section rejected
        let err = validate_improvement_evidence(&json!({"observed_value": 123.0})).unwrap_err();
        assert_eq!(err.code, ERROR_INVALID_EVIDENCE);

        // Foreign numeric field inside finding section rejected
        let err = validate_improvement_evidence(&json!({
            "findings": [{ "finding_id": "f-1", "count": 999 }]
        }))
        .unwrap_err();
        assert_eq!(err.code, ERROR_INVALID_EVIDENCE);
    }

    #[test]
    fn parse_finding_ids_deduplicates_and_rejects_malformed_uuid() {
        let a = Uuid::new_v4();
        let b = Uuid::new_v4();
        let parsed =
            parse_finding_ids(&[a.to_string(), b.to_string(), a.to_string()]).expect("valid");
        assert_eq!(parsed, vec![a, b]);

        let err = parse_finding_ids(&["not-a-uuid".to_string()]).unwrap_err();
        assert_eq!(err.code, ERROR_INVALID_FINDINGS);
    }
}
