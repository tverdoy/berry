//! Политика удержания журнала событий через неблокирующее отсоединение партиций (v2, D10).
//!
//! Перед удалением каждой истёкшей месячной партиции (`default` >= 90д, `audit` >= 365д,
//! `metrics` >= 365д) снимаются снапшоты всех активных проекций и вычисляется защитная нижняя
//! граница `(base_txid, base_seq)`. Партиции отсоединяются через `DETACH PARTITION ... CONCURRENTLY`
//! и удаляются `DROP TABLE`, а `event_idempotency` очищается батчами по 500 строк.

use std::str::FromStr;
use std::sync::Arc;

use berry_core::{
    AppError, Database, Result, Settings, config::normalize_database_url, redact_str,
};
use chrono::{DateTime, Duration, Utc};
use serde::{Deserialize, Serialize};
use sqlx::{Connection, Executor, PgConnection, postgres::PgConnectOptions};

use crate::cursor::EventCursor;
use crate::partitions::{MonthlyPartition, list_monthly_partitions, parse_monthly_partition_name};
use crate::projections::{Projection, ProjectionEngine};
use crate::registry::RetentionClass;

/// Размер одного батча удаления просроченных строк `event_idempotency`.
pub const IDEMPOTENCY_PURGE_BATCH: i64 = 500;

/// Вычисленные временные пороги отсечения для всех трёх классов удержания.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct RetentionCutoffs {
    pub default_cutoff: DateTime<Utc>,
    pub audit_cutoff: DateTime<Utc>,
    pub metrics_cutoff: DateTime<Utc>,
}

impl RetentionCutoffs {
    /// Вычисляет пороги отсечения из `Settings` относительно момента `now` (UTC).
    pub fn from_settings(now: DateTime<Utc>, settings: &Settings) -> Self {
        Self {
            default_cutoff: now - Duration::days(settings.event_retention_days.max(0)),
            audit_cutoff: now - Duration::days(settings.audit_retention_days.max(0)),
            metrics_cutoff: now - Duration::days(settings.coo_event_retention_days.max(0)),
        }
    }

    /// Возвращает порог отсечения для указанного класса удержания.
    pub const fn for_class(&self, retention_class: RetentionClass) -> DateTime<Utc> {
        match retention_class {
            RetentionClass::Default => self.default_cutoff,
            RetentionClass::Audit => self.audit_cutoff,
            RetentionClass::Metrics => self.metrics_cutoff,
        }
    }
}

/// Проверяет, полностью ли истекла месячная партиция (`upper_bound <= cutoff`).
pub fn is_partition_expired(partition: &MonthlyPartition, cutoffs: &RetentionCutoffs) -> bool {
    partition.end <= cutoffs.for_class(partition.retention_class)
}

/// Вычисляет защитную минимальную границу курсора по всем активным проекциям.
pub fn compute_protective_boundary(cursors: &[EventCursor]) -> Option<EventCursor> {
    cursors.iter().copied().min()
}

/// Итоговая статистика запуска политики удержания журнала событий.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RetentionResult {
    pub deleted: i64,
    pub protected_by_projections: i64,
    pub boundary_cursor: Option<EventCursor>,
    pub default_cutoff: DateTime<Utc>,
    pub audit_cutoff: DateTime<Utc>,
    pub metrics_cutoff: DateTime<Utc>,
    pub detached_partitions: Vec<String>,
    pub idempotency_deleted: i64,
}

/// Выбирает URL PostgreSQL для привилегированных операций удержания журнала
/// (`DETACH PARTITION CONCURRENTLY`, `DROP TABLE`, очистка `event_idempotency`):
/// при наличии `settings.retention_database_url` используется выделенная роль с минимальными
/// привилегиями, иначе — основной URL `fallback_url` (`db.url()`).
pub fn select_retention_database_url(settings: &Settings, fallback_url: &str) -> String {
    match settings
        .retention_database_url
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        Some(custom) => normalize_database_url(custom),
        None => normalize_database_url(fallback_url),
    }
}

/// Открывает выделенное autocommit-соединение PostgreSQL для удержания журнала событий.
async fn open_retention_connection(
    settings: &Settings,
    fallback_url: &str,
) -> Result<PgConnection> {
    let url = select_retention_database_url(settings, fallback_url);
    let opts = PgConnectOptions::from_str(&url).map_err(|e| {
        AppError::validation(format!(
            "Некорректный URL подключения удержания журнала: {}",
            redact_str(&e.to_string())
        ))
    })?;
    let mut conn = PgConnection::connect_with(&opts).await?;
    let lock_timeout = settings.db_lock_timeout_ms;
    let idle_tx_timeout = settings.db_idle_in_transaction_timeout_ms;
    let setup_sql = format!(
        "SET lock_timeout = '{lock_timeout}ms'; \
         SET idle_in_transaction_session_timeout = '{idle_tx_timeout}ms';"
    );
    conn.execute(setup_sql.as_str()).await?;
    Ok(conn)
}

/// Применяет политику удержания журнала: снапшоты проекций, `DETACH PARTITION CONCURRENTLY` + `DROP TABLE`
/// и батчевая очистка `event_idempotency` (по 500 строк).
pub async fn apply_retention(
    db: &Database,
    settings: &Settings,
    projections: &[Arc<dyn Projection>],
) -> Result<RetentionResult> {
    apply_retention_at(db, settings, projections, Utc::now()).await
}

/// Вариант `apply_retention` с явной временной точкой `now` (удобно для детерминированных тестов).
pub async fn apply_retention_at(
    db: &Database,
    settings: &Settings,
    projections: &[Arc<dyn Projection>],
    now: DateTime<Utc>,
) -> Result<RetentionResult> {
    let cutoffs = RetentionCutoffs::from_settings(now, settings);
    let engine = ProjectionEngine::new(db.clone());

    let mut base_cursors = Vec::with_capacity(projections.len());
    for projection in projections {
        let base_cursor = engine.snapshot_projection(projection.as_ref()).await?;
        base_cursors.push(base_cursor);
    }
    let boundary = compute_protective_boundary(&base_cursors);

    let partitions = {
        let mut conn = db.pool().acquire().await?;
        list_monthly_partitions(&mut conn).await?
    };

    let mut candidates: Vec<(MonthlyPartition, i64)> = Vec::new();
    let mut protected_by_projections = 0i64;

    for partition in partitions {
        if !is_partition_expired(&partition, &cutoffs) {
            continue;
        }
        // Повторная защита имени партиции перед интерполяцией в SQL.
        if parse_monthly_partition_name(&partition.name).is_none() {
            return Err(AppError::internal(format!(
                "Недопустимое имя месячной партиции: {}",
                partition.name
            )));
        }

        if let Some(boundary_cursor) = boundary {
            let protected_sql = format!(
                "SELECT count(*) FROM {} WHERE (txid, seq) > (CAST($1 AS text)::xid8, $2)",
                partition.name
            );
            let protected_rows: i64 = sqlx::query_scalar(&protected_sql)
                .bind(boundary_cursor.txid.to_string())
                .bind(boundary_cursor.seq)
                .fetch_one(db.pool())
                .await?;
            if protected_rows > 0 {
                protected_by_projections += protected_rows;
                continue;
            }
        }

        let count_sql = format!("SELECT count(*) FROM {}", partition.name);
        let row_count: i64 = sqlx::query_scalar(&count_sql).fetch_one(db.pool()).await?;
        candidates.push((partition, row_count));
    }

    let mut retention_conn = open_retention_connection(settings, db.url()).await?;

    let retention_ops: Result<(i64, Vec<String>, i64)> = async {
        let mut deleted = 0i64;
        let mut detached_partitions = Vec::with_capacity(candidates.len());
        for (partition, row_count) in candidates {
            detach_and_drop_partition(&mut retention_conn, &partition).await?;
            deleted += row_count;
            detached_partitions.push(partition.name);
        }

        let mut idempotency_deleted = 0i64;
        for cls in RetentionClass::ALL {
            idempotency_deleted += purge_expired_idempotency(
                &mut retention_conn,
                cls,
                cutoffs.for_class(cls),
                boundary,
                IDEMPOTENCY_PURGE_BATCH,
            )
            .await?;
        }
        Ok((deleted, detached_partitions, idempotency_deleted))
    }
    .await;

    let _ = retention_conn.close().await;
    let (deleted, detached_partitions, idempotency_deleted) = retention_ops?;

    tracing::info!(
        deleted,
        detached_partitions = ?detached_partitions,
        idempotency_deleted,
        protected_by_projections,
        boundary_txid = boundary.map(|c| c.txid),
        boundary_seq = boundary.map(|c| c.seq),
        default_cutoff = %cutoffs.default_cutoff.to_rfc3339(),
        audit_cutoff = %cutoffs.audit_cutoff.to_rfc3339(),
        metrics_cutoff = %cutoffs.metrics_cutoff.to_rfc3339(),
        "event_log.retention_applied"
    );

    Ok(RetentionResult {
        deleted,
        protected_by_projections,
        boundary_cursor: boundary,
        default_cutoff: cutoffs.default_cutoff,
        audit_cutoff: cutoffs.audit_cutoff,
        metrics_cutoff: cutoffs.metrics_cutoff,
        detached_partitions,
        idempotency_deleted,
    })
}

async fn detach_and_drop_partition(
    conn: &mut PgConnection,
    partition: &MonthlyPartition,
) -> Result<()> {
    // DETACH PARTITION CONCURRENTLY обязан выполняться вне блока транзакции (autocommit).
    let parent = partition.retention_class.parent_table();
    let detach_sql = format!(
        "ALTER TABLE {parent} DETACH PARTITION {} CONCURRENTLY",
        partition.name
    );
    let drop_sql = format!("DROP TABLE IF EXISTS {}", partition.name);

    conn.execute(detach_sql.as_str()).await?;
    conn.execute(drop_sql.as_str()).await?;
    Ok(())
}

async fn purge_expired_idempotency(
    conn: &mut PgConnection,
    retention_class: RetentionClass,
    cutoff: DateTime<Utc>,
    boundary: Option<EventCursor>,
    batch_size: i64,
) -> Result<i64> {
    let mut total = 0i64;
    let batch = batch_size.max(1);

    loop {
        let rows_affected = match boundary {
            Some(boundary_cursor) => sqlx::query(
                "DELETE FROM event_idempotency \
                     WHERE (workspace_key, idempotency_key) IN ( \
                         SELECT workspace_key, idempotency_key \
                         FROM event_idempotency \
                         WHERE retention_class = $1 \
                           AND occurred_at < $2 \
                           AND event_seq <= $3 \
                         LIMIT $4 \
                     )",
            )
            .bind(retention_class.as_str())
            .bind(cutoff)
            .bind(boundary_cursor.seq)
            .bind(batch)
            .execute(&mut *conn)
            .await?
            .rows_affected(),
            None => sqlx::query(
                "DELETE FROM event_idempotency \
                     WHERE (workspace_key, idempotency_key) IN ( \
                         SELECT workspace_key, idempotency_key \
                         FROM event_idempotency \
                         WHERE retention_class = $1 \
                           AND occurred_at < $2 \
                         LIMIT $3 \
                     )",
            )
            .bind(retention_class.as_str())
            .bind(cutoff)
            .bind(batch)
            .execute(&mut *conn)
            .await?
            .rows_affected(),
        };

        let deleted_batch = rows_affected as i64;
        total += deleted_batch;
        if deleted_batch < batch {
            break;
        }
    }

    Ok(total)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::partitions::{month_bounds, partition_name};
    use chrono::TimeZone;

    fn make_partition(cls: RetentionClass, year: i32, month: u32) -> MonthlyPartition {
        let dt = Utc.with_ymd_and_hms(year, month, 1, 0, 0, 0).unwrap();
        let (start, end, y, m) = month_bounds(dt).expect("bounds");
        MonthlyPartition {
            name: partition_name(cls, y, m),
            parent_name: cls.parent_table().to_string(),
            retention_class: cls,
            year: y,
            month: m,
            start,
            end,
        }
    }

    #[test]
    fn cutoffs_and_partition_expiry_respect_each_retention_class() {
        let settings = Settings {
            event_retention_days: 90,
            audit_retention_days: 365,
            coo_event_retention_days: 365,
            ..Settings::default()
        };

        let now = Utc.with_ymd_and_hms(2026, 12, 15, 0, 0, 0).unwrap();
        let cutoffs = RetentionCutoffs::from_settings(now, &settings);

        assert_eq!(cutoffs.default_cutoff, now - Duration::days(90));
        assert_eq!(cutoffs.audit_cutoff, now - Duration::days(365));
        assert_eq!(cutoffs.metrics_cutoff, now - Duration::days(365));

        // Август 2026 заканчивается 2026-09-01 <= default_cutoff (~2026-09-16): истёк для default,
        // но ещё актуален для audit и metrics (~2025-12-15).
        let aug_default = make_partition(RetentionClass::Default, 2026, 8);
        let aug_audit = make_partition(RetentionClass::Audit, 2026, 8);
        let aug_metrics = make_partition(RetentionClass::Metrics, 2026, 8);
        assert!(is_partition_expired(&aug_default, &cutoffs));
        assert!(!is_partition_expired(&aug_audit, &cutoffs));
        assert!(!is_partition_expired(&aug_metrics, &cutoffs));

        // Сентябрь 2026 заканчивается 2026-10-01 > default_cutoff (~2026-09-16): ещё НЕ истёк целиком!
        let sep_default = make_partition(RetentionClass::Default, 2026, 9);
        assert!(!is_partition_expired(&sep_default, &cutoffs));

        // Ноябрь 2025 заканчивается 2025-12-01 <= audit_cutoff (2025-12-15): истёк для audit и metrics.
        let nov25_audit = make_partition(RetentionClass::Audit, 2025, 11);
        let nov25_metrics = make_partition(RetentionClass::Metrics, 2025, 11);
        assert!(is_partition_expired(&nov25_audit, &cutoffs));
        assert!(is_partition_expired(&nov25_metrics, &cutoffs));

        // Декабрь 2025 заканчивается 2026-01-01 > audit_cutoff (2025-12-15): ещё НЕ истёк.
        let dec25_audit = make_partition(RetentionClass::Audit, 2025, 12);
        assert!(!is_partition_expired(&dec25_audit, &cutoffs));
    }

    #[test]
    fn protective_boundary_picks_minimum_cursor_across_projections() {
        assert_eq!(compute_protective_boundary(&[]), None);
        assert_eq!(
            compute_protective_boundary(&[
                EventCursor::new(200, 50),
                EventCursor::new(150, 999),
                EventCursor::new(150, 12),
                EventCursor::new(300, 1),
            ]),
            Some(EventCursor::new(150, 12))
        );
    }

    #[test]
    fn retention_database_url_prefers_dedicated_setting_and_falls_back_to_db_url() {
        let fallback = "postgresql://berry_app:pass@db:5432/berry";

        let mut settings = Settings::default();
        assert_eq!(select_retention_database_url(&settings, fallback), fallback);

        settings.retention_database_url = Some("   ".to_string());
        assert_eq!(select_retention_database_url(&settings, fallback), fallback);

        settings.retention_database_url =
            Some("postgresql+asyncpg://berry_retention:retpass@db:5432/berry".to_string());
        assert_eq!(
            select_retention_database_url(&settings, fallback),
            "postgresql://berry_retention:retpass@db:5432/berry"
        );
    }
}
