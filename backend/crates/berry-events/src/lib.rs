//! `berry-events` — append-only журнал доменных событий, push-fanout (`LISTEN/NOTIFY`),
//! движок проекций (`FOR UPDATE SKIP LOCKED`, `REPEATABLE READ` снапшоты) и партиционная
//! политика удержания (v2, D10).

pub mod cursor;
pub mod fanout;
pub mod models;
pub mod partitions;
pub mod projections;
pub mod publisher;
pub mod reader;
pub mod registry;
pub mod retention;

pub use cursor::{EventCursor, ZERO_CURSOR, parse_ascii_int};
pub use fanout::{
    EventFanout, FALLBACK_POLL_INTERVAL, FANOUT_BATCH_SIZE, FanoutBroker, FanoutMessage,
    FanoutSubscription, RECHECK_STEPS, RECONNECT_DELAY, REVOCATION_AND_SCOPE_EVENTS,
    SLOW_CONSUMER_REASON, SUBSCRIBER_QUEUE_CAPACITY, SubscriberFilter,
    is_revocation_or_scope_event,
};
pub use models::{
    EventFilter, EventRecord, EventScope, GLOBAL_WORKSPACE_KEY, GLOBAL_WORKSPACE_SENTINEL,
    NOTIFICATION_CREATED, PublishInput, PublishResult,
};
pub use partitions::{
    ENSURE_PARTITIONS_JOB, MonthlyPartition, ensure_event_partitions, ensure_partition_for,
    list_monthly_partitions, month_bounds, parse_monthly_partition_name, partition_name,
    shift_month,
};
pub use projections::{
    DEFAULT_BATCH_SIZE, Projection, ProjectionEngine, ProjectionLag, ProjectionSnapshotRecord,
    WORKSPACE_ACTIVITY_PROJECTION_NAME, WorkspaceActivityProjection, WorkspaceActivityRow,
};
pub use publisher::{
    EVENT_NOTIFY_CHANNEL, MAX_CORRELATION_ID_LENGTH, MAX_IDEMPOTENCY_KEY_LENGTH, publish_event,
    publish_event_with_registry,
};
pub use reader::{
    DEFAULT_LIMIT, MAX_LIMIT, SAFE_MVCC_TXID_SQL, cursor_expired, find_by_correlation_id,
    global_head_cursor, global_head_cursor_conn, head_cursor, is_cursor_expired, is_seq_expired,
    oldest_cursor, read_entity_events, read_events, read_journal, resolve_cursor,
    resolve_cursor_at_or_before_seq, resolve_cursor_by_seq,
};
pub use registry::{
    EventDefinition, EventRegistry, RetentionClass, WorkspaceScope, builtin_event_definitions,
    global_registry,
};
pub use retention::{
    IDEMPOTENCY_PURGE_BATCH, RetentionCutoffs, RetentionResult, apply_retention,
    apply_retention_at, compute_protective_boundary, is_partition_expired,
    select_retention_database_url,
};
