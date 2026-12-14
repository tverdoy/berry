//! Push-fanout журнала событий поверх одного выделенного `PgListener` (`LISTEN berry_events`) (v2, D10).
//!
//! Обеспечивает:
//! - Zero-stall доставку закоммиченных событий с `txid >= xmin` через `_delivered_above_xmin`;
//! - Продвижение `_safe_cursor` только ниже безопасного водяного знака `xmin`;
//! - Прогрессивные интервалы re-check `(50ms, 200ms, 1000ms)` + страховочный полл `15s`;
//! - Ограниченный канал `mpsc::channel(1024)` на каждого подписчика с переводом в
//!   `FanoutMessage::Gap { reason: "slow_consumer" }` при переполнении;
//! - Рассылку `FanoutMessage::Revocation` по всем 14 событиям отзыва прав / смены области
//!   видимости независимо от фильтра `types` подписчика.

use std::collections::{HashMap, HashSet};
use std::sync::{Arc, Mutex, RwLock};
use std::time::Duration;

use berry_core::{Database, Result, Xid8};
use sqlx::postgres::PgListener;
use tokio::sync::{Notify, mpsc, watch};
use tokio::task::JoinHandle;
use uuid::Uuid;

use crate::cursor::{EventCursor, ZERO_CURSOR};
use crate::models::EventRecord;
use crate::publisher::EVENT_NOTIFY_CHANNEL;
use crate::reader::EVENT_SELECT_COLUMNS;

/// Все 14 типов событий, требующих немедленной перепроверки доступа / видимости проектов в SSE.
pub const REVOCATION_AND_SCOPE_EVENTS: [&str; 14] = [
    "identity.logout",
    "identity.session_revoked",
    "identity.token_revoked",
    "identity.membership_removed",
    "identity.role_changed",
    "project.created",
    "project.updated",
    "project.deleted",
    "project.member_added",
    "project.member_removed",
    "access.user_deactivated",
    "access.password_changed",
    "access.session_revoked",
    "access.member_removed",
];

/// Прогрессивные интервалы повторной проверки при активных параллельных транзакциях (`xmin < xmax`).
pub const RECHECK_STEPS: [Duration; 3] = [
    Duration::from_millis(50),
    Duration::from_millis(200),
    Duration::from_millis(1000),
];

/// Страховочный период опроса БД при отсутствии активных транзакций и уведомлений.
pub const FALLBACK_POLL_INTERVAL: Duration = Duration::from_secs(15);

/// Задержка перед повторным подключением `PgListener` после обрыва.
pub const RECONNECT_DELAY: Duration = Duration::from_millis(500);

/// Размер одного батча чтения в pump-цикле fanout.
pub const FANOUT_BATCH_SIZE: i64 = 500;

/// Ёмкость ограниченной очереди сообщений одного SSE-подписчика.
pub const SUBSCRIBER_QUEUE_CAPACITY: usize = 1024;

/// Причина разрыва потока при переполнении буфера медленного потребителя.
pub const SLOW_CONSUMER_REASON: &str = "slow_consumer";

/// Проверяет, относится ли тип события к 14 событиям отзыва прав или изменения области видимости.
pub fn is_revocation_or_scope_event(event_type: &str) -> bool {
    REVOCATION_AND_SCOPE_EVENTS.contains(&event_type)
}

/// Сообщение в канале SSE-подписчика: доменное событие, сигнал отзыва прав или сигнал разрыва (`gap`).
#[derive(Debug, Clone)]
pub enum FanoutMessage {
    /// Новое доменное событие, прошедшее фильтр подписчика.
    Event(Arc<EventRecord>),
    /// Управляющий сигнал отзыва прав / изменения видимости (рассылается независимо от `types`).
    Revocation(Arc<EventRecord>),
    /// Разрыв потока (например, переполнение очереди `slow_consumer`).
    Gap { reason: String },
}

/// Параметры фильтрации сообщений для отдельного подписчика fanout.
#[derive(Debug, Clone, Default)]
pub struct SubscriberFilter {
    /// Допустимые `workspace_id` (`None` — без фильтрации по workspace).
    pub workspace_ids: Option<HashSet<Uuid>>,
    /// Доставлять ли глобальные события (`workspace_id IS NULL`).
    pub include_global: bool,
    /// Разрешённые типы событий (`None` или пустое множество — все типы).
    /// Не влияет на доставку `FanoutMessage::Revocation`.
    pub types: Option<HashSet<String>>,
}

impl SubscriberFilter {
    /// Проверяет, подходит ли событие под фильтр обычной доставки `FanoutMessage::Event`.
    pub fn matches_event(&self, event: &EventRecord) -> bool {
        match event.workspace_id {
            None => {
                if !self.include_global {
                    return false;
                }
            }
            Some(ws_id) => {
                if let Some(ref allowed_ws) = self.workspace_ids
                    && !allowed_ws.contains(&ws_id)
                {
                    return false;
                }
            }
        }

        if let Some(ref allowed_types) = self.types
            && !allowed_types.is_empty()
            && !allowed_types.contains(&event.event_type)
        {
            return false;
        }

        true
    }
}

struct SubscriberEntry {
    tx: mpsc::Sender<FanoutMessage>,
    filter: SubscriberFilter,
    gap_reason: Arc<Mutex<Option<String>>>,
}

/// Потокобезопасный in-memory брокер подписчиков fanout.
#[derive(Default)]
pub struct FanoutBroker {
    subscribers: Arc<RwLock<HashMap<Uuid, SubscriberEntry>>>,
}

impl FanoutBroker {
    /// Создаёт новый пустой брокер подписчиков.
    pub fn new() -> Self {
        Self {
            subscribers: Arc::new(RwLock::new(HashMap::new())),
        }
    }

    /// Возвращает текущее число активных подписчиков.
    pub fn subscriber_count(&self) -> usize {
        self.subscribers
            .read()
            .unwrap_or_else(|p| p.into_inner())
            .len()
    }

    /// Регистрирует нового подписчика с ограниченной очередью `mpsc::channel(1024)`.
    pub fn subscribe(&self, filter: SubscriberFilter) -> FanoutSubscription {
        let id = Uuid::new_v4();
        let (tx, rx) = mpsc::channel(SUBSCRIBER_QUEUE_CAPACITY);
        let gap_reason = Arc::new(Mutex::new(None));

        let entry = SubscriberEntry {
            tx,
            filter,
            gap_reason: Arc::clone(&gap_reason),
        };
        self.subscribers
            .write()
            .unwrap_or_else(|p| p.into_inner())
            .insert(id, entry);

        FanoutSubscription {
            id,
            rx,
            gap_reason,
            subscribers: Arc::clone(&self.subscribers),
            closed: false,
        }
    }

    /// Обновляет фильтр живого подписчика после перепроверки прав.
    pub fn update_subscription(&self, subscription_id: Uuid, filter: SubscriberFilter) {
        let mut guard = self.subscribers.write().unwrap_or_else(|p| p.into_inner());
        if let Some(entry) = guard.get_mut(&subscription_id) {
            entry.filter = filter;
        }
    }

    /// Явно отписывает подписчика по идентификатору.
    pub fn unsubscribe(&self, subscription_id: Uuid) {
        self.subscribers
            .write()
            .unwrap_or_else(|p| p.into_inner())
            .remove(&subscription_id);
    }

    /// Удаляет всех активных подписчиков (вызывается при остановке брокера).
    pub fn clear(&self) {
        self.subscribers
            .write()
            .unwrap_or_else(|p| p.into_inner())
            .clear();
    }

    /// Рассылает событие всем подходящим подписчикам.
    ///
    /// Для всех 14 событий отзыва/видимости сначала рассылает `FanoutMessage::Revocation`
    /// каждому подписчику независимо от его `types` и `workspace_ids`. При переполнении
    /// канала 1024 отбрасывает события, фиксирует `Gap { reason: "slow_consumer" }` и
    /// закрывает передающую сторону канала, чтобы потребитель немедленно получил `Gap`.
    pub fn broadcast(&self, event: Arc<EventRecord>) {
        let is_revocation = is_revocation_or_scope_event(&event.event_type);
        let mut to_remove: Vec<Uuid> = Vec::new();

        {
            let guard = self.subscribers.read().unwrap_or_else(|p| p.into_inner());
            for (&sub_id, entry) in guard.iter() {
                if is_revocation
                    && !Self::try_enqueue(entry, FanoutMessage::Revocation(Arc::clone(&event)))
                {
                    to_remove.push(sub_id);
                    continue;
                }
                if entry.filter.matches_event(&event)
                    && !Self::try_enqueue(entry, FanoutMessage::Event(Arc::clone(&event)))
                {
                    to_remove.push(sub_id);
                }
            }
        }

        if !to_remove.is_empty() {
            let mut guard = self.subscribers.write().unwrap_or_else(|p| p.into_inner());
            for sub_id in to_remove {
                guard.remove(&sub_id);
            }
        }
    }

    fn try_enqueue(entry: &SubscriberEntry, message: FanoutMessage) -> bool {
        match entry.tx.try_send(message) {
            Ok(()) => true,
            Err(mpsc::error::TrySendError::Closed(_)) => false,
            Err(mpsc::error::TrySendError::Full(_)) => {
                // Медленный подписчик: помечаем разрыв slow_consumer и удаляем запись (закрывая tx).
                let mut reason = entry.gap_reason.lock().unwrap_or_else(|p| p.into_inner());
                *reason = Some(SLOW_CONSUMER_REASON.to_string());
                false
            }
        }
    }
}

/// Подписка SSE-клиента на поток `EventFanout` с автоматической отпиской при `Drop`.
pub struct FanoutSubscription {
    id: Uuid,
    rx: mpsc::Receiver<FanoutMessage>,
    gap_reason: Arc<Mutex<Option<String>>>,
    subscribers: Arc<RwLock<HashMap<Uuid, SubscriberEntry>>>,
    closed: bool,
}

impl FanoutSubscription {
    /// Уникальный идентификатор подписки.
    pub const fn id(&self) -> Uuid {
        self.id
    }

    /// Асинхронно получает следующее сообщение потока.
    ///
    /// При переполнении очереди немедленно сбрасывает устаревшие буферизованные события
    /// и возвращает `Some(FanoutMessage::Gap { reason: "slow_consumer" })`, после чего поток закрывается.
    pub async fn recv(&mut self) -> Option<FanoutMessage> {
        if self.closed {
            return None;
        }
        if let Some(gap) = self.take_gap_if_overflowed() {
            return Some(gap);
        }
        let msg = self.rx.recv().await;
        // Проверяем флаг переполнения и после пробуждения (на случай одновременного Full + drop tx).
        if let Some(gap) = self.take_gap_if_overflowed() {
            return Some(gap);
        }
        if msg.is_none() {
            self.closed = true;
        }
        msg
    }

    /// Неблокирующее чтение следующего сообщения (удобно в тестах).
    pub fn try_recv(&mut self) -> std::result::Result<FanoutMessage, mpsc::error::TryRecvError> {
        if self.closed {
            return Err(mpsc::error::TryRecvError::Disconnected);
        }
        if let Some(gap) = self.take_gap_if_overflowed() {
            return Ok(gap);
        }
        match self.rx.try_recv() {
            Ok(msg) => Ok(msg),
            Err(err) => {
                if let Some(gap) = self.take_gap_if_overflowed() {
                    return Ok(gap);
                }
                if matches!(err, mpsc::error::TryRecvError::Disconnected) {
                    self.closed = true;
                }
                Err(err)
            }
        }
    }

    fn take_gap_if_overflowed(&mut self) -> Option<FanoutMessage> {
        let reason = self
            .gap_reason
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .take()?;
        // Сливаем устаревшие буферизованные сообщения и закрываем приёмник.
        self.rx.close();
        while self.rx.try_recv().is_ok() {}
        self.closed = true;
        Some(FanoutMessage::Gap { reason })
    }
}

impl Drop for FanoutSubscription {
    fn drop(&mut self) {
        self.subscribers
            .write()
            .unwrap_or_else(|p| p.into_inner())
            .remove(&self.id);
    }
}

struct RunningTasks {
    pump_task: JoinHandle<()>,
    listener_task: JoinHandle<()>,
}

struct EventFanoutInner {
    db: Database,
    fallback_poll_interval: Duration,
    broker: FanoutBroker,
    safe_cursor: RwLock<EventCursor>,
    wakeup: Arc<Notify>,
    shutdown_tx: watch::Sender<bool>,
    tasks: tokio::sync::Mutex<Option<RunningTasks>>,
}

/// Единый per-process фоновый `LISTEN/NOTIFY` потребитель и in-memory брокер для SSE.
#[derive(Clone)]
pub struct EventFanout {
    inner: Arc<EventFanoutInner>,
}

impl EventFanout {
    /// Создаёт экземпляр `EventFanout` со стандартным страховочным поллингом `15s`.
    pub fn new(db: Database) -> Self {
        Self::with_fallback_poll(db, FALLBACK_POLL_INTERVAL)
    }

    /// Создаёт экземпляр `EventFanout` с настраиваемым интервалом страховочного поллинга.
    pub fn with_fallback_poll(db: Database, fallback_poll_interval: Duration) -> Self {
        let (shutdown_tx, _) = watch::channel(false);
        Self {
            inner: Arc::new(EventFanoutInner {
                db,
                fallback_poll_interval,
                broker: FanoutBroker::new(),
                safe_cursor: RwLock::new(ZERO_CURSOR),
                wakeup: Arc::new(Notify::new()),
                shutdown_tx,
                tasks: tokio::sync::Mutex::new(None),
            }),
        }
    }

    /// Текущий безопасный курсор `(txid, seq)` ниже `xmin`.
    pub fn safe_cursor(&self) -> EventCursor {
        *self
            .inner
            .safe_cursor
            .read()
            .unwrap_or_else(|p| p.into_inner())
    }

    /// Текущее число активных подписчиков.
    pub fn subscriber_count(&self) -> usize {
        self.inner.broker.subscriber_count()
    }

    /// Регистрирует нового SSE-подписчика (должно вызываться ДО начального catch-up из БД).
    pub fn subscribe(&self, filter: SubscriberFilter) -> FanoutSubscription {
        self.inner.broker.subscribe(filter)
    }

    /// Обновляет фильтр живого подписчика после перепроверки прав.
    pub fn update_subscription(&self, subscription_id: Uuid, filter: SubscriberFilter) {
        self.inner
            .broker
            .update_subscription(subscription_id, filter);
    }

    /// Явно удаляет подписчика.
    pub fn unsubscribe(&self, subscription_id: Uuid) {
        self.inner.broker.unsubscribe(subscription_id);
    }

    /// Локально будит pump-цикл (удобно в тестах и после локальной публикации).
    pub fn notify_local(&self) {
        self.inner.wakeup.notify_one();
    }

    /// Идемпотентно запускает выделенный `PgListener` (`LISTEN berry_events`) и фоновый pump-цикл.
    pub async fn ensure_started(&self) -> Result<()> {
        let mut guard = self.inner.tasks.lock().await;
        if let Some(ref running) = *guard
            && !running.pump_task.is_finished()
            && !running.listener_task.is_finished()
        {
            return Ok(());
        }

        let _ = self.inner.shutdown_tx.send(false);

        // Подключаем LISTEN ДО инициализации курсора: любые коммиты во время старта
        // уже доставят NOTIFY и не будут пропущены.
        let initial_listener = match connect_listener(self.inner.db.url()).await {
            Ok(listener) => Some(listener),
            Err(err) => {
                tracing::warn!(error = %err, "event_fanout.listen_connect_failed");
                None
            }
        };

        let initial_cursor = init_safe_cursor(&self.inner.db).await;
        *self
            .inner
            .safe_cursor
            .write()
            .unwrap_or_else(|p| p.into_inner()) = initial_cursor;

        let listener_shutdown = self.inner.shutdown_tx.subscribe();
        let pump_shutdown = self.inner.shutdown_tx.subscribe();

        let listener_url = self.inner.db.url().to_string();
        let listener_wakeup = Arc::clone(&self.inner.wakeup);
        let listener_task = tokio::spawn(async move {
            listener_loop(
                listener_url,
                initial_listener,
                listener_wakeup,
                listener_shutdown,
            )
            .await;
        });

        let pump_inner = Arc::clone(&self.inner);
        let pump_task = tokio::spawn(async move {
            pump_loop(pump_inner, pump_shutdown).await;
        });

        *guard = Some(RunningTasks {
            pump_task,
            listener_task,
        });
        Ok(())
    }

    /// Останавливает фоновые задачи, закрывает выделенное `PgListener`-соединение и очищает подписчиков.
    pub async fn stop(&self) {
        let _ = self.inner.shutdown_tx.send(true);
        self.inner.wakeup.notify_waiters();

        let running = { self.inner.tasks.lock().await.take() };
        if let Some(tasks) = running {
            tasks.listener_task.abort();
            tasks.pump_task.abort();
            let _ = tasks.listener_task.await;
            let _ = tasks.pump_task.await;
        }
        self.inner.broker.clear();
    }
}

async fn connect_listener(url: &str) -> std::result::Result<PgListener, sqlx::Error> {
    let mut listener = PgListener::connect(url).await?;
    listener.listen(EVENT_NOTIFY_CHANNEL).await?;
    Ok(listener)
}

async fn init_safe_cursor(db: &Database) -> EventCursor {
    let pool = db.pool();
    let res: std::result::Result<EventCursor, sqlx::Error> = async {
        let head: Option<(i64, i64)> = sqlx::query_as(
            "SELECT txid::text::bigint AS txid, seq \
             FROM events \
             ORDER BY txid DESC, seq DESC \
             LIMIT 1",
        )
        .fetch_optional(pool)
        .await?;

        let xmin_raw: i64 =
            sqlx::query_scalar("SELECT pg_snapshot_xmin(pg_current_snapshot())::text::bigint")
                .fetch_one(pool)
                .await?;
        let xmin = Xid8::from_i64(xmin_raw).0;

        let Some((head_txid_raw, head_seq)) = head else {
            return Ok(ZERO_CURSOR);
        };
        let head_txid = Xid8::from_i64(head_txid_raw).0;
        if head_txid < xmin {
            return Ok(EventCursor::new(head_txid, head_seq));
        }

        // При активной длинной транзакции не перепрыгиваем через xmin.
        let safe_row: Option<(i64, i64)> = sqlx::query_as(
            "SELECT txid::text::bigint AS txid, seq \
             FROM events \
             WHERE txid < CAST($1 AS text)::xid8 \
             ORDER BY txid DESC, seq DESC \
             LIMIT 1",
        )
        .bind(xmin.to_string())
        .fetch_optional(pool)
        .await?;

        Ok(match safe_row {
            Some((txid_raw, seq)) => EventCursor::new(Xid8::from_i64(txid_raw).0, seq),
            None => ZERO_CURSOR,
        })
    }
    .await;

    match res {
        Ok(cursor) => cursor,
        Err(err) => {
            tracing::warn!(error = %err, "event_fanout.init_cursor_failed");
            ZERO_CURSOR
        }
    }
}

async fn listener_loop(
    url: String,
    initial_listener: Option<PgListener>,
    wakeup: Arc<Notify>,
    mut shutdown_rx: watch::Receiver<bool>,
) {
    let mut listener = initial_listener;

    while !*shutdown_rx.borrow() {
        if listener.is_none() {
            match connect_listener(&url).await {
                Ok(connected) => {
                    listener = Some(connected);
                    // После переподключения немедленно перечитываем журнал, чтобы не потерять события.
                    wakeup.notify_one();
                }
                Err(err) => {
                    tracing::warn!(error = %err, "event_fanout.listen_connect_failed");
                    tokio::select! {
                        _ = shutdown_rx.changed() => break,
                        _ = tokio::time::sleep(RECONNECT_DELAY) => continue,
                    }
                }
            }
        }

        let Some(active) = listener.as_mut() else {
            continue;
        };

        // `try_recv()` возвращает `Ok(Some(n))` при уведомлении и `Ok(None)` после
        // внутреннего авто-переподключения `PgListener`: в обоих случаях будим pump-цикл.
        let recv_result = tokio::select! {
            _ = shutdown_rx.changed() => break,
            res = active.try_recv() => res,
        };

        match recv_result {
            Ok(Some(_notification)) => {
                wakeup.notify_one();
            }
            Ok(None) => {
                tracing::info!("event_fanout.listener_reconnected");
                wakeup.notify_one();
            }
            Err(err) => {
                tracing::warn!(error = %err, "event_fanout.listen_recv_failed");
                listener = None;
                tokio::select! {
                    _ = shutdown_rx.changed() => break,
                    _ = tokio::time::sleep(RECONNECT_DELAY) => {}
                }
            }
        }
    }
}

async fn pump_loop(inner: Arc<EventFanoutInner>, mut shutdown_rx: watch::Receiver<bool>) {
    let mut delivered_above_xmin: HashSet<(u64, i64)> = HashSet::new();
    let mut recheck_idx: usize = 0;

    while !*shutdown_rx.borrow() {
        match pump_once(&inner, &mut delivered_above_xmin).await {
            Ok((has_inflight, advanced)) => {
                if advanced {
                    recheck_idx = 0;
                }
                let timeout = if has_inflight || !delivered_above_xmin.is_empty() {
                    let step = RECHECK_STEPS[recheck_idx.min(RECHECK_STEPS.len() - 1)];
                    recheck_idx = (recheck_idx + 1).min(RECHECK_STEPS.len() - 1);
                    step
                } else {
                    recheck_idx = 0;
                    inner.fallback_poll_interval
                };

                tokio::select! {
                    _ = shutdown_rx.changed() => break,
                    _ = inner.wakeup.notified() => {
                        recheck_idx = 0;
                    }
                    _ = tokio::time::sleep(timeout) => {}
                }
            }
            Err(err) => {
                tracing::warn!(error = %err, "event_fanout.pump_failed");
                tokio::select! {
                    _ = shutdown_rx.changed() => break,
                    _ = tokio::time::sleep(RECONNECT_DELAY) => {}
                }
            }
        }
    }
}

/// Читает новые закоммиченные события и раздаёт их подписчикам (zero-stall).
///
/// Возвращает `(has_inflight_tx, advanced)`.
async fn pump_once(
    inner: &EventFanoutInner,
    delivered_above_xmin: &mut HashSet<(u64, i64)>,
) -> std::result::Result<(bool, bool), sqlx::Error> {
    let mut advanced = false;
    let mut has_inflight;
    let mut scan_cursor = *inner.safe_cursor.read().unwrap_or_else(|p| p.into_inner());
    let query_sql = format!(
        "SELECT {EVENT_SELECT_COLUMNS} \
         FROM events \
         WHERE (txid, seq) > (CAST($1 AS text)::xid8, $2) \
         ORDER BY txid ASC, seq ASC \
         LIMIT $3"
    );

    loop {
        let mut safe_cursor = *inner.safe_cursor.read().unwrap_or_else(|p| p.into_inner());

        let mut conn = inner.db.pool().acquire().await?;
        let (xmin_raw, xmax_raw): (i64, i64) = sqlx::query_as(
            "SELECT pg_snapshot_xmin(pg_current_snapshot())::text::bigint, \
                    pg_snapshot_xmax(pg_current_snapshot())::text::bigint",
        )
        .fetch_one(&mut *conn)
        .await?;
        let xmin = Xid8::from_i64(xmin_raw).0;
        let xmax = Xid8::from_i64(xmax_raw).0;
        has_inflight = xmin < xmax;

        let rows: Vec<EventRecord> = sqlx::query_as(&query_sql)
            .bind(scan_cursor.txid.to_string())
            .bind(scan_cursor.seq)
            .bind(FANOUT_BATCH_SIZE)
            .fetch_all(&mut *conn)
            .await?;
        drop(conn);

        // Освобождаем ранее доставленные события, чей txid теперь строго ниже xmin.
        let mut settled: Vec<(u64, i64)> = Vec::new();
        for &(txid_val, seq_val) in delivered_above_xmin.iter() {
            if txid_val < xmin {
                settled.push((txid_val, seq_val));
            }
        }
        for (txid_val, seq_val) in settled {
            delivered_above_xmin.remove(&(txid_val, seq_val));
            let candidate = EventCursor::new(txid_val, seq_val);
            if candidate > safe_cursor {
                safe_cursor = candidate;
                advanced = true;
            }
        }

        let row_count = rows.len() as i64;
        for event in rows {
            let key = (event.txid, event.seq);
            let ev_cursor = EventCursor::new(key.0, key.1);
            if ev_cursor > scan_cursor {
                scan_cursor = ev_cursor;
            }
            if delivered_above_xmin.contains(&key) {
                continue;
            }
            inner.broker.broadcast(Arc::new(event));
            advanced = true;

            if key.0 < xmin {
                if ev_cursor > safe_cursor {
                    safe_cursor = ev_cursor;
                }
            } else {
                delivered_above_xmin.insert(key);
            }
        }

        *inner.safe_cursor.write().unwrap_or_else(|p| p.into_inner()) = safe_cursor;

        if row_count < FANOUT_BATCH_SIZE {
            break;
        }
    }

    Ok((has_inflight, advanced))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::registry::RetentionClass;
    use chrono::Utc;
    use serde_json::json;

    fn make_event(event_type: &str, workspace_id: Option<Uuid>, seq: i64) -> Arc<EventRecord> {
        let now = Utc::now();
        Arc::new(EventRecord {
            id: Uuid::new_v4(),
            seq,
            txid: 500,
            occurred_at: now,
            workspace_id,
            project_id: None,
            task_id: None,
            actor_type: "user".to_string(),
            actor_id: Some("u1".to_string()),
            event_type: event_type.to_string(),
            schema_version: 1,
            correlation_id: "corr".to_string(),
            idempotency_key: format!("idem-{seq}"),
            retention_class: RetentionClass::Default,
            payload: json!({}),
            created_at: now,
        })
    }

    #[test]
    fn revocation_list_has_all_14_events() {
        assert_eq!(REVOCATION_AND_SCOPE_EVENTS.len(), 14);
        let unique: HashSet<&str> = REVOCATION_AND_SCOPE_EVENTS.iter().copied().collect();
        assert_eq!(unique.len(), 14);
        assert!(is_revocation_or_scope_event("identity.logout"));
        assert!(is_revocation_or_scope_event("project.member_removed"));
        assert!(is_revocation_or_scope_event("access.member_removed"));
        assert!(!is_revocation_or_scope_event("task.created"));
    }

    #[test]
    fn broker_filters_workspaces_globals_and_types_but_always_broadcasts_revocations() {
        let broker = FanoutBroker::new();
        let ws1 = Uuid::new_v4();
        let ws2 = Uuid::new_v4();

        let mut sub_filtered = broker.subscribe(SubscriberFilter {
            workspace_ids: Some(HashSet::from([ws1])),
            include_global: false,
            types: Some(HashSet::from(["task.created".to_string()])),
        });
        let mut sub_global = broker.subscribe(SubscriberFilter {
            workspace_ids: Some(HashSet::from([ws2])),
            include_global: true,
            types: None,
        });
        assert_eq!(broker.subscriber_count(), 2);

        // Обычное событие ws1, подходящий тип.
        broker.broadcast(make_event("task.created", Some(ws1), 1));
        assert!(matches!(sub_filtered.try_recv(), Ok(FanoutMessage::Event(e)) if e.seq == 1));
        assert!(sub_global.try_recv().is_err());

        // Обычное событие ws1, другой тип — отфильтровано у sub_filtered.
        broker.broadcast(make_event("task.cancelled", Some(ws1), 2));
        assert!(sub_filtered.try_recv().is_err());

        // Глобальное не-revocation событие — только sub_global.
        broker.broadcast(make_event("identity.login_succeeded", None, 3));
        assert!(sub_filtered.try_recv().is_err());
        assert!(matches!(sub_global.try_recv(), Ok(FanoutMessage::Event(e)) if e.seq == 3));

        // Событие отзыва прав приходит КАЖДОМУ подписчику как Revocation независимо от types/workspace!
        for (idx, &rev_type) in REVOCATION_AND_SCOPE_EVENTS.iter().enumerate() {
            let seq = 100 + idx as i64;
            let ws = if rev_type.starts_with("project.") {
                Some(ws2)
            } else {
                None
            };
            broker.broadcast(make_event(rev_type, ws, seq));

            // sub_filtered НЕ подписан на ws2, include_global=false, types={"task.created"},
            // но обязан получить Revocation и НЕ получить Event.
            assert!(
                matches!(sub_filtered.try_recv(), Ok(FanoutMessage::Revocation(e)) if e.event_type == rev_type)
            );
            assert!(sub_filtered.try_recv().is_err());

            // sub_global получает и Revocation, и Event (т.к. подходит по ws2/include_global и types=None).
            assert!(
                matches!(sub_global.try_recv(), Ok(FanoutMessage::Revocation(e)) if e.event_type == rev_type)
            );
            assert!(
                matches!(sub_global.try_recv(), Ok(FanoutMessage::Event(e)) if e.event_type == rev_type)
            );
        }

        // Drop автоматически отписывает подписчика.
        drop(sub_filtered);
        assert_eq!(broker.subscriber_count(), 1);
        drop(sub_global);
        assert_eq!(broker.subscriber_count(), 0);
    }

    #[tokio::test]
    async fn slow_consumer_overflow_drops_backlog_and_emits_gap() {
        let broker = FanoutBroker::new();
        let ws = Uuid::new_v4();
        let mut sub = broker.subscribe(SubscriberFilter {
            workspace_ids: Some(HashSet::from([ws])),
            include_global: false,
            types: None,
        });

        // Заполняем канал до лимита 1024 — переполнения ещё нет.
        for i in 1..=(SUBSCRIBER_QUEUE_CAPACITY as i64) {
            broker.broadcast(make_event("task.created", Some(ws), i));
        }
        assert_eq!(broker.subscriber_count(), 1);

        // 1025-е сообщение переполняет канал -> подписчик отписывается и получает Gap { reason: "slow_consumer" }.
        broker.broadcast(make_event(
            "task.created",
            Some(ws),
            SUBSCRIBER_QUEUE_CAPACITY as i64 + 1,
        ));
        assert_eq!(broker.subscriber_count(), 0);

        let first = sub.recv().await;
        assert!(matches!(
            first,
            Some(FanoutMessage::Gap { ref reason }) if reason == SLOW_CONSUMER_REASON
        ));
        // После Gap поток закрывается.
        assert!(sub.recv().await.is_none());
    }

    #[test]
    fn update_subscription_dynamically_changes_workspace_and_types_filter() {
        let broker = FanoutBroker::new();
        let ws1 = Uuid::new_v4();
        let ws2 = Uuid::new_v4();

        let mut sub = broker.subscribe(SubscriberFilter {
            workspace_ids: Some(HashSet::from([ws1])),
            include_global: false,
            types: Some(HashSet::from(["task.created".to_string()])),
        });

        broker.broadcast(make_event("task.created", Some(ws2), 1));
        assert!(sub.try_recv().is_err());

        // Расширяем подписку на ws2 и новый тип.
        broker.update_subscription(
            sub.id(),
            SubscriberFilter {
                workspace_ids: Some(HashSet::from([ws2])),
                include_global: true,
                types: Some(HashSet::from(["task.status_changed".to_string()])),
            },
        );

        broker.broadcast(make_event("task.created", Some(ws1), 2));
        assert!(sub.try_recv().is_err());

        broker.broadcast(make_event("task.status_changed", Some(ws2), 3));
        assert!(matches!(sub.try_recv(), Ok(FanoutMessage::Event(e)) if e.seq == 3));
    }
}
