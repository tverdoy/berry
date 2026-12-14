//! Управление 2-уровневыми месячными партициями таблицы `events` (v2, D10).

use berry_core::{AppError, Result};
use chrono::{DateTime, Datelike, NaiveDate, TimeZone, Utc};
use sqlx::{Executor, PgConnection};

use crate::registry::RetentionClass;

/// Имя фоновой задачи создания будущих месячных партиций журнала.
pub const ENSURE_PARTITIONS_JOB: &str = "events.ensure_partitions";

/// Месячная партиция журнала событий с границами UTC `[start, end)`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MonthlyPartition {
    pub name: String,
    pub parent_name: String,
    pub retention_class: RetentionClass,
    pub year: i32,
    pub month: u32,
    pub start: DateTime<Utc>,
    pub end: DateTime<Utc>,
}

/// Сдвигает `(year, month)` на `delta` месяцев с корректным переходом через границы года.
pub fn shift_month(year: i32, month: u32, delta: i32) -> (i32, u32) {
    let total = year * 12 + (month as i32 - 1) + delta;
    let shifted_year = total.div_euclid(12);
    let shifted_month = (total.rem_euclid(12) + 1) as u32;
    (shifted_year, shifted_month)
}

/// Возвращает границы UTC-месяца `[start, end)` и пару `(year, month)` для заданной даты.
pub fn month_bounds(moment: DateTime<Utc>) -> Result<(DateTime<Utc>, DateTime<Utc>, i32, u32)> {
    let year = moment.year();
    let month = moment.month();
    let start_date = NaiveDate::from_ymd_opt(year, month, 1)
        .ok_or_else(|| AppError::internal("Некорректная начальная дата месячной партиции"))?;
    let (next_year, next_month) = shift_month(year, month, 1);
    let end_date = NaiveDate::from_ymd_opt(next_year, next_month, 1)
        .ok_or_else(|| AppError::internal("Некорректная конечная дата месячной партиции"))?;

    let start_naive = start_date
        .and_hms_opt(0, 0, 0)
        .ok_or_else(|| AppError::internal("Некорректное время начала партиции"))?;
    let end_naive = end_date
        .and_hms_opt(0, 0, 0)
        .ok_or_else(|| AppError::internal("Некорректное время конца партиции"))?;

    Ok((
        Utc.from_utc_datetime(&start_naive),
        Utc.from_utc_datetime(&end_naive),
        year,
        month,
    ))
}

/// Формирует каноническое имя месячной партиции `events_<class>_<YYYY>_<MM>`.
pub fn partition_name(retention_class: RetentionClass, year: i32, month: u32) -> String {
    format!("events_{}_{year:04}_{month:02}", retention_class.as_str())
}

/// Строго разбирает и валидирует имя месячной партиции `^events_(default|audit|metrics)_(\d{4})_(\d{2})$`.
///
/// Гарантирует защиту от SQL-инъекций перед подстановкой имени таблицы в DDL/DML.
pub fn parse_monthly_partition_name(name: &str) -> Option<(RetentionClass, i32, u32)> {
    let rest = name.strip_prefix("events_")?;
    let (class_part, date_part) = rest.split_once('_')?;
    let retention_class = RetentionClass::parse(class_part)?;
    let (year_part, month_part) = date_part.split_once('_')?;
    if year_part.len() != 4
        || month_part.len() != 2
        || !year_part.bytes().all(|b| b.is_ascii_digit())
        || !month_part.bytes().all(|b| b.is_ascii_digit())
    {
        return None;
    }
    let year = year_part.parse::<i32>().ok()?;
    let month = month_part.parse::<u32>().ok()?;
    if !(1..=12).contains(&month) {
        return None;
    }
    Some((retention_class, year, month))
}

/// Гарантирует существование месячной партиции для `(retention_class, occurred_at)`.
///
/// Если партиция уже существует (`to_regclass`), DDL не выполняется (безопасно для роли `berry_app`).
pub async fn ensure_partition_for(
    conn: &mut PgConnection,
    retention_class: RetentionClass,
    occurred_at: DateTime<Utc>,
) -> Result<String> {
    let (start, end, year, month) = month_bounds(occurred_at)?;
    let name = partition_name(retention_class, year, month);
    let parent = retention_class.parent_table();

    let exists: bool = sqlx::query_scalar("SELECT to_regclass($1) IS NOT NULL")
        .bind(&name)
        .fetch_one(&mut *conn)
        .await?;
    if exists {
        return Ok(name);
    }

    // Имя сформировано строго из enum RetentionClass и целочисленных year/month.
    let create_sql = format!(
        "CREATE TABLE IF NOT EXISTS {name} PARTITION OF {parent} \
         FOR VALUES FROM ('{}') TO ('{}')",
        start.format("%Y-%m-%d %H:%M:%S+00"),
        end.format("%Y-%m-%d %H:%M:%S+00"),
    );
    conn.execute(create_sql.as_str()).await?;

    // Применяем ролевые права и владельца для новой партиции (если роли существуют).
    let grant_sql = format!(
        "DO $$ \
         BEGIN \
             IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'berry_app') THEN \
                 REVOKE UPDATE, DELETE, TRUNCATE ON {name} FROM berry_app; \
                 GRANT SELECT, INSERT ON {name} TO berry_app; \
             END IF; \
             IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'berry_retention') THEN \
                 ALTER TABLE {name} OWNER TO berry_retention; \
             END IF; \
         EXCEPTION WHEN insufficient_privilege THEN \
             NULL; \
         END $$;"
    );
    conn.execute(grant_sql.as_str()).await?;

    Ok(name)
}

/// Заблаговременно создаёт месячные партиции для всех трёх классов удержания.
pub async fn ensure_event_partitions(
    conn: &mut PgConnection,
    now: Option<DateTime<Utc>>,
    months_back: i32,
    months_ahead: i32,
) -> Result<Vec<String>> {
    let moment = now.unwrap_or_else(Utc::now);
    let mut created = Vec::new();

    for delta in -months_back..=months_ahead {
        let (year, month) = shift_month(moment.year(), moment.month(), delta);
        let date = NaiveDate::from_ymd_opt(year, month, 1)
            .ok_or_else(|| AppError::internal("Некорректная дата партиции"))?;
        let naive = date
            .and_hms_opt(0, 0, 0)
            .ok_or_else(|| AppError::internal("Некорректное время партиции"))?;
        let target = Utc.from_utc_datetime(&naive);

        for retention_class in RetentionClass::ALL {
            let name = partition_name(retention_class, year, month);
            let existed: bool = sqlx::query_scalar("SELECT to_regclass($1) IS NOT NULL")
                .bind(&name)
                .fetch_one(&mut *conn)
                .await?;
            let _ = ensure_partition_for(conn, retention_class, target).await?;
            if !existed {
                created.push(name);
            }
        }
    }

    if !created.is_empty() {
        tracing::info!(
            created_count = created.len(),
            partitions = ?created,
            "event_log.partitions_ensured"
        );
    }

    Ok(created)
}

/// Возвращает все присоединённые месячные партиции `events`, отсортированные по времени и классу.
pub async fn list_monthly_partitions(conn: &mut PgConnection) -> Result<Vec<MonthlyPartition>> {
    let rows: Vec<(String, String)> = sqlx::query_as(
        "SELECT c.relname::text AS child_name, p.relname::text AS parent_name \
         FROM pg_inherits i \
         JOIN pg_class c ON c.oid = i.inhrelid \
         JOIN pg_class p ON p.oid = i.inhparent \
         JOIN pg_namespace n ON n.oid = c.relnamespace \
         WHERE n.nspname = current_schema() \
           AND p.relname IN ('events_default', 'events_audit', 'events_metrics') \
         ORDER BY c.relname",
    )
    .fetch_all(&mut *conn)
    .await?;

    let mut partitions = Vec::with_capacity(rows.len());
    for (child_name, parent_name) in rows {
        let Some((retention_class, year, month)) = parse_monthly_partition_name(&child_name) else {
            continue;
        };
        let Some(start_date) = NaiveDate::from_ymd_opt(year, month, 1) else {
            continue;
        };
        let (next_year, next_month) = shift_month(year, month, 1);
        let Some(end_date) = NaiveDate::from_ymd_opt(next_year, next_month, 1) else {
            continue;
        };
        let Some(start_naive) = start_date.and_hms_opt(0, 0, 0) else {
            continue;
        };
        let Some(end_naive) = end_date.and_hms_opt(0, 0, 0) else {
            continue;
        };

        partitions.push(MonthlyPartition {
            name: child_name,
            parent_name,
            retention_class,
            year,
            month,
            start: Utc.from_utc_datetime(&start_naive),
            end: Utc.from_utc_datetime(&end_naive),
        });
    }

    partitions.sort_by(|a, b| {
        a.start
            .cmp(&b.start)
            .then_with(|| a.retention_class.cmp(&b.retention_class))
    });
    Ok(partitions)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn shift_month_and_bounds_handle_year_rollover() {
        assert_eq!(shift_month(2026, 12, 1), (2027, 1));
        assert_eq!(shift_month(2026, 1, -1), (2025, 12));
        assert_eq!(shift_month(2026, 6, 12), (2027, 6));

        let moment = Utc.with_ymd_and_hms(2026, 12, 19, 15, 30, 0).unwrap();
        let (start, end, y, m) = month_bounds(moment).expect("bounds");
        assert_eq!((y, m), (2026, 12));
        assert_eq!(start, Utc.with_ymd_and_hms(2026, 12, 1, 0, 0, 0).unwrap());
        assert_eq!(end, Utc.with_ymd_and_hms(2027, 1, 1, 0, 0, 0).unwrap());
    }

    #[test]
    fn parse_monthly_partition_name_is_strict() {
        assert_eq!(
            parse_monthly_partition_name("events_default_2026_05"),
            Some((RetentionClass::Default, 2026, 5))
        );
        assert_eq!(
            parse_monthly_partition_name("events_audit_2025_12"),
            Some((RetentionClass::Audit, 2025, 12))
        );
        assert_eq!(
            parse_monthly_partition_name("events_metrics_2027_01"),
            Some((RetentionClass::Metrics, 2027, 1))
        );
        assert_eq!(parse_monthly_partition_name("events_default_2026_00"), None);
        assert_eq!(parse_monthly_partition_name("events_default_2026_13"), None);
        assert_eq!(parse_monthly_partition_name("events_other_2026_05"), None);
        assert_eq!(
            parse_monthly_partition_name("events_default_2026_05; DROP TABLE events"),
            None
        );
        assert_eq!(parse_monthly_partition_name("events_default_26_05"), None);
    }
}
