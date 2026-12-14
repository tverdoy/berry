//! Проекции (read-модели): `(txid, seq)`, `FOR UPDATE SKIP LOCKED`, `REPEATABLE READ` снапшоты (v2, D10).

use std::collections::BTreeMap;

use async_trait::async_trait;
use berry_core::{AppError, Database, Result, Xid8};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::{PgConnection, PgPool};

use crate::cursor::{EventCursor, ZERO_CURSOR};
use crate::models::{EventRecord, GLOBAL_WORKSPACE_KEY};
use crate::reader::{global_head_cursor_conn, read_journal};

/// Размер батча событий проекции по умолчанию.
pub const DEFAULT_BATCH_SIZE: i64 = 500;

/// Имя встроенной проекции активности по workspace и типам событий.
pub const WORKSPACE_ACTIVITY_PROJECTION_NAME: &str = "workspace_activity";

/// Асинхронный контракт read-модели (проекции) журнала событий.
#[async_trait]
pub trait Projection: Send + Sync {
    /// Уникальное имя проекции в таблицах `projection_checkpoints` и `projection_snapshots`.
    fn name(&self) -> &str;

    /// Применяет батч событий в порядке `(txid, seq)` внутри транзакции чекпоинта.
    async fn apply_batch(&self, conn: &mut PgConnection, events: &[EventRecord]) -> Result<()>;

    /// Полностью очищает таблицы read-модели перед пересборкой.
    async fn reset(&self, conn: &mut PgConnection) -> Result<()>;

    /// Сериализует текущее состояние проекции для `projection_snapshots`.
    async fn snapshot(&self, conn: &mut PgConnection) -> Result<Value> {
        let _ = conn;
        Ok(json!({}))
    }

    /// Восстанавливает состояние проекции из снапшота перед доигрыванием хвоста журнала.
    async fn restore(&self, conn: &mut PgConnection, state: &Value) -> Result<()> {
        let _ = (conn, state);
        Ok(())
    }
}

/// Метрика отставания проекции от головы журнала событий.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ProjectionLag {
    pub projection: String,
    pub last_cursor: EventCursor,
    pub head_cursor: EventCursor,
    pub lag_events: i64,
    pub eventual: bool,
}

/// Сохранённый снапшот проекции из таблицы `projection_snapshots`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProjectionSnapshotRecord {
    pub name: String,
    pub base_cursor: EventCursor,
    pub state: Value,
    pub created_at: DateTime<Utc>,
}

/// Строка read-модели `workspace_activity`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct WorkspaceActivityRow {
    pub workspace_key: String,
    pub event_type: String,
    pub event_count: i64,
    pub last_seq: i64,
    pub last_occurred_at: DateTime<Utc>,
}

/// Движок управления проекциями: `apply_pending`, `catch_up`, `rebuild`, `snapshot_projection`, `projection_lag`.
#[derive(Clone, Debug)]
pub struct ProjectionEngine {
    db: Database,
    batch_size: i64,
}

impl ProjectionEngine {
    /// Создаёт движок проекций поверх пула БД с батчем по умолчанию (`500`).
    pub fn new(db: Database) -> Self {
        Self {
            db,
            batch_size: DEFAULT_BATCH_SIZE,
        }
    }

    /// Переопределяет размер батча по умолчанию.
    pub fn with_batch_size(mut self, batch_size: i64) -> Self {
        self.batch_size = batch_size.max(1);
        self
    }

    /// Читает текущую контрольную точку проекции `(last_txid, last_seq)`.
    pub async fn get_checkpoint(&self, name: &str) -> Result<EventCursor> {
        let mut conn = self.db.pool().acquire().await?;
        get_checkpoint_conn(&mut conn, name).await
    }

    /// Читает сохранённый снапшот проекции из `projection_snapshots`.
    pub async fn get_snapshot(&self, name: &str) -> Result<Option<ProjectionSnapshotRecord>> {
        let mut conn = self.db.pool().acquire().await?;
        get_snapshot_conn(&mut conn, name).await
    }

    /// Применяет один батч новых событий под эксклюзивным локом `FOR UPDATE SKIP LOCKED`.
    ///
    /// Если другая реплика воркера уже держит лок чекпоинта, немедленно возвращает `Ok(0)`
    /// без блокировки и без повторного применения батча.
    pub async fn apply_pending(
        &self,
        projection: &dyn Projection,
        batch_size: Option<i64>,
    ) -> Result<usize> {
        let batch = batch_size.unwrap_or(self.batch_size).max(1);
        let mut tx = self.db.pool().begin().await?;

        ensure_checkpoint_row(&mut tx, projection.name()).await?;

        let locked: Option<(i64, i64)> = sqlx::query_as(
            "SELECT last_txid::text::bigint AS last_txid, last_seq \
             FROM projection_checkpoints \
             WHERE name = $1 \
             FOR UPDATE SKIP LOCKED",
        )
        .bind(projection.name())
        .fetch_optional(&mut *tx)
        .await?;

        let Some((last_txid_raw, last_seq)) = locked else {
            tx.rollback().await?;
            return Ok(0);
        };

        let cursor = EventCursor::new(Xid8::from_i64(last_txid_raw).0, last_seq);
        let events = read_journal(&mut tx, Some(cursor), None, batch, true).await?;
        let applied = events.len();

        if let Some(last) = events.last() {
            projection.apply_batch(&mut tx, &events).await?;
            update_checkpoint_conn(&mut tx, projection.name(), last.cursor()).await?;
        }

        tx.commit().await?;
        Ok(applied)
    }

    /// Догоняет журнал событий до текущего безопасного водяного знака `xmin`.
    pub async fn catch_up(
        &self,
        projection: &dyn Projection,
        batch_size: Option<i64>,
    ) -> Result<usize> {
        let mut total = 0usize;
        loop {
            let applied = self.apply_pending(projection, batch_size).await?;
            total += applied;
            if applied == 0 {
                return Ok(total);
            }
        }
    }

    /// Снимает согласованный read-only `REPEATABLE READ` снапшот проекции без блокировки писателей
    /// и сохраняет его в `projection_snapshots`. Возвращает базовый курсор `(base_txid, base_seq)`.
    pub async fn snapshot_projection(&self, projection: &dyn Projection) -> Result<EventCursor> {
        let mut rr_tx = self.db.pool().begin().await?;
        sqlx::query("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            .execute(&mut *rr_tx)
            .await?;

        let base_cursor = get_checkpoint_conn(&mut rr_tx, projection.name()).await?;
        let state = projection.snapshot(&mut rr_tx).await?;
        rr_tx.commit().await?;

        sqlx::query(
            "INSERT INTO projection_snapshots (name, base_txid, base_seq, state, created_at) \
             VALUES ($1, CAST($2 AS text)::xid8, $3, CAST($4 AS jsonb), now()) \
             ON CONFLICT (name) DO UPDATE \
             SET base_txid = EXCLUDED.base_txid, \
                 base_seq = EXCLUDED.base_seq, \
                 state = EXCLUDED.state, \
                 created_at = now()",
        )
        .bind(projection.name())
        .bind(base_cursor.txid.to_string())
        .bind(base_cursor.seq)
        .bind(&state)
        .execute(self.db.pool())
        .await?;

        Ok(base_cursor)
    }

    /// Пересобирает проекцию под эксклюзивной блокировкой `FOR UPDATE` чекпоинта.
    ///
    /// При `use_snapshot = true` восстанавливает состояние из `projection_snapshots` и доигрывает
    /// события после `(base_txid, base_seq)`; при `false` начинает строго с `ZERO_CURSOR`.
    pub async fn rebuild(
        &self,
        projection: &dyn Projection,
        use_snapshot: bool,
        batch_size: Option<i64>,
    ) -> Result<usize> {
        let batch = batch_size.unwrap_or(self.batch_size).max(1);
        let mut tx = self.db.pool().begin().await?;

        ensure_checkpoint_row(&mut tx, projection.name()).await?;
        let _: (i64, i64) = sqlx::query_as(
            "SELECT last_txid::text::bigint AS last_txid, last_seq \
             FROM projection_checkpoints \
             WHERE name = $1 \
             FOR UPDATE",
        )
        .bind(projection.name())
        .fetch_one(&mut *tx)
        .await?;

        let snap = if use_snapshot {
            get_snapshot_conn(&mut tx, projection.name()).await?
        } else {
            None
        };

        projection.reset(&mut tx).await?;
        let (base_cursor, from_snapshot) = match snap {
            Some(record) => {
                projection.restore(&mut tx, &record.state).await?;
                (record.base_cursor, true)
            }
            None => (ZERO_CURSOR, false),
        };
        update_checkpoint_conn(&mut tx, projection.name(), base_cursor).await?;

        let mut cursor = base_cursor;
        let mut total = 0usize;
        loop {
            let events = read_journal(&mut tx, Some(cursor), None, batch, true).await?;
            if events.is_empty() {
                break;
            }
            projection.apply_batch(&mut tx, &events).await?;
            if let Some(last) = events.last() {
                cursor = last.cursor();
                update_checkpoint_conn(&mut tx, projection.name(), cursor).await?;
            }
            total += events.len();
        }

        tx.commit().await?;

        tracing::info!(
            projection = projection.name(),
            base_txid = base_cursor.txid,
            base_seq = base_cursor.seq,
            applied = total,
            from_snapshot,
            "projection.rebuilt"
        );

        Ok(total)
    }

    /// Вычисляет отставание проекции от головы журнала (`lag_events`, `eventual`).
    pub async fn projection_lag(&self, projection: &dyn Projection) -> Result<ProjectionLag> {
        self.projection_lag_by_name(projection.name()).await
    }

    /// Вычисляет отставание проекции по её имени.
    pub async fn projection_lag_by_name(&self, name: &str) -> Result<ProjectionLag> {
        let mut conn = self.db.pool().acquire().await?;
        let last_cursor = get_checkpoint_conn(&mut conn, name).await?;
        let head_cursor = global_head_cursor_conn(&mut conn).await?;

        let lag_events: i64 = sqlx::query_scalar(
            "SELECT count(*) \
             FROM events \
             WHERE (txid, seq) > (CAST($1 AS text)::xid8, $2)",
        )
        .bind(last_cursor.txid.to_string())
        .bind(last_cursor.seq)
        .fetch_one(&mut *conn)
        .await?;

        Ok(ProjectionLag {
            projection: name.to_string(),
            last_cursor,
            head_cursor,
            lag_events,
            eventual: lag_events > 0,
        })
    }
}

async fn ensure_checkpoint_row(conn: &mut PgConnection, name: &str) -> Result<()> {
    sqlx::query(
        "INSERT INTO projection_checkpoints (name, last_txid, last_seq) \
         VALUES ($1, '0'::xid8, 0) \
         ON CONFLICT (name) DO NOTHING",
    )
    .bind(name)
    .execute(&mut *conn)
    .await?;
    Ok(())
}

async fn get_checkpoint_conn(conn: &mut PgConnection, name: &str) -> Result<EventCursor> {
    let row: Option<(i64, i64)> = sqlx::query_as(
        "SELECT last_txid::text::bigint AS last_txid, last_seq \
         FROM projection_checkpoints \
         WHERE name = $1",
    )
    .bind(name)
    .fetch_optional(&mut *conn)
    .await?;

    Ok(match row {
        Some((txid_raw, seq)) => EventCursor::new(Xid8::from_i64(txid_raw).0, seq),
        None => ZERO_CURSOR,
    })
}

async fn update_checkpoint_conn(
    conn: &mut PgConnection,
    name: &str,
    cursor: EventCursor,
) -> Result<()> {
    sqlx::query(
        "INSERT INTO projection_checkpoints (name, last_txid, last_seq, updated_at) \
         VALUES ($1, CAST($2 AS text)::xid8, $3, now()) \
         ON CONFLICT (name) DO UPDATE \
         SET last_txid = EXCLUDED.last_txid, \
             last_seq = EXCLUDED.last_seq, \
             updated_at = now()",
    )
    .bind(name)
    .bind(cursor.txid.to_string())
    .bind(cursor.seq)
    .execute(&mut *conn)
    .await?;
    Ok(())
}

async fn get_snapshot_conn(
    conn: &mut PgConnection,
    name: &str,
) -> Result<Option<ProjectionSnapshotRecord>> {
    let row: Option<(String, i64, i64, Value, DateTime<Utc>)> = sqlx::query_as(
        "SELECT name, base_txid::text::bigint AS base_txid, base_seq, state, created_at \
         FROM projection_snapshots \
         WHERE name = $1",
    )
    .bind(name)
    .fetch_optional(&mut *conn)
    .await?;

    Ok(row.map(
        |(n, txid_raw, base_seq, state, created_at)| ProjectionSnapshotRecord {
            name: n,
            base_cursor: EventCursor::new(Xid8::from_i64(txid_raw).0, base_seq),
            state,
            created_at,
        },
    ))
}

/// Проекция счётчиков событий по workspace и типу (`workspace_activity`).
#[derive(Debug, Default, Clone, Copy)]
pub struct WorkspaceActivityProjection;

impl WorkspaceActivityProjection {
    /// Читает состояние read-модели `workspace_activity` (опционально для одного `workspace_key`).
    pub async fn read_state(
        pool: &PgPool,
        workspace_key: Option<&str>,
    ) -> Result<Vec<WorkspaceActivityRow>> {
        let mut conn = pool.acquire().await?;
        Self::read_state_conn(&mut conn, workspace_key).await
    }

    /// Читает состояние read-модели `workspace_activity` через открытое соединение.
    pub async fn read_state_conn(
        conn: &mut PgConnection,
        workspace_key: Option<&str>,
    ) -> Result<Vec<WorkspaceActivityRow>> {
        let rows: Vec<(String, String, i64, i64, DateTime<Utc>)> = match workspace_key {
            Some(key) => {
                sqlx::query_as(
                    "SELECT workspace_key, event_type, event_count, last_seq, last_occurred_at \
                     FROM workspace_activity \
                     WHERE workspace_key = $1 \
                     ORDER BY workspace_key ASC, event_type ASC",
                )
                .bind(key)
                .fetch_all(&mut *conn)
                .await?
            }
            None => {
                sqlx::query_as(
                    "SELECT workspace_key, event_type, event_count, last_seq, last_occurred_at \
                     FROM workspace_activity \
                     ORDER BY workspace_key ASC, event_type ASC",
                )
                .fetch_all(&mut *conn)
                .await?
            }
        };

        Ok(rows
            .into_iter()
            .map(
                |(wk, event_type, event_count, last_seq, last_occurred_at)| WorkspaceActivityRow {
                    workspace_key: wk,
                    event_type,
                    event_count,
                    last_seq,
                    last_occurred_at,
                },
            )
            .collect())
    }
}

#[async_trait]
impl Projection for WorkspaceActivityProjection {
    fn name(&self) -> &str {
        WORKSPACE_ACTIVITY_PROJECTION_NAME
    }

    async fn apply_batch(&self, conn: &mut PgConnection, events: &[EventRecord]) -> Result<()> {
        if events.is_empty() {
            return Ok(());
        }

        // Агрегируем батч по `(workspace_key, event_type)` в детерминированном порядке ключей.
        let mut aggregated: BTreeMap<(String, String), (i64, i64, DateTime<Utc>)> = BTreeMap::new();
        for event in events {
            let workspace_key = event
                .workspace_id
                .map(|ws| ws.to_string())
                .unwrap_or_else(|| GLOBAL_WORKSPACE_KEY.to_string());
            let key = (workspace_key, event.event_type.clone());
            aggregated
                .entry(key)
                .and_modify(|(count, last_seq, last_occurred_at)| {
                    *count += 1;
                    *last_seq = event.seq;
                    *last_occurred_at = event.occurred_at;
                })
                .or_insert((1, event.seq, event.occurred_at));
        }

        for ((workspace_key, event_type), (delta_count, last_seq, last_occurred_at)) in aggregated {
            sqlx::query(
                "INSERT INTO workspace_activity ( \
                     workspace_key, event_type, event_count, last_seq, last_occurred_at \
                 ) \
                 VALUES ($1, $2, $3, $4, $5) \
                 ON CONFLICT (workspace_key, event_type) DO UPDATE \
                 SET event_count = workspace_activity.event_count + EXCLUDED.event_count, \
                     last_seq = EXCLUDED.last_seq, \
                     last_occurred_at = EXCLUDED.last_occurred_at",
            )
            .bind(workspace_key)
            .bind(event_type)
            .bind(delta_count)
            .bind(last_seq)
            .bind(last_occurred_at)
            .execute(&mut *conn)
            .await?;
        }

        Ok(())
    }

    async fn reset(&self, conn: &mut PgConnection) -> Result<()> {
        sqlx::query("DELETE FROM workspace_activity")
            .execute(&mut *conn)
            .await?;
        Ok(())
    }

    async fn snapshot(&self, conn: &mut PgConnection) -> Result<Value> {
        let rows = Self::read_state_conn(conn, None).await?;
        Ok(json!({ "rows": rows }))
    }

    async fn restore(&self, conn: &mut PgConnection, state: &Value) -> Result<()> {
        let rows_val = state
            .get("rows")
            .cloned()
            .unwrap_or_else(|| Value::Array(Vec::new()));
        let rows: Vec<WorkspaceActivityRow> = serde_json::from_value(rows_val).map_err(|err| {
            AppError::validation(format!(
                "Снапшот проекции workspace_activity повреждён: {err}"
            ))
        })?;

        for row in rows {
            sqlx::query(
                "INSERT INTO workspace_activity ( \
                     workspace_key, event_type, event_count, last_seq, last_occurred_at \
                 ) \
                 VALUES ($1, $2, $3, $4, $5)",
            )
            .bind(row.workspace_key)
            .bind(row.event_type)
            .bind(row.event_count)
            .bind(row.last_seq)
            .bind(row.last_occurred_at)
            .execute(&mut *conn)
            .await?;
        }

        Ok(())
    }
}
