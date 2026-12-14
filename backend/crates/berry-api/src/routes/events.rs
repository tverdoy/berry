//! Маршруты журнала событий и единый push-fanout SSE (`/api/events*`).

use std::collections::HashSet;
use std::convert::Infallible;
use std::time::{Duration, Instant};

use axum::extract::{RawQuery, State};
use axum::response::sse::{Event as SseEvent, Sse};
use axum::response::{IntoResponse, Response};
use axum::routing::get;
use axum::{Json, Router};
use berry_core::{AppError, Result};
use berry_events::{
    DEFAULT_LIMIT, EventCursor, EventFilter, EventRecord, EventScope, FanoutMessage,
    NOTIFICATION_CREATED, SubscriberFilter, ZERO_CURSOR, global_head_cursor, is_cursor_expired,
    is_seq_expired, oldest_cursor, parse_ascii_int, read_entity_events, read_events,
    resolve_cursor_at_or_before_seq, resolve_cursor_by_seq,
};
use berry_identity::{build_event_scope_audited, refresh_event_scope_silent};
use berry_observability::metrics;
use chrono::{DateTime, Utc};
use http::header::{CACHE_CONTROL, HeaderName};
use http::{HeaderMap, HeaderValue};
use serde::Serialize;
use serde_json::{Value, json};
use tokio::sync::mpsc;
use tokio_stream::wrappers::ReceiverStream;
use uuid::Uuid;

use crate::extractors::{ApiPath, ApiQuery, ApiResult, Authenticated, with_actor_context};
use crate::middleware::HEAD_CURSOR_HEADER;
use crate::state::AppState;

const SSE_KEEPALIVE_INTERVAL: Duration = Duration::from_secs(15);
const SSE_AUTH_RECHECK_INTERVAL: Duration = Duration::from_secs(30);
const SSE_RETRY_MILLIS: u64 = 3000;

/// Подроутер `/events`.
pub fn router() -> Router<AppState> {
    Router::new()
        .route("/events/head", get(events_head_handler))
        .route("/events", get(list_events_handler))
        .route(
            "/events/entities/{entity_type}/{entity_id}",
            get(entity_history_handler),
        )
        .route("/events/stream", get(stream_events_handler))
}

#[derive(Debug, Serialize)]
struct EventResponse {
    id: Uuid,
    seq: i64,
    txid: u64,
    cursor: String,
    occurred_at: DateTime<Utc>,
    workspace_id: Option<Uuid>,
    project_id: Option<Uuid>,
    task_id: Option<Uuid>,
    actor_type: String,
    actor_id: Option<String>,
    #[serde(rename = "type")]
    event_type: String,
    schema_version: i32,
    correlation_id: String,
    payload: Value,
}

impl From<EventRecord> for EventResponse {
    fn from(event: EventRecord) -> Self {
        let cursor = event.cursor().format();
        Self {
            id: event.id,
            seq: event.seq,
            txid: event.txid,
            cursor,
            occurred_at: event.occurred_at,
            workspace_id: event.workspace_id,
            project_id: event.project_id,
            task_id: event.task_id,
            actor_type: event.actor_type,
            actor_id: event.actor_id,
            event_type: event.event_type,
            schema_version: event.schema_version,
            correlation_id: event.correlation_id,
            payload: event.payload,
        }
    }
}

#[derive(Debug, Serialize)]
struct HeadCursorResponse {
    head_cursor: String,
    txid: u64,
    seq: i64,
}

#[derive(Debug, serde::Deserialize)]
struct HeadQuery {
    #[serde(default)]
    workspace_id: Option<Uuid>,
    #[serde(default)]
    project_id: Option<Uuid>,
}

#[derive(Debug, serde::Deserialize)]
struct EntityHistoryQuery {
    #[serde(default)]
    workspace_id: Option<Uuid>,
}

#[derive(Debug, Default)]
struct ParsedEventsQuery {
    workspace_id: Option<Uuid>,
    project_id: Option<Uuid>,
    types: Vec<String>,
    since: Option<DateTime<Utc>>,
    until: Option<DateTime<Utc>>,
    after_cursor: Option<String>,
    after_seq: Option<i64>,
    limit: Option<i64>,
}

fn percent_decode(raw: &str) -> String {
    let bytes = raw.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        match bytes[i] {
            b'+' => {
                out.push(b' ');
                i += 1;
            }
            b'%' if i + 2 < bytes.len() => {
                let hi = (bytes[i + 1] as char).to_digit(16);
                let lo = (bytes[i + 2] as char).to_digit(16);
                if let (Some(h), Some(l)) = (hi, lo) {
                    out.push(((h << 4) | l) as u8);
                    i += 3;
                } else {
                    out.push(bytes[i]);
                    i += 1;
                }
            }
            b => {
                out.push(b);
                i += 1;
            }
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn parse_events_query(raw: Option<&str>) -> Result<ParsedEventsQuery> {
    let mut parsed = ParsedEventsQuery::default();
    let Some(qs) = raw else {
        return Ok(parsed);
    };
    for pair in qs.split('&').filter(|p| !p.is_empty()) {
        let (raw_k, raw_v) = match pair.split_once('=') {
            Some((k, v)) => (k, v),
            None => (pair, ""),
        };
        let key = percent_decode(raw_k);
        let val = percent_decode(raw_v);
        if val.is_empty() && key != "after_cursor" {
            continue;
        }
        match key.as_str() {
            "workspace_id" => {
                parsed.workspace_id = Some(
                    Uuid::parse_str(&val)
                        .map_err(|_| AppError::validation("Некорректный workspace_id"))?,
                );
            }
            "project_id" => {
                parsed.project_id = Some(
                    Uuid::parse_str(&val)
                        .map_err(|_| AppError::validation("Некорректный project_id"))?,
                );
            }
            "type" => {
                if !val.is_empty() {
                    parsed.types.push(val);
                }
            }
            "since" => {
                parsed.since = Some(
                    DateTime::parse_from_rfc3339(&val)
                        .map(|dt| dt.with_timezone(&Utc))
                        .map_err(|_| AppError::validation("Некорректный формат since (RFC3339)"))?,
                );
            }
            "until" => {
                parsed.until = Some(
                    DateTime::parse_from_rfc3339(&val)
                        .map(|dt| dt.with_timezone(&Utc))
                        .map_err(|_| AppError::validation("Некорректный формат until (RFC3339)"))?,
                );
            }
            "after_cursor" => {
                parsed.after_cursor = Some(val);
            }
            "after_seq" => {
                let seq = val
                    .parse::<i64>()
                    .map_err(|_| AppError::validation("Некорректный after_seq"))?;
                parsed.after_seq = Some(seq);
            }
            "limit" => {
                let lim = val
                    .parse::<i64>()
                    .map_err(|_| AppError::validation("Некорректный limit"))?;
                parsed.limit = Some(lim);
            }
            _ => {}
        }
    }
    Ok(parsed)
}

fn subscriber_filter_for(scope: &EventScope, types: &Option<HashSet<String>>) -> SubscriberFilter {
    SubscriberFilter {
        workspace_ids: Some(scope.workspace_ids.clone()),
        include_global: scope.includes_any_global(),
        types: types.clone(),
    }
}

fn event_matches_subscriber(
    event: &EventRecord,
    scope: &EventScope,
    types_set: &Option<HashSet<String>>,
    project_id: Option<Uuid>,
    user_id: Uuid,
) -> bool {
    if !scope.allows_event(event) {
        return false;
    }
    if let Some(allowed) = types_set
        && !allowed.contains(&event.event_type)
    {
        return false;
    }
    if event.event_type == NOTIFICATION_CREATED {
        let recipient = event.payload.get("user_id").and_then(Value::as_str);
        if recipient != Some(user_id.to_string().as_str()) {
            return false;
        }
    }
    if let Some(pid) = project_id {
        if event.project_id == Some(pid) {
            return true;
        }
        let pid_str = pid.to_string();
        if event.payload.get("project_id").and_then(Value::as_str) == Some(pid_str.as_str()) {
            return true;
        }
        if event.payload.get("entity_type").and_then(Value::as_str) == Some("project")
            && event.payload.get("entity_id").and_then(Value::as_str) == Some(pid_str.as_str())
        {
            return true;
        }
        return false;
    }
    true
}

enum StreamCursorInput {
    Latest,
    Composite(EventCursor),
    LegacySeq(i64),
}

fn parse_stream_cursor_inputs(
    headers: &HeaderMap,
    after_cursor: Option<&str>,
    after_seq: Option<i64>,
) -> Result<StreamCursorInput> {
    if let Some(last_event_id) = headers
        .get("last-event-id")
        .and_then(|v| v.to_str().ok())
        .filter(|s| !s.is_empty())
    {
        if let Some(composite) = EventCursor::parse(last_event_id) {
            return Ok(StreamCursorInput::Composite(composite));
        }
        if let Some(legacy_seq) = parse_ascii_int(last_event_id) {
            return Ok(StreamCursorInput::LegacySeq(legacy_seq));
        }
        // Некорректный не-ASCII Last-Event-ID безопасно игнорируется.
    }

    if let Some(raw_cursor) = after_cursor {
        let trimmed = raw_cursor.trim();
        if trimmed == "latest" {
            return Ok(StreamCursorInput::Latest);
        }
        let composite = EventCursor::parse(trimmed).ok_or_else(|| {
            AppError::validation(
                "Некорректный after_cursor: ожидается '<txid>:<seq>' в ASCII-цифрах или 'latest'",
            )
        })?;
        return Ok(StreamCursorInput::Composite(composite));
    }

    if let Some(seq) = after_seq {
        if seq < 0 {
            return Err(AppError::validation(
                "after_seq должен быть неотрицательным",
            ));
        }
        return Ok(StreamCursorInput::LegacySeq(seq));
    }

    Ok(StreamCursorInput::Composite(ZERO_CURSOR))
}

fn make_event_sse_frame(event: &EventRecord) -> Option<SseEvent> {
    let cursor_str = event.cursor().format();
    let ev_type = event.event_type.clone();
    let payload_json = serde_json::to_string(&EventResponse::from(event.clone())).ok()?;
    metrics().inc_counter("surface_stream_events_total", &[("event_type", &ev_type)]);
    Some(
        SseEvent::default()
            .id(cursor_str)
            .event(ev_type)
            .data(payload_json),
    )
}

async fn events_head_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiQuery(query): ApiQuery<HeadQuery>,
) -> ApiResult<Json<HeadCursorResponse>> {
    let head = with_actor_context(&actor, query.workspace_id, async {
        let mut conn = state.db.pool().acquire().await?;
        let _ = build_event_scope_audited(
            state.db.pool(),
            &mut conn,
            &actor,
            query.workspace_id,
            query.project_id,
        )
        .await?;
        drop(conn);
        global_head_cursor(state.db.pool()).await
    })
    .await?;

    Ok(Json(HeadCursorResponse {
        head_cursor: head.format(),
        txid: head.txid,
        seq: head.seq,
    }))
}

async fn list_events_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    RawQuery(raw_query): RawQuery,
) -> ApiResult<(HeaderMap, Json<Vec<EventResponse>>)> {
    let query = parse_events_query(raw_query.as_deref())?;
    let parsed_cursor = match query.after_cursor.as_deref() {
        Some(raw) => Some(EventCursor::parse(raw).ok_or_else(|| {
            AppError::validation("Некорректный after_cursor: ожидается '<txid>:<seq>'")
        })?),
        None => None,
    };

    let (head, events) = with_actor_context(&actor, query.workspace_id, async {
        let mut conn = state.db.pool().acquire().await?;
        let scope = build_event_scope_audited(
            state.db.pool(),
            &mut conn,
            &actor,
            query.workspace_id,
            query.project_id,
        )
        .await?;
        drop(conn);

        let head = global_head_cursor(state.db.pool()).await?;
        let filter = EventFilter {
            types: if query.types.is_empty() {
                None
            } else {
                Some(query.types)
            },
            since: query.since,
            until: query.until,
            after_cursor: parsed_cursor,
            after_seq: query.after_seq,
            project_id: query.project_id,
            limit: query.limit.or(Some(DEFAULT_LIMIT)),
            only_below_xmin: false,
        };
        let rows = read_events(state.db.pool(), &scope, &filter).await?;
        Ok::<_, AppError>((head, rows))
    })
    .await?;

    let mut resp_headers = HeaderMap::new();
    if let Ok(val) = HeaderValue::from_str(&head.format()) {
        resp_headers.insert(HeaderName::from_static(HEAD_CURSOR_HEADER), val);
    }

    Ok((
        resp_headers,
        Json(events.into_iter().map(EventResponse::from).collect()),
    ))
}

async fn entity_history_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath((entity_type, entity_id)): ApiPath<(String, String)>,
    ApiQuery(query): ApiQuery<EntityHistoryQuery>,
) -> ApiResult<Json<Vec<EventResponse>>> {
    let events = with_actor_context(&actor, query.workspace_id, async {
        let mut conn = state.db.pool().acquire().await?;
        let scope =
            build_event_scope_audited(state.db.pool(), &mut conn, &actor, query.workspace_id, None)
                .await?;
        drop(conn);
        read_entity_events(state.db.pool(), &scope, &entity_type, &entity_id, None).await
    })
    .await?;

    Ok(Json(events.into_iter().map(EventResponse::from).collect()))
}

async fn stream_events_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    RawQuery(raw_query): RawQuery,
) -> ApiResult<Response> {
    let query = parse_events_query(raw_query.as_deref())?;
    let cursor_input =
        parse_stream_cursor_inputs(&headers, query.after_cursor.as_deref(), query.after_seq)?;

    state.fanout.ensure_started().await?;

    let types_vec = if query.types.is_empty() {
        None
    } else {
        Some(query.types)
    };
    let types_set: Option<HashSet<String>> = types_vec
        .as_ref()
        .map(|list| list.iter().cloned().collect());

    let (initial_scope, head, oldest) = with_actor_context(&actor, query.workspace_id, async {
        let mut conn = state.db.pool().acquire().await?;
        let scope = build_event_scope_audited(
            state.db.pool(),
            &mut conn,
            &actor,
            query.workspace_id,
            query.project_id,
        )
        .await?;
        drop(conn);
        let head = global_head_cursor(state.db.pool()).await?;
        let oldest = oldest_cursor(state.db.pool()).await?;
        Ok::<_, AppError>((scope, head, oldest))
    })
    .await?;

    // Подписываемся на fanout ДО catch-up, чтобы не потерять события на стыке.
    let mut subscription = state
        .fanout
        .subscribe(subscriber_filter_for(&initial_scope, &types_set));

    let mut start_at_latest = false;
    let mut gap_payload: Option<Value> = None;
    let start_cursor = match cursor_input {
        StreamCursorInput::Latest => {
            start_at_latest = true;
            head
        }
        StreamCursorInput::Composite(cursor) => {
            if cursor > ZERO_CURSOR {
                if is_cursor_expired(cursor, oldest) {
                    let oldest_str = oldest.map(|c| c.format()).unwrap_or_default();
                    gap_payload = Some(json!({
                        "reason": "cursor_expired",
                        "oldest_cursor": oldest_str,
                        "head_cursor": head.format(),
                    }));
                    head
                } else if cursor > head {
                    gap_payload = Some(json!({
                        "reason": "cursor_ahead_of_head",
                        "head_cursor": head.format(),
                    }));
                    ZERO_CURSOR
                } else {
                    cursor
                }
            } else {
                ZERO_CURSOR
            }
        }
        StreamCursorInput::LegacySeq(seq) => {
            if seq <= 0 {
                ZERO_CURSOR
            } else if let Some(resolved) = resolve_cursor_by_seq(state.db.pool(), seq).await? {
                resolved
            } else if is_seq_expired(seq, oldest) {
                let oldest_str = oldest.map(|c| c.format()).unwrap_or_default();
                gap_payload = Some(json!({
                    "reason": "cursor_expired",
                    "oldest_cursor": oldest_str,
                    "head_cursor": head.format(),
                }));
                head
            } else if seq > head.seq {
                ZERO_CURSOR
            } else {
                resolve_cursor_at_or_before_seq(state.db.pool(), seq).await?
            }
        }
    };

    let (tx, rx) = mpsc::channel::<std::result::Result<SseEvent, Infallible>>(64);
    let workspace_id = query.workspace_id;
    let project_id = query.project_id;
    let pool = state.db.pool().clone();
    let fanout = state.fanout.clone();

    tokio::spawn(async move {
        let mut scope = initial_scope;
        let mut catchup_cursor = start_cursor;
        let mut emitted_keys: HashSet<(u64, i64)> = HashSet::new();
        let mut last_sent = Instant::now();
        let mut last_auth_check = Instant::now();

        // Немедленная директива retry: 3000 для сброса заголовков ответа через reverse-proxy.
        if tx
            .send(Ok(
                SseEvent::default().retry(Duration::from_millis(SSE_RETRY_MILLIS))
            ))
            .await
            .is_err()
        {
            return;
        }

        if let Some(gap) = gap_payload.as_ref() {
            if let Ok(data) = serde_json::to_string(gap) {
                if tx
                    .send(Ok(SseEvent::default().event("gap").data(data)))
                    .await
                    .is_err()
                {
                    return;
                }
                last_sent = Instant::now();
            }
        }

        // 1. Фаза catch-up (короткими запросами к пулу).
        if !start_at_latest && (gap_payload.is_none() || start_cursor == ZERO_CURSOR) {
            loop {
                let filter = EventFilter {
                    types: types_vec.clone(),
                    since: None,
                    until: None,
                    after_cursor: Some(catchup_cursor),
                    after_seq: None,
                    project_id,
                    limit: Some(DEFAULT_LIMIT),
                    only_below_xmin: false,
                };
                let batch = match read_events(&pool, &scope, &filter).await {
                    Ok(rows) => rows,
                    Err(err) => {
                        tracing::warn!(error = %err, "events.sse_catchup_error");
                        return;
                    }
                };
                if batch.is_empty() {
                    break;
                }
                let batch_len = batch.len() as i64;
                for event in batch {
                    let key = (event.txid, event.seq);
                    catchup_cursor = EventCursor::new(key.0, key.1);
                    emitted_keys.insert(key);
                    if let Some(frame) = make_event_sse_frame(&event) {
                        if tx.send(Ok(frame)).await.is_err() {
                            return;
                        }
                        last_sent = Instant::now();
                    }
                }
                if batch_len < DEFAULT_LIMIT {
                    break;
                }
                tokio::task::yield_now().await;
            }
        }

        // 2. Живая фаза поверх EventFanout (0 поллинга БД на вкладку).
        loop {
            let now = Instant::now();
            let keepalive_wait = SSE_KEEPALIVE_INTERVAL
                .checked_sub(now.saturating_duration_since(last_sent))
                .unwrap_or(Duration::from_millis(10));
            let auth_wait = SSE_AUTH_RECHECK_INTERVAL
                .checked_sub(now.saturating_duration_since(last_auth_check))
                .unwrap_or(Duration::from_millis(10));
            let wait_timeout = keepalive_wait.min(auth_wait).min(Duration::from_secs(1));

            let next_msg = tokio::select! {
                _ = tx.closed() => return,
                msg = subscription.recv() => Some(msg),
                _ = tokio::time::sleep(wait_timeout) => None,
            };

            if let Some(maybe_msg) = next_msg {
                let Some(msg) = maybe_msg else {
                    return;
                };
                match msg {
                    FanoutMessage::Gap { reason } => {
                        let data = json!({ "reason": reason }).to_string();
                        let _ = tx
                            .send(Ok(SseEvent::default().event("gap").data(data)))
                            .await;
                        return;
                    }
                    FanoutMessage::Revocation(_) => {
                        let refreshed = match pool.acquire().await {
                            Ok(mut conn) => refresh_event_scope_silent(
                                &mut conn,
                                &actor,
                                workspace_id,
                                project_id,
                            )
                            .await
                            .ok()
                            .flatten(),
                            Err(_) => None,
                        };
                        last_auth_check = Instant::now();
                        let Some(new_scope) = refreshed else {
                            return;
                        };
                        scope = new_scope;
                        fanout.update_subscription(
                            subscription.id(),
                            subscriber_filter_for(&scope, &types_set),
                        );
                        continue;
                    }
                    FanoutMessage::Event(ev) => {
                        let key = (ev.txid, ev.seq);
                        if emitted_keys.contains(&key) {
                            continue;
                        }
                        if start_at_latest && ev.cursor() <= start_cursor {
                            continue;
                        }
                        if !event_matches_subscriber(
                            &ev,
                            &scope,
                            &types_set,
                            project_id,
                            actor.user_id,
                        ) {
                            continue;
                        }
                        emitted_keys.insert(key);
                        if emitted_keys.len() > 2048 {
                            let safe_txid = fanout.safe_cursor().txid;
                            emitted_keys.retain(|&(txid, _)| txid >= safe_txid);
                        }
                        if let Some(frame) = make_event_sse_frame(&ev) {
                            if tx.send(Ok(frame)).await.is_err() {
                                return;
                            }
                            last_sent = Instant::now();
                        }
                        continue;
                    }
                }
            }

            let now = Instant::now();
            if now.saturating_duration_since(last_auth_check) >= SSE_AUTH_RECHECK_INTERVAL {
                let refreshed = match pool.acquire().await {
                    Ok(mut conn) => {
                        refresh_event_scope_silent(&mut conn, &actor, workspace_id, project_id)
                            .await
                            .ok()
                            .flatten()
                    }
                    Err(_) => None,
                };
                last_auth_check = now;
                let Some(new_scope) = refreshed else {
                    return;
                };
                scope = new_scope;
                fanout.update_subscription(
                    subscription.id(),
                    subscriber_filter_for(&scope, &types_set),
                );
            }

            if now.saturating_duration_since(last_sent) >= SSE_KEEPALIVE_INTERVAL {
                last_sent = now;
                if tx
                    .send(Ok(SseEvent::default().comment("keep-alive")))
                    .await
                    .is_err()
                {
                    return;
                }
            }
        }
    });

    let stream = ReceiverStream::new(rx);
    let mut response = Sse::new(stream).into_response();
    let headers_mut = response.headers_mut();
    headers_mut.insert(CACHE_CONTROL, HeaderValue::from_static("no-cache"));
    headers_mut.insert(
        HeaderName::from_static("x-accel-buffering"),
        HeaderValue::from_static("no"),
    );

    Ok(response)
}
