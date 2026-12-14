//! Поток событий сессии (`agent_stream_events`), проверка курсора, очистка и батчинг дельт (75мс).

use std::time::{Duration, Instant};

use async_trait::async_trait;
use berry_core::{AppError, Result};
use berry_worker::{JobContext, JobHandler};
use chrono::{DateTime, Utc};
use serde_json::{Map, Value, json};
use sqlx::{PgConnection, PgPool};
use uuid::Uuid;

use crate::models::{
    AgentSession, AgentStreamEvent, FINAL_TURN_STATUSES, STREAM_DELTA, STREAM_EVENT_TYPES,
};

/// Тип фоновой периодической задачи очистки устаревших событий потока сессии.
pub const CLEANUP_STREAM_JOB: &str = "agent.cleanup_stream";
/// Максимальный размер одного буфера батча потоковой дельты в символах.
pub const MAX_DELTA_BATCH_CHARS: usize = 4096;
/// Минимальное окно батчинга дельт в миллисекундах.
pub const MIN_DELTA_BATCH_MS: u64 = 10;

const STREAM_EVENT_COLUMNS: &str = "id, session_id, turn_id, seq, type, data, created_at";

/// Атомарно увеличивает `agent_sessions.last_stream_seq` и добавляет событие в `agent_stream_events`.
pub async fn append_stream_event(
    conn: &mut PgConnection,
    session_id: Uuid,
    turn_id: Uuid,
    event_type: &str,
    data: Value,
) -> Result<AgentStreamEvent> {
    if !STREAM_EVENT_TYPES.contains(&event_type) {
        return Err(AppError::validation(format!(
            "Недопустимый тип события потока: {event_type}"
        )));
    }

    let next_seq: Option<i64> = sqlx::query_scalar(
        "UPDATE agent_sessions \
         SET last_stream_seq = last_stream_seq + 1 \
         WHERE id = $1 \
         RETURNING last_stream_seq",
    )
    .bind(session_id)
    .fetch_optional(&mut *conn)
    .await?;

    let Some(seq) = next_seq else {
        return Err(AppError::not_found("Сессия агента не найдена"));
    };

    let safe_data = if data.is_object() { data } else { json!({}) };
    let sql = format!(
        "INSERT INTO agent_stream_events (session_id, turn_id, seq, type, data) \
         VALUES ($1, $2, $3, $4, $5) \
         RETURNING {STREAM_EVENT_COLUMNS}"
    );
    let event: AgentStreamEvent = sqlx::query_as(&sql)
        .bind(session_id)
        .bind(turn_id)
        .bind(seq)
        .bind(event_type)
        .bind(safe_data)
        .fetch_one(&mut *conn)
        .await?;
    Ok(event)
}

/// Читает события потока сессии строго после курсора `after_seq` в порядке возрастания `seq`.
pub async fn read_stream_events(
    conn: &mut PgConnection,
    session_id: Uuid,
    after_seq: i64,
    limit: i64,
) -> Result<Vec<AgentStreamEvent>> {
    let effective_limit = limit.clamp(1, 1000);
    let sql = format!(
        "SELECT {STREAM_EVENT_COLUMNS} FROM agent_stream_events \
         WHERE session_id = $1 AND seq > $2 \
         ORDER BY seq ASC LIMIT $3"
    );
    let rows: Vec<AgentStreamEvent> = sqlx::query_as(&sql)
        .bind(session_id)
        .bind(after_seq)
        .bind(effective_limit)
        .fetch_all(&mut *conn)
        .await?;
    Ok(rows)
}

/// Возвращает наименьший сохранённый `seq` потока сессии (`None`, если событий нет).
pub async fn oldest_stream_seq(conn: &mut PgConnection, session_id: Uuid) -> Result<Option<i64>> {
    let min_seq: Option<i64> = sqlx::query_scalar(
        "SELECT MIN(seq)::bigint FROM agent_stream_events WHERE session_id = $1",
    )
    .bind(session_id)
    .fetch_one(&mut *conn)
    .await?;
    Ok(min_seq)
}

/// Собирает накопленный текст хода из всех событий `delta` потока в порядке `seq`.
pub async fn collect_turn_text(conn: &mut PgConnection, turn_id: Uuid) -> Result<String> {
    let rows: Vec<(Value,)> = sqlx::query_as(
        "SELECT data FROM agent_stream_events \
         WHERE turn_id = $1 AND type = $2 \
         ORDER BY seq ASC",
    )
    .bind(turn_id)
    .bind(STREAM_DELTA)
    .fetch_all(&mut *conn)
    .await?;

    let mut out = String::new();
    for (data,) in rows {
        if let Some(text) = data.get("text").and_then(Value::as_str) {
            out.push_str(text);
        }
    }
    Ok(out)
}

/// Проверяет, устарел ли курсор клиента `cursor` (часть событий после него уже удалена ретеншеном).
///
/// Курсор `0` означает чтение с начала потока и не считается устаревшим.
pub async fn stream_cursor_expired(
    conn: &mut PgConnection,
    agent_session: &AgentSession,
    cursor: i64,
) -> Result<bool> {
    if cursor <= 0 || cursor >= agent_session.last_stream_seq {
        return Ok(false);
    }
    let oldest = oldest_stream_seq(conn, agent_session.id).await?;
    Ok(oldest.is_none_or(|o| cursor < o - 1))
}

/// Удаляет события `agent_stream_events` старше `retention_hours`, не уменьшая `last_stream_seq`.
pub async fn cleanup_old_stream_events(
    conn: &mut PgConnection,
    retention_hours: i64,
    now: Option<DateTime<Utc>>,
) -> Result<u64> {
    let cutoff = now.unwrap_or_else(Utc::now) - chrono::Duration::hours(retention_hours.max(1));
    let res = sqlx::query("DELETE FROM agent_stream_events WHERE created_at < $1")
        .bind(cutoff)
        .execute(&mut *conn)
        .await?;
    Ok(res.rows_affected())
}

/// Периодический обработчик очереди воркера для задачи `agent.cleanup_stream`.
#[derive(Debug, Default, Clone, Copy)]
pub struct StreamCleanupHandler;

#[async_trait]
impl JobHandler for StreamCleanupHandler {
    async fn handle(&self, ctx: JobContext) -> Result<()> {
        let mut conn = ctx.db.pool().acquire().await?;
        let deleted =
            cleanup_old_stream_events(&mut conn, ctx.settings.agent_stream_retention_hours, None)
                .await?;
        tracing::info!(deleted, "agent.stream_cleanup_completed");
        Ok(())
    }
}

// --- Батчер потоковых дельт (75мс окно / 4096 символов) ---

/// Сформированный батч потоковых фрагментов одного типа (`delta` или `thinking_delta`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BatchedDelta {
    pub event_type: &'static str,
    pub text: String,
}

/// Объединяет мелкие фрагменты `delta`/`thinking_delta` в батчи по окну времени (по умолчанию 75мс)
/// или порогу `MAX_DELTA_BATCH_CHARS`.
#[derive(Debug)]
pub struct DeltaBatcher {
    window: Duration,
    current_kind: Option<&'static str>,
    buffer: String,
    char_count: usize,
    started_at: Option<Instant>,
}

impl DeltaBatcher {
    /// Создаёт батчер с окном `batch_ms` миллисекунд (минимум 10мс).
    pub fn new(batch_ms: u64) -> Self {
        Self {
            window: Duration::from_millis(batch_ms.max(MIN_DELTA_BATCH_MS)),
            current_kind: None,
            buffer: String::new(),
            char_count: 0,
            started_at: None,
        }
    }

    /// Добавляет фрагмент в буфер и возвращает 0..=2 готовых батча для записи в БД.
    pub fn push(&mut self, event_type: &'static str, chunk: &str) -> Vec<BatchedDelta> {
        self.push_at(event_type, chunk, Instant::now())
    }

    /// Детерминированный вариант `push` с явной меткой `Instant` (для юнит-тестов).
    pub fn push_at(
        &mut self,
        event_type: &'static str,
        chunk: &str,
        now: Instant,
    ) -> Vec<BatchedDelta> {
        if chunk.is_empty() {
            return Vec::new();
        }
        let mut ready = Vec::new();
        if let Some(prev_kind) = self.current_kind
            && prev_kind != event_type
            && let Some(batch) = self.take_pending()
        {
            ready.push(batch);
        }

        if self.current_kind.is_none() {
            self.current_kind = Some(event_type);
            self.started_at = Some(now);
        }
        self.buffer.push_str(chunk);
        self.char_count += chunk.chars().count();

        let elapsed = self
            .started_at
            .map_or(Duration::ZERO, |start| now.saturating_duration_since(start));
        if elapsed >= self.window || self.char_count >= MAX_DELTA_BATCH_CHARS {
            if let Some(batch) = self.take_pending() {
                ready.push(batch);
            }
        }
        ready
    }

    /// Извлекает накопленный буфер, если он непуст, и сбрасывает состояние.
    pub fn take_pending(&mut self) -> Option<BatchedDelta> {
        let kind = self.current_kind.take()?;
        self.started_at = None;
        self.char_count = 0;
        if self.buffer.is_empty() {
            return None;
        }
        Some(BatchedDelta {
            event_type: kind,
            text: std::mem::take(&mut self.buffer),
        })
    }

    /// Записывает батч в `agent_stream_events` короткой транзакцией.
    /// Возвращает `Ok(false)`, если ход уже завершён или запрошена отмена (при `!ignore_cancel`).
    pub async fn write_batch_to_db(
        pool: &PgPool,
        turn_id: Uuid,
        batch: &BatchedDelta,
        ignore_cancel: bool,
    ) -> Result<bool> {
        let mut tx = pool.begin().await?;
        let row: Option<(Uuid, String, bool)> = sqlx::query_as(
            "SELECT session_id, status, cancel_requested FROM agent_turns WHERE id = $1",
        )
        .bind(turn_id)
        .fetch_optional(&mut *tx)
        .await?;

        let Some((session_id, status, cancel_requested)) = row else {
            tx.commit().await?;
            return Ok(false);
        };
        if FINAL_TURN_STATUSES.contains(&status.as_str()) {
            tx.commit().await?;
            return Ok(false);
        }
        if !ignore_cancel && cancel_requested {
            tx.commit().await?;
            return Ok(false);
        }

        let _ = append_stream_event(
            &mut tx,
            session_id,
            turn_id,
            batch.event_type,
            json!({ "text": batch.text }),
        )
        .await?;
        tx.commit().await?;
        Ok(true)
    }
}

// --- Типизированные конструкторы payload событий потока (1:1 с stream.py) ---

/// Данные события `tool_call_started` (без аргументов и результата).
pub fn tool_call_started_data(
    tool_call_id: Uuid,
    turn_id: Uuid,
    name: &str,
    kind: &str,
    iteration: i32,
    status: Option<&str>,
) -> Value {
    let mut map = Map::new();
    map.insert("tool_call_id".to_string(), json!(tool_call_id.to_string()));
    map.insert("turn_id".to_string(), json!(turn_id.to_string()));
    map.insert("name".to_string(), json!(name));
    map.insert("kind".to_string(), json!(kind));
    map.insert("iteration".to_string(), json!(iteration));
    if let Some(st) = status {
        map.insert("status".to_string(), json!(st));
    }
    Value::Object(map)
}

/// Данные события `tool_call_completed` (результат — только длиной).
#[allow(clippy::too_many_arguments)]
pub fn tool_call_completed_data(
    tool_call_id: Uuid,
    turn_id: Uuid,
    name: &str,
    kind: &str,
    status: &str,
    duration_ms: Option<i32>,
    result_length: Option<usize>,
    full_result_length: Option<usize>,
    truncated: Option<bool>,
    error_code: Option<&str>,
) -> Value {
    let mut map = Map::new();
    map.insert("tool_call_id".to_string(), json!(tool_call_id.to_string()));
    map.insert("turn_id".to_string(), json!(turn_id.to_string()));
    map.insert("name".to_string(), json!(name));
    map.insert("kind".to_string(), json!(kind));
    map.insert("status".to_string(), json!(status));
    if let Some(v) = duration_ms {
        map.insert("duration_ms".to_string(), json!(v));
    }
    if let Some(v) = result_length {
        map.insert("result_length".to_string(), json!(v));
    }
    if let Some(v) = full_result_length {
        map.insert("full_result_length".to_string(), json!(v));
    }
    if let Some(v) = truncated {
        map.insert("truncated".to_string(), json!(v));
    }
    if let Some(v) = error_code {
        map.insert("error_code".to_string(), json!(v));
    }
    Value::Object(map)
}

/// Данные события `tool_output_chunk` (потоковый чанк команды песочницы).
pub fn tool_output_chunk_data(
    tool_call_id: Uuid,
    turn_id: Uuid,
    name: &str,
    stream: &str,
    chunk: &str,
) -> Value {
    json!({
        "tool_call_id": tool_call_id.to_string(),
        "turn_id": turn_id.to_string(),
        "name": name,
        "stream": stream,
        "chunk": chunk,
    })
}

/// Данные события `approval_requested`.
#[allow(clippy::too_many_arguments)]
pub fn approval_requested_data(
    approval_id: Uuid,
    kind: &str,
    turn_id: Uuid,
    status: &str,
    expires_at: &str,
    tool_call_id: Option<Uuid>,
    tool_name: Option<&str>,
) -> Value {
    let mut map = Map::new();
    map.insert("approval_id".to_string(), json!(approval_id.to_string()));
    map.insert("kind".to_string(), json!(kind));
    map.insert("turn_id".to_string(), json!(turn_id.to_string()));
    map.insert("status".to_string(), json!(status));
    map.insert("expires_at".to_string(), json!(expires_at));
    if let Some(id) = tool_call_id {
        map.insert("tool_call_id".to_string(), json!(id.to_string()));
    }
    if let Some(name) = tool_name {
        map.insert("tool_name".to_string(), json!(name));
    }
    Value::Object(map)
}

/// Данные события `approval_resolved`.
#[allow(clippy::too_many_arguments)]
pub fn approval_resolved_data(
    approval_id: Uuid,
    kind: &str,
    turn_id: Uuid,
    status: &str,
    tool_call_id: Option<Uuid>,
    tool_name: Option<&str>,
    decided_at: Option<&str>,
    decided_by: Option<&str>,
    comment: Option<&str>,
) -> Value {
    let mut map = Map::new();
    map.insert("approval_id".to_string(), json!(approval_id.to_string()));
    map.insert("kind".to_string(), json!(kind));
    map.insert("turn_id".to_string(), json!(turn_id.to_string()));
    map.insert("status".to_string(), json!(status));
    if let Some(id) = tool_call_id {
        map.insert("tool_call_id".to_string(), json!(id.to_string()));
    }
    if let Some(name) = tool_name {
        map.insert("tool_name".to_string(), json!(name));
    }
    if let Some(v) = decided_at {
        map.insert("decided_at".to_string(), json!(v));
    }
    if let Some(v) = decided_by {
        map.insert("decided_by".to_string(), json!(v));
    }
    if let Some(v) = comment {
        map.insert("comment".to_string(), json!(v));
    }
    Value::Object(map)
}

/// Данные события `question_asked`.
#[allow(clippy::too_many_arguments)]
pub fn question_asked_data(
    question_id: Uuid,
    turn_id: Uuid,
    task_id: Uuid,
    step_id: Uuid,
    question: &str,
    status: &str,
    expires_at: &str,
    context: Option<&str>,
) -> Value {
    let mut map = Map::new();
    map.insert("question_id".to_string(), json!(question_id.to_string()));
    map.insert("turn_id".to_string(), json!(turn_id.to_string()));
    map.insert("task_id".to_string(), json!(task_id.to_string()));
    map.insert("step_id".to_string(), json!(step_id.to_string()));
    map.insert("question".to_string(), json!(question));
    map.insert("status".to_string(), json!(status));
    map.insert("expires_at".to_string(), json!(expires_at));
    if let Some(ctx) = context {
        map.insert("context".to_string(), json!(ctx));
    }
    Value::Object(map)
}

/// Данные события `question_answered`.
#[allow(clippy::too_many_arguments)]
pub fn question_answered_data(
    question_id: Uuid,
    turn_id: Uuid,
    task_id: Uuid,
    step_id: Uuid,
    answer: &str,
    status: &str,
    answered_by: Option<&str>,
    answered_at: Option<&str>,
) -> Value {
    let mut map = Map::new();
    map.insert("question_id".to_string(), json!(question_id.to_string()));
    map.insert("turn_id".to_string(), json!(turn_id.to_string()));
    map.insert("task_id".to_string(), json!(task_id.to_string()));
    map.insert("step_id".to_string(), json!(step_id.to_string()));
    map.insert("answer".to_string(), json!(answer));
    map.insert("status".to_string(), json!(status));
    if let Some(v) = answered_by {
        map.insert("answered_by".to_string(), json!(v));
    }
    if let Some(v) = answered_at {
        map.insert("answered_at".to_string(), json!(v));
    }
    Value::Object(map)
}

/// Данные события `surface_open`.
pub fn surface_open_data(surface: &str, path: &str, params: Option<Value>) -> Value {
    let mut map = Map::new();
    map.insert("surface".to_string(), json!(surface));
    map.insert("path".to_string(), json!(path));
    if let Some(p) = params {
        map.insert("params".to_string(), p);
    }
    Value::Object(map)
}

/// Данные события `subagent_started`.
pub fn subagent_started_data(
    subagent_session_id: Uuid,
    tool_call_id: Uuid,
    turn_id: Uuid,
    name: &str,
    status: Option<&str>,
    iterations: Option<usize>,
) -> Value {
    let mut map = Map::new();
    map.insert(
        "subagent_session_id".to_string(),
        json!(subagent_session_id.to_string()),
    );
    map.insert("tool_call_id".to_string(), json!(tool_call_id.to_string()));
    map.insert("turn_id".to_string(), json!(turn_id.to_string()));
    map.insert("name".to_string(), json!(name));
    if let Some(st) = status {
        map.insert("status".to_string(), json!(st));
    }
    if let Some(it) = iterations {
        map.insert("iterations".to_string(), json!(it));
    }
    Value::Object(map)
}

/// Данные события `subagent_completed`.
#[allow(clippy::too_many_arguments)]
pub fn subagent_completed_data(
    subagent_session_id: Uuid,
    tool_call_id: Uuid,
    turn_id: Uuid,
    name: &str,
    status: &str,
    iterations: Option<usize>,
    result_length: Option<usize>,
    duration_ms: Option<i64>,
) -> Value {
    let mut map = Map::new();
    map.insert(
        "subagent_session_id".to_string(),
        json!(subagent_session_id.to_string()),
    );
    map.insert("tool_call_id".to_string(), json!(tool_call_id.to_string()));
    map.insert("turn_id".to_string(), json!(turn_id.to_string()));
    map.insert("name".to_string(), json!(name));
    map.insert("status".to_string(), json!(status));
    if let Some(v) = iterations {
        map.insert("iterations".to_string(), json!(v));
    }
    if let Some(v) = result_length {
        map.insert("result_length".to_string(), json!(v));
    }
    if let Some(v) = duration_ms {
        map.insert("duration_ms".to_string(), json!(v));
    }
    Value::Object(map)
}

/// Данные счётчиков события `turn_completed`.
pub fn turn_completed_data(tool_calls: Option<usize>, iterations: Option<usize>) -> Value {
    let mut map = Map::new();
    if let Some(tc) = tool_calls {
        map.insert("tool_calls".to_string(), json!(tc));
    }
    if let Some(it) = iterations {
        map.insert("iterations".to_string(), json!(it));
    }
    Value::Object(map)
}

#[cfg(test)]
mod tests {
    use crate::models::STREAM_THINKING_DELTA;

    use super::*;

    #[test]
    fn delta_batcher_batches_by_window_type_switch_and_char_limit() {
        let mut batcher = DeltaBatcher::new(75);
        let t0 = Instant::now();

        assert!(batcher.push_at(STREAM_DELTA, "Hel", t0).is_empty());
        assert!(
            batcher
                .push_at(STREAM_DELTA, "lo", t0 + Duration::from_millis(20))
                .is_empty()
        );

        // По достижении 75мс окно сбрасывается.
        let flushed = batcher.push_at(STREAM_DELTA, "!", t0 + Duration::from_millis(80));
        assert_eq!(flushed.len(), 1);
        assert_eq!(flushed[0].event_type, STREAM_DELTA);
        assert_eq!(flushed[0].text, "Hello!");

        // Переключение типа события немедленно сбрасывает предыдущий тип.
        assert!(
            batcher
                .push_at(
                    STREAM_THINKING_DELTA,
                    "plan",
                    t0 + Duration::from_millis(100)
                )
                .is_empty()
        );
        let switched = batcher.push_at(STREAM_DELTA, "ans", t0 + Duration::from_millis(105));
        assert_eq!(switched.len(), 1);
        assert_eq!(switched[0].event_type, STREAM_THINKING_DELTA);
        assert_eq!(switched[0].text, "plan");

        let pending = batcher.take_pending().unwrap();
        assert_eq!(pending.event_type, STREAM_DELTA);
        assert_eq!(pending.text, "ans");
        assert!(batcher.take_pending().is_none());

        // Превышение MAX_DELTA_BATCH_CHARS сбрасывает сразу.
        let big = "a".repeat(MAX_DELTA_BATCH_CHARS);
        let big_flushed = batcher.push_at(STREAM_DELTA, &big, t0 + Duration::from_millis(110));
        assert_eq!(big_flushed.len(), 1);
        assert_eq!(big_flushed[0].text.len(), MAX_DELTA_BATCH_CHARS);
    }

    #[test]
    fn stream_event_types_contains_all_17_types() {
        assert_eq!(STREAM_EVENT_TYPES.len(), 17);
    }
}
