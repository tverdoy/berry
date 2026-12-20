//! Трёхкорзинный rate limiter и временная блокировка попыток входа:
//! `(username, ip)`, `ip` (защита от password spraying) и `username` (защита от перебора).

use berry_core::{Actor, AppError, Result, Settings};
use chrono::{DateTime, Duration, Utc};
use serde_json::json;
use sqlx::{PgConnection, PgPool};
use uuid::Uuid;

use crate::events::{IDENTITY_LOGIN_BLOCKED, publish_audit};

/// Состояние блокировки попыток входа.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LockoutState {
    pub attempts: i64,
    pub blocked_until: Option<DateTime<Utc>>,
    pub bucket: Option<&'static str>,
}

impl LockoutState {
    /// Возвращает `true`, если вход в данный момент заблокирован.
    pub const fn is_blocked(&self) -> bool {
        self.blocked_until.is_some()
    }

    /// Возвращает оставшееся время блокировки в секундах (минимум `1`, если заблокировано).
    pub fn retry_after_seconds(&self, now: DateTime<Utc>) -> Option<u64> {
        let until = self.blocked_until?;
        let remaining = (until - now).num_seconds().max(1);
        u64::try_from(remaining).ok()
    }
}

/// Записывает факт попытки входа в таблицу `login_attempts`.
pub async fn record_login_attempt(
    conn: &mut PgConnection,
    username: &str,
    source: &str,
    succeeded: bool,
) -> Result<Uuid> {
    let id = Uuid::new_v4();
    let now = Utc::now();
    sqlx::query(
        "INSERT INTO login_attempts (id, username, source, succeeded, attempted_at) \
         VALUES ($1, $2, $3, $4, $5)",
    )
    .bind(id)
    .bind(username)
    .bind(source)
    .bind(succeeded)
    .bind(now)
    .execute(&mut *conn)
    .await?;
    Ok(id)
}

/// Чистая оценка серии неудачных попыток (отсортированных по убыванию `attempted_at`).
///
/// Проверяет, была ли в пределах `lockout_seconds` от `now` точка, перед которой в окне
/// `window_seconds` накопилось `>= limit` неудачных попыток. Блокировка держится полный
/// срок `lockout_seconds`, даже если `lockout_seconds > window_seconds`.
pub fn evaluate_timestamps(
    timestamps_desc: &[DateTime<Utc>],
    limit: i64,
    window_seconds: i64,
    lockout_seconds: i64,
    now: DateTime<Utc>,
) -> (i64, Option<DateTime<Utc>>) {
    if timestamps_desc.is_empty() || limit <= 0 {
        return (0, None);
    }
    let window = Duration::seconds(window_seconds.max(1));
    let lockout = Duration::seconds(lockout_seconds.max(1));

    let recent_cutoff = now - window;
    let recent_window_count = timestamps_desc
        .iter()
        .filter(|&&ts| ts >= recent_cutoff)
        .count() as i64;

    for (idx, &ts) in timestamps_desc.iter().enumerate() {
        let blocked_until = ts + lockout;
        if blocked_until <= now {
            break;
        }
        let burst_start = ts - window;
        let mut burst_count: i64 = 0;
        for &earlier in &timestamps_desc[idx..] {
            if earlier >= burst_start {
                burst_count += 1;
            } else {
                break;
            }
        }
        if burst_count >= limit {
            return (recent_window_count.max(burst_count), Some(blocked_until));
        }
    }

    (recent_window_count, None)
}

async fn fetch_bucket_failures(
    conn: &mut PgConnection,
    lookback_since: DateTime<Utc>,
    username: Option<&str>,
    source: Option<&str>,
) -> Result<Vec<DateTime<Utc>>> {
    let rows: Vec<DateTime<Utc>> = match (username, source) {
        (Some(u), Some(s)) => {
            sqlx::query_scalar(
                "SELECT attempted_at FROM login_attempts \
                 WHERE succeeded = false AND attempted_at >= $1 \
                   AND username = $2 AND source = $3 \
                 ORDER BY attempted_at DESC",
            )
            .bind(lookback_since)
            .bind(u)
            .bind(s)
            .fetch_all(&mut *conn)
            .await?
        }
        (None, Some(s)) => {
            sqlx::query_scalar(
                "SELECT attempted_at FROM login_attempts \
                 WHERE succeeded = false AND attempted_at >= $1 \
                   AND source = $2 \
                 ORDER BY attempted_at DESC",
            )
            .bind(lookback_since)
            .bind(s)
            .fetch_all(&mut *conn)
            .await?
        }
        (Some(u), None) => {
            sqlx::query_scalar(
                "SELECT attempted_at FROM login_attempts \
                 WHERE succeeded = false AND attempted_at >= $1 \
                   AND username = $2 \
                 ORDER BY attempted_at DESC",
            )
            .bind(lookback_since)
            .bind(u)
            .fetch_all(&mut *conn)
            .await?
        }
        (None, None) => Vec::new(),
    };
    Ok(rows)
}

/// Вычисляет состояние блокировки по трём независимым корзинам: `(username, ip)`, `ip`, `username`.
pub async fn evaluate_lockout(
    conn: &mut PgConnection,
    settings: &Settings,
    username: &str,
    source: &str,
    now: Option<DateTime<Utc>>,
) -> Result<LockoutState> {
    let moment = now.unwrap_or_else(Utc::now);
    let pair_limit = settings.login_rate_limit_attempts;
    let ip_limit = pair_limit.max(settings.login_ip_rate_limit_attempts);
    let user_limit = pair_limit.max(settings.login_user_rate_limit_attempts);
    let window = settings.login_rate_limit_window_seconds;
    let lockout = settings.login_lockout_seconds;

    // Расширенное окно выборки `max(window, lockout) + window` гарантирует полный срок lockout.
    let lookback_since = moment - Duration::seconds(window.max(lockout) + window);

    let pair_ts = fetch_bucket_failures(conn, lookback_since, Some(username), Some(source)).await?;
    let (pair_attempts, pair_until) =
        evaluate_timestamps(&pair_ts, pair_limit, window, lockout, moment);

    let ip_ts = fetch_bucket_failures(conn, lookback_since, None, Some(source)).await?;
    let (ip_attempts, ip_until) = evaluate_timestamps(&ip_ts, ip_limit, window, lockout, moment);

    let user_ts = fetch_bucket_failures(conn, lookback_since, Some(username), None).await?;
    let (user_attempts, user_until) =
        evaluate_timestamps(&user_ts, user_limit, window, lockout, moment);

    let mut best: Option<(DateTime<Utc>, i64, &'static str)> = None;
    for candidate in [
        pair_until.map(|u| (u, pair_attempts, "pair")),
        ip_until.map(|u| (u, ip_attempts, "ip")),
        user_until.map(|u| (u, user_attempts, "user")),
    ]
    .into_iter()
    .flatten()
    {
        if best.is_none_or(|cur| candidate.0 > cur.0) {
            best = Some(candidate);
        }
    }

    Ok(match best {
        Some((blocked_until, attempts, bucket)) => LockoutState {
            attempts,
            blocked_until: Some(blocked_until),
            bucket: Some(bucket),
        },
        None => LockoutState {
            attempts: pair_attempts,
            blocked_until: None,
            bucket: None,
        },
    })
}

/// Проверяет лимит попыток входа и при превышении публикует `identity.login_blocked`
/// в независимой транзакции пула, возвращая HTTP 429 `rate_limited`.
pub async fn check_login_rate_limit(
    pool: &PgPool,
    conn: &mut PgConnection,
    settings: &Settings,
    username: &str,
    source: &str,
) -> Result<()> {
    let now = Utc::now();
    let state = evaluate_lockout(conn, settings, username, source, Some(now)).await?;
    if state.is_blocked() {
        publish_audit(
            pool,
            IDENTITY_LOGIN_BLOCKED,
            json!({
                "username": username,
                "source": source,
                "attempts": state.attempts,
                "lockout_seconds": settings.login_lockout_seconds,
            }),
            None,
            Actor::system("auth"),
        )
        .await;
        return Err(AppError::rate_limited(
            "Слишком много попыток входа. Повторите позже.",
            state.retry_after_seconds(now),
        ));
    }
    Ok(())
}

/// Удаляет устаревшие записи из `login_attempts` старше `retention_days` дней.
pub async fn cleanup_old_login_attempts(pool: &PgPool, retention_days: i64) -> Result<u64> {
    let cutoff = Utc::now() - Duration::days(retention_days.max(1));
    let res = sqlx::query("DELETE FROM login_attempts WHERE attempted_at < $1")
        .bind(cutoff)
        .execute(pool)
        .await?;
    Ok(res.rows_affected())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn evaluate_timestamps_holds_lockout_beyond_counting_window() {
        let base = Utc::now();
        // 5 неудачных попыток с интервалом 10 секунд, отсортированные по убыванию.
        let attempts_desc: Vec<DateTime<Utc>> = (0..5)
            .rev()
            .map(|i| base + Duration::seconds(i * 10))
            .collect();

        // Через 10 минут (window = 5 мин, lockout = 15 мин): блокировка всё ещё активна.
        let at_10m = base + Duration::minutes(10);
        let (count_10m, until_10m) = evaluate_timestamps(&attempts_desc, 5, 300, 900, at_10m);
        assert_eq!(count_10m, 5);
        assert_eq!(
            until_10m,
            Some(base + Duration::seconds(40) + Duration::seconds(900))
        );

        // Через 16 минут: срок lockout истёк.
        let at_16m = base + Duration::minutes(16);
        let (count_16m, until_16m) = evaluate_timestamps(&attempts_desc, 5, 300, 900, at_16m);
        assert_eq!(count_16m, 0);
        assert_eq!(until_16m, None);
    }

    #[test]
    fn evaluate_timestamps_does_not_block_below_limit_or_spread_outside_window() {
        let base = Utc::now();
        // 4 попытки при пороге 5 — не блокируется.
        let four: Vec<DateTime<Utc>> = (0..4)
            .rev()
            .map(|i| base + Duration::seconds(i * 10))
            .collect();
        let (count, until) = evaluate_timestamps(&four, 5, 300, 900, base + Duration::seconds(45));
        assert_eq!(count, 4);
        assert!(until.is_none());

        // 5 попыток с шагом 100с (разброс 400с > окна 300с) — в окне 300с максимум 4 попытки.
        let spread: Vec<DateTime<Utc>> = (0..5)
            .rev()
            .map(|i| base + Duration::seconds(i * 100))
            .collect();
        let (_, until_spread) =
            evaluate_timestamps(&spread, 5, 300, 900, base + Duration::seconds(410));
        assert!(until_spread.is_none());
    }
}
