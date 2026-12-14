//! Кольцевой буфер диагностических спанов (`maxlen = 2000`) с редакцией секретов.

use std::collections::VecDeque;
use std::sync::Mutex;

use chrono::{DateTime, Utc};
use once_cell::sync::Lazy;
use serde::{Deserialize, Serialize};
use serde_json::Value;

use berry_core::{current_context, redact_value};

const SPAN_BUFFER_CAPACITY: usize = 2000;

/// Запись завершённого спана для `GET /api/diagnostics/{correlation_id}`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SpanRecord {
    pub name: String,
    pub trace_id: Option<String>,
    pub correlation_id: Option<String>,
    pub start_time: DateTime<Utc>,
    pub end_time: DateTime<Utc>,
    pub duration_ms: f64,
    pub status: String,
    pub attributes: Value,
}

static SPAN_BUFFER: Lazy<Mutex<VecDeque<SpanRecord>>> =
    Lazy::new(|| Mutex::new(VecDeque::with_capacity(SPAN_BUFFER_CAPACITY)));

/// Записывает завершённый спан в кольцевой буфер (с автоматической редакцией атрибутов).
pub fn record_span(
    name: impl Into<String>,
    start_time: DateTime<Utc>,
    status: impl Into<String>,
    attributes: Value,
) {
    let end_time = Utc::now();
    let duration_ms = (end_time - start_time).num_microseconds().unwrap_or(0) as f64 / 1000.0;
    let ctx = current_context();
    let record = SpanRecord {
        name: name.into(),
        trace_id: ctx.as_ref().and_then(|c| c.trace_id.clone()),
        correlation_id: ctx.as_ref().map(|c| c.correlation_id.clone()),
        start_time,
        end_time,
        duration_ms,
        status: status.into(),
        attributes: redact_value(&attributes),
    };

    if let Ok(mut guard) = SPAN_BUFFER.lock() {
        if guard.len() >= SPAN_BUFFER_CAPACITY {
            guard.pop_front();
        }
        guard.push_back(record);
    }
}

/// Возвращает все буферизованные спаны для указанного `correlation_id`.
pub fn recent_spans_for_correlation(correlation_id: &str) -> Vec<SpanRecord> {
    let Ok(guard) = SPAN_BUFFER.lock() else {
        return Vec::new();
    };
    guard
        .iter()
        .filter(|s| s.correlation_id.as_deref() == Some(correlation_id))
        .cloned()
        .collect()
}
