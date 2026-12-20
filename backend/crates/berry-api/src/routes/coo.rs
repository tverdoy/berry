//! Маршруты Engineering Ops (COO): метрики с 1-го дня, здоровье доски, находки и ручной анализ.

use axum::extract::State;
use axum::routing::{get, post};
use axum::{Json, Router};
use berry_coo::{
    AnalysisTrigger, BoardHealthReport, CooAnalysisSummary, CooFinding, CooMetricsResponse,
    FindingKind, FindingListFilter, FindingSeverity, FindingStatus, MAX_WINDOW_DAYS,
    MetricsQueryFilter, RunAnalysisInput, get_project_board_health, get_project_metrics,
    list_project_findings, run_project_analysis,
};
use berry_core::AppError;
use berry_identity::{Action, policy::authorize, resolve_project_workspace_id};
use chrono::{DateTime, Utc};
use http::HeaderMap;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use uuid::Uuid;

use crate::extractors::{
    ApiPath, ApiQuery, ApiResult, Authenticated, require_csrf, with_actor_context,
};
use crate::state::AppState;

/// Подроутер `/projects/{project_id}/coo/*`.
pub fn router() -> Router<AppState> {
    let base = "/projects/{project_id}/coo";
    Router::new()
        .route(&format!("{base}/metrics"), get(project_coo_metrics_handler))
        .route(&format!("{base}/health"), get(project_coo_health_handler))
        .route(
            &format!("{base}/findings"),
            get(project_coo_findings_handler),
        )
        .route(
            &format!("{base}/analysis"),
            post(run_project_coo_analysis_handler),
        )
}

#[derive(Debug, Deserialize)]
struct CooMetricsQuery {
    #[serde(default)]
    days: Option<i64>,
    #[serde(default)]
    metric_key: Option<String>,
    #[serde(default)]
    dimension: Option<String>,
    #[serde(default)]
    role_key: Option<String>,
    #[serde(default)]
    node_key: Option<String>,
    #[serde(default)]
    model_id: Option<String>,
    #[serde(default)]
    error_code: Option<String>,
}

#[derive(Debug, Deserialize)]
struct CooFindingsQuery {
    #[serde(default)]
    kind: Option<String>,
    #[serde(default)]
    severity: Option<String>,
    #[serde(default)]
    status: Option<String>,
    #[serde(default)]
    limit: Option<i64>,
    #[serde(default)]
    offset: Option<i64>,
}

#[derive(Debug, Serialize)]
struct CooFindingResponse {
    id: Uuid,
    kind: String,
    severity: String,
    status: String,
    subject_type: String,
    subject_id: String,
    task_id: Option<Uuid>,
    run_id: Option<Uuid>,
    metric_key: Option<String>,
    dimension: Option<String>,
    observed_value: Option<f64>,
    baseline_value: Option<f64>,
    threshold: Option<f64>,
    evidence: Value,
    tentative: bool,
    detected_at: DateTime<Utc>,
}

impl From<CooFinding> for CooFindingResponse {
    fn from(f: CooFinding) -> Self {
        Self {
            id: f.id,
            kind: f.kind.as_str().to_string(),
            severity: f.severity.as_str().to_string(),
            status: f.status.as_str().to_string(),
            subject_type: f.subject_type.as_str().to_string(),
            subject_id: f.subject_id,
            task_id: f.task_id,
            run_id: f.run_id,
            metric_key: f.metric_key,
            dimension: f.dimension,
            observed_value: f.observed_value,
            baseline_value: f.baseline_value,
            threshold: f.threshold,
            evidence: f.evidence,
            tentative: f.tentative,
            detected_at: f.detected_at,
        }
    }
}

#[derive(Debug, Serialize)]
struct CooFindingsResponse {
    project_id: Uuid,
    findings: Vec<CooFindingResponse>,
}

async fn project_coo_metrics_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(project_id): ApiPath<Uuid>,
    ApiQuery(query): ApiQuery<CooMetricsQuery>,
) -> ApiResult<Json<CooMetricsResponse>> {
    if let Some(days) = query.days
        && !(1..=MAX_WINDOW_DAYS).contains(&days)
    {
        return Err(AppError::validation(format!(
            "days должен быть в диапазоне 1..={MAX_WINDOW_DAYS}"
        ))
        .into());
    }
    let filter = MetricsQueryFilter {
        metric_key: query.metric_key,
        dimension: query.dimension,
        role_key: query.role_key,
        node_key: query.node_key,
        model_id: query.model_id,
        error_code: query.error_code,
    };

    let resp = with_actor_context(&actor, None, async {
        let mut conn = state.db.pool().acquire().await?;
        let workspace_id = resolve_project_workspace_id(&mut conn, project_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::CooRead,
            Some(project_id),
        )
        .await?;
        get_project_metrics(
            &mut conn,
            &state.settings,
            workspace_id,
            project_id,
            query.days,
            &filter,
            None,
        )
        .await
    })
    .await?;

    Ok(Json(resp))
}

async fn project_coo_health_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(project_id): ApiPath<Uuid>,
) -> ApiResult<Json<BoardHealthReport>> {
    let report = with_actor_context(&actor, None, async {
        let mut conn = state.db.pool().acquire().await?;
        let workspace_id = resolve_project_workspace_id(&mut conn, project_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::CooRead,
            Some(project_id),
        )
        .await?;
        get_project_board_health(&mut conn, &state.settings, workspace_id, project_id, None).await
    })
    .await?;

    Ok(Json(report))
}

async fn project_coo_findings_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(project_id): ApiPath<Uuid>,
    ApiQuery(query): ApiQuery<CooFindingsQuery>,
) -> ApiResult<Json<CooFindingsResponse>> {
    let limit = query.limit.unwrap_or(100);
    let offset = query.offset.unwrap_or(0);
    if !(1..=500).contains(&limit) {
        return Err(AppError::validation("limit должен быть в диапазоне 1..=500").into());
    }
    if offset < 0 {
        return Err(AppError::validation("offset должен быть неотрицательным").into());
    }

    let kind: Option<FindingKind> = match query.kind.as_deref() {
        Some(raw) => Some(raw.parse()?),
        None => None,
    };
    let severity: Option<FindingSeverity> = match query.severity.as_deref() {
        Some(raw) => Some(raw.parse()?),
        None => None,
    };
    let status: Option<FindingStatus> = match query.status.as_deref() {
        Some(raw) => Some(raw.parse()?),
        None => None,
    };

    let filter = FindingListFilter {
        kind,
        severity,
        status,
        limit: Some(limit),
        offset: Some(offset),
    };

    let findings = with_actor_context(&actor, None, async {
        let mut conn = state.db.pool().acquire().await?;
        let workspace_id = resolve_project_workspace_id(&mut conn, project_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::CooRead,
            Some(project_id),
        )
        .await?;
        list_project_findings(&mut conn, workspace_id, project_id, &filter).await
    })
    .await?;

    Ok(Json(CooFindingsResponse {
        project_id,
        findings: findings.into_iter().map(CooFindingResponse::from).collect(),
    }))
}

async fn run_project_coo_analysis_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(project_id): ApiPath<Uuid>,
) -> ApiResult<Json<CooAnalysisSummary>> {
    require_csrf(&actor, &headers)?;
    let summary = with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let workspace_id = resolve_project_workspace_id(&mut tx, project_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            workspace_id,
            Action::CooRun,
            Some(project_id),
        )
        .await?;
        let outcome = run_project_analysis(
            &mut tx,
            &state.settings,
            RunAnalysisInput {
                workspace_id,
                project_id,
                trigger: AnalysisTrigger::Manual,
                window_start: None,
                window_end: None,
                now: None,
                actor: Some(actor.to_core_actor()),
            },
            None,
        )
        .await?;
        tx.commit().await?;
        Ok::<_, AppError>(CooAnalysisSummary {
            project_id,
            analysis_id: outcome.analysis.id,
            status: outcome.analysis.status,
            window_start: outcome.analysis.window_start,
            window_end: outcome.analysis.window_end,
            findings_count: outcome.analysis.findings_count,
            consistency: outcome.analysis.consistency,
            base_seq: outcome.analysis.base_seq,
            created: outcome.created,
            session_id: outcome.session_id,
            turn_id: outcome.turn_id,
            blocked_by_lag: outcome.blocked_by_lag,
        })
    })
    .await?;

    Ok(Json(summary))
}
