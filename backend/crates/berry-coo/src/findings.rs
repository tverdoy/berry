//! Запись и чтение находок COO (`coo_findings`): строгий allowlist доказательств,
//! частичная уникальность `uq_coo_findings_open`, признак `tentative` при лаге и публикация
//! события `coo.finding_detected`.

use berry_core::{Actor, AppError, Result, Settings};
use berry_events::{PublishInput, publish_event};
use chrono::Utc;
use serde_json::{Map, Value, json};
use sqlx::{Connection, PgConnection, Postgres, QueryBuilder};
use uuid::Uuid;

use crate::contracts::{
    ALLOWED_CODE_KEYS, ALLOWED_EVIDENCE_KEYS, ALLOWED_TIME_KEYS, CONSISTENCY_CURRENT, CooError,
    EVENT_COO_FINDING_DETECTED, FINDING_OPEN, FindingKind, FindingSeverity, FindingStatus,
    REASON_PROJECTION_LAGGED,
};
use crate::detection::DetectedFinding;
use crate::models::{COO_FINDING_COLUMNS, CooFinding};

/// Максимальный размер страницы выборки находок проекта.
pub const MAX_FINDINGS_LIMIT: i64 = 500;
/// Размер страницы выборки находок по умолчанию.
pub const DEFAULT_FINDINGS_LIMIT: i64 = 200;

/// Результат записи находки: сама запись и признак, была ли она создана (а не дедуплицирована).
#[derive(Debug, Clone, PartialEq)]
pub struct RecordedFinding {
    pub finding: CooFinding,
    pub created: bool,
}

/// Входные параметры записи находки правила детекции.
#[derive(Debug, Clone)]
pub struct RecordFindingInput {
    pub workspace_id: Uuid,
    pub project_id: Uuid,
    pub analysis_id: Uuid,
    pub detection: DetectedFinding,
    pub evidence: Option<Map<String, Value>>,
    pub consistency: String,
    pub base_seq: Option<i64>,
    pub lag_events: Option<i64>,
    pub max_lag_events: Option<i64>,
    pub actor: Option<Actor>,
}

impl RecordFindingInput {
    /// Создаёт параметры записи находки с режимом согласованности `current`.
    pub fn new(
        workspace_id: Uuid,
        project_id: Uuid,
        analysis_id: Uuid,
        detection: DetectedFinding,
    ) -> Self {
        Self {
            workspace_id,
            project_id,
            analysis_id,
            detection,
            evidence: None,
            consistency: CONSISTENCY_CURRENT.to_string(),
            base_seq: None,
            lag_events: None,
            max_lag_events: None,
            actor: None,
        }
    }
}

/// Фильтры выборки находок проекта (`list_project_findings`).
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct FindingListFilter {
    pub kind: Option<FindingKind>,
    pub severity: Option<FindingSeverity>,
    pub status: Option<FindingStatus>,
    pub limit: Option<i64>,
    pub offset: Option<i64>,
}

/// Проверяет карту доказательств находки по белому списку `ALLOWED_EVIDENCE_KEYS`:
/// разрешены только числа, булевы флаги, `null`, коды/ID (`ALLOWED_CODE_KEYS`) и метки времени
/// (`ALLOWED_TIME_KEYS`). Любые текстовые поля, массивы и вложенные объекты отклоняются.
pub fn validate_evidence(evidence: &Map<String, Value>) -> Result<Map<String, Value>> {
    let mut validated = Map::with_capacity(evidence.len());
    for (key, value) in evidence {
        let key_str = key.as_str();
        if !ALLOWED_EVIDENCE_KEYS.contains(&key_str) {
            return Err(CooError::InvalidEvidence(format!(
                "Недопустимое поле доказательства: {key_str}"
            ))
            .into());
        }
        match value {
            Value::Null | Value::Bool(_) | Value::Number(_) => {
                validated.insert(key.clone(), value.clone());
            }
            Value::String(_) => {
                if ALLOWED_CODE_KEYS.contains(&key_str) || ALLOWED_TIME_KEYS.contains(&key_str) {
                    validated.insert(key.clone(), value.clone());
                } else {
                    return Err(CooError::InvalidEvidence(format!(
                        "Доказательство {key_str} не должно содержать текст"
                    ))
                    .into());
                }
            }
            Value::Array(_) | Value::Object(_) => {
                return Err(CooError::InvalidEvidence(format!(
                    "Недопустимое значение доказательства: {key_str}"
                ))
                .into());
            }
        }
    }
    Ok(validated)
}

/// Записывает находку в `coo_findings` и публикует `coo.finding_detected` в той же транзакции.
///
/// Дубликаты среди открытых находок (`uq_coo_findings_open WHERE status = 'open'`) отсекаются
/// через savepoint с возвратом существующей открытой находки (`created = false`).
pub async fn record_finding(
    conn: &mut PgConnection,
    settings: &Settings,
    input: RecordFindingInput,
) -> Result<RecordedFinding> {
    let raw_evidence = input.evidence.as_ref().unwrap_or(&input.detection.evidence);
    let mut payload_evidence = validate_evidence(raw_evidence)?;

    let max_lag = input.max_lag_events.unwrap_or(settings.coo_max_lag_events);
    let tentative = input.lag_events.is_some_and(|lag| lag > max_lag);
    if tentative {
        payload_evidence.insert("consistency".to_string(), json!(input.consistency));
        payload_evidence.insert("rule".to_string(), json!(REASON_PROJECTION_LAGGED));
        if let Some(seq) = input.base_seq {
            payload_evidence.insert("base_seq".to_string(), json!(seq));
        }
        if let Some(lag) = input.lag_events {
            payload_evidence.insert("lag_events".to_string(), json!(lag));
        }
    }

    let id = Uuid::new_v4();
    let now = Utc::now();
    let evidence_json = Value::Object(payload_evidence);

    let insert_sql = format!(
        "INSERT INTO coo_findings ( \
            id, workspace_id, project_id, analysis_id, kind, severity, status, \
            subject_type, subject_id, task_id, run_id, metric_key, dimension, \
            observed_value, baseline_value, threshold, evidence, tentative, detected_at \
         ) \
         VALUES ( \
            $1, $2, $3, $4, $5, $6, $7, \
            $8, $9, $10, $11, $12, $13, \
            $14, $15, $16, $17, $18, $19 \
         ) \
         RETURNING {COO_FINDING_COLUMNS}"
    );

    let mut sp = conn.begin().await?;
    let inserted: std::result::Result<CooFinding, sqlx::Error> = sqlx::query_as(&insert_sql)
        .bind(id)
        .bind(input.workspace_id)
        .bind(input.project_id)
        .bind(input.analysis_id)
        .bind(input.detection.kind.as_str())
        .bind(input.detection.severity.as_str())
        .bind(FINDING_OPEN)
        .bind(input.detection.subject_type.as_str())
        .bind(&input.detection.subject_id)
        .bind(input.detection.task_id)
        .bind(input.detection.run_id)
        .bind(&input.detection.metric_key)
        .bind(&input.detection.dimension)
        .bind(input.detection.observed_value)
        .bind(input.detection.baseline_value)
        .bind(input.detection.threshold)
        .bind(&evidence_json)
        .bind(tentative)
        .bind(now)
        .fetch_one(&mut *sp)
        .await;

    let finding = match inserted {
        Ok(row) => {
            sp.commit().await?;
            row
        }
        Err(err) => {
            let _ = sp.rollback().await;
            let is_unique_violation = matches!(
                &err,
                sqlx::Error::Database(db) if db.code().as_deref() == Some("23505")
            );
            if is_unique_violation
                && let Some(existing) = find_existing_open(
                    conn,
                    input.project_id,
                    input.detection.kind,
                    input.detection.subject_type.as_str(),
                    &input.detection.subject_id,
                    input.detection.metric_key.as_deref(),
                    input.detection.dimension.as_deref(),
                )
                .await?
            {
                return Ok(RecordedFinding {
                    finding: existing,
                    created: false,
                });
            }
            return Err(AppError::from(err));
        }
    };

    let mut ev = PublishInput::new(
        EVENT_COO_FINDING_DETECTED,
        format!("coo_finding:{}:detected", finding.id),
        json!({
            "entity_type": "coo_finding",
            "entity_id": finding.id.to_string(),
            "workspace_id": input.workspace_id.to_string(),
            "project_id": input.project_id.to_string(),
            "analysis_id": input.analysis_id.to_string(),
            "kind": finding.kind.as_str(),
            "severity": finding.severity.as_str(),
            "subject_type": finding.subject_type.as_str(),
            "subject_id": finding.subject_id,
            "task_id": finding.task_id.map(|t| t.to_string()),
            "run_id": finding.run_id.map(|r| r.to_string()),
            "metric_key": finding.metric_key,
            "observed_value": finding.observed_value,
            "baseline_value": finding.baseline_value,
            "threshold": finding.threshold,
            "tentative": finding.tentative,
        }),
    )
    .with_workspace_id(input.workspace_id)
    .with_project_id(input.project_id)
    .with_task_id_opt(finding.task_id);
    if let Some(actor) = input.actor {
        ev = ev.with_actor(actor);
    }
    let _ = publish_event(conn, &ev).await?;

    Ok(RecordedFinding {
        finding,
        created: true,
    })
}

async fn find_existing_open(
    conn: &mut PgConnection,
    project_id: Uuid,
    kind: FindingKind,
    subject_type: &str,
    subject_id: &str,
    metric_key: Option<&str>,
    dimension: Option<&str>,
) -> Result<Option<CooFinding>> {
    let sql = format!(
        "SELECT {COO_FINDING_COLUMNS} \
         FROM coo_findings \
         WHERE project_id = $1 \
           AND kind = $2 \
           AND subject_type = $3 \
           AND subject_id = $4 \
           AND status = $5 \
           AND metric_key IS NOT DISTINCT FROM $6 \
           AND dimension IS NOT DISTINCT FROM $7 \
         LIMIT 1"
    );
    let row: Option<CooFinding> = sqlx::query_as(&sql)
        .bind(project_id)
        .bind(kind.as_str())
        .bind(subject_type)
        .bind(subject_id)
        .bind(FINDING_OPEN)
        .bind(metric_key)
        .bind(dimension)
        .fetch_optional(&mut *conn)
        .await?;
    Ok(row)
}

/// Возвращает список находок проекта с фильтрацией по виду, серьёзности и статусу.
pub async fn list_project_findings(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    filter: &FindingListFilter,
) -> Result<Vec<CooFinding>> {
    let limit = filter
        .limit
        .unwrap_or(DEFAULT_FINDINGS_LIMIT)
        .clamp(1, MAX_FINDINGS_LIMIT);
    let offset = filter.offset.unwrap_or(0).max(0);

    let mut qb: QueryBuilder<'_, Postgres> = QueryBuilder::new(format!(
        "SELECT {COO_FINDING_COLUMNS} FROM coo_findings WHERE workspace_id = "
    ));
    qb.push_bind(workspace_id);
    qb.push(" AND project_id = ");
    qb.push_bind(project_id);

    if let Some(kind) = filter.kind {
        qb.push(" AND kind = ");
        qb.push_bind(kind.as_str());
    }
    if let Some(severity) = filter.severity {
        qb.push(" AND severity = ");
        qb.push_bind(severity.as_str());
    }
    if let Some(status) = filter.status {
        qb.push(" AND status = ");
        qb.push_bind(status.as_str());
    }
    qb.push(" ORDER BY detected_at DESC, id ASC LIMIT ");
    qb.push_bind(limit);
    qb.push(" OFFSET ");
    qb.push_bind(offset);

    let rows: Vec<CooFinding> = qb.build_query_as().fetch_all(&mut *conn).await?;
    Ok(rows)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::contracts::ERROR_INVALID_EVIDENCE;

    #[test]
    fn evidence_allowlist_accepts_safe_types_and_rejects_free_text_and_nested_values() {
        let mut ok_map = Map::new();
        ok_map.insert("observed_value".to_string(), json!(12.5));
        ok_map.insert("samples".to_string(), json!(3));
        ok_map.insert("share".to_string(), json!(0.5));
        ok_map.insert("status".to_string(), json!("in_progress"));
        ok_map.insert("error_code".to_string(), json!("provider_timeout"));
        ok_map.insert("expires_at".to_string(), json!("2026-12-10T12:00:00Z"));
        ok_map.insert("last_event_at".to_string(), Value::Null);
        let validated = validate_evidence(&ok_map).expect("valid evidence");
        assert_eq!(validated, ok_map);

        // Free text unknown key MUST be rejected
        let mut bad_key = Map::new();
        bad_key.insert("title".to_string(), json!("Секретное название задачи"));
        let err = validate_evidence(&bad_key).unwrap_err();
        assert_eq!(err.code, ERROR_INVALID_EVIDENCE);

        // String value on numeric key MUST be rejected
        let mut bad_str_on_num = Map::new();
        bad_str_on_num.insert("observed_value".to_string(), json!("Текст вопроса"));
        let err = validate_evidence(&bad_str_on_num).unwrap_err();
        assert_eq!(err.code, ERROR_INVALID_EVIDENCE);

        // Array value MUST be rejected
        let mut bad_arr = Map::new();
        bad_arr.insert("samples".to_string(), json!([1, 2, 3]));
        let err = validate_evidence(&bad_arr).unwrap_err();
        assert_eq!(err.code, ERROR_INVALID_EVIDENCE);

        // Object value MUST be rejected
        let mut bad_obj = Map::new();
        bad_obj.insert("dimension".to_string(), json!({"nested": "secret"}));
        let err = validate_evidence(&bad_obj).unwrap_err();
        assert_eq!(err.code, ERROR_INVALID_EVIDENCE);
    }
}
