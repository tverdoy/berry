//! Проекция телеметрии Engineering Ops (`coo_observations`) из журнала событий (`coo_metrics`).
//!
//! Идемпотентно поглощает события классов `metrics` и `audit` (`ON CONFLICT (event_seq, kind)
//! DO NOTHING`), не хранит текстов задач и секретов, а снапшот содержит только водяной знак
//! `(txid, seq)` (`version = 2`) без OOM-сериализации таблицы фактов.

use async_trait::async_trait;
use berry_core::{AppError, Result, Xid8};
use berry_events::{
    EventCursor, EventRecord, Projection, ProjectionLag, ZERO_CURSOR, global_head_cursor_conn,
};
use chrono::{DateTime, Datelike, TimeZone, Utc};
use serde_json::{Value, json};
use sqlx::{PgConnection, Postgres, QueryBuilder};
use uuid::Uuid;

use crate::contracts::{
    EVENT_AGENT_USAGE_RECORDED, EVENT_APPROVAL_APPROVED, EVENT_APPROVAL_DENIED,
    EVENT_APPROVAL_EXPIRED, EVENT_APPROVAL_REQUESTED, EVENT_QUESTION_ANSWERED,
    EVENT_QUESTION_ASKED, EVENT_QUESTION_EXPIRED, EVENT_TASK_STEP_FINISHED,
    EVENT_WORKFLOW_ATTEMPT_FINISHED, EVENT_WORKFLOW_NODE_FINISHED, EVENT_WORKFLOW_RUN_CANCELLED,
    EVENT_WORKFLOW_RUN_FINISHED, ObservationKind, SOURCE_EVENT_TYPES, WAIT_KIND_QUESTION,
    WAIT_KINDS, is_source_event_type,
};

/// Уникальное имя проекции телеметрии COO в `projection_checkpoints` и `projection_snapshots`.
pub const COO_METRICS_PROJECTION_NAME: &str = "coo_metrics";

/// Исходы узла, считающиеся возвратом на доработку (`rework`).
pub const REWORK_OUTCOMES: &[&str] = &["rework", "human_reject"];

/// Границы legacy-гистограммы длительностей (секунды), сохранённые для совместимости.
pub const DURATION_BOUNDS: &[f64] = &[
    1.0, 5.0, 15.0, 30.0, 60.0, 120.0, 300.0, 600.0, 1800.0, 3600.0, 7200.0, 14400.0, 28800.0,
    86400.0,
];

/// Границы legacy-гистограммы стоимости (USD), сохранённые для совместимости.
pub const COST_BOUNDS: &[f64] = &[
    0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 25.0, 50.0, 100.0,
];

/// Возвращает начало суток UTC для указанной метки времени.
pub fn bucket_start(moment: DateTime<Utc>) -> DateTime<Utc> {
    let date = moment.date_naive();
    match Utc
        .with_ymd_and_hms(date.year(), date.month(), date.day(), 0, 0, 0)
        .single()
    {
        Some(ts) => ts,
        None => moment,
    }
}

/// Извлечённый факт телеметрии, готовый к идемпотентной вставке в `coo_observations`.
#[derive(Debug, Clone, PartialEq)]
pub struct NewObservation {
    pub id: Uuid,
    pub workspace_id: Uuid,
    pub project_id: Uuid,
    pub event_seq: i64,
    pub event_txid: i64,
    pub occurred_at: DateTime<Utc>,
    pub kind: ObservationKind,
    pub task_id: Option<Uuid>,
    pub run_id: Option<Uuid>,
    pub role_key: Option<String>,
    pub node_key: Option<String>,
    pub node_type: Option<String>,
    pub model_id: Option<String>,
    pub outcome: Option<String>,
    pub error_code: Option<String>,
    pub wait_kind: Option<String>,
    pub active_duration_ms: Option<i64>,
    pub wall_duration_ms: Option<i64>,
    pub cost_usd: Option<f64>,
    pub tokens: Option<i32>,
}

/// Описание запроса поиска стартового события для расчёта длительности ожидания человека.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WaitLookupSpec {
    pub asked_event_type: &'static str,
    pub entity_id: String,
    pub wait_kind: String,
    pub outcome: &'static str,
}

fn uuid_opt(raw: Option<&Value>) -> Option<Uuid> {
    let s = raw?.as_str()?.trim();
    if s.is_empty() {
        return None;
    }
    Uuid::parse_str(s).ok()
}

fn float_opt(raw: Option<&Value>) -> Option<f64> {
    let v = raw?;
    match v {
        Value::Number(n) => n.as_f64().filter(|f| f.is_finite()),
        Value::String(s) => s.trim().parse::<f64>().ok().filter(|f| f.is_finite()),
        _ => None,
    }
}

fn i64_opt(raw: Option<&Value>) -> Option<i64> {
    let v = raw?;
    match v {
        Value::Number(n) => n
            .as_i64()
            .or_else(|| n.as_u64().and_then(|u| i64::try_from(u).ok()))
            .or_else(|| n.as_f64().filter(|f| f.is_finite()).map(|f| f as i64)),
        Value::String(s) => s.trim().parse::<i64>().ok(),
        _ => None,
    }
}

fn str_opt(raw: Option<&Value>, max_chars: usize) -> Option<String> {
    let cleaned = raw?.as_str()?.trim();
    if cleaned.is_empty() {
        return None;
    }
    Some(cleaned.chars().take(max_chars).collect())
}

/// Чистая сборка наблюдения завершения узла/попытки/шага (`OBS_KIND_NODE`).
///
/// Отмены (`status == "cancelled"`) не считаются ошибками: `error_code` принудительно обнуляется.
pub fn build_node_observation(
    event: &EventRecord,
    project_id: Uuid,
    task_id: Option<Uuid>,
    role_key: Option<String>,
) -> Option<NewObservation> {
    let workspace_id = event.workspace_id?;
    let payload = &event.payload;
    let status = str_opt(payload.get("status"), 32);
    let mut outcome = str_opt(payload.get("outcome"), 32);
    let error_code = if status.as_deref() == Some("cancelled") {
        None
    } else {
        str_opt(payload.get("error_code"), 64)
    };
    if outcome.is_none()
        && matches!(
            status.as_deref(),
            Some("failed" | "cancelled" | "succeeded")
        )
    {
        outcome = status;
    }
    let duration_ms = i64_opt(payload.get("duration_ms")).map(|d| d.max(0));

    Some(NewObservation {
        id: Uuid::new_v4(),
        workspace_id,
        project_id,
        event_seq: event.seq,
        event_txid: Xid8(event.txid).as_i64(),
        occurred_at: event.occurred_at,
        kind: ObservationKind::Node,
        task_id,
        run_id: uuid_opt(payload.get("run_id")),
        role_key: role_key.map(|r| r.chars().take(64).collect()),
        node_key: str_opt(payload.get("node_key"), 128),
        node_type: str_opt(payload.get("node_type"), 32),
        model_id: str_opt(payload.get("model_id"), 128),
        outcome,
        error_code,
        wait_kind: None,
        active_duration_ms: duration_ms,
        wall_duration_ms: duration_ms,
        cost_usd: None,
        tokens: None,
    })
}

/// Чистая сборка наблюдения завершения или отмены прогона (`OBS_KIND_RUN` | `OBS_KIND_RUN_CANCELLED`).
///
/// Отмены отделены в самостоятельный вид `run_cancelled` с `error_code = None`.
pub fn build_run_observation(
    event: &EventRecord,
    project_id: Uuid,
    task_id: Option<Uuid>,
) -> Option<NewObservation> {
    let workspace_id = event.workspace_id?;
    let payload = &event.payload;
    let is_cancelled = event.event_type == EVENT_WORKFLOW_RUN_CANCELLED
        || payload.get("status").and_then(Value::as_str) == Some("cancelled");
    let cost = float_opt(payload.get("spent_cost_usd")).filter(|&c| c >= 0.0);
    let tokens = i64_opt(payload.get("spent_tokens"))
        .filter(|&t| t >= 0)
        .map(|t| i32::try_from(t).unwrap_or(i32::MAX));
    let status = str_opt(payload.get("status"), 32).unwrap_or_else(|| {
        if is_cancelled {
            "cancelled".to_string()
        } else {
            "succeeded".to_string()
        }
    });
    let error_code = if is_cancelled {
        None
    } else {
        str_opt(payload.get("error_code"), 64)
    };
    let run_id = uuid_opt(payload.get("run_id")).or_else(|| uuid_opt(payload.get("entity_id")));

    Some(NewObservation {
        id: Uuid::new_v4(),
        workspace_id,
        project_id,
        event_seq: event.seq,
        event_txid: Xid8(event.txid).as_i64(),
        occurred_at: event.occurred_at,
        kind: if is_cancelled {
            ObservationKind::RunCancelled
        } else {
            ObservationKind::Run
        },
        task_id,
        run_id,
        role_key: None,
        node_key: None,
        node_type: None,
        model_id: None,
        outcome: Some(status),
        error_code,
        wait_kind: None,
        active_duration_ms: None,
        wall_duration_ms: None,
        cost_usd: cost,
        tokens,
    })
}

/// Чистая сборка наблюдения расхода `agent.usage_recorded` по модели (`OBS_KIND_USAGE`).
pub fn build_usage_observation(
    event: &EventRecord,
    project_id: Uuid,
    task_id: Option<Uuid>,
    role_key: Option<String>,
) -> Option<NewObservation> {
    let workspace_id = event.workspace_id?;
    let payload = &event.payload;
    let cost = float_opt(payload.get("cost"))
        .filter(|&c| c >= 0.0)
        .unwrap_or(0.0);
    let input_tokens = i64_opt(payload.get("input_tokens")).unwrap_or(0);
    let output_tokens = i64_opt(payload.get("output_tokens")).unwrap_or(0);
    let reasoning_tokens = i64_opt(payload.get("reasoning_tokens")).unwrap_or(0);
    let total_tokens_i64 = input_tokens
        .saturating_add(output_tokens)
        .saturating_add(reasoning_tokens)
        .max(0);
    let total_tokens = i32::try_from(total_tokens_i64).unwrap_or(i32::MAX);

    let model_id = str_opt(payload.get("served_model_identifier"), 128)
        .or_else(|| str_opt(payload.get("model_identifier"), 128))
        .or_else(|| str_opt(payload.get("model_id"), 128));

    Some(NewObservation {
        id: Uuid::new_v4(),
        workspace_id,
        project_id,
        event_seq: event.seq,
        event_txid: Xid8(event.txid).as_i64(),
        occurred_at: event.occurred_at,
        kind: ObservationKind::Usage,
        task_id,
        run_id: uuid_opt(payload.get("run_id")),
        role_key: role_key.map(|r| r.chars().take(64).collect()),
        node_key: None,
        node_type: None,
        model_id,
        outcome: str_opt(payload.get("purpose"), 32),
        error_code: None,
        wait_kind: None,
        active_duration_ms: None,
        wall_duration_ms: None,
        cost_usd: Some(cost),
        tokens: Some(total_tokens),
    })
}

/// Извлекает параметры поиска стартового события ожидания человека для закрытия вопроса или
/// подтверждения. Подтверждения `tool_call` исключаются (`None`).
pub fn wait_lookup_spec(event: &EventRecord) -> Option<WaitLookupSpec> {
    let payload = &event.payload;
    let entity_id = payload
        .get("entity_id")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())?
        .to_string();

    match event.event_type.as_str() {
        EVENT_QUESTION_ANSWERED | EVENT_QUESTION_EXPIRED => Some(WaitLookupSpec {
            asked_event_type: EVENT_QUESTION_ASKED,
            entity_id,
            wait_kind: WAIT_KIND_QUESTION.to_string(),
            outcome: if event.event_type == EVENT_QUESTION_EXPIRED {
                "expired"
            } else {
                "answered"
            },
        }),
        EVENT_APPROVAL_APPROVED | EVENT_APPROVAL_DENIED | EVENT_APPROVAL_EXPIRED => {
            let kind = payload.get("kind").and_then(Value::as_str)?;
            if !WAIT_KINDS.contains(&kind) {
                return None;
            }
            let outcome = match event.event_type.as_str() {
                EVENT_APPROVAL_EXPIRED => "expired",
                EVENT_APPROVAL_DENIED => "denied",
                _ => "approved",
            };
            Some(WaitLookupSpec {
                asked_event_type: EVENT_APPROVAL_REQUESTED,
                entity_id,
                wait_kind: kind.to_string(),
                outcome,
            })
        }
        _ => None,
    }
}

/// Чистая сборка наблюдения ожидания человека (`OBS_KIND_HUMAN_WAIT`) по моменту создания
/// вопроса/подтверждения `asked_at`.
pub fn build_human_wait_observation(
    event: &EventRecord,
    project_id: Uuid,
    task_id: Option<Uuid>,
    asked_at: DateTime<Utc>,
) -> Option<NewObservation> {
    let workspace_id = event.workspace_id?;
    let spec = wait_lookup_spec(event)?;
    let wait_ms = (event.occurred_at - asked_at).num_milliseconds();
    if wait_ms < 0 {
        return None;
    }

    Some(NewObservation {
        id: Uuid::new_v4(),
        workspace_id,
        project_id,
        event_seq: event.seq,
        event_txid: Xid8(event.txid).as_i64(),
        occurred_at: event.occurred_at,
        kind: ObservationKind::HumanWait,
        task_id,
        run_id: uuid_opt(event.payload.get("run_id")),
        role_key: None,
        node_key: None,
        node_type: None,
        model_id: None,
        outcome: Some(spec.outcome.to_string()),
        error_code: if spec.outcome == "expired" {
            Some("human_wait_expired".to_string())
        } else {
            None
        },
        wait_kind: Some(spec.wait_kind),
        active_duration_ms: Some(wait_ms),
        wall_duration_ms: Some(wait_ms),
        cost_usd: None,
        tokens: None,
    })
}

async fn resolve_project_and_task(
    conn: &mut PgConnection,
    event: &EventRecord,
) -> Result<(Option<Uuid>, Option<Uuid>, Option<String>)> {
    let payload = &event.payload;
    let mut project_id = event
        .project_id
        .or_else(|| uuid_opt(payload.get("project_id")));
    let mut task_id = event.task_id.or_else(|| uuid_opt(payload.get("task_id")));
    let mut role_key =
        str_opt(payload.get("profile_key"), 64).or_else(|| str_opt(payload.get("role_key"), 64));

    if project_id.is_none()
        && let Some(tid) = task_id
    {
        project_id = sqlx::query_scalar("SELECT project_id FROM tasks WHERE id = $1")
            .bind(tid)
            .fetch_optional(&mut *conn)
            .await?;
    }

    if (project_id.is_none()
        || (event.event_type == EVENT_AGENT_USAGE_RECORDED && task_id.is_none()))
        && let Some(sid) = uuid_opt(payload.get("session_id"))
    {
        let row: Option<(Uuid, Option<Uuid>, Option<String>)> = sqlx::query_as(
            "SELECT project_id, task_id, role_key FROM agent_sessions WHERE id = $1",
        )
        .bind(sid)
        .fetch_optional(&mut *conn)
        .await?;
        if let Some((sess_proj, sess_task, sess_role)) = row {
            if project_id.is_none() {
                project_id = Some(sess_proj);
            }
            if task_id.is_none() {
                task_id = sess_task;
            }
            if role_key.is_none() {
                role_key = sess_role.map(|r| r.chars().take(64).collect());
            }
        }
    }

    Ok((project_id, task_id, role_key))
}

async fn find_asked_at(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    event_type: &str,
    entity_id: &str,
    before_seq: i64,
) -> Result<Option<DateTime<Utc>>> {
    let row: Option<DateTime<Utc>> = sqlx::query_scalar(
        "SELECT occurred_at \
         FROM events \
         WHERE workspace_id = $1 \
           AND type = $2 \
           AND payload->>'entity_id' = $3 \
           AND seq < $4 \
         ORDER BY txid DESC, seq DESC \
         LIMIT 1",
    )
    .bind(workspace_id)
    .bind(event_type)
    .bind(entity_id)
    .bind(before_seq)
    .fetch_optional(&mut *conn)
    .await?;
    Ok(row)
}

async fn insert_observation(conn: &mut PgConnection, obs: &NewObservation) -> Result<()> {
    sqlx::query(
        "INSERT INTO coo_observations ( \
            id, workspace_id, project_id, event_seq, event_txid, occurred_at, kind, \
            task_id, run_id, role_key, node_key, node_type, model_id, outcome, \
            error_code, wait_kind, active_duration_ms, wall_duration_ms, cost_usd, tokens \
         ) \
         VALUES ( \
            $1, $2, $3, $4, $5, $6, $7, \
            $8, $9, $10, $11, $12, $13, $14, \
            $15, $16, $17, $18, $19, $20 \
         ) \
         ON CONFLICT (event_seq, kind) DO NOTHING",
    )
    .bind(obs.id)
    .bind(obs.workspace_id)
    .bind(obs.project_id)
    .bind(obs.event_seq)
    .bind(obs.event_txid)
    .bind(obs.occurred_at)
    .bind(obs.kind.as_str())
    .bind(obs.task_id)
    .bind(obs.run_id)
    .bind(&obs.role_key)
    .bind(&obs.node_key)
    .bind(&obs.node_type)
    .bind(&obs.model_id)
    .bind(&obs.outcome)
    .bind(&obs.error_code)
    .bind(&obs.wait_kind)
    .bind(obs.active_duration_ms)
    .bind(obs.wall_duration_ms)
    .bind(obs.cost_usd)
    .bind(obs.tokens)
    .execute(&mut *conn)
    .await?;
    Ok(())
}

/// Проекция телеметрии Engineering Ops (`name = "coo_metrics"`), заполняющая `coo_observations`.
#[derive(Debug, Default, Clone, Copy)]
pub struct CooMetricsProjection;

impl CooMetricsProjection {
    /// Применяет одно событие к проекции `coo_observations`.
    pub async fn apply_event(&self, conn: &mut PgConnection, event: &EventRecord) -> Result<()> {
        let Some(workspace_id) = event.workspace_id else {
            return Ok(());
        };
        if !is_source_event_type(&event.event_type) {
            return Ok(());
        }

        let (project_id, task_id, role_key) = resolve_project_and_task(conn, event).await?;
        let Some(project_id) = project_id else {
            tracing::info!(
                event_type = %event.event_type,
                reason = "no_project",
                "coo.projection_event_skipped"
            );
            return Ok(());
        };

        let obs = match event.event_type.as_str() {
            EVENT_WORKFLOW_NODE_FINISHED
            | EVENT_WORKFLOW_ATTEMPT_FINISHED
            | EVENT_TASK_STEP_FINISHED => {
                build_node_observation(event, project_id, task_id, role_key)
            }
            EVENT_WORKFLOW_RUN_FINISHED | EVENT_WORKFLOW_RUN_CANCELLED => {
                build_run_observation(event, project_id, task_id)
            }
            EVENT_AGENT_USAGE_RECORDED => {
                build_usage_observation(event, project_id, task_id, role_key)
            }
            _ => match wait_lookup_spec(event) {
                Some(spec) => {
                    let asked_at = find_asked_at(
                        conn,
                        workspace_id,
                        spec.asked_event_type,
                        &spec.entity_id,
                        event.seq,
                    )
                    .await?;
                    asked_at
                        .and_then(|ts| build_human_wait_observation(event, project_id, task_id, ts))
                }
                None => None,
            },
        };

        if let Some(record) = obs {
            insert_observation(conn, &record).await?;
        }
        Ok(())
    }
}

#[async_trait]
impl Projection for CooMetricsProjection {
    fn name(&self) -> &str {
        COO_METRICS_PROJECTION_NAME
    }

    async fn apply_batch(&self, conn: &mut PgConnection, events: &[EventRecord]) -> Result<()> {
        for event in events {
            self.apply_event(conn, event).await?;
        }
        Ok(())
    }

    async fn reset(&self, conn: &mut PgConnection) -> Result<()> {
        sqlx::query("DELETE FROM coo_observations")
            .execute(&mut *conn)
            .await?;
        sqlx::query("DELETE FROM coo_metric_buckets")
            .execute(&mut *conn)
            .await?;
        Ok(())
    }

    async fn snapshot(&self, conn: &mut PgConnection) -> Result<Value> {
        let cursor = checkpoint_cursor_conn(conn, self.name()).await?;
        Ok(json!({
            "watermark_only": true,
            "version": 2,
            "txid": cursor.txid,
            "seq": cursor.seq,
            "last_txid": cursor.txid,
            "last_seq": cursor.seq,
        }))
    }

    async fn restore(&self, conn: &mut PgConnection, state: &Value) -> Result<()> {
        if state.get("watermark_only").and_then(Value::as_bool) == Some(true)
            || state.get("version").and_then(Value::as_i64) == Some(2)
        {
            return Ok(());
        }
        let Some(rows_val) = state.get("rows") else {
            return Ok(());
        };
        if rows_val.is_null() {
            return Ok(());
        }
        let Some(rows) = rows_val.as_array() else {
            return Err(AppError::validation(
                "Снапшот проекции метрик повреждён: ожидается список строк",
            ));
        };
        for row in rows {
            let workspace_id = uuid_opt(row.get("workspace_id"))
                .ok_or_else(|| AppError::validation("Некорректный workspace_id в снапшоте"))?;
            let project_id = uuid_opt(row.get("project_id"))
                .ok_or_else(|| AppError::validation("Некорректный project_id в снапшоте"))?;
            let bucket_ts = row
                .get("bucket_start")
                .and_then(Value::as_str)
                .and_then(|s| DateTime::parse_from_rfc3339(s).ok())
                .map(|dt| dt.with_timezone(&Utc))
                .ok_or_else(|| AppError::validation("Некорректный bucket_start в снапшоте"))?;
            let metric_key = row
                .get("metric_key")
                .and_then(Value::as_str)
                .ok_or_else(|| AppError::validation("Некорректный metric_key в снапшоте"))?;
            let dimension = row.get("dimension").and_then(Value::as_str).unwrap_or("");
            let count = i64_opt(row.get("count")).unwrap_or(0) as i32;
            let sum_value = float_opt(row.get("sum_value")).unwrap_or(0.0);
            let histogram = row.get("histogram").cloned().unwrap_or_else(|| json!({}));

            sqlx::query(
                "INSERT INTO coo_metric_buckets ( \
                    id, workspace_id, project_id, bucket_start, metric_key, dimension, \
                    count, sum_value, histogram \
                 ) \
                 VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) \
                 ON CONFLICT (workspace_id, project_id, bucket_start, metric_key, dimension) \
                 DO NOTHING",
            )
            .bind(Uuid::new_v4())
            .bind(workspace_id)
            .bind(project_id)
            .bind(bucket_ts)
            .bind(metric_key)
            .bind(dimension)
            .bind(count)
            .bind(sum_value)
            .bind(histogram)
            .execute(&mut *conn)
            .await?;
        }
        Ok(())
    }
}

/// Читает сохранённый курсор `(last_txid, last_seq)` проекции по её имени.
pub async fn checkpoint_cursor_conn(conn: &mut PgConnection, name: &str) -> Result<EventCursor> {
    let row: Option<(i64, i64)> = sqlx::query_as(
        "SELECT last_txid::text::bigint AS last_txid, last_seq \
         FROM projection_checkpoints \
         WHERE name = $1",
    )
    .bind(name)
    .fetch_optional(&mut *conn)
    .await?;

    Ok(match row {
        Some((txid_raw, seq)) => EventCursor::new(Xid8::from_i64(txid_raw).0, seq),
        None => ZERO_CURSOR,
    })
}

/// Вычисляет точную свежесть проекции `coo_metrics` для целевого workspace/проекта:
/// `lag_events` считает только неприменённые события из `SOURCE_EVENT_TYPES`.
pub async fn project_freshness(
    conn: &mut PgConnection,
    workspace_id: Option<Uuid>,
    project_id: Option<Uuid>,
) -> Result<ProjectionLag> {
    let last_cursor = checkpoint_cursor_conn(conn, COO_METRICS_PROJECTION_NAME).await?;
    let head_cursor = global_head_cursor_conn(conn).await?;

    let mut qb: QueryBuilder<'_, Postgres> =
        QueryBuilder::new("SELECT COUNT(*)::bigint FROM events WHERE (txid, seq) > (CAST(");
    qb.push_bind(last_cursor.txid.to_string());
    qb.push(" AS text)::xid8, ");
    qb.push_bind(last_cursor.seq);
    qb.push(") AND type = ANY(");
    let source_types: Vec<String> = SOURCE_EVENT_TYPES
        .iter()
        .map(|s| (*s).to_string())
        .collect();
    qb.push_bind(source_types);
    qb.push(")");

    if let Some(ws_id) = workspace_id {
        qb.push(" AND workspace_id = ");
        qb.push_bind(ws_id);
    }
    if let Some(proj_id) = project_id {
        qb.push(" AND project_id = ");
        qb.push_bind(proj_id);
    }

    let lag_events: i64 = qb.build_query_scalar().fetch_one(&mut *conn).await?;

    Ok(ProjectionLag {
        projection: COO_METRICS_PROJECTION_NAME.to_string(),
        last_cursor,
        head_cursor,
        lag_events,
        eventual: lag_events > 0,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use berry_events::RetentionClass;
    use chrono::Duration;

    fn sample_event(
        event_type: &str,
        payload: Value,
        seq: i64,
        occurred_at: DateTime<Utc>,
    ) -> EventRecord {
        EventRecord {
            id: Uuid::new_v4(),
            seq,
            txid: 420,
            occurred_at,
            workspace_id: Some(Uuid::new_v4()),
            project_id: Some(Uuid::new_v4()),
            task_id: Some(Uuid::new_v4()),
            actor_type: "system".to_string(),
            actor_id: None,
            event_type: event_type.to_string(),
            schema_version: 1,
            correlation_id: "corr-1".to_string(),
            idempotency_key: format!("idem-{seq}"),
            retention_class: RetentionClass::Metrics,
            payload,
            created_at: occurred_at,
        }
    }

    #[test]
    fn builds_all_five_observation_kinds_and_excludes_tool_call_waits() {
        let now = Utc::now();
        let proj = Uuid::new_v4();
        let task = Uuid::new_v4();
        let run = Uuid::new_v4();

        // 1. Node observation: cancelled clears error_code
        let ev_cancelled_node = sample_event(
            EVENT_WORKFLOW_NODE_FINISHED,
            json!({
                "run_id": run.to_string(),
                "node_key": "dev",
                "node_type": "agent",
                "profile_key": "engineer",
                "status": "cancelled",
                "error_code": "cancelled",
                "duration_ms": 1500
            }),
            1,
            now,
        );
        let obs_node = build_node_observation(
            &ev_cancelled_node,
            proj,
            Some(task),
            Some("engineer".into()),
        )
        .expect("node obs");
        assert_eq!(obs_node.kind, ObservationKind::Node);
        assert_eq!(obs_node.outcome.as_deref(), Some("cancelled"));
        assert_eq!(obs_node.error_code, None);
        assert_eq!(obs_node.active_duration_ms, Some(1500));

        // 1b. Node observation: failed preserves error_code
        let ev_failed_node = sample_event(
            EVENT_WORKFLOW_ATTEMPT_FINISHED,
            json!({
                "node_key": "qa",
                "node_type": "agent",
                "status": "failed",
                "error_code": "provider_timeout",
                "duration_ms": -10
            }),
            2,
            now,
        );
        let obs_failed =
            build_node_observation(&ev_failed_node, proj, Some(task), Some("qa_e2e".into()))
                .expect("failed node obs");
        assert_eq!(obs_failed.error_code.as_deref(), Some("provider_timeout"));
        assert_eq!(obs_failed.active_duration_ms, Some(0));

        // 2. Run observation
        let ev_run = sample_event(
            EVENT_WORKFLOW_RUN_FINISHED,
            json!({
                "run_id": run.to_string(),
                "status": "succeeded",
                "spent_cost_usd": 1.25,
                "spent_tokens": 5000
            }),
            3,
            now,
        );
        let obs_run = build_run_observation(&ev_run, proj, Some(task)).expect("run obs");
        assert_eq!(obs_run.kind, ObservationKind::Run);
        assert_eq!(obs_run.run_id, Some(run));
        assert_eq!(obs_run.cost_usd, Some(1.25));
        assert_eq!(obs_run.tokens, Some(5000));

        // 3. RunCancelled observation
        let ev_run_cancel = sample_event(
            EVENT_WORKFLOW_RUN_CANCELLED,
            json!({
                "run_id": run.to_string(),
                "status": "cancelled",
                "error_code": "should_be_cleared"
            }),
            4,
            now,
        );
        let obs_cancel =
            build_run_observation(&ev_run_cancel, proj, Some(task)).expect("cancel obs");
        assert_eq!(obs_cancel.kind, ObservationKind::RunCancelled);
        assert_eq!(obs_cancel.error_code, None);

        // 4. Usage observation (including string cost + reasoning tokens)
        let ev_usage = sample_event(
            EVENT_AGENT_USAGE_RECORDED,
            json!({
                "served_model_identifier": "gpt-5",
                "input_tokens": 1000,
                "output_tokens": 500,
                "reasoning_tokens": 200,
                "cost": "0.15",
                "purpose": "turn"
            }),
            5,
            now,
        );
        let obs_usage =
            build_usage_observation(&ev_usage, proj, Some(task), Some("engineer".into()))
                .expect("usage obs");
        assert_eq!(obs_usage.kind, ObservationKind::Usage);
        assert_eq!(obs_usage.model_id.as_deref(), Some("gpt-5"));
        assert_eq!(obs_usage.tokens, Some(1700));
        assert_eq!(obs_usage.cost_usd, Some(0.15));

        // 5a. HumanWait observation (question.expired -> human_wait_expired)
        let asked_at = now - Duration::seconds(120);
        let ev_q_exp = sample_event(
            EVENT_QUESTION_EXPIRED,
            json!({ "entity_id": Uuid::new_v4().to_string() }),
            6,
            now,
        );
        let obs_wait = build_human_wait_observation(&ev_q_exp, proj, Some(task), asked_at)
            .expect("question wait obs");
        assert_eq!(obs_wait.kind, ObservationKind::HumanWait);
        assert_eq!(obs_wait.wait_kind.as_deref(), Some("question"));
        assert_eq!(obs_wait.outcome.as_deref(), Some("expired"));
        assert_eq!(obs_wait.error_code.as_deref(), Some("human_wait_expired"));
        assert_eq!(obs_wait.active_duration_ms, Some(120_000));

        // 5b. HumanWait for task_acceptance approval
        let ev_appr_ok = sample_event(
            EVENT_APPROVAL_APPROVED,
            json!({ "entity_id": Uuid::new_v4().to_string(), "kind": "task_acceptance" }),
            7,
            now,
        );
        let obs_appr = build_human_wait_observation(&ev_appr_ok, proj, Some(task), asked_at)
            .expect("approval wait obs");
        assert_eq!(obs_appr.wait_kind.as_deref(), Some("task_acceptance"));
        assert_eq!(obs_appr.outcome.as_deref(), Some("approved"));
        assert_eq!(obs_appr.error_code, None);

        // 5c. Approval kind=tool_call MUST be excluded
        let ev_tool_appr = sample_event(
            EVENT_APPROVAL_APPROVED,
            json!({ "entity_id": Uuid::new_v4().to_string(), "kind": "tool_call" }),
            8,
            now,
        );
        assert!(wait_lookup_spec(&ev_tool_appr).is_none());
        assert!(build_human_wait_observation(&ev_tool_appr, proj, Some(task), asked_at).is_none());

        // Negative wait duration MUST be ignored
        assert!(
            build_human_wait_observation(&ev_q_exp, proj, Some(task), now + Duration::seconds(10))
                .is_none()
        );
        assert_eq!(CooMetricsProjection.name(), COO_METRICS_PROJECTION_NAME);
    }
}
