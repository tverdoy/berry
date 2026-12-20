//! Подключение к PostgreSQL 16, защитные таймауты, тип `Xid8` и встроенный раннер SQL-миграций.

use std::collections::HashSet;
use std::fmt;
use std::str::FromStr;
use std::time::Duration;

use chrono::{Datelike, NaiveDate, Utc};
use once_cell::sync::Lazy;
use regex::Regex;
use serde::{Deserialize, Serialize};
use sqlx::{
    Executor, PgPool,
    postgres::{PgConnectOptions, PgPoolOptions},
};

use crate::config::{Settings, normalize_database_url};
use crate::errors::{AppError, Result};
use crate::redaction::redact_str;

/// Базовая SQL-миграция схемы PostgreSQL 16 (59 таблиц, партиции `events`, триггер `events_append_only`).
const INITIAL_SCHEMA_SQL: &str = include_str!("../../../sql_migrations/0001_initial_schema.sql");

/// Описание одной встроенной SQL-миграции схемы PostgreSQL.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SqlMigration {
    pub version: &'static str,
    pub description: &'static str,
    pub sql: &'static str,
}

/// Упорядоченный реестр встроенных SQL-миграций `berry`.
pub const MIGRATIONS: &[SqlMigration] = &[SqlMigration {
    version: "0001_initial_schema",
    description: "Базовая схема PostgreSQL 16 (совместима с v2 0028_v2_ops_backup_runs)",
    sql: INITIAL_SCHEMA_SQL,
}];

/// Актуальная версия встроенной схемы миграций Rust.
pub const LATEST_MIGRATION_VERSION: &str = MIGRATIONS[MIGRATIONS.len() - 1].version;
/// Совместимая ревизия Alembic при обновлении существующей Python-установки.
pub const LEGACY_ALEMBIC_HEAD: &str = "0028_v2_ops_backup_runs";

const INITIAL_SCHEMA_VERSION: &str = "0001_initial_schema";
const MIGRATION_ADVISORY_LOCK_KEY: i64 = 0x6265_7272_796d_6967; // "berrymig"

static DROP_COLUMN_RE: Lazy<Regex> =
    Lazy::new(|| Regex::new(r"(?i)\bDROP\s+COLUMN\b").expect("drop column regex"));
static RENAME_COLUMN_RE: Lazy<Regex> =
    Lazy::new(|| Regex::new(r"(?i)\bRENAME\s+COLUMN\b").expect("rename column regex"));
static SET_NOT_NULL_RE: Lazy<Regex> =
    Lazy::new(|| Regex::new(r"(?i)\bSET\s+NOT\s+NULL\b").expect("set not null regex"));
static CREATE_INDEX_RE: Lazy<Regex> = Lazy::new(|| {
    Regex::new(r"(?i)\bCREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:(CONCURRENTLY)\b)?")
        .expect("create index regex")
});

/// 64-битный идентификатор транзакции PostgreSQL (`xid8`).
#[derive(
    Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Default, Serialize, Deserialize,
)]
pub struct Xid8(pub u64);

impl Xid8 {
    /// Преобразует `i64` из `txid::text::bigint` в `Xid8`.
    pub fn from_i64(v: i64) -> Self {
        Self(v.max(0) as u64)
    }

    /// Возвращает значение как `i64` для передачи в SQL-параметры.
    pub fn as_i64(self) -> i64 {
        self.0 as i64
    }
}

/// Обёртка над `PgPool` с метаданными и встроенным раннером миграций.
#[derive(Clone)]
pub struct Database {
    pool: PgPool,
    url: String,
}

impl fmt::Debug for Database {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Database")
            .field("url", &redact_str(&self.url))
            .field("pool", &self.pool)
            .finish()
    }
}

/// Результат проверки готовности миграций БД (для `/health/ready` и `worker.migration_check`).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MigrationStatus {
    pub current: Option<String>,
    pub expected: String,
    pub pending_count: i64,
    pub up_to_date: bool,
}

impl Database {
    /// Создаёт пул подключений PostgreSQL с защитными таймаутами на каждом соединении.
    pub async fn connect(settings: &Settings) -> Result<Self> {
        let normalized = normalize_database_url(&settings.database_url);
        let connect_opts = PgConnectOptions::from_str(&normalized).map_err(|e| {
            AppError::validation(format!(
                "Некорректный BERRY_DATABASE_URL: {}",
                redact_str(&e.to_string())
            ))
        })?;

        let stmt_timeout = settings.db_statement_timeout_ms;
        let lock_timeout = settings.db_lock_timeout_ms;
        let idle_tx_timeout = settings.db_idle_in_transaction_timeout_ms;
        let max_conns = settings
            .db_pool_size
            .saturating_add(settings.db_max_overflow)
            .max(2);

        let pool = PgPoolOptions::new()
            .max_connections(max_conns)
            .min_connections(1)
            .acquire_timeout(Duration::from_secs_f64(
                settings.db_command_timeout_seconds.max(1.0),
            ))
            .max_lifetime(Duration::from_secs(
                settings.db_pool_recycle_seconds.max(60),
            ))
            .test_before_acquire(true)
            .after_connect(move |conn, _meta| {
                Box::pin(async move {
                    let sql = format!(
                        "SET statement_timeout = '{stmt_timeout}ms'; \
                         SET lock_timeout = '{lock_timeout}ms'; \
                         SET idle_in_transaction_session_timeout = '{idle_tx_timeout}ms';"
                    );
                    conn.execute(sql.as_str()).await?;
                    Ok(())
                })
            })
            .connect_with(connect_opts)
            .await?;

        Ok(Self {
            pool,
            url: normalized,
        })
    }

    /// Создаёт ленивый пул подключений PostgreSQL (мгновенный старт HTTP/Worker; проверка БД на `/health/ready`).
    pub fn connect_lazy(settings: &Settings) -> Result<Self> {
        let normalized = normalize_database_url(&settings.database_url);
        let connect_opts = PgConnectOptions::from_str(&normalized).map_err(|e| {
            AppError::validation(format!(
                "Некорректный BERRY_DATABASE_URL: {}",
                redact_str(&e.to_string())
            ))
        })?;

        let stmt_timeout = settings.db_statement_timeout_ms;
        let lock_timeout = settings.db_lock_timeout_ms;
        let idle_tx_timeout = settings.db_idle_in_transaction_timeout_ms;
        let max_conns = settings
            .db_pool_size
            .saturating_add(settings.db_max_overflow)
            .max(2);

        let pool = PgPoolOptions::new()
            .max_connections(max_conns)
            .min_connections(0)
            .acquire_timeout(Duration::from_secs_f64(
                settings.db_command_timeout_seconds.max(1.0),
            ))
            .max_lifetime(Duration::from_secs(
                settings.db_pool_recycle_seconds.max(60),
            ))
            .test_before_acquire(true)
            .after_connect(move |conn, _meta| {
                Box::pin(async move {
                    let sql = format!(
                        "SET statement_timeout = '{stmt_timeout}ms'; \
                         SET lock_timeout = '{lock_timeout}ms'; \
                         SET idle_in_transaction_session_timeout = '{idle_tx_timeout}ms';"
                    );
                    conn.execute(sql.as_str()).await?;
                    Ok(())
                })
            })
            .connect_lazy_with(connect_opts);

        Ok(Self {
            pool,
            url: normalized,
        })
    }

    /// Оборачивает уже существующий `PgPool` (удобно в тестах).
    pub fn from_pool(pool: PgPool, url: impl Into<String>) -> Self {
        Self {
            pool,
            url: normalize_database_url(&url.into()),
        }
    }

    /// Возвращает ссылку на внутренний `PgPool`.
    pub fn pool(&self) -> &PgPool {
        &self.pool
    }

    /// Возвращает нормализованный URL (для создания отдельного `PgListener` вне пула).
    pub fn url(&self) -> &str {
        &self.url
    }

    /// Выполняет лёгкий healthcheck `SELECT 1`.
    pub async fn ping(&self) -> Result<()> {
        let _: i32 = sqlx::query_scalar("SELECT 1").fetch_one(&self.pool).await?;
        Ok(())
    }

    /// Применяет встроенные SQL-миграции под advisory lock, поддерживая чистую БД и апгрейд с Alembic `0028`.
    pub async fn run_migrations(&self) -> Result<MigrationStatus> {
        let mut conn = self.pool.acquire().await?;
        sqlx::query("SELECT pg_advisory_lock($1)")
            .bind(MIGRATION_ADVISORY_LOCK_KEY)
            .execute(&mut *conn)
            .await?;

        let res = apply_migrations_locked(&mut conn).await;

        let _ = sqlx::query("SELECT pg_advisory_unlock($1)")
            .bind(MIGRATION_ADVISORY_LOCK_KEY)
            .execute(&mut *conn)
            .await;

        res
    }

    /// Проверяет статус миграций для `/health/ready` и метрики `db_migrations_pending`.
    pub async fn migration_status(&self) -> Result<MigrationStatus> {
        // Сначала проверяем таблицу Rust-миграций `berry_schema_migrations`.
        let rust_table_exists: bool =
            sqlx::query_scalar("SELECT to_regclass('public.berry_schema_migrations') IS NOT NULL")
                .fetch_one(&self.pool)
                .await?;

        if rust_table_exists {
            let applied_rows: Vec<String> = sqlx::query_scalar(
                "SELECT version FROM berry_schema_migrations ORDER BY applied_at ASC, version ASC",
            )
            .fetch_all(&self.pool)
            .await?;

            if !applied_rows.is_empty() {
                let applied_set: HashSet<&str> = applied_rows.iter().map(String::as_str).collect();
                let pending_count = MIGRATIONS
                    .iter()
                    .filter(|m| !applied_set.contains(m.version))
                    .count() as i64;
                return Ok(MigrationStatus {
                    current: applied_rows.last().cloned(),
                    expected: LATEST_MIGRATION_VERSION.to_string(),
                    pending_count,
                    up_to_date: pending_count == 0,
                });
            }
        }

        // Совместимость с БД, уже мигрированной до Alembic `0028_v2_ops_backup_runs`.
        let alembic_exists: bool =
            sqlx::query_scalar("SELECT to_regclass('public.alembic_version') IS NOT NULL")
                .fetch_one(&self.pool)
                .await?;
        if alembic_exists {
            let alembic_rev: Option<String> =
                sqlx::query_scalar("SELECT version_num FROM alembic_version LIMIT 1")
                    .fetch_optional(&self.pool)
                    .await?;
            if alembic_rev.as_deref() == Some(LEGACY_ALEMBIC_HEAD) {
                let pending_count = MIGRATIONS
                    .iter()
                    .filter(|m| m.version != INITIAL_SCHEMA_VERSION)
                    .count() as i64;
                return Ok(MigrationStatus {
                    current: alembic_rev,
                    expected: LATEST_MIGRATION_VERSION.to_string(),
                    pending_count,
                    up_to_date: pending_count == 0,
                });
            }
            return Ok(MigrationStatus {
                current: alembic_rev,
                expected: LATEST_MIGRATION_VERSION.to_string(),
                pending_count: MIGRATIONS.len() as i64,
                up_to_date: false,
            });
        }

        Ok(MigrationStatus {
            current: None,
            expected: LATEST_MIGRATION_VERSION.to_string(),
            pending_count: MIGRATIONS.len() as i64,
            up_to_date: false,
        })
    }

    /// Создаёт недостающие месячные партиции журнала событий (`events_<class>_YYYY_MM`).
    pub async fn ensure_event_partitions(
        &self,
        months_back: i32,
        months_ahead: i32,
    ) -> Result<usize> {
        let mut conn = self.pool.acquire().await?;
        ensure_event_partitions_conn(&mut conn, months_back, months_ahead).await
    }
}

/// Проверяет, содержит ли SQL-миграция директиву `-- no-transaction` для неблокирующих DDL
/// (`CREATE INDEX CONCURRENTLY`, `ALTER TYPE ... ADD VALUE` и др.).
pub fn migration_uses_no_transaction(sql: &str) -> bool {
    sql.lines().any(|line| {
        let trimmed = line.trim();
        let Some(rest) = trimmed.strip_prefix("--") else {
            return false;
        };
        let directive = rest.trim_start();
        directive.eq_ignore_ascii_case("no-transaction")
            || directive
                .get(..14)
                .is_some_and(|prefix| prefix.eq_ignore_ascii_case("no-transaction"))
                && directive
                    .as_bytes()
                    .get(14)
                    .is_some_and(|b| b.is_ascii_whitespace() || matches!(b, b':' | b'-'))
    })
}

/// Статически проверяет инкрементальную SQL-миграцию (`version != "0001_initial_schema"`)
/// на соблюдение правил zero-downtime expand/contract:
/// запрещает `DROP COLUMN`, `RENAME COLUMN`, небезопасный `SET NOT NULL` и блокирующий
/// `CREATE [UNIQUE] INDEX` без `CONCURRENTLY` (игнорируя SQL-комментарии и строковые литералы).
pub fn check_incremental_migration_sql(version: &str, sql: &str) -> Vec<String> {
    if version == INITIAL_SCHEMA_VERSION {
        return Vec::new();
    }

    let cleaned = strip_sql_comments_and_literals(sql);
    let mut violations = Vec::new();

    if DROP_COLUMN_RE.is_match(&cleaned) {
        violations.push(format!(
            "{version}: запрещён разрушающий DROP COLUMN в инкрементальной миграции (expand/contract)"
        ));
    }
    if RENAME_COLUMN_RE.is_match(&cleaned) {
        violations.push(format!(
            "{version}: запрещён разрушающий RENAME COLUMN в инкрементальной миграции (expand/contract)"
        ));
    }
    if SET_NOT_NULL_RE.is_match(&cleaned) {
        violations.push(format!(
            "{version}: запрещён небезопасный SET NOT NULL в инкрементальной миграции (используйте NOT VALID CHECK + VALIDATE CONSTRAINT)"
        ));
    }
    for cap in CREATE_INDEX_RE.captures_iter(&cleaned) {
        if cap.get(1).is_none() {
            violations.push(format!(
                "{version}: запрещён блокирующий CREATE [UNIQUE] INDEX без CONCURRENTLY в инкрементальной миграции"
            ));
        }
    }

    violations
}

async fn apply_migrations_locked(conn: &mut sqlx::PgConnection) -> Result<MigrationStatus> {
    sqlx::query(
        "CREATE TABLE IF NOT EXISTS berry_schema_migrations (
            version VARCHAR(128) PRIMARY KEY,
            description TEXT NOT NULL,
            applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )",
    )
    .execute(&mut *conn)
    .await?;

    let applied_rows: Vec<String> =
        sqlx::query_scalar("SELECT version FROM berry_schema_migrations")
            .fetch_all(&mut *conn)
            .await?;
    let mut applied: HashSet<String> = applied_rows.into_iter().collect();

    for migration in MIGRATIONS {
        if applied.contains(migration.version) {
            continue;
        }

        let mut skip_sql = false;
        if migration.version == INITIAL_SCHEMA_VERSION {
            // Проверяем, не была ли базовая схема уже создана ранее (например, Alembic 0028).
            let core_tables_exist: bool = sqlx::query_scalar(
                "SELECT to_regclass('public.events') IS NOT NULL \
                 AND to_regclass('public.users') IS NOT NULL \
                 AND to_regclass('public.ops_backup_runs') IS NOT NULL",
            )
            .fetch_one(&mut *conn)
            .await?;
            skip_sql = core_tables_exist;
        }

        if !skip_sql {
            if migration_uses_no_transaction(migration.sql) {
                execute_migration_autocommit(conn, migration.sql).await?;
            } else {
                use sqlx::Connection as _;
                let mut tx = conn.begin().await?;
                tx.execute("SET LOCAL statement_timeout = '0'").await?;
                sqlx::raw_sql(migration.sql).execute(&mut *tx).await?;
                tx.commit().await?;
            }
        }

        sqlx::query(
            "INSERT INTO berry_schema_migrations (version, description) \
             VALUES ($1, $2) ON CONFLICT (version) DO NOTHING",
        )
        .bind(migration.version)
        .bind(migration.description)
        .execute(&mut *conn)
        .await?;
        applied.insert(migration.version.to_string());
    }

    // Гарантируем наличие месячных партиций журнала событий на текущий период.
    let _ = ensure_event_partitions_conn(conn, 1, 3).await?;

    Ok(MigrationStatus {
        current: Some(LATEST_MIGRATION_VERSION.to_string()),
        expected: LATEST_MIGRATION_VERSION.to_string(),
        pending_count: 0,
        up_to_date: true,
    })
}

async fn execute_migration_autocommit(conn: &mut sqlx::PgConnection, sql: &str) -> Result<()> {
    let previous_timeout: String = sqlx::query_scalar("SHOW statement_timeout")
        .fetch_one(&mut *conn)
        .await?;
    conn.execute("SET statement_timeout = '0'").await?;

    let statements = split_sql_statements(sql);
    let mut exec_res: Result<()> = Ok(());
    for stmt in statements {
        if let Err(err) = sqlx::raw_sql(&stmt).execute(&mut *conn).await {
            exec_res = Err(err.into());
            break;
        }
    }

    let _ = sqlx::query("SELECT set_config('statement_timeout', $1, false)")
        .bind(&previous_timeout)
        .execute(&mut *conn)
        .await;

    exec_res
}

/// Разбивает SQL-скрипт на отдельные операторы по верхнеуровневой `;` с учётом комментариев,
/// строковых литералов и dollar-quoting (`$$...$$`, `$tag$...$tag$`) для autocommit-миграций.
fn split_sql_statements(sql: &str) -> Vec<String> {
    let bytes = sql.as_bytes();
    let len = bytes.len();
    let mut i = 0usize;
    let mut start = 0usize;
    let mut out = Vec::new();

    while i < len {
        // Однострочный комментарий `-- ...`
        if bytes[i] == b'-' && i + 1 < len && bytes[i + 1] == b'-' {
            i += 2;
            while i < len && bytes[i] != b'\n' {
                i += 1;
            }
            continue;
        }
        // Блочный комментарий `/* ... */` (в PostgreSQL допускает вложенность)
        if bytes[i] == b'/' && i + 1 < len && bytes[i + 1] == b'*' {
            let mut depth = 1usize;
            i += 2;
            while i < len && depth > 0 {
                if bytes[i] == b'/' && i + 1 < len && bytes[i + 1] == b'*' {
                    depth += 1;
                    i += 2;
                } else if bytes[i] == b'*' && i + 1 < len && bytes[i + 1] == b'/' {
                    depth -= 1;
                    i += 2;
                } else {
                    i += 1;
                }
            }
            continue;
        }
        // Строковый литерал `'...'`
        if bytes[i] == b'\'' {
            i += 1;
            while i < len {
                if bytes[i] == b'\'' {
                    if i + 1 < len && bytes[i + 1] == b'\'' {
                        i += 2;
                    } else {
                        i += 1;
                        break;
                    }
                } else {
                    i += 1;
                }
            }
            continue;
        }
        // Идентификатор в двойных кавычках `"..."`
        if bytes[i] == b'"' {
            i += 1;
            while i < len {
                if bytes[i] == b'"' {
                    if i + 1 < len && bytes[i + 1] == b'"' {
                        i += 2;
                    } else {
                        i += 1;
                        break;
                    }
                } else {
                    i += 1;
                }
            }
            continue;
        }
        // Dollar-quoted строка `$tag$...$tag$`
        if bytes[i] == b'$'
            && let Some(tag_end) = parse_dollar_tag(bytes, i)
        {
            let tag = &bytes[i..=tag_end];
            i = tag_end + 1;
            while i + tag.len() <= len {
                if &bytes[i..i + tag.len()] == tag {
                    i += tag.len();
                    break;
                }
                i += 1;
            }
            continue;
        }
        if bytes[i] == b';' {
            let candidate = sql[start..i].trim();
            if !strip_sql_comments_and_literals(candidate).trim().is_empty() {
                out.push(candidate.to_string());
            }
            i += 1;
            start = i;
            continue;
        }
        i += 1;
    }

    if start < len {
        let tail = sql[start..].trim();
        if !strip_sql_comments_and_literals(tail).trim().is_empty() {
            out.push(tail.to_string());
        }
    }

    out
}

/// Удаляет SQL-комментарии (`--`, `/* */`) и содержимое строковых литералов (`'...'`, `$tag$...$tag$`),
/// сохраняя пробелы для статической проверки DDL-конструкций.
fn strip_sql_comments_and_literals(sql: &str) -> String {
    let bytes = sql.as_bytes();
    let len = bytes.len();
    let mut out = String::with_capacity(len);
    let mut i = 0usize;

    while i < len {
        if bytes[i] == b'-' && i + 1 < len && bytes[i + 1] == b'-' {
            i += 2;
            while i < len && bytes[i] != b'\n' {
                i += 1;
            }
            out.push(' ');
            continue;
        }
        if bytes[i] == b'/' && i + 1 < len && bytes[i + 1] == b'*' {
            let mut depth = 1usize;
            i += 2;
            while i < len && depth > 0 {
                if bytes[i] == b'/' && i + 1 < len && bytes[i + 1] == b'*' {
                    depth += 1;
                    i += 2;
                } else if bytes[i] == b'*' && i + 1 < len && bytes[i + 1] == b'/' {
                    depth -= 1;
                    i += 2;
                } else {
                    i += 1;
                }
            }
            out.push(' ');
            continue;
        }
        if bytes[i] == b'\'' {
            i += 1;
            while i < len {
                if bytes[i] == b'\'' {
                    if i + 1 < len && bytes[i + 1] == b'\'' {
                        i += 2;
                    } else {
                        i += 1;
                        break;
                    }
                } else {
                    i += 1;
                }
            }
            out.push_str(" '' ");
            continue;
        }
        if bytes[i] == b'$'
            && let Some(tag_end) = parse_dollar_tag(bytes, i)
        {
            let tag = &bytes[i..=tag_end];
            i = tag_end + 1;
            while i + tag.len() <= len {
                if &bytes[i..i + tag.len()] == tag {
                    i += tag.len();
                    break;
                }
                i += 1;
            }
            out.push_str(" '' ");
            continue;
        }
        // Безопасно копируем UTF-8 символ целиком.
        if let Some(ch) = sql[i..].chars().next() {
            out.push(ch);
            i += ch.len_utf8();
        } else {
            break;
        }
    }

    out
}

fn parse_dollar_tag(bytes: &[u8], start: usize) -> Option<usize> {
    if bytes.get(start) != Some(&b'$') {
        return None;
    }
    let mut j = start + 1;
    while j < bytes.len() {
        let b = bytes[j];
        if b == b'$' {
            return Some(j);
        }
        if !(b.is_ascii_alphanumeric() || b == b'_') {
            return None;
        }
        if j == start + 1 && b.is_ascii_digit() {
            return None;
        }
        j += 1;
    }
    None
}

/// Создаёт месячные партиции `events_<class>_YYYY_MM` для всех трёх классов удержания.
pub async fn ensure_event_partitions_conn(
    conn: &mut sqlx::PgConnection,
    months_back: i32,
    months_ahead: i32,
) -> Result<usize> {
    let now = Utc::now().date_naive();
    let base_year = now.year();
    let base_month = now.month() as i32;
    let mut created = 0usize;

    for offset in -months_back..=months_ahead {
        let (y, m) = add_months(base_year, base_month, offset);
        let (ny, nm) = add_months(y, m, 1);
        let start = NaiveDate::from_ymd_opt(y, m as u32, 1)
            .ok_or_else(|| AppError::internal("Некорректная дата партиции"))?;
        let end = NaiveDate::from_ymd_opt(ny, nm as u32, 1)
            .ok_or_else(|| AppError::internal("Некорректная конечная дата партиции"))?;

        for retention_class in ["default", "audit", "metrics"] {
            let part_name = format!("events_{retention_class}_{y:04}_{m:02}");
            let parent_name = format!("events_{retention_class}");
            let exists: bool = sqlx::query_scalar("SELECT to_regclass($1) IS NOT NULL")
                .bind(format!("public.{part_name}"))
                .fetch_one(&mut *conn)
                .await?;
            if !exists {
                let ddl = format!(
                    "CREATE TABLE IF NOT EXISTS public.{part_name} \
                     PARTITION OF public.{parent_name} \
                     FOR VALUES FROM ('{start} 00:00:00+00') TO ('{end} 00:00:00+00')"
                );
                conn.execute(ddl.as_str()).await?;
                created += 1;
            }
        }
    }
    Ok(created)
}

fn add_months(year: i32, month: i32, delta: i32) -> (i32, i32) {
    let total = year * 12 + (month - 1) + delta;
    let y = total.div_euclid(12);
    let m = total.rem_euclid(12) + 1;
    (y, m)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn add_months_handles_year_boundaries() {
        assert_eq!(add_months(2026, 12, 1), (2027, 1));
        assert_eq!(add_months(2026, 1, -1), (2025, 12));
        assert_eq!(add_months(2026, 12, 3), (2027, 3));
    }

    #[tokio::test]
    async fn database_debug_redacts_url_credentials() {
        let settings = Settings {
            database_url: "postgresql://berry:SuperSecretDatabasePass42@127.0.0.1:5433/berry"
                .to_string(),
            ..Default::default()
        };
        let db = Database::connect_lazy(&settings).expect("lazy pool");
        let dbg = format!("{db:?}");
        assert!(
            !dbg.contains("SuperSecretDatabasePass42"),
            "Database Debug leaked password: {dbg}"
        );
        assert!(dbg.contains("postgresql://[REDACTED]@127.0.0.1:5433/berry"));
    }

    #[test]
    fn no_transaction_directive_and_statement_splitting() {
        assert!(migration_uses_no_transaction(
            "-- no-transaction\nCREATE INDEX CONCURRENTLY ix_t ON t(a);"
        ));
        assert!(migration_uses_no_transaction(
            "-- Описание\n  -- NO-TRANSACTION: required for CONCURRENTLY\nCREATE INDEX CONCURRENTLY ix_t ON t(a);"
        ));
        assert!(!migration_uses_no_transaction(
            "-- обычная миграция\nALTER TABLE t ADD COLUMN c TEXT;"
        ));

        let script = r#"
            -- no-transaction
            CREATE INDEX CONCURRENTLY ix_a ON t(a);
            /* comment with ; inside */
            CREATE UNIQUE INDEX CONCURRENTLY ix_b ON t(b) WHERE note <> 'semi;colon';
            CREATE FUNCTION f() RETURNS void LANGUAGE plpgsql AS $$ BEGIN PERFORM 1; END; $$;
        "#;
        let stmts = split_sql_statements(script);
        assert_eq!(stmts.len(), 3);
        assert!(stmts[0].contains("ix_a"));
        assert!(stmts[1].contains("semi;colon"));
        assert!(stmts[2].contains("PERFORM 1;"));
    }

    #[test]
    fn incremental_migration_safety_check_detects_forbidden_ddl_and_ignores_comments() {
        // Базовая схема освобождена от инкрементальных проверок.
        assert!(
            check_incremental_migration_sql(
                "0001_initial_schema",
                "CREATE INDEX ix_base ON t(a); ALTER TABLE t DROP COLUMN x;"
            )
            .is_empty()
        );

        // Встроенный реестр миграций проходит проверку без нарушений.
        for m in MIGRATIONS {
            assert!(
                check_incremental_migration_sql(m.version, m.sql).is_empty(),
                "migration {} failed safety check",
                m.version
            );
        }

        // Безопасная инкрементальная миграция с комментариями и строками.
        let safe_sql = r#"
            -- no-transaction
            -- Комментарий: раньше тут был DROP COLUMN, RENAME COLUMN, SET NOT NULL, CREATE INDEX
            /* Блочный комментарий: ALTER TABLE tasks DROP COLUMN old_col; */
            ALTER TABLE tasks ADD COLUMN new_note TEXT NOT NULL DEFAULT 'DROP COLUMN safe literal';
            CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_tasks_new_note ON tasks (new_note);
            CREATE UNIQUE INDEX CONCURRENTLY ix_tasks_uniq ON tasks (workspace_id, new_note);
        "#;
        assert!(check_incremental_migration_sql("0002_safe_expand", safe_sql).is_empty());

        // Запрещённые операции в инкрементальных миграциях ловятся по отдельности.
        let drop_col = check_incremental_migration_sql(
            "0003_bad_drop",
            "ALTER TABLE tasks DROP COLUMN legacy_field;",
        );
        assert_eq!(drop_col.len(), 1);
        assert!(drop_col[0].contains("DROP COLUMN"));

        let rename_col = check_incremental_migration_sql(
            "0004_bad_rename",
            "ALTER TABLE tasks RENAME COLUMN old_name TO new_name;",
        );
        assert_eq!(rename_col.len(), 1);
        assert!(rename_col[0].contains("RENAME COLUMN"));

        let set_not_null = check_incremental_migration_sql(
            "0005_bad_not_null",
            "ALTER TABLE tasks ALTER COLUMN title SET NOT NULL;",
        );
        assert_eq!(set_not_null.len(), 1);
        assert!(set_not_null[0].contains("SET NOT NULL"));

        let blocking_idx = check_incremental_migration_sql(
            "0006_bad_index",
            "CREATE INDEX ix_blocking ON tasks (status); CREATE UNIQUE INDEX ix_uniq ON tasks (id);",
        );
        assert_eq!(blocking_idx.len(), 2);
        assert!(blocking_idx[0].contains("CONCURRENTLY"));
    }
}
