//! `berry-core` — базовый листовой крейт ядра `berry`.
//!
//! Содержит конфигурацию (`BERRY_*`), контекст запроса, структурированные ошибки API,
//! envelope-шифрование AES-256-GCM (`v2`/`v1`), редакцию секретов, пул PostgreSQL,
//! встроенный раннер SQL-миграций и JSON-логирование с кольцевым буфером диагностики.

pub mod config;
pub mod context;
pub mod crypto;
pub mod db;
pub mod errors;
pub mod logging;
pub mod redaction;

pub use config::Settings;
pub use context::{
    Actor, ActorType, RequestContext, current_context, sanitize_correlation_id, with_context,
};
pub use crypto::{CryptoKeyring, build_secret_aad};
pub use db::{
    Database, LATEST_MIGRATION_VERSION, MIGRATIONS, MigrationStatus, SqlMigration, Xid8,
    check_incremental_migration_sql, migration_uses_no_transaction,
};
pub use errors::{AppError, ErrorBody, ErrorEnvelope, Result};
pub use logging::{LogEntry, init_logging, recent_logs_for_correlation};
pub use redaction::{
    MASK, is_sensitive_key, is_sensitive_value, mask_proxy_url, mask_secret, redact_path,
    redact_str, redact_value,
};
