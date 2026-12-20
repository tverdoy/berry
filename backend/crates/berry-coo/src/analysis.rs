//! Ретроспективный цикл Engineering Ops: per-project анализ (`run_project_analysis`),
//! финализация по завершению хода (`finalize_analysis_by_turn`), веерное планирование
//! (`fanout_coo_analyses`) и обработчики `berry-worker` (`CooAnalyzeFanoutHandler`,
//! `CooAnalyzeProjectHandler`, `register_coo_handlers`).

use std::collections::BTreeMap;
use std::str::FromStr;
use std::sync::Arc;
use std::time::Instant;

use async_trait::async_trait;
use berry_agent::{
    ASSISTANT_MODE_COORDINATOR, AgentSession, EVENT_AGENT_SESSION_CREATED,
    MODEL_NOT_CONFIGURED_CODE, SESSION_ACTIVE, SESSION_KIND_ROLE, TurnRuntimeHooks, send_message,
};
use berry_core::{Actor, AppError, Result, Settings, redact_str};
use berry_events::{PublishInput, publish_event};
use berry_observability::{metrics, record_span};
use berry_office::{ROLE_COO, role_aliases_for_chain};
use berry_worker::{DEFAULT_QUEUE, EnqueueInput, JobContext, JobHandler, WorkerRegistry, enqueue};
use chrono::{DateTime, Utc};
use serde_json::{Value, json};
use sqlx::{Connection, PgConnection};
use uuid::Uuid;

use crate::contracts::{
    ANALYSIS_FAILED, ANALYSIS_RUNNING, ANALYSIS_SUCCEEDED, AnalysisStatus, AnalysisTrigger,
    Consistency, EVENT_COO_ANALYSIS_FINISHED, EVENT_COO_ANALYSIS_STARTED, IMP_ACCEPTED,
    IMP_PROPOSED, IMP_REJECTED, TRIGGER_PERIODIC,
};
use crate::detection::{DetectionThresholds, detect_anomalies, detect_stuck};
use crate::findings::{RecordFindingInput, record_finding};
use crate::metrics::{MetricsQueryFilter, metrics_freshness, read_series, rolling_window};
use crate::models::{
    COO_ANALYSIS_COLUMNS, COO_FINDING_COLUMNS, CooAnalysis, CooAnalysisSummary, CooFinding,
    IMPROVEMENT_COLUMNS, Improvement, MetricSeries,
};
use crate::triage::check_pending_impacts;

/// Имя периодической задачи веерного запуска анализа по активным проектам.
pub const COO_ANALYZE_JOB: &str = "coo.analyze";
/// Имя per-project задачи анализа одного проекта.
pub const COO_ANALYZE_PROJECT_JOB: &str = "coo.analyze_project";
/// Название ролевой диагностической сессии Engineering Ops.
pub const COO_SESSION_TITLE: &str = "Анализ Engineering Ops";

/// Метка Prometheus для нового анализа проекта.
pub const RESULT_SUCCEEDED: &str = "succeeded";
/// Метка Prometheus для переиспользованного анализа в том же окне.
pub const RESULT_REUSED: &str = "reused";

const AGENT_SESSION_COLUMNS: &str = "id, workspace_id, project_id, title, status, kind, \
    assistant_mode, parent_session_id, parent_turn_id, role_key, task_id, step_id, \
    node_execution_id, created_by, last_stream_seq, created_at, updated_at";

/// Входные параметры запуска анализа одного проекта (`run_project_analysis`).
#[derive(Debug, Clone)]
pub struct RunAnalysisInput {
    pub workspace_id: Uuid,
    pub project_id: Uuid,
    pub trigger: AnalysisTrigger,
    pub window_start: Option<DateTime<Utc>>,
    pub window_end: Option<DateTime<Utc>>,
    pub now: Option<DateTime<Utc>>,
    pub actor: Option<Actor>,
}

impl RunAnalysisInput {
    /// Создаёт параметры запуска анализа проекта с дефолтным скользящим окном.
    pub fn new(workspace_id: Uuid, project_id: Uuid, trigger: AnalysisTrigger) -> Self {
        Self {
            workspace_id,
            project_id,
            trigger,
            window_start: None,
            window_end: None,
            now: None,
            actor: None,
        }
    }
}

/// Полный итог запуска анализа проекта Engineering Ops.
#[derive(Debug, Clone)]
pub struct AnalysisOutcome {
    pub analysis: CooAnalysis,
    pub findings: Vec<CooFinding>,
    pub created: bool,
    pub session_id: Option<Uuid>,
    pub turn_id: Option<Uuid>,
    pub blocked_by_lag: bool,
}

impl AnalysisOutcome {
    /// Преобразует итог анализа в ответный DTO `CooAnalysisSummary`.
    pub fn to_summary(&self) -> CooAnalysisSummary {
        CooAnalysisSummary {
            project_id: self.analysis.project_id,
            analysis_id: self.analysis.id,
            status: self.analysis.status,
            window_start: self.analysis.window_start,
            window_end: self.analysis.window_end,
            findings_count: self.analysis.findings_count,
            consistency: self.analysis.consistency.clone(),
            base_seq: self.analysis.base_seq,
            created: self.created,
            session_id: self.session_id,
            turn_id: self.turn_id,
            blocked_by_lag: self.blocked_by_lag,
        }
    }
}

/// Встроенные хуки резолвинга алиасов ролей (`coo` <-> `ops`) для `send_message`.
#[derive(Debug, Default, Clone, Copy)]
struct CooRoleAliasHooks;

#[async_trait]
impl TurnRuntimeHooks for CooRoleAliasHooks {
    fn role_aliases(&self, role_key: Option<&str>) -> (Option<String>, Vec<String>) {
        role_aliases_for_chain(role_key)
    }
}

/// Выполняет анализ одного проекта:
/// 1. Проверяет отложенные оценки эффекта внедрённых улучшений (`check_pending_impacts`).
/// 2. Открывает или переиспользует запись `CooAnalysis` для `(project_id, window_start, window_end)`.
/// 3. Запускает `detect_stuck` + `detect_anomalies` и фиксирует находки с учётом лага проекции.
/// 4. Запускает диагностическую сессию и ход роли `coo`/`ops` ТОЛЬКО при отсутствии блокировки
///    по лагу и наличии новых (или перезапущенных) находок.
pub async fn run_project_analysis(
    conn: &mut PgConnection,
    settings: &Settings,
    input: RunAnalysisInput,
    hooks: Option<&dyn TurnRuntimeHooks>,
) -> Result<AnalysisOutcome> {
    let moment = input.now.unwrap_or_else(Utc::now);
    let (default_start, default_end) = rolling_window(settings.coo_window_days, Some(moment));
    let window_start = input.window_start.unwrap_or(default_start);
    let window_end = input.window_end.unwrap_or(default_end);
    let span_started_at = Utc::now();
    let started_clock = Instant::now();

    // 1. Попутно проверяем замкнутый эффект уже внедрённых улучшений проекта.
    let _ = check_pending_impacts(conn, settings, Some(input.project_id), Some(moment)).await?;

    // 2. Открываем или переиспользуем запись анализа.
    let (mut analysis, created, restarted) = open_analysis(
        conn,
        input.workspace_id,
        input.project_id,
        window_start,
        window_end,
        input.trigger,
        moment,
        input.actor.as_ref(),
    )
    .await?;

    // 3. Детекция застреваний и аномалий.
    let thresholds = DetectionThresholds::from_settings(settings);
    let mut detections = detect_stuck(
        conn,
        settings,
        input.workspace_id,
        input.project_id,
        Some(moment),
        Some(&thresholds),
    )
    .await?;
    let anomalies = detect_anomalies(
        conn,
        settings,
        input.workspace_id,
        input.project_id,
        window_start,
        window_end,
        Some(moment),
        Some(&thresholds),
    )
    .await?;
    detections.extend(anomalies);

    // 4. Оценка лага проекции и запись находок.
    let freshness =
        metrics_freshness(conn, Some(input.workspace_id), Some(input.project_id)).await?;
    let consistency = if freshness.eventual {
        Consistency::Eventual
    } else {
        Consistency::Current
    };
    let lag_blocked = freshness.lag_events > settings.coo_max_lag_events;

    let mut fresh = Vec::new();
    for detection in detections {
        let kind_str = detection.kind.as_str();
        let sev_str = detection.severity.as_str();
        let mut rec_input =
            RecordFindingInput::new(input.workspace_id, input.project_id, analysis.id, detection);
        rec_input.consistency = consistency.as_str().to_string();
        rec_input.base_seq = Some(freshness.last_cursor.seq);
        rec_input.lag_events = Some(freshness.lag_events);
        rec_input.actor = input.actor.clone();

        let recorded = record_finding(conn, settings, rec_input).await?;
        if recorded.created {
            fresh.push(recorded.finding);
            metrics().inc_counter(
                "coo_findings_total",
                &[("kind", kind_str), ("severity", sev_str)],
            );
        }
    }

    let own = load_analysis_findings(conn, analysis.id).await?;
    let aggregates = read_series(
        conn,
        input.workspace_id,
        input.project_id,
        window_start,
        window_end,
        &MetricsQueryFilter::default(),
        Some(moment),
    )
    .await?;

    // 5. Запуск диагностического хода роли `coo`/`ops` только при отсутствии lag_blocked и наличии находок.
    let mut session_id: Option<Uuid> = None;
    let mut turn_id: Option<Uuid> = None;
    let has_findings_for_turn = !fresh.is_empty() || (restarted && !own.is_empty());

    if !lag_blocked && has_findings_for_turn {
        let recent_imps = recent_improvements_for_context(conn, input.project_id, moment).await?;
        let default_hooks = CooRoleAliasHooks;
        let effective_hooks: &dyn TurnRuntimeHooks = hooks.unwrap_or(&default_hooks);
        let (sid, tid) = start_coo_turn(
            conn,
            input.workspace_id,
            input.project_id,
            analysis.id,
            window_start,
            window_end,
            consistency,
            freshness.last_cursor.seq,
            freshness.lag_events,
            &aggregates,
            &own,
            &recent_imps,
            input.actor.as_ref(),
            effective_hooks,
        )
        .await?;
        session_id = sid;
        turn_id = tid;
    } else if lag_blocked && !fresh.is_empty() {
        tracing::warn!(
            project_id = %input.project_id,
            lag_events = freshness.lag_events,
            max_lag = settings.coo_max_lag_events,
            "coo.analysis.imp_blocked_by_lag"
        );
    }

    // 6. Сохранение состояния анализа: `running` если запущен ход, иначе `succeeded` + событие.
    let final_session_id = session_id.or(analysis.session_id);
    let final_turn_id = turn_id.or(analysis.turn_id);
    let findings_count = i32::try_from(own.len()).unwrap_or(i32::MAX);
    let (next_status, finished_at) = if turn_id.is_some() {
        (AnalysisStatus::Running, None)
    } else {
        (AnalysisStatus::Succeeded, Some(moment))
    };

    let update_sql = format!(
        "UPDATE coo_analyses \
         SET findings_count = $2, consistency = $3, base_seq = $4, session_id = $5, \
             turn_id = $6, status = $7, finished_at = $8, error_code = NULL \
         WHERE id = $1 \
         RETURNING {COO_ANALYSIS_COLUMNS}"
    );
    analysis = sqlx::query_as(&update_sql)
        .bind(analysis.id)
        .bind(findings_count)
        .bind(consistency.as_str())
        .bind(freshness.last_cursor.seq)
        .bind(final_session_id)
        .bind(final_turn_id)
        .bind(next_status.as_str())
        .bind(finished_at)
        .fetch_one(&mut *conn)
        .await?;

    if turn_id.is_none() {
        publish_analysis_finished(
            conn,
            &analysis,
            consistency.as_str(),
            Some(freshness.last_cursor.seq),
            input.actor.as_ref(),
        )
        .await?;
    }

    let result_label = if created {
        RESULT_SUCCEEDED
    } else {
        RESULT_REUSED
    };
    let duration_secs = started_clock.elapsed().as_secs_f64();
    metrics().inc_counter("coo_analyses_total", &[("result", result_label)]);
    metrics().observe_histogram("coo_analysis_duration_seconds", &[], duration_secs);
    record_span(
        "coo.analysis",
        span_started_at,
        "ok",
        json!({
            "project_id": input.project_id.to_string(),
            "analysis_id": analysis.id.to_string(),
            "trigger": input.trigger.as_str(),
            "findings_count": findings_count,
            "blocked_by_lag": lag_blocked,
        }),
    );

    Ok(AnalysisOutcome {
        analysis,
        findings: own,
        created,
        session_id,
        turn_id,
        blocked_by_lag: lag_blocked,
    })
}

/// Завершает асинхронный `CooAnalysis` (`running` -> `succeeded` | `failed`) по окончанию хода LLM.
pub async fn finalize_analysis_by_turn(
    conn: &mut PgConnection,
    turn_id: Uuid,
    succeeded: bool,
    error_code: Option<&str>,
    now: Option<DateTime<Utc>>,
) -> Result<Option<CooAnalysis>> {
    let lock_sql = format!(
        "SELECT {COO_ANALYSIS_COLUMNS} \
         FROM coo_analyses \
         WHERE turn_id = $1 AND status = $2 \
         FOR UPDATE"
    );
    let existing: Option<CooAnalysis> = sqlx::query_as(&lock_sql)
        .bind(turn_id)
        .bind(ANALYSIS_RUNNING)
        .fetch_optional(&mut *conn)
        .await?;

    let Some(analysis) = existing else {
        return Ok(None);
    };

    let moment = now.unwrap_or_else(Utc::now);
    let next_status = if succeeded {
        ANALYSIS_SUCCEEDED
    } else {
        ANALYSIS_FAILED
    };
    let final_error_code = if succeeded {
        None
    } else {
        Some(error_code.unwrap_or("turn_failed"))
    };

    let update_sql = format!(
        "UPDATE coo_analyses \
         SET status = $2, error_code = $3, finished_at = $4 \
         WHERE id = $1 \
         RETURNING {COO_ANALYSIS_COLUMNS}"
    );
    let updated: CooAnalysis = sqlx::query_as(&update_sql)
        .bind(analysis.id)
        .bind(next_status)
        .bind(final_error_code)
        .bind(moment)
        .fetch_one(&mut *conn)
        .await?;

    let consistency = updated
        .consistency
        .as_deref()
        .unwrap_or(Consistency::Current.as_str());
    publish_analysis_finished(conn, &updated, consistency, updated.base_seq, None).await?;

    Ok(Some(updated))
}

/// Ставит отдельные фоновые задачи `coo.analyze_project` по каждому активному проекту окна.
pub async fn fanout_coo_analyses(
    conn: &mut PgConnection,
    settings: &Settings,
    now: Option<DateTime<Utc>>,
) -> Result<usize> {
    let moment = now.unwrap_or_else(Utc::now);
    let (window_start, _) = rolling_window(settings.coo_window_days, Some(moment));
    let candidates = candidate_projects(conn, window_start).await?;

    for &(workspace_id, project_id) in &candidates {
        let job = EnqueueInput::new(COO_ANALYZE_PROJECT_JOB)
            .with_queue(DEFAULT_QUEUE)
            .with_workspace_id(workspace_id)
            .with_payload(json!({
                "workspace_id": workspace_id.to_string(),
                "project_id": project_id.to_string(),
                "trigger": TRIGGER_PERIODIC,
            }));
        let _ = enqueue(conn, &job).await?;
    }

    Ok(candidates.len())
}

async fn candidate_projects(
    conn: &mut PgConnection,
    window_start: DateTime<Utc>,
) -> Result<Vec<(Uuid, Uuid)>> {
    let task_rows: Vec<(Uuid, Uuid)> = sqlx::query_as(
        "SELECT DISTINCT workspace_id, project_id \
         FROM tasks \
         WHERE updated_at >= $1",
    )
    .bind(window_start)
    .fetch_all(&mut *conn)
    .await?;

    let run_rows: Vec<(Uuid, Uuid)> = sqlx::query_as(
        "SELECT DISTINCT workspace_id, project_id \
         FROM execution_runs \
         WHERE started_at >= $1",
    )
    .bind(window_start)
    .fetch_all(&mut *conn)
    .await?;

    let mut projects: BTreeMap<Uuid, Uuid> = BTreeMap::new();
    for (ws_id, proj_id) in task_rows.into_iter().chain(run_rows) {
        projects.entry(proj_id).or_insert(ws_id);
    }
    Ok(projects
        .into_iter()
        .map(|(proj_id, ws_id)| (ws_id, proj_id))
        .collect())
}

#[allow(clippy::too_many_arguments)]
async fn open_analysis(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    window_start: DateTime<Utc>,
    window_end: DateTime<Utc>,
    trigger: AnalysisTrigger,
    moment: DateTime<Utc>,
    actor: Option<&Actor>,
) -> Result<(CooAnalysis, bool, bool)> {
    let select_sql = format!(
        "SELECT {COO_ANALYSIS_COLUMNS} \
         FROM coo_analyses \
         WHERE project_id = $1 AND window_start = $2 AND window_end = $3 \
         LIMIT 1"
    );
    let existing: Option<CooAnalysis> = sqlx::query_as(&select_sql)
        .bind(project_id)
        .bind(window_start)
        .bind(window_end)
        .fetch_optional(&mut *conn)
        .await?;

    if let Some(row) = existing {
        if row.status == AnalysisStatus::Failed {
            let restart_sql = format!(
                "UPDATE coo_analyses \
                 SET status = $2, error_code = NULL, finished_at = NULL \
                 WHERE id = $1 \
                 RETURNING {COO_ANALYSIS_COLUMNS}"
            );
            let restarted_row: CooAnalysis = sqlx::query_as(&restart_sql)
                .bind(row.id)
                .bind(ANALYSIS_RUNNING)
                .fetch_one(&mut *conn)
                .await?;
            return Ok((restarted_row, false, true));
        }
        return Ok((row, false, false));
    }

    let id = Uuid::new_v4();
    let insert_sql = format!(
        "INSERT INTO coo_analyses ( \
            id, workspace_id, project_id, window_start, window_end, status, \
            findings_count, trigger, started_at \
         ) \
         VALUES ($1, $2, $3, $4, $5, $6, 0, $7, $8) \
         RETURNING {COO_ANALYSIS_COLUMNS}"
    );

    let mut sp = conn.begin().await?;
    let inserted: std::result::Result<CooAnalysis, sqlx::Error> = sqlx::query_as(&insert_sql)
        .bind(id)
        .bind(workspace_id)
        .bind(project_id)
        .bind(window_start)
        .bind(window_end)
        .bind(ANALYSIS_RUNNING)
        .bind(trigger.as_str())
        .bind(moment)
        .fetch_one(&mut *sp)
        .await;

    let analysis = match inserted {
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
            if is_unique
                && let Some(current) = sqlx::query_as(&select_sql)
                    .bind(project_id)
                    .bind(window_start)
                    .bind(window_end)
                    .fetch_optional(&mut *conn)
                    .await?
            {
                return Ok((current, false, false));
            }
            return Err(AppError::from(err));
        }
    };

    let mut ev = PublishInput::new(
        EVENT_COO_ANALYSIS_STARTED,
        format!("coo_analysis:{}:started", analysis.id),
        json!({
            "entity_type": "coo_analysis",
            "entity_id": analysis.id.to_string(),
            "workspace_id": workspace_id.to_string(),
            "project_id": project_id.to_string(),
            "window_start": window_start.to_rfc3339(),
            "window_end": window_end.to_rfc3339(),
            "trigger": trigger.as_str(),
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id(project_id);
    if let Some(a) = actor {
        ev = ev.with_actor(a.clone());
    }
    let _ = publish_event(conn, &ev).await?;

    Ok((analysis, true, false))
}

async fn publish_analysis_finished(
    conn: &mut PgConnection,
    analysis: &CooAnalysis,
    consistency: &str,
    base_seq: Option<i64>,
    actor: Option<&Actor>,
) -> Result<()> {
    let mut ev = PublishInput::new(
        EVENT_COO_ANALYSIS_FINISHED,
        format!("coo_analysis:{}:finished:{}", analysis.id, analysis.status),
        json!({
            "entity_type": "coo_analysis",
            "entity_id": analysis.id.to_string(),
            "workspace_id": analysis.workspace_id.to_string(),
            "project_id": analysis.project_id.to_string(),
            "window_start": analysis.window_start.to_rfc3339(),
            "window_end": analysis.window_end.to_rfc3339(),
            "status": analysis.status.as_str(),
            "trigger": analysis.trigger.as_str(),
            "findings_count": analysis.findings_count,
            "consistency": consistency,
            "base_seq": base_seq,
        }),
    )
    .with_workspace_id(analysis.workspace_id)
    .with_project_id(analysis.project_id);
    if let Some(a) = actor {
        ev = ev.with_actor(a.clone());
    }
    let _ = publish_event(conn, &ev).await?;
    Ok(())
}

async fn load_analysis_findings(
    conn: &mut PgConnection,
    analysis_id: Uuid,
) -> Result<Vec<CooFinding>> {
    let sql = format!(
        "SELECT {COO_FINDING_COLUMNS} \
         FROM coo_findings \
         WHERE analysis_id = $1 \
         ORDER BY detected_at ASC, id ASC"
    );
    let rows: Vec<CooFinding> = sqlx::query_as(&sql)
        .bind(analysis_id)
        .fetch_all(&mut *conn)
        .await?;
    Ok(rows)
}

async fn recent_improvements_for_context(
    conn: &mut PgConnection,
    project_id: Uuid,
    now: DateTime<Utc>,
) -> Result<Vec<Improvement>> {
    let statuses = vec![
        IMP_PROPOSED.to_string(),
        IMP_ACCEPTED.to_string(),
        IMP_REJECTED.to_string(),
    ];
    let sql = format!(
        "SELECT {IMPROVEMENT_COLUMNS} \
         FROM improvements \
         WHERE project_id = $1 AND status = ANY($2) \
         ORDER BY created_at DESC \
         LIMIT 20"
    );
    let rows: Vec<Improvement> = sqlx::query_as(&sql)
        .bind(project_id)
        .bind(statuses)
        .fetch_all(&mut *conn)
        .await?;
    Ok(rows
        .into_iter()
        .filter(|row| row.status.is_open() || row.cooldown_until.is_some_and(|until| until > now))
        .collect())
}

async fn create_coo_session(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    actor: Option<&Actor>,
) -> Result<AgentSession> {
    let id = Uuid::new_v4();
    let now = Utc::now();
    let sql = format!(
        "INSERT INTO agent_sessions ( \
            id, workspace_id, project_id, title, status, kind, assistant_mode, \
            role_key, task_id, step_id, last_stream_seq, created_at, updated_at \
         ) \
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, NULL, NULL, 0, $9, $9) \
         RETURNING {AGENT_SESSION_COLUMNS}"
    );
    let agent_session: AgentSession = sqlx::query_as(&sql)
        .bind(id)
        .bind(workspace_id)
        .bind(project_id)
        .bind(COO_SESSION_TITLE)
        .bind(SESSION_ACTIVE)
        .bind(SESSION_KIND_ROLE)
        .bind(ASSISTANT_MODE_COORDINATOR)
        .bind(ROLE_COO)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    let mut ev = PublishInput::new(
        EVENT_AGENT_SESSION_CREATED,
        format!("agent_session:{}:created", agent_session.id),
        json!({
            "entity_type": "agent_session",
            "entity_id": agent_session.id.to_string(),
            "project_id": project_id.to_string(),
            "title_length": COO_SESSION_TITLE.chars().count(),
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id(project_id);
    if let Some(a) = actor {
        ev = ev.with_actor(a.clone());
    }
    let _ = publish_event(conn, &ev).await?;

    Ok(agent_session)
}

#[allow(clippy::too_many_arguments)]
async fn start_coo_turn(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    analysis_id: Uuid,
    window_start: DateTime<Utc>,
    window_end: DateTime<Utc>,
    consistency: Consistency,
    base_seq: i64,
    lag_events: i64,
    aggregates: &[MetricSeries],
    findings: &[CooFinding],
    recent_improvements: &[Improvement],
    actor: Option<&Actor>,
    hooks: &dyn TurnRuntimeHooks,
) -> Result<(Option<Uuid>, Option<Uuid>)> {
    if findings.is_empty() {
        return Ok((None, None));
    }
    let agent_session = create_coo_session(conn, workspace_id, project_id, actor).await?;
    let content = build_analysis_context(
        project_id,
        Some(analysis_id),
        window_start,
        window_end,
        consistency,
        base_seq,
        lag_events,
        aggregates,
        findings,
        recent_improvements,
    );

    match send_message(conn, &agent_session, &content, None, Some(hooks)).await {
        Ok(sent) => Ok((Some(agent_session.id), Some(sent.turn.id))),
        Err(err) if err.code == MODEL_NOT_CONFIGURED_CODE => {
            tracing::warn!(
                project_id = %project_id,
                "coo.analysis.model_not_configured"
            );
            Ok((Some(agent_session.id), None))
        }
        Err(err) => Err(err),
    }
}

fn fmt_opt_f64(value: Option<f64>) -> String {
    match value {
        Some(v) => format!("{v:.6}"),
        None => "-".to_string(),
    }
}

fn truncate_chars(text: &str, max_chars: usize) -> String {
    text.chars().take(max_chars).collect()
}

/// Строит контекст диагностического хода роли `coo`/`ops` с редакцией секретов и историей
/// открытых/отклонённых IMP (защита от дублирования в период cooldown).
#[allow(clippy::too_many_arguments)]
pub fn build_analysis_context(
    project_id: Uuid,
    analysis_id: Option<Uuid>,
    window_start: DateTime<Utc>,
    window_end: DateTime<Utc>,
    consistency: Consistency,
    base_seq: i64,
    lag_events: i64,
    aggregates: &[MetricSeries],
    findings: &[CooFinding],
    recent_improvements: &[Improvement],
) -> String {
    let mut lines = vec![format!(
        "Анализ Engineering Ops (COO) по проекту {project_id}."
    )];
    if let Some(aid) = analysis_id {
        lines.push(format!("analysis_id={aid}"));
    }
    lines.push(format!(
        "Окно: {} — {}.",
        window_start.to_rfc3339(),
        window_end.to_rfc3339()
    ));
    lines.push(format!(
        "Проекция метрик: consistency={}, base_seq={base_seq}, lag_events={lag_events}.",
        consistency.as_str()
    ));
    lines.push(String::new());
    lines.push(
        "Агрегаты метрик окна (metric_key, dimension, count, sum, mean, p50, p90):".to_string(),
    );

    if aggregates.is_empty() {
        lines.push("- нет данных".to_string());
    } else {
        for item in aggregates {
            let dim = if item.dimension.is_empty() {
                "-"
            } else {
                item.dimension.as_str()
            };
            lines.push(format!(
                "- {} | {} | count={} | sum={} | mean={} | p50={} | p90={}",
                item.metric_key,
                dim,
                item.count,
                fmt_opt_f64(Some(item.sum_value)),
                fmt_opt_f64(item.mean),
                fmt_opt_f64(item.p50),
                fmt_opt_f64(item.p90),
            ));
        }
    }

    lines.push(String::new());
    lines.push(format!("Находки ({}):", findings.len()));
    if findings.is_empty() {
        lines.push("- нет".to_string());
    } else {
        for f in findings {
            lines.push(format!(
                "- finding_id={} | kind={} | severity={} | subject_type={} | subject_id={} | \
                 dimension={} | metric_key={} | observed={} | baseline={} | threshold={} | \
                 tentative={}",
                f.id,
                f.kind.as_str(),
                f.severity.as_str(),
                f.subject_type.as_str(),
                f.subject_id,
                f.dimension.as_deref().unwrap_or("-"),
                f.metric_key.as_deref().unwrap_or("-"),
                fmt_opt_f64(f.observed_value),
                fmt_opt_f64(f.baseline_value),
                fmt_opt_f64(f.threshold),
                f.tentative,
            ));
        }
    }

    if !recent_improvements.is_empty() {
        lines.push(String::new());
        lines.push(
            "Открытые и недавно отклонённые предложения (НЕ дублируй в период cooldown):"
                .to_string(),
        );
        for imp in recent_improvements {
            let safe_title = truncate_chars(&redact_str(&imp.title), 120);
            let safe_comment = match imp.decision_comment.as_deref() {
                Some(c) if !c.is_empty() => truncate_chars(&redact_str(c), 200),
                _ => "-".to_string(),
            };
            lines.push(format!(
                "- imp_id={} | status={} | dedup_key={} | title={} | comment={}",
                imp.id,
                imp.status.as_str(),
                imp.dedup_key.as_deref().unwrap_or("-"),
                safe_title,
                safe_comment,
            ));
        }
    }

    lines.push(String::new());
    lines.push(
        "Используй диагностические тулзы (coo_query_metrics, coo_list_incident_samples, \
         coo_list_improvements, coo_read_profile_config, coo_read_workflow_plan), \
         затем оформи доказательное предложение через imp_create с analysis_id, category, \
         proposed_change и finding_ids этого анализа."
            .to_string(),
    );
    lines.join("\n")
}

// --- Обработчики фоновых задач `berry-worker` ---

fn parse_uuid_field(payload: &Value, key: &str) -> Option<Uuid> {
    payload
        .get(key)
        .and_then(Value::as_str)
        .map(str::trim)
        .and_then(|s| Uuid::parse_str(s).ok())
}

/// Обработчик периодической задачи `coo.analyze`: ставит per-project задачи `coo.analyze_project`.
#[derive(Debug, Default, Clone, Copy)]
pub struct CooAnalyzeFanoutHandler;

#[async_trait]
impl JobHandler for CooAnalyzeFanoutHandler {
    async fn handle(&self, ctx: JobContext) -> Result<()> {
        let mut tx = ctx.db.pool().begin().await?;
        let enqueued = fanout_coo_analyses(&mut tx, &ctx.settings, None).await?;
        tx.commit().await?;
        tracing::info!(enqueued_projects = enqueued, "coo.analyze_fanout");
        Ok(())
    }
}

/// Обработчик per-project задачи `coo.analyze_project`: выполняет анализ одного проекта.
#[derive(Clone, Default)]
pub struct CooAnalyzeProjectHandler {
    hooks: Option<Arc<dyn TurnRuntimeHooks>>,
}

impl CooAnalyzeProjectHandler {
    /// Создаёт обработчик анализа проекта с опциональными хуками агентного рантайма.
    pub fn new(hooks: Option<Arc<dyn TurnRuntimeHooks>>) -> Self {
        Self { hooks }
    }
}

#[async_trait]
impl JobHandler for CooAnalyzeProjectHandler {
    async fn handle(&self, ctx: JobContext) -> Result<()> {
        let Some(workspace_id) = parse_uuid_field(&ctx.job.payload, "workspace_id") else {
            tracing::warn!(job_id = %ctx.job.id, "coo.analyze_project missing workspace_id");
            return Ok(());
        };
        let Some(project_id) = parse_uuid_field(&ctx.job.payload, "project_id") else {
            tracing::warn!(job_id = %ctx.job.id, "coo.analyze_project missing project_id");
            return Ok(());
        };
        let trigger = ctx
            .job
            .payload
            .get("trigger")
            .and_then(Value::as_str)
            .and_then(|raw| AnalysisTrigger::from_str(raw).ok())
            .unwrap_or(AnalysisTrigger::Periodic);

        let mut tx = ctx.db.pool().begin().await?;
        let outcome = run_project_analysis(
            &mut tx,
            &ctx.settings,
            RunAnalysisInput::new(workspace_id, project_id, trigger),
            self.hooks.as_deref(),
        )
        .await?;
        tx.commit().await?;

        tracing::info!(
            project_id = %project_id,
            analysis_id = %outcome.analysis.id,
            status = outcome.analysis.status.as_str(),
            findings_count = outcome.analysis.findings_count,
            blocked_by_lag = outcome.blocked_by_lag,
            "coo.analyze_project_completed"
        );
        Ok(())
    }
}

/// Регистрирует обработчики фоновых задач Engineering Ops (`coo.analyze`, `coo.analyze_project`)
/// в `berry_worker::WorkerRegistry`.
pub fn register_coo_handlers(
    registry: &mut WorkerRegistry,
    hooks: Option<Arc<dyn TurnRuntimeHooks>>,
) {
    registry
        .register_handler(COO_ANALYZE_JOB, Arc::new(CooAnalyzeFanoutHandler))
        .register_handler(
            COO_ANALYZE_PROJECT_JOB,
            Arc::new(CooAnalyzeProjectHandler::new(hooks)),
        );
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::contracts::{FindingKind, FindingSeverity, FindingStatus, ImpStatus, SubjectType};

    #[test]
    fn build_analysis_context_redacts_secrets_and_includes_cooldown_history() {
        let now = Utc::now();
        let proj = Uuid::new_v4();
        let analysis_id = Uuid::new_v4();
        let finding = CooFinding {
            id: Uuid::new_v4(),
            workspace_id: Uuid::new_v4(),
            project_id: proj,
            analysis_id,
            kind: FindingKind::FailureCluster,
            severity: FindingSeverity::Critical,
            status: FindingStatus::Open,
            subject_type: SubjectType::Project,
            subject_id: proj.to_string(),
            task_id: None,
            run_id: None,
            metric_key: Some("failure_reason".to_string()),
            dimension: Some("provider_timeout".to_string()),
            observed_value: Some(0.6),
            baseline_value: None,
            threshold: Some(0.4),
            evidence: json!({}),
            tentative: false,
            detected_at: now,
        };
        let rejected_imp = Improvement {
            id: Uuid::new_v4(),
            workspace_id: finding.workspace_id,
            project_id: proj,
            title: "Использовать ключ sk-123456789012345678901234567890".to_string(),
            summary: "s".to_string(),
            problem: "p".to_string(),
            category: Some("model".to_string()),
            proposed_change: None,
            dedup_key: Some("model:failure_cluster:failure_reason:provider_timeout".to_string()),
            cooldown_until: Some(now + chrono::Duration::days(10)),
            metric_snapshot_before: None,
            metric_snapshot_after: None,
            impact_status: None,
            impact_checked_at: None,
            status: ImpStatus::Rejected,
            severity: FindingSeverity::Critical,
            finding_ids: vec![finding.id.to_string()],
            evidence: json!({}),
            task_id: None,
            result_task_id: None,
            created_by_session_id: None,
            created_by_user_id: None,
            decided_by: None,
            decided_at: Some(now),
            decision_comment: Some(
                "Токен ghp_abcdefghijklmnopqrstuvwxyz123456 не нужен".to_string(),
            ),
            created_at: now,
            updated_at: now,
        };

        let ctx = build_analysis_context(
            proj,
            Some(analysis_id),
            now - chrono::Duration::days(7),
            now,
            Consistency::Current,
            42,
            0,
            &[],
            &[finding],
            &[rejected_imp],
        );

        assert!(ctx.contains(&analysis_id.to_string()));
        assert!(ctx.contains("provider_timeout"));
        assert!(!ctx.contains("sk-123456789012345678901234567890"));
        assert!(!ctx.contains("ghp_abcdefghijklmnopqrstuvwxyz123456"));
        assert!(ctx.contains("imp_create"));
    }

    #[test]
    fn register_coo_handlers_registers_fanout_and_project_jobs() {
        let mut registry = WorkerRegistry::new();
        register_coo_handlers(&mut registry, None);
        assert!(registry.get_handler(COO_ANALYZE_JOB).is_some());
        assert!(registry.get_handler(COO_ANALYZE_PROJECT_JOB).is_some());
    }
}
