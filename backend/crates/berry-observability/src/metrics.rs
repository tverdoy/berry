//! Потокобезопасный реестр метрик Prometheus с разделением экспорта API и Worker,
//! чтением `/proc` (RSS/CPU/FD) и обновлением метрик `ops_backup_runs` из БД.

use std::collections::BTreeMap;
use std::fmt::Write as _;
use std::sync::RwLock;

use once_cell::sync::Lazy;
use sqlx::PgPool;

use berry_core::Result;

/// Префиксы метрик, исключаемых из `/metrics` процесса API.
pub const API_EXCLUDED_PREFIXES: &[&str] = &[
    "background_job",
    "worker_",
    "sandbox_",
    "agent_model_",
    "agent_tokens",
    "agent_cost",
    "agent_turn",
    "agent_fallback",
    "agent_subagent",
    "mcp_",
    "git_pull_request",
    "workflow_",
];

/// Префиксы метрик, исключаемых из `/metrics` процесса Worker.
pub const WORKER_EXCLUDED_PREFIXES: &[&str] = &["http_", "surface_"];

/// Стандартные бакеты гистограмм длительности (секунды).
pub const DEFAULT_HISTOGRAM_BUCKETS: &[f64] = &[
    0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 180.0, 600.0,
];

#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord)]
struct MetricKey {
    name: String,
    labels: Vec<(String, String)>,
}

#[derive(Debug, Clone)]
struct HistogramState {
    buckets: Vec<(f64, u64)>,
    sum: f64,
    count: u64,
}

impl HistogramState {
    fn new() -> Self {
        Self {
            buckets: DEFAULT_HISTOGRAM_BUCKETS.iter().map(|&b| (b, 0)).collect(),
            sum: 0.0,
            count: 0,
        }
    }

    fn observe(&mut self, value: f64) {
        self.sum += value;
        self.count += 1;
        for (upper, cnt) in &mut self.buckets {
            if value <= *upper {
                *cnt += 1;
            }
        }
    }
}

/// Внутренний реестр метрик процесса `berry`.
#[derive(Default)]
pub struct MetricsRegistry {
    counters: RwLock<BTreeMap<MetricKey, f64>>,
    gauges: RwLock<BTreeMap<MetricKey, f64>>,
    histograms: RwLock<BTreeMap<MetricKey, HistogramState>>,
}

static GLOBAL_METRICS: Lazy<MetricsRegistry> = Lazy::new(MetricsRegistry::default);

/// Возвращает глобальный реестр метрик процесса.
pub fn metrics() -> &'static MetricsRegistry {
    &GLOBAL_METRICS
}

impl MetricsRegistry {
    /// Увеличивает счётчик на `1.0`.
    pub fn inc_counter(&self, name: &str, labels: &[(&str, &str)]) {
        self.add_counter(name, labels, 1.0);
    }

    /// Увеличивает счётчик на заданную величину `delta`.
    pub fn add_counter(&self, name: &str, labels: &[(&str, &str)], delta: f64) {
        if delta < 0.0 {
            return;
        }
        let key = make_key(name, labels);
        if let Ok(mut guard) = self.counters.write() {
            *guard.entry(key).or_insert(0.0) += delta;
        }
    }

    /// Устанавливает абсолютное значение `gauge`.
    pub fn set_gauge(&self, name: &str, labels: &[(&str, &str)], value: f64) {
        let key = make_key(name, labels);
        if let Ok(mut guard) = self.gauges.write() {
            guard.insert(key, value);
        }
    }

    /// Сдвигает значение `gauge` на `delta` (может быть отрицательным).
    pub fn add_gauge(&self, name: &str, labels: &[(&str, &str)], delta: f64) {
        let key = make_key(name, labels);
        if let Ok(mut guard) = self.gauges.write() {
            *guard.entry(key).or_insert(0.0) += delta;
        }
    }

    /// Записывает наблюдение в гистограмму.
    pub fn observe_histogram(&self, name: &str, labels: &[(&str, &str)], value: f64) {
        let key = make_key(name, labels);
        if let Ok(mut guard) = self.histograms.write() {
            guard
                .entry(key)
                .or_insert_with(HistogramState::new)
                .observe(value);
        }
    }

    /// Удобные хелперы для HTTP-метрик.
    pub fn record_http_request(&self, method: &str, path: &str, status: u16, duration_secs: f64) {
        let status_str = status.to_string();
        let labels = [("method", method), ("path", path), ("status", &status_str)];
        self.inc_counter("http_requests_total", &labels);
        self.observe_histogram(
            "http_request_duration_seconds",
            &[("method", method), ("path", path)],
            duration_secs,
        );
        if status >= 500 {
            self.inc_counter("http_errors_total", &labels);
        }
    }

    /// Сериализует метрики в Prometheus Text Exposition Format 0.0.4 с фильтрацией префиксов.
    pub fn render_filtered(&self, excluded_prefixes: &[&str]) -> String {
        let mut out = String::with_capacity(4096);

        // Метрики ресурсов текущего процесса (/proc на Linux).
        write_process_metrics(&mut out);

        // Counters
        if let Ok(guard) = self.counters.read() {
            let mut last_name = String::new();
            for (k, v) in guard.iter() {
                if is_excluded(&k.name, excluded_prefixes) {
                    continue;
                }
                if k.name != last_name {
                    let _ = writeln!(out, "# TYPE {} counter", k.name);
                    last_name.clone_from(&k.name);
                }
                let _ = writeln!(out, "{}{} {}", k.name, format_labels(&k.labels), v);
            }
        }

        // Gauges
        if let Ok(guard) = self.gauges.read() {
            let mut last_name = String::new();
            for (k, v) in guard.iter() {
                if is_excluded(&k.name, excluded_prefixes) {
                    continue;
                }
                if k.name != last_name {
                    let _ = writeln!(out, "# TYPE {} gauge", k.name);
                    last_name.clone_from(&k.name);
                }
                let _ = writeln!(out, "{}{} {}", k.name, format_labels(&k.labels), v);
            }
        }

        // Histograms
        if let Ok(guard) = self.histograms.read() {
            let mut last_name = String::new();
            for (k, h) in guard.iter() {
                if is_excluded(&k.name, excluded_prefixes) {
                    continue;
                }
                if k.name != last_name {
                    let _ = writeln!(out, "# TYPE {} histogram", k.name);
                    last_name.clone_from(&k.name);
                }
                for (upper, cnt) in &h.buckets {
                    let mut b_labels = k.labels.clone();
                    b_labels.push(("le".to_string(), format!("{upper}")));
                    let _ = writeln!(out, "{}_bucket{} {}", k.name, format_labels(&b_labels), cnt);
                }
                let mut inf_labels = k.labels.clone();
                inf_labels.push(("le".to_string(), "+Inf".to_string()));
                let _ = writeln!(
                    out,
                    "{}_bucket{} {}",
                    k.name,
                    format_labels(&inf_labels),
                    h.count
                );
                let base_labels = format_labels(&k.labels);
                let _ = writeln!(out, "{}_sum{} {}", k.name, base_labels, h.sum);
                let _ = writeln!(out, "{}_count{} {}", k.name, base_labels, h.count);
            }
        }

        out
    }
}

/// Экспорт метрик для процесса API (исключает worker/sandbox/workflow/agent_model префиксы).
pub fn render_api_metrics() -> String {
    metrics().render_filtered(API_EXCLUDED_PREFIXES)
}

/// Экспорт метрик для процесса Worker (исключает http_/surface_ префиксы).
pub fn render_worker_metrics() -> String {
    metrics().render_filtered(WORKER_EXCLUDED_PREFIXES)
}

/// Обновляет операционные gauge-метрики из `ops_backup_runs` и `pg_stat_activity`.
pub async fn refresh_ops_metrics_from_db(pool: &PgPool) -> Result<()> {
    let reg = metrics();

    let long_tx: Option<f64> = sqlx::query_scalar(
        "SELECT COALESCE(MAX(EXTRACT(EPOCH FROM (now() - xact_start))), 0)::float8 \
         FROM pg_stat_activity \
         WHERE datname = current_database() \
           AND state IN ('active', 'idle in transaction') \
           AND xact_start IS NOT NULL",
    )
    .fetch_optional(pool)
    .await?
    .flatten();
    if let Some(secs) = long_tx {
        reg.set_gauge("pg_long_running_write_tx_seconds", &[], secs.max(0.0));
    }

    let backup_row: Option<(Option<f64>, Option<f64>)> = sqlx::query_as(
        "SELECT EXTRACT(EPOCH FROM finished_at)::float8, duration_seconds::float8 \
         FROM ops_backup_runs \
         WHERE kind = 'backup' AND status = 'succeeded' \
         ORDER BY finished_at DESC LIMIT 1",
    )
    .fetch_optional(pool)
    .await
    .ok()
    .flatten();
    if let Some((Some(ts), dur)) = backup_row {
        reg.set_gauge("backup_last_success_timestamp_seconds", &[], ts);
        if let Some(d) = dur {
            reg.set_gauge("backup_last_duration_seconds", &[], d);
        }
    }

    let restore_ok: Option<f64> = sqlx::query_scalar(
        "SELECT EXTRACT(EPOCH FROM finished_at)::float8 \
         FROM ops_backup_runs \
         WHERE kind = 'restore_check' AND status = 'succeeded' \
         ORDER BY finished_at DESC LIMIT 1",
    )
    .fetch_optional(pool)
    .await
    .ok()
    .flatten()
    .flatten();
    if let Some(ts) = restore_ok {
        reg.set_gauge("restore_check_last_success_timestamp_seconds", &[], ts);
    }

    let restore_failures: i64 = sqlx::query_scalar(
        "SELECT COUNT(*)::bigint FROM ops_backup_runs \
         WHERE kind = 'restore_check' AND status = 'failed'",
    )
    .fetch_one(pool)
    .await
    .unwrap_or(0);
    reg.set_gauge("restore_check_failures_total", &[], restore_failures as f64);

    Ok(())
}

fn make_key(name: &str, labels: &[(&str, &str)]) -> MetricKey {
    let mut vec: Vec<(String, String)> = labels
        .iter()
        .map(|(k, v)| ((*k).to_string(), (*v).to_string()))
        .collect();
    vec.sort_by(|a, b| a.0.cmp(&b.0));
    MetricKey {
        name: name.to_string(),
        labels: vec,
    }
}

fn is_excluded(name: &str, prefixes: &[&str]) -> bool {
    prefixes.iter().any(|p| name.starts_with(p))
}

fn format_labels(labels: &[(String, String)]) -> String {
    if labels.is_empty() {
        return String::new();
    }
    let mut out = String::from("{");
    for (i, (k, v)) in labels.iter().enumerate() {
        if i > 0 {
            out.push(',');
        }
        let escaped = v
            .replace('\\', "\\\\")
            .replace('"', "\\\"")
            .replace('\n', "\\n");
        let _ = write!(out, "{k}=\"{escaped}\"");
    }
    out.push('}');
    out
}

fn write_process_metrics(out: &mut String) {
    if let Some(rss) = read_process_rss_bytes() {
        let _ = writeln!(out, "# TYPE process_resident_memory_bytes gauge");
        let _ = writeln!(out, "process_resident_memory_bytes {rss}");
    }
    if let Some(fds) = read_open_fds() {
        let _ = writeln!(out, "# TYPE process_open_fds gauge");
        let _ = writeln!(out, "process_open_fds {fds}");
    }
    if let Some((user_s, sys_s)) = read_cpu_seconds() {
        let _ = writeln!(out, "# TYPE process_cpu_seconds_total counter");
        let _ = writeln!(
            out,
            "process_cpu_seconds_total{{mode=\"user\"}} {user_s:.6}"
        );
        let _ = writeln!(
            out,
            "process_cpu_seconds_total{{mode=\"system\"}} {sys_s:.6}"
        );
    }
}

fn read_process_rss_bytes() -> Option<u64> {
    let raw = std::fs::read_to_string("/proc/self/statm").ok()?;
    let rss_pages: u64 = raw.split_whitespace().nth(1)?.parse().ok()?;
    Some(rss_pages.saturating_mul(4096))
}

fn read_open_fds() -> Option<usize> {
    std::fs::read_dir("/proc/self/fd").ok().map(|it| it.count())
}

fn read_cpu_seconds() -> Option<(f64, f64)> {
    let raw = std::fs::read_to_string("/proc/self/stat").ok()?;
    let after_comm = raw.rsplit_once(')')?.1;
    let parts: Vec<&str> = after_comm.split_whitespace().collect();
    // Поля после `)`: индекс 11 -> utime, 12 -> stime (в тиках, стандартно 100 Hz на Linux)
    let utime: f64 = parts.get(11)?.parse().ok()?;
    let stime: f64 = parts.get(12)?.parse().ok()?;
    Some((utime / 100.0, stime / 100.0))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn role_filtering_separates_api_and_worker_metrics() {
        let reg = MetricsRegistry::default();
        reg.record_http_request("GET", "/api/tasks", 200, 0.012);
        reg.inc_counter(
            "background_jobs_total",
            &[("type", "noop"), ("result", "ok")],
        );
        reg.set_gauge("db_migrations_pending", &[], 0.0);

        let api_text = reg.render_filtered(API_EXCLUDED_PREFIXES);
        assert!(api_text.contains("http_requests_total"));
        assert!(api_text.contains("db_migrations_pending"));
        assert!(!api_text.contains("background_jobs_total"));
        assert!(api_text.contains("process_resident_memory_bytes"));

        let worker_text = reg.render_filtered(WORKER_EXCLUDED_PREFIXES);
        assert!(worker_text.contains("background_jobs_total"));
        assert!(worker_text.contains("db_migrations_pending"));
        assert!(!worker_text.contains("http_requests_total"));
    }
}
