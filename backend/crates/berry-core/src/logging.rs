//! Структурное JSON/console-логирование на `tracing` с обязательной редакцией секретов
//! перед записью в `stdout` и кольцевой буфер диагностики.

use std::collections::VecDeque;
use std::io::Write;
use std::sync::{Mutex, OnceLock};

use chrono::{DateTime, SecondsFormat, Utc};
use once_cell::sync::Lazy;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use tracing::field::{Field, Visit};
use tracing_subscriber::{
    EnvFilter, Layer,
    layer::{Context, SubscriberExt},
    util::SubscriberInitExt,
};

use crate::config::Settings;
use crate::context::current_context;
use crate::redaction::{MASK, is_sensitive_key, redact_str};

const LOG_BUFFER_CAPACITY: usize = 5000;

/// Одна отредактированная запись лога в кольцевом буфере диагностики.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LogEntry {
    pub timestamp: DateTime<Utc>,
    pub level: String,
    pub target: String,
    pub event: String,
    pub correlation_id: Option<String>,
    pub workspace_id: Option<String>,
    pub fields: Value,
}

static LOG_BUFFER: Lazy<Mutex<VecDeque<LogEntry>>> =
    Lazy::new(|| Mutex::new(VecDeque::with_capacity(LOG_BUFFER_CAPACITY)));

static INIT_ONCE: OnceLock<()> = OnceLock::new();

struct RedactingVisitor {
    message: Option<String>,
    fields: Map<String, Value>,
}

impl RedactingVisitor {
    fn new() -> Self {
        Self {
            message: None,
            fields: Map::new(),
        }
    }

    fn insert_redacted_text(&mut self, name: &str, raw: &str) {
        let redacted = if is_sensitive_key(name) {
            MASK.to_string()
        } else {
            redact_str(raw)
        };
        if name == "message" {
            self.message = Some(redacted);
        } else {
            self.fields
                .insert(name.to_string(), Value::String(redacted));
        }
    }
}

impl Visit for RedactingVisitor {
    fn record_str(&mut self, field: &Field, value: &str) {
        self.insert_redacted_text(field.name(), value);
    }

    fn record_i64(&mut self, field: &Field, value: i64) {
        let name = field.name();
        if is_sensitive_key(name) {
            self.fields
                .insert(name.to_string(), Value::String(MASK.to_string()));
        } else {
            self.fields.insert(name.to_string(), Value::from(value));
        }
    }

    fn record_u64(&mut self, field: &Field, value: u64) {
        let name = field.name();
        if is_sensitive_key(name) {
            self.fields
                .insert(name.to_string(), Value::String(MASK.to_string()));
        } else {
            self.fields.insert(name.to_string(), Value::from(value));
        }
    }

    fn record_i128(&mut self, field: &Field, value: i128) {
        self.insert_redacted_text(field.name(), &value.to_string());
    }

    fn record_u128(&mut self, field: &Field, value: u128) {
        self.insert_redacted_text(field.name(), &value.to_string());
    }

    fn record_f64(&mut self, field: &Field, value: f64) {
        let name = field.name();
        if is_sensitive_key(name) {
            self.fields
                .insert(name.to_string(), Value::String(MASK.to_string()));
        } else {
            self.fields.insert(name.to_string(), Value::from(value));
        }
    }

    fn record_bool(&mut self, field: &Field, value: bool) {
        let name = field.name();
        if is_sensitive_key(name) {
            self.fields
                .insert(name.to_string(), Value::String(MASK.to_string()));
        } else {
            self.fields.insert(name.to_string(), Value::from(value));
        }
    }

    fn record_error(&mut self, field: &Field, value: &(dyn std::error::Error + 'static)) {
        self.insert_redacted_text(field.name(), &value.to_string());
    }

    fn record_debug(&mut self, field: &Field, value: &dyn std::fmt::Debug) {
        let formatted = format!("{value:?}");
        self.insert_redacted_text(field.name(), &formatted);
    }
}

/// Форматирует отредактированную запись лога в одну строку JSON или console.
pub(crate) fn format_log_entry(entry: &LogEntry, json_format: bool) -> String {
    if json_format {
        return serde_json::to_string(entry)
            .unwrap_or_else(|_| r#"{"level":"error","event":"log.serialization_failed"}"#.into());
    }

    let mut out = format!(
        "{} {:<5} {}: {}",
        entry.timestamp.to_rfc3339_opts(SecondsFormat::Millis, true),
        entry.level.to_ascii_uppercase(),
        entry.target,
        entry.event
    );
    if let Some(ref cid) = entry.correlation_id {
        out.push_str(" correlation_id=");
        out.push_str(cid);
    }
    if let Some(ref ws) = entry.workspace_id {
        out.push_str(" workspace_id=");
        out.push_str(ws);
    }
    if let Some(map) = entry.fields.as_object() {
        for (k, v) in map {
            if k == "correlation_id" && entry.correlation_id.is_some() {
                continue;
            }
            out.push(' ');
            out.push_str(k);
            out.push('=');
            match v {
                Value::String(s) => out.push_str(s),
                other => out.push_str(&other.to_string()),
            }
        }
    }
    out
}

/// Единый `tracing`-слой с обязательной редакцией секретов для `LOG_BUFFER` и `stdout`.
struct RedactingLogLayer {
    json_format: bool,
    #[cfg(test)]
    sink: Option<std::sync::Arc<Mutex<Vec<String>>>>,
}

impl RedactingLogLayer {
    fn new(json_format: bool) -> Self {
        Self {
            json_format,
            #[cfg(test)]
            sink: None,
        }
    }

    #[cfg(test)]
    fn with_sink(json_format: bool, sink: std::sync::Arc<Mutex<Vec<String>>>) -> Self {
        Self {
            json_format,
            sink: Some(sink),
        }
    }
}

impl<S: tracing::Subscriber> Layer<S> for RedactingLogLayer {
    fn on_event(&self, event: &tracing::Event<'_>, _ctx: Context<'_, S>) {
        let mut visitor = RedactingVisitor::new();
        event.record(&mut visitor);

        let req_ctx = current_context();
        let corr = visitor
            .fields
            .get("correlation_id")
            .and_then(Value::as_str)
            .map(ToString::to_string)
            .or_else(|| req_ctx.as_ref().map(|c| c.correlation_id.clone()));
        let ws = req_ctx
            .as_ref()
            .and_then(|c| c.workspace_id.map(|id| id.to_string()));

        let entry = LogEntry {
            timestamp: Utc::now(),
            level: event.metadata().level().as_str().to_ascii_lowercase(),
            target: event.metadata().target().to_string(),
            event: visitor.message.unwrap_or_default(),
            correlation_id: corr,
            workspace_id: ws,
            fields: Value::Object(visitor.fields),
        };

        let line = format_log_entry(&entry, self.json_format);

        if let Ok(mut guard) = LOG_BUFFER.lock() {
            if guard.len() >= LOG_BUFFER_CAPACITY {
                guard.pop_front();
            }
            guard.push_back(entry);
        }

        #[cfg(test)]
        if let Some(ref sink) = self.sink {
            if let Ok(mut lines) = sink.lock() {
                lines.push(line);
            }
            return;
        }

        let mut stdout = std::io::stdout().lock();
        let _ = writeln!(stdout, "{line}");
    }
}

/// Инициализирует глобальный `tracing`-подписчик (идемпотентно, один раз на процесс).
pub fn init_logging(settings: &Settings) {
    INIT_ONCE.get_or_init(|| {
        let default_filter = format!(
            "{},sqlx=warn,hyper=warn,reqwest=warn",
            settings.log_level.to_ascii_lowercase()
        );
        let env_filter =
            EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new(default_filter));

        let json_format = !settings.log_format.eq_ignore_ascii_case("console");
        let _ = tracing_subscriber::registry()
            .with(env_filter)
            .with(RedactingLogLayer::new(json_format))
            .try_init();
    });
}

/// Возвращает отредактированные записи буфера логов для указанного `correlation_id`.
pub fn recent_logs_for_correlation(correlation_id: &str) -> Vec<LogEntry> {
    let Ok(guard) = LOG_BUFFER.lock() else {
        return Vec::new();
    };
    guard
        .iter()
        .filter(|e| e.correlation_id.as_deref() == Some(correlation_id))
        .cloned()
        .collect()
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use super::*;

    #[test]
    fn redacting_log_layer_redacts_keys_and_values_in_json_and_console_stdout() {
        let corr_json = format!("corr-json-{}", uuid::Uuid::new_v4());
        let corr_console = format!("corr-console-{}", uuid::Uuid::new_v4());

        let json_sink = Arc::new(Mutex::new(Vec::<String>::new()));
        let json_sub = tracing_subscriber::registry()
            .with(RedactingLogLayer::with_sink(true, Arc::clone(&json_sink)));

        tracing::subscriber::with_default(json_sub, || {
            tracing::info!(
                correlation_id = %corr_json,
                api_key = "raw-api-key-value",
                password = "SuperSecretPassword123",
                header = "Bearer supersecrettoken1234567890",
                pat = "ber_pat_1234567890abcdefghij",
                dsn = "postgresql://berry:DbPass999@pg:5432/berry",
                input_tokens = 42,
                "Provider call with sk-proj-1234567890abcdefghij failed"
            );
        });

        let json_lines = json_sink.lock().expect("lock json sink");
        assert_eq!(json_lines.len(), 1);
        let json_line = &json_lines[0];
        for secret in [
            "raw-api-key-value",
            "SuperSecretPassword123",
            "supersecrettoken1234567890",
            "ber_pat_1234567890abcdefghij",
            "DbPass999",
            "sk-proj-1234567890abcdefghij",
        ] {
            assert!(
                !json_line.contains(secret),
                "JSON stdout line leaked secret '{secret}': {json_line}"
            );
        }
        let parsed: LogEntry = serde_json::from_str(json_line).expect("valid JSON line");
        assert_eq!(parsed.fields["api_key"], MASK);
        assert_eq!(parsed.fields["password"], MASK);
        assert_eq!(parsed.fields["header"], MASK);
        assert_eq!(parsed.fields["pat"], MASK);
        assert_eq!(
            parsed.fields["dsn"],
            "postgresql://[REDACTED]@pg:5432/berry"
        );
        assert_eq!(parsed.fields["input_tokens"], 42);
        assert_eq!(parsed.event, "Provider call with [REDACTED] failed");

        let buffered = recent_logs_for_correlation(&corr_json);
        assert_eq!(buffered.len(), 1);
        assert_eq!(buffered[0].fields["api_key"], MASK);

        // Проверяем также console-формат.
        let console_sink = Arc::new(Mutex::new(Vec::<String>::new()));
        let console_sub = tracing_subscriber::registry().with(RedactingLogLayer::with_sink(
            false,
            Arc::clone(&console_sink),
        ));

        tracing::subscriber::with_default(console_sub, || {
            tracing::warn!(
                correlation_id = %corr_console,
                api_key = "another-secret-key",
                password = "AnotherPassword456",
                detail = "Authorization Bearer anotherbearertoken987654321 and ber_pat_abcdefghijklmnopqrst",
                "Console warning sk-ant-abcdefghijklmnopqrst"
            );
        });

        let console_lines = console_sink.lock().expect("lock console sink");
        assert_eq!(console_lines.len(), 1);
        let console_line = &console_lines[0];
        for secret in [
            "another-secret-key",
            "AnotherPassword456",
            "anotherbearertoken987654321",
            "ber_pat_abcdefghijklmnopqrst",
            "sk-ant-abcdefghijklmnopqrst",
        ] {
            assert!(
                !console_line.contains(secret),
                "Console stdout line leaked secret '{secret}': {console_line}"
            );
        }
        assert!(console_line.contains("WARN"));
        assert!(console_line.contains("api_key=[REDACTED]"));
        assert!(console_line.contains("password=[REDACTED]"));
        assert!(console_line.contains("Console warning [REDACTED]"));
    }
}
