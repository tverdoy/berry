//! Триаж предложений улучшения (`FOR UPDATE`), конвертация в задачу доски и замкнутая
//! проверка эффекта внедрённого улучшения (`evaluate_improvement_impact`, `check_pending_impacts`).

use berry_core::{AppError, Result, Settings};
use berry_events::{PublishInput, publish_event};
use berry_observability::metrics;
use berry_office::{CreateTaskInput, Task, TaskStatus, create_task};
use chrono::{DateTime, Duration, Utc};
use serde_json::{Value, json};
use sqlx::{PgConnection, Postgres, QueryBuilder};
use uuid::Uuid;

use crate::contracts::{
    CooError, EVENT_IMP_CONVERTED, EVENT_IMP_DECIDED, FINDING_CONVERTED, FINDING_DISMISSED,
    FINDING_OPEN, IMP_CONVERTED, IMP_REJECTED, IMPACT_PENDING, ImpDecision, ImpStatus,
    ImpactStatus, METRIC_FAILURE_REASON,
};
use crate::improvements::{build_metric_snapshot, extract_metric_value, select_matching_series};
use crate::metrics::{MetricsQueryFilter, read_series};
use crate::models::{
    COO_FINDING_COLUMNS, CooFinding, IMPROVEMENT_COLUMNS, Improvement, ImprovementCard,
};

/// Максимальное количество предложений за один запрос списка.
pub const MAX_IMPROVEMENTS_LIMIT: i64 = 100;
/// Размер страницы списка предложений по умолчанию.
pub const DEFAULT_IMPROVEMENTS_LIMIT: i64 = 50;

/// Порог относительного сдвига (10%) для отличия улучшения/регрессии от стационарного шума.
pub const IMPACT_CHANGE_TOLERANCE: f64 = 0.10;
/// Минимальное число наблюдений после внедрения для оценки эффекта.
pub const IMPACT_MIN_SAMPLES: i64 = 3;

/// Фильтр списка предложений улучшения с поддержкой ограничения видимых проектов.
#[derive(Debug, Clone, Default)]
pub struct ImprovementListFilter {
    pub workspace_ids: Vec<Uuid>,
    pub project_id: Option<Uuid>,
    pub project_ids: Option<Vec<Uuid>>,
    pub status: Option<ImpStatus>,
    pub limit: Option<i64>,
    pub offset: Option<i64>,
}

/// Чистая классификация эффекта внедрённого улучшения (для всех метрик COO меньше = лучше).
pub fn classify_impact(
    before_value: Option<f64>,
    after_value: Option<f64>,
    after_samples: i64,
    min_samples: i64,
    tolerance: f64,
) -> ImpactStatus {
    let (Some(before), Some(after)) = (before_value, after_value) else {
        return ImpactStatus::InsufficientData;
    };
    if !before.is_finite() || !after.is_finite() || after_samples < min_samples {
        return ImpactStatus::InsufficientData;
    }
    if before <= 0.0 {
        return if after <= 0.0 {
            ImpactStatus::NoChange
        } else {
            ImpactStatus::Regressed
        };
    }
    let delta_ratio = (after - before) / before;
    if delta_ratio <= -tolerance {
        ImpactStatus::Improved
    } else if delta_ratio >= tolerance {
        ImpactStatus::Regressed
    } else {
        ImpactStatus::NoChange
    }
}

/// Собирает полное описание задачи доски из предложения улучшения: сводка, проблема,
/// предлагаемые изменения и категория.
pub fn build_converted_task_description(improvement: &Improvement) -> String {
    let mut sections = vec![
        format!("Предложение улучшения {}", improvement.id),
        format!("## Сводка\n{}", improvement.summary),
        format!("## Проблема\n{}", improvement.problem),
    ];
    if let Some(ref proposed) = improvement.proposed_change
        && !proposed.trim().is_empty()
    {
        sections.push(format!("## Предлагаемые изменения\n{proposed}"));
    }
    if let Some(ref category) = improvement.category
        && !category.trim().is_empty()
    {
        sections.push(format!("Категория: `{category}`"));
    }
    sections.join("\n\n")
}

fn parsed_finding_uuids(improvement: &Improvement) -> Vec<Uuid> {
    improvement
        .finding_ids
        .iter()
        .filter_map(|raw| Uuid::parse_str(raw.trim()).ok())
        .collect()
}

async fn lock_improvement(conn: &mut PgConnection, imp_id: Uuid) -> Result<Improvement> {
    let sql = format!("SELECT {IMPROVEMENT_COLUMNS} FROM improvements WHERE id = $1 FOR UPDATE");
    sqlx::query_as(&sql)
        .bind(imp_id)
        .fetch_optional(&mut *conn)
        .await?
        .ok_or_else(|| AppError::not_found("Предложение улучшения не найдено"))
}

async fn update_linked_findings_status(
    conn: &mut PgConnection,
    improvement: &Improvement,
    new_status: &str,
) -> Result<()> {
    let ids = parsed_finding_uuids(improvement);
    if ids.is_empty() {
        return Ok(());
    }
    sqlx::query(
        "UPDATE coo_findings \
         SET status = $1 \
         WHERE id = ANY($2) \
           AND project_id = $3 \
           AND status = $4",
    )
    .bind(new_status)
    .bind(&ids)
    .bind(improvement.project_id)
    .bind(FINDING_OPEN)
    .execute(&mut *conn)
    .await?;
    Ok(())
}

/// Загружает предложение улучшения по идентификатору или возвращает 404.
pub async fn get_improvement(conn: &mut PgConnection, imp_id: Uuid) -> Result<Improvement> {
    let sql = format!("SELECT {IMPROVEMENT_COLUMNS} FROM improvements WHERE id = $1");
    sqlx::query_as(&sql)
        .bind(imp_id)
        .fetch_optional(&mut *conn)
        .await?
        .ok_or_else(|| AppError::not_found("Предложение улучшения не найдено"))
}

/// Загружает связанные находки предложения улучшения, отсортированные по `id`.
pub async fn load_improvement_findings(
    conn: &mut PgConnection,
    improvement: &Improvement,
) -> Result<Vec<CooFinding>> {
    let ids = parsed_finding_uuids(improvement);
    if ids.is_empty() {
        return Ok(Vec::new());
    }
    let sql = format!("SELECT {COO_FINDING_COLUMNS} FROM coo_findings WHERE id = ANY($1)");
    let mut rows: Vec<CooFinding> = sqlx::query_as(&sql)
        .bind(&ids)
        .fetch_all(&mut *conn)
        .await?;
    rows.sort_by_key(|r| r.id.to_string());
    Ok(rows)
}

/// Загружает полную карточку предложения улучшения (`ImprovementCard`) вместе с находками.
pub async fn get_improvement_card(
    conn: &mut PgConnection,
    imp_id: Uuid,
) -> Result<ImprovementCard> {
    let imp = get_improvement(conn, imp_id).await?;
    let findings = load_improvement_findings(conn, &imp).await?;
    Ok(ImprovementCard::from_parts(&imp, &findings))
}

/// Список предложений улучшения от новых к старым с фильтрацией по видимым проектам и статусу.
pub async fn list_improvements(
    conn: &mut PgConnection,
    filter: &ImprovementListFilter,
) -> Result<Vec<Improvement>> {
    if filter.workspace_ids.is_empty() {
        return Ok(Vec::new());
    }
    if filter.project_id.is_none()
        && let Some(ref visible) = filter.project_ids
        && visible.is_empty()
    {
        return Ok(Vec::new());
    }

    let limit = filter
        .limit
        .unwrap_or(DEFAULT_IMPROVEMENTS_LIMIT)
        .clamp(1, MAX_IMPROVEMENTS_LIMIT);
    let offset = filter.offset.unwrap_or(0).max(0);

    let mut qb: QueryBuilder<'_, Postgres> = QueryBuilder::new(format!(
        "SELECT {IMPROVEMENT_COLUMNS} FROM improvements WHERE workspace_id = ANY("
    ));
    qb.push_bind(&filter.workspace_ids);
    qb.push(")");

    if let Some(project_id) = filter.project_id {
        qb.push(" AND project_id = ");
        qb.push_bind(project_id);
    } else if let Some(ref visible_projects) = filter.project_ids {
        qb.push(" AND project_id = ANY(");
        qb.push_bind(visible_projects);
        qb.push(")");
    }

    if let Some(status) = filter.status {
        qb.push(" AND status = ");
        qb.push_bind(status.as_str());
    }

    qb.push(" ORDER BY created_at DESC, id DESC LIMIT ");
    qb.push_bind(limit);
    qb.push(" OFFSET ");
    qb.push_bind(offset);

    let rows: Vec<Improvement> = qb.build_query_as().fetch_all(&mut *conn).await?;
    Ok(rows)
}

/// Возвращает предложения улучшения, связанные с задачей (`task_id` или `result_task_id`).
pub async fn list_task_improvements(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    task_id: Uuid,
) -> Result<Vec<Improvement>> {
    let sql = format!(
        "SELECT {IMPROVEMENT_COLUMNS} FROM improvements \
         WHERE workspace_id = $1 AND (task_id = $2 OR result_task_id = $2) \
         ORDER BY created_at DESC, id DESC"
    );
    let rows: Vec<Improvement> = sqlx::query_as(&sql)
        .bind(workspace_id)
        .bind(task_id)
        .fetch_all(&mut *conn)
        .await?;
    Ok(rows)
}

/// Атомарное решение человека по предложению (`FOR UPDATE`): `accepted` | `rejected`.
///
/// При `rejected` выставляет `cooldown_until` на `coo_imp_rejection_cooldown_days` и переводит
/// связанные открытые находки в `dismissed`. Публикует `imp.decided` без текста комментария.
pub async fn decide_improvement(
    conn: &mut PgConnection,
    settings: &Settings,
    imp_id: Uuid,
    decision: ImpDecision,
    comment: Option<&str>,
    actor_id: Option<Uuid>,
    now: Option<DateTime<Utc>>,
) -> Result<Improvement> {
    let locked = lock_improvement(conn, imp_id).await?;
    if locked.status != ImpStatus::Proposed {
        return Err(
            CooError::ImpAlreadyDecided("Решение по предложению уже принято".to_string()).into(),
        );
    }

    let moment = now.unwrap_or_else(Utc::now);
    let clean_comment = comment
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string);
    let cooldown_until = if decision == ImpDecision::Rejected {
        Some(moment + Duration::days(settings.coo_imp_rejection_cooldown_days))
    } else {
        locked.cooldown_until
    };

    let update_sql = format!(
        "UPDATE improvements \
         SET status = $2, decided_by = $3, decided_at = $4, decision_comment = $5, \
             cooldown_until = $6, updated_at = $4 \
         WHERE id = $1 \
         RETURNING {IMPROVEMENT_COLUMNS}"
    );
    let updated: Improvement = sqlx::query_as(&update_sql)
        .bind(locked.id)
        .bind(decision.as_str())
        .bind(actor_id)
        .bind(moment)
        .bind(&clean_comment)
        .bind(cooldown_until)
        .fetch_one(&mut *conn)
        .await?;

    if decision == ImpDecision::Rejected {
        update_linked_findings_status(conn, &updated, FINDING_DISMISSED).await?;
    }

    let comment_len = clean_comment.as_deref().map_or(0, |s| s.chars().count());
    let ev = PublishInput::new(
        EVENT_IMP_DECIDED,
        format!("imp:{}:decided", updated.id),
        json!({
            "entity_type": "improvement",
            "entity_id": updated.id.to_string(),
            "workspace_id": updated.workspace_id.to_string(),
            "project_id": updated.project_id.to_string(),
            "status": decision.as_str(),
            "decision": decision.as_str(),
            "decided_by": actor_id.map(|u| u.to_string()),
            "comment_length": comment_len,
        }),
    )
    .with_workspace_id(updated.workspace_id)
    .with_project_id(updated.project_id)
    .with_task_id_opt(updated.task_id);
    let _ = publish_event(conn, &ev).await?;

    metrics().inc_counter("coo_improvements_total", &[("status", decision.as_str())]);
    let waited_secs = ((moment - updated.created_at)
        .num_microseconds()
        .unwrap_or(0) as f64
        / 1_000_000.0)
        .max(0.0);
    metrics().observe_histogram("coo_improvement_decision_seconds", &[], waited_secs);

    let _ = IMP_REJECTED;
    Ok(updated)
}

/// Атомарно (`FOR UPDATE`) превращает принятое предложение улучшения в задачу доски (`Task`),
/// проставляет `imp_id`/`result_task_id`, `status = 'converted'`, `impact_status = 'pending'`,
/// переводит открытые находки в `converted` и публикует `imp.converted`.
pub async fn convert_improvement_to_task(
    conn: &mut PgConnection,
    imp_id: Uuid,
    actor_id: Option<Uuid>,
    now: Option<DateTime<Utc>>,
) -> Result<(Improvement, Task)> {
    let locked = lock_improvement(conn, imp_id).await?;
    if locked.status == ImpStatus::Converted {
        return Err(CooError::ImpAlreadyConverted(
            "Предложение уже превращено в задачу".to_string(),
        )
        .into());
    }
    if locked.status != ImpStatus::Accepted {
        return Err(CooError::ImpNotAccepted(
            "Превратить в задачу можно только принятое предложение".to_string(),
        )
        .into());
    }

    let moment = now.unwrap_or_else(Utc::now);
    let task = create_task(
        conn,
        CreateTaskInput {
            workspace_id: locked.workspace_id,
            project_id: locked.project_id,
            title: locked.title.clone(),
            description: build_converted_task_description(&locked),
            created_by: actor_id,
            imp_id: Some(locked.id),
        },
    )
    .await?;

    let snapshot_before = match locked.metric_snapshot_before {
        Some(ref existing) => existing.clone(),
        None => {
            let findings = load_improvement_findings(conn, &locked).await?;
            build_metric_snapshot(&findings, &[], moment)
        }
    };

    let update_sql = format!(
        "UPDATE improvements \
         SET result_task_id = $2, status = $3, impact_status = $4, \
             metric_snapshot_before = $5, updated_at = $6 \
         WHERE id = $1 \
         RETURNING {IMPROVEMENT_COLUMNS}"
    );
    let updated: Improvement = sqlx::query_as(&update_sql)
        .bind(locked.id)
        .bind(task.id)
        .bind(IMP_CONVERTED)
        .bind(IMPACT_PENDING)
        .bind(&snapshot_before)
        .bind(moment)
        .fetch_one(&mut *conn)
        .await?;

    update_linked_findings_status(conn, &updated, FINDING_CONVERTED).await?;

    let ev = PublishInput::new(
        EVENT_IMP_CONVERTED,
        format!("imp:{}:converted", updated.id),
        json!({
            "entity_type": "improvement",
            "entity_id": updated.id.to_string(),
            "workspace_id": updated.workspace_id.to_string(),
            "project_id": updated.project_id.to_string(),
            "status": IMP_CONVERTED,
            "result_task_id": task.id.to_string(),
        }),
    )
    .with_workspace_id(updated.workspace_id)
    .with_project_id(updated.project_id)
    .with_task_id(task.id);
    let _ = publish_event(conn, &ev).await?;

    metrics().inc_counter("coo_improvements_total", &[("status", IMP_CONVERTED)]);

    Ok((updated, task))
}

/// Оценивает замкнутый эффект внедрённого улучшения после перехода `result_task` в `done`
/// и истечения контрольного окна `coo_impact_window_days`. Возвращает `true`, если оценка записана.
pub async fn evaluate_improvement_impact(
    conn: &mut PgConnection,
    settings: &Settings,
    improvement: &mut Improvement,
    now: Option<DateTime<Utc>>,
    force: bool,
) -> Result<bool> {
    let Some(result_task_id) = improvement.result_task_id else {
        return Ok(false);
    };
    if improvement.status != ImpStatus::Converted {
        return Ok(false);
    }

    let task_row: Option<(String, DateTime<Utc>)> =
        sqlx::query_as("SELECT status, updated_at FROM tasks WHERE id = $1")
            .bind(result_task_id)
            .fetch_optional(&mut *conn)
            .await?;
    let Some((task_status, done_at)) = task_row else {
        return Ok(false);
    };
    if task_status != TaskStatus::Done.as_str() {
        return Ok(false);
    }

    let moment = now.unwrap_or_else(Utc::now);
    let window_end = done_at + Duration::days(settings.coo_impact_window_days);
    if !force && moment < window_end {
        return Ok(false);
    }

    let before = improvement.metric_snapshot_before.as_ref();
    let metric_key = before
        .and_then(|v| v.get("metric_key"))
        .and_then(Value::as_str);
    let dimension = before
        .and_then(|v| v.get("dimension"))
        .and_then(Value::as_str);
    let before_value = before
        .and_then(|v| v.get("observed_value"))
        .and_then(Value::as_f64);

    let filter = MetricsQueryFilter {
        metric_key: metric_key.map(str::to_string),
        ..MetricsQueryFilter::default()
    };
    let series = read_series(
        conn,
        improvement.workspace_id,
        improvement.project_id,
        done_at,
        moment,
        &filter,
        Some(moment),
    )
    .await?;

    let matched = select_matching_series(&series, metric_key, dimension);
    let (after_value, after_samples) = extract_metric_value(&matched, metric_key);

    // Если для `failure_reason` после внедрения фикса отказов 0 — это явное улучшение.
    let effective_samples =
        if metric_key == Some(METRIC_FAILURE_REASON) && before_value.is_some_and(|v| v > 0.0) {
            after_samples.max(IMPACT_MIN_SAMPLES)
        } else {
            after_samples
        };

    let impact = classify_impact(
        before_value,
        after_value,
        effective_samples,
        IMPACT_MIN_SAMPLES,
        IMPACT_CHANGE_TOLERANCE,
    );
    let first = matched.first();
    let snapshot_after = json!({
        "captured_at": moment.to_rfc3339(),
        "metric_key": metric_key,
        "dimension": dimension,
        "observed_value": after_value,
        "p50": first.and_then(|s| s.p50),
        "p90": first.and_then(|s| s.p90),
        "mean": first.and_then(|s| s.mean),
        "samples": after_samples,
    });

    let previous = improvement.impact_status.clone();
    let update_sql = format!(
        "UPDATE improvements \
         SET metric_snapshot_after = $2, impact_status = $3, impact_checked_at = $4, \
             updated_at = $4 \
         WHERE id = $1 \
         RETURNING {IMPROVEMENT_COLUMNS}"
    );
    let updated: Improvement = sqlx::query_as(&update_sql)
        .bind(improvement.id)
        .bind(&snapshot_after)
        .bind(impact.as_str())
        .bind(moment)
        .fetch_one(&mut *conn)
        .await?;

    *improvement = updated;
    Ok(previous.as_deref() != Some(impact.as_str()) && impact != ImpactStatus::Pending)
}

/// Проверяет все сконвертированные предложения в статусе `impact_status = 'pending'` (или `NULL`).
/// Возвращает число оценённых предложений.
pub async fn check_pending_impacts(
    conn: &mut PgConnection,
    settings: &Settings,
    project_id: Option<Uuid>,
    now: Option<DateTime<Utc>>,
) -> Result<usize> {
    let mut qb: QueryBuilder<'_, Postgres> = QueryBuilder::new(format!(
        "SELECT {IMPROVEMENT_COLUMNS} FROM improvements \
         WHERE status = "
    ));
    qb.push_bind(IMP_CONVERTED);
    qb.push(" AND result_task_id IS NOT NULL AND (impact_status = ");
    qb.push_bind(IMPACT_PENDING);
    qb.push(" OR impact_status IS NULL)");
    if let Some(pid) = project_id {
        qb.push(" AND project_id = ");
        qb.push_bind(pid);
    }

    let mut rows: Vec<Improvement> = qb.build_query_as().fetch_all(&mut *conn).await?;
    let mut checked = 0usize;
    for item in &mut rows {
        if evaluate_improvement_impact(conn, settings, item, now, false).await? {
            checked += 1;
        }
    }
    Ok(checked)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::contracts::FindingSeverity;

    #[test]
    fn classify_impact_handles_all_four_outcomes_and_zero_baseline() {
        // Lower is better: -30% -> improved
        assert_eq!(
            classify_impact(
                Some(100.0),
                Some(70.0),
                5,
                IMPACT_MIN_SAMPLES,
                IMPACT_CHANGE_TOLERANCE,
            ),
            ImpactStatus::Improved
        );
        // +30% -> regressed
        assert_eq!(
            classify_impact(
                Some(100.0),
                Some(130.0),
                5,
                IMPACT_MIN_SAMPLES,
                IMPACT_CHANGE_TOLERANCE,
            ),
            ImpactStatus::Regressed
        );
        // Within +-10% tolerance (-4%) -> no_change
        assert_eq!(
            classify_impact(
                Some(100.0),
                Some(96.0),
                5,
                IMPACT_MIN_SAMPLES,
                IMPACT_CHANGE_TOLERANCE,
            ),
            ImpactStatus::NoChange
        );
        // Exact boundary -10% -> improved; +10% -> regressed
        assert_eq!(
            classify_impact(Some(100.0), Some(90.0), 3, 3, 0.10),
            ImpactStatus::Improved
        );
        assert_eq!(
            classify_impact(Some(100.0), Some(110.0), 3, 3, 0.10),
            ImpactStatus::Regressed
        );
        // Too few samples or missing values -> insufficient_data
        assert_eq!(
            classify_impact(Some(100.0), Some(50.0), 2, 3, 0.10),
            ImpactStatus::InsufficientData
        );
        assert_eq!(
            classify_impact(None, Some(50.0), 10, 3, 0.10),
            ImpactStatus::InsufficientData
        );
        assert_eq!(
            classify_impact(Some(100.0), None, 10, 3, 0.10),
            ImpactStatus::InsufficientData
        );
        // Zero baseline: 0 -> 0 is no_change; 0 -> >0 is regressed
        assert_eq!(
            classify_impact(Some(0.0), Some(0.0), 5, 3, 0.10),
            ImpactStatus::NoChange
        );
        assert_eq!(
            classify_impact(Some(0.0), Some(2.0), 5, 3, 0.10),
            ImpactStatus::Regressed
        );
    }

    #[test]
    fn converted_task_description_includes_summary_problem_proposed_change_and_category() {
        let now = Utc::now();
        let imp = Improvement {
            id: Uuid::new_v4(),
            workspace_id: Uuid::new_v4(),
            project_id: Uuid::new_v4(),
            title: "Уменьшить таймауты провайдера".to_string(),
            summary: "Добавить fallback на резервную модель".to_string(),
            problem: "30% ходов падают с provider_timeout".to_string(),
            category: Some("model".to_string()),
            proposed_change: Some("Настроить цепочку [primary, fallback]".to_string()),
            dedup_key: None,
            cooldown_until: None,
            metric_snapshot_before: None,
            metric_snapshot_after: None,
            impact_status: None,
            impact_checked_at: None,
            status: ImpStatus::Accepted,
            severity: FindingSeverity::Warning,
            finding_ids: Vec::new(),
            evidence: json!({}),
            task_id: None,
            result_task_id: None,
            created_by_session_id: None,
            created_by_user_id: None,
            decided_by: None,
            decided_at: None,
            decision_comment: None,
            created_at: now,
            updated_at: now,
        };
        let desc = build_converted_task_description(&imp);
        assert!(desc.contains(&imp.id.to_string()));
        assert!(desc.contains(&imp.summary));
        assert!(desc.contains(&imp.problem));
        assert!(desc.contains("Настроить цепочку [primary, fallback]"));
        assert!(desc.contains("`model`"));
    }
}
