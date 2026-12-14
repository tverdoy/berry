//! `berry-observability` — метрики Prometheus (API/Worker role-filtered), коллектор ресурсов
//! процесса (`/proc`), кольцевой буфер спанов и обновление операционных метрик из PostgreSQL.

pub mod metrics;
pub mod spans;

pub use metrics::{
    API_EXCLUDED_PREFIXES, DEFAULT_HISTOGRAM_BUCKETS, MetricsRegistry, WORKER_EXCLUDED_PREFIXES,
    metrics, refresh_ops_metrics_from_db, render_api_metrics, render_worker_metrics,
};
pub use spans::{SpanRecord, recent_spans_for_correlation, record_span};
