//! Диагностика запроса по `correlation_id`: логи, спаны и доменные события.

use std::collections::{BTreeSet, HashSet};

use axum::extract::State;
use axum::routing::get;
use axum::{Json, Router};
use berry_core::{LogEntry, recent_logs_for_correlation};
use berry_events::{EventScope, find_by_correlation_id};
use berry_identity::{Action, authorize_superadmin_resource};
use berry_observability::{SpanRecord, recent_spans_for_correlation};
use serde::Serialize;
use serde_json::{Value, json};
use uuid::Uuid;

use crate::extractors::{ApiPath, ApiResult, Authenticated, with_actor_context};
use crate::state::AppState;

/// Подроутер `/diagnostics`.
pub fn router() -> Router<AppState> {
    Router::new().route(
        "/diagnostics/{correlation_id}",
        get(get_diagnostics_handler),
    )
}

#[derive(Debug, Serialize)]
struct DiagnosticsResponse {
    correlation_id: String,
    trace_ids: Vec<String>,
    logs: Vec<LogEntry>,
    spans: Vec<SpanRecord>,
    events: Vec<Value>,
}

async fn get_diagnostics_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(correlation_id): ApiPath<String>,
) -> ApiResult<Json<DiagnosticsResponse>> {
    let events = with_actor_context(&actor, None, async {
        authorize_superadmin_resource(
            state.db.pool(),
            &actor,
            Action::DiagnosticsRead,
            "diagnostics",
            None,
        )
        .await?;

        let workspace_ids: Vec<Uuid> =
            sqlx::query_scalar("SELECT workspace_id FROM memberships WHERE user_id = $1")
                .bind(actor.user_id)
                .fetch_all(state.db.pool())
                .await?;

        let scope = EventScope {
            workspace_ids: workspace_ids.into_iter().collect::<HashSet<_>>(),
            include_all_global: true,
            ..EventScope::default()
        };
        find_by_correlation_id(state.db.pool(), &scope, &correlation_id, None).await
    })
    .await?;

    let logs = recent_logs_for_correlation(&correlation_id);
    let spans = recent_spans_for_correlation(&correlation_id);

    let mut trace_ids = BTreeSet::new();
    for span in &spans {
        if let Some(ref tid) = span.trace_id
            && !tid.is_empty()
        {
            trace_ids.insert(tid.clone());
        }
    }

    let serialized_events = events
        .into_iter()
        .map(|ev| {
            json!({
                "id": ev.id.to_string(),
                "seq": ev.seq,
                "occurred_at": ev.occurred_at.to_rfc3339(),
                "workspace_id": ev.workspace_id.map(|id| id.to_string()),
                "actor_type": ev.actor_type,
                "actor_id": ev.actor_id,
                "type": ev.event_type,
                "schema_version": ev.schema_version,
                "correlation_id": ev.correlation_id,
                "payload": ev.payload,
            })
        })
        .collect();

    Ok(Json(DiagnosticsResponse {
        correlation_id,
        trace_ids: trace_ids.into_iter().collect(),
        logs,
        spans,
        events: serialized_events,
    }))
}
