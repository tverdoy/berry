//! Lock-free MVCC публикация событий: валидация, редакция секретов, `event_idempotency` и `pg_notify` (v2, D10).

use berry_core::{AppError, Result, Xid8, current_context, redact_value};
use chrono::{DateTime, Utc};
use serde_json::Value;
use sqlx::PgConnection;
use uuid::Uuid;

use crate::models::{
    EventRecord, GLOBAL_WORKSPACE_KEY, GLOBAL_WORKSPACE_SENTINEL, PublishInput, PublishResult,
};
use crate::partitions::ensure_partition_for;
use crate::reader::EVENT_SELECT_COLUMNS;
use crate::registry::{EventRegistry, global_registry};

/// Имя канала PostgreSQL `LISTEN/NOTIFY` для push-fanout журнала событий.
pub const EVENT_NOTIFY_CHANNEL: &str = "berry_events";

/// Максимальная длина `correlation_id` в колонке `events.correlation_id`.
pub const MAX_CORRELATION_ID_LENGTH: usize = 64;

/// Максимальная длина `idempotency_key` в колонках `events` и `event_idempotency`.
pub const MAX_IDEMPOTENCY_KEY_LENGTH: usize = 255;

/// Извлекает UUID из строкового поля JSON-объекта.
fn payload_uuid(payload: &Value, key: &str) -> Option<Uuid> {
    payload
        .get(key)
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .and_then(|s| Uuid::parse_str(s).ok())
}

/// Извлекает строковое поле JSON-объекта.
fn payload_str<'a>(payload: &'a Value, key: &str) -> Option<&'a str> {
    payload.get(key).and_then(Value::as_str)
}

/// Извлекает явные или производные `(project_id, task_id)` из payload без обращения к БД.
pub(crate) fn extract_scope_ids_from_payload(
    payload: &Value,
    explicit_project_id: Option<Uuid>,
    explicit_task_id: Option<Uuid>,
) -> (Option<Uuid>, Option<Uuid>) {
    let mut resolved_task = explicit_task_id.or_else(|| payload_uuid(payload, "task_id"));
    if resolved_task.is_none() && payload_str(payload, "entity_type") == Some("task") {
        resolved_task = payload_uuid(payload, "entity_id");
    }

    let mut resolved_project = explicit_project_id.or_else(|| payload_uuid(payload, "project_id"));
    if resolved_project.is_none() && payload_str(payload, "entity_type") == Some("project") {
        resolved_project = payload_uuid(payload, "entity_id");
    }

    (resolved_project, resolved_task)
}

/// Разрешает индексируемые колонки `project_id` и `task_id` из явных аргументов, payload, `tasks` и `agent_sessions`.
async fn resolve_scope_columns(
    conn: &mut PgConnection,
    payload: &Value,
    explicit_project_id: Option<Uuid>,
    explicit_task_id: Option<Uuid>,
) -> Result<(Option<Uuid>, Option<Uuid>)> {
    let (mut resolved_project, mut resolved_task) =
        extract_scope_ids_from_payload(payload, explicit_project_id, explicit_task_id);

    if resolved_project.is_none()
        && let Some(task_id) = resolved_task
    {
        let row: Option<(Option<Uuid>,)> =
            sqlx::query_as("SELECT project_id FROM tasks WHERE id = $1")
                .bind(task_id)
                .fetch_optional(&mut *conn)
                .await?;
        if let Some((Some(project_id),)) = row {
            resolved_project = Some(project_id);
        }
    }

    if resolved_project.is_none() {
        let session_id = payload_uuid(payload, "session_id").or_else(|| {
            if payload_str(payload, "entity_type") == Some("agent_session") {
                payload_uuid(payload, "entity_id")
            } else {
                None
            }
        });
        if let Some(sid) = session_id {
            let row: Option<(Option<Uuid>, Option<Uuid>)> =
                sqlx::query_as("SELECT project_id, task_id FROM agent_sessions WHERE id = $1")
                    .bind(sid)
                    .fetch_optional(&mut *conn)
                    .await?;
            if let Some((project_id, task_id)) = row {
                if let Some(pid) = project_id {
                    resolved_project = Some(pid);
                }
                if resolved_task.is_none() {
                    resolved_task = task_id;
                }
            }
        }
    }

    Ok((resolved_project, resolved_task))
}

/// Загружает ранее сохранённое событие по ключу `(workspace_key, idempotency_key)` при дубликате.
async fn load_existing_event(
    conn: &mut PgConnection,
    workspace_key: Uuid,
    idempotency_key: &str,
) -> Result<Option<EventRecord>> {
    let idem: Option<(Uuid, i64, String, DateTime<Utc>)> = sqlx::query_as(
        "SELECT event_id, event_seq, retention_class, occurred_at \
         FROM event_idempotency \
         WHERE workspace_key = $1 AND idempotency_key = $2",
    )
    .bind(workspace_key)
    .bind(idempotency_key)
    .fetch_optional(&mut *conn)
    .await?;

    let Some((event_id, event_seq, retention_class, occurred_at)) = idem else {
        return Ok(None);
    };

    // Сначала ищем по полному составному PK с отсечением партиций.
    let by_pk_sql = format!(
        "SELECT {EVENT_SELECT_COLUMNS} FROM events \
         WHERE seq = $1 AND retention_class = $2 AND occurred_at = $3"
    );
    let existing: Option<EventRecord> = sqlx::query_as(&by_pk_sql)
        .bind(event_seq)
        .bind(&retention_class)
        .bind(occurred_at)
        .fetch_optional(&mut *conn)
        .await?;
    if existing.is_some() {
        return Ok(existing);
    }

    let by_id_sql = format!("SELECT {EVENT_SELECT_COLUMNS} FROM events WHERE id = $1 LIMIT 1");
    let fallback: Option<EventRecord> = sqlx::query_as(&by_id_sql)
        .bind(event_id)
        .fetch_optional(&mut *conn)
        .await?;
    Ok(fallback)
}

/// Атомарно публикует событие в текущей транзакции PostgreSQL через глобальный реестр типов.
///
/// Выполняет валидацию типа/версии/workspace, рекурсивную редакцию секретов (`redact_value`),
/// создание месячной партиции при явном `occurred_at` вне текущего окна, авто-разрешение
/// `project_id`/`task_id` и однозапросную lock-free CTE вставку (`nextval` + `event_idempotency`
/// + `events` + `pg_notify('berry_events', ...)`).
pub async fn publish_event(conn: &mut PgConnection, input: &PublishInput) -> Result<PublishResult> {
    publish_event_with_registry(conn, global_registry(), input).await
}

/// Атомарно публикует событие в текущей транзакции, используя указанный `EventRegistry`.
pub async fn publish_event_with_registry(
    conn: &mut PgConnection,
    registry: &EventRegistry,
    input: &PublishInput,
) -> Result<PublishResult> {
    let definition = registry.validate(
        &input.event_type,
        input.schema_version,
        input.workspace_id,
        &input.payload,
    )?;

    let ctx = current_context();
    let actor = input
        .actor
        .clone()
        .or_else(|| ctx.as_ref().map(|c| c.actor.clone()))
        .ok_or_else(|| {
            AppError::validation("Не определён субъект действия: событие публикуется без actor")
        })?;

    let correlation_id = input
        .correlation_id
        .clone()
        .or_else(|| ctx.map(|c| c.correlation_id))
        .filter(|c| !c.is_empty())
        .ok_or_else(|| {
            AppError::validation(
                "Не определён correlation_id: событие публикуется вне контекста выполнения",
            )
        })?;
    if correlation_id.len() > MAX_CORRELATION_ID_LENGTH {
        return Err(AppError::validation(format!(
            "correlation_id не должен превышать {MAX_CORRELATION_ID_LENGTH} символов"
        )));
    }

    if input.idempotency_key.is_empty() {
        return Err(AppError::validation("idempotency_key обязателен"));
    }
    if input.idempotency_key.len() > MAX_IDEMPOTENCY_KEY_LENGTH {
        return Err(AppError::validation(format!(
            "idempotency_key не должен превышать {MAX_IDEMPOTENCY_KEY_LENGTH} символов"
        )));
    }

    let occurred = input.occurred_at.unwrap_or_else(Utc::now);

    // Секреты не попадают в журнал: рекурсивное маскирование выполняется строго до вставки.
    let safe_payload = redact_value(&input.payload);

    // При явной передаче occurred_at (исторические события / тесты) гарантируем наличие партиции.
    if input.occurred_at.is_some() {
        let _ = ensure_partition_for(conn, definition.retention_class, occurred).await?;
    }

    let (resolved_project, resolved_task) =
        resolve_scope_columns(conn, &safe_payload, input.project_id, input.task_id).await?;

    let workspace_key = input.workspace_id.unwrap_or(GLOBAL_WORKSPACE_SENTINEL);
    let event_id = Uuid::new_v4();
    let notify_payload = input
        .workspace_id
        .map(|ws| ws.to_string())
        .unwrap_or_else(|| GLOBAL_WORKSPACE_KEY.to_string());
    let actor_id_opt = if actor.id.is_empty() {
        None
    } else {
        Some(actor.id.clone())
    };

    // Одна lock-free CTE: nextval + event_idempotency + events + pg_notify.
    // При конфликте ключа идемпотентности вставка в events и pg_notify не выполняются.
    let inserted: Option<(Uuid, i64, i64, DateTime<Utc>)> = sqlx::query_as(
        "WITH seq_val AS ( \
             SELECT nextval('events_seq_seq'::regclass) AS seq \
         ), \
         idem AS ( \
             INSERT INTO event_idempotency ( \
                 workspace_key, idempotency_key, event_id, event_seq, \
                 retention_class, occurred_at \
             ) \
             SELECT $1, $2, $3, seq_val.seq, $4, $5 \
             FROM seq_val \
             ON CONFLICT (workspace_key, idempotency_key) DO NOTHING \
             RETURNING event_id, event_seq \
         ), \
         inserted AS ( \
             INSERT INTO events ( \
                 id, seq, type, schema_version, workspace_id, project_id, task_id, \
                 actor_type, actor_id, correlation_id, idempotency_key, \
                 retention_class, payload, occurred_at \
             ) \
             SELECT \
                 idem.event_id, idem.event_seq, $6, $7, \
                 $8, $9, $10, \
                 $11, $12, $13, $2, \
                 $4, CAST($14 AS jsonb), $5 \
             FROM idem \
             RETURNING id, seq, txid::text::bigint AS txid, created_at \
         ), \
         notified AS MATERIALIZED ( \
             SELECT pg_notify($15, $16) AS _n FROM inserted \
         ) \
         SELECT inserted.id, inserted.seq, inserted.txid, inserted.created_at \
         FROM inserted \
         CROSS JOIN notified",
    )
    .bind(workspace_key)
    .bind(&input.idempotency_key)
    .bind(event_id)
    .bind(definition.retention_class.as_str())
    .bind(occurred)
    .bind(&input.event_type)
    .bind(definition.schema_version)
    .bind(input.workspace_id)
    .bind(resolved_project)
    .bind(resolved_task)
    .bind(actor.actor_type.as_str())
    .bind(actor_id_opt.as_deref())
    .bind(&correlation_id)
    .bind(&safe_payload)
    .bind(EVENT_NOTIFY_CHANNEL)
    .bind(&notify_payload)
    .fetch_optional(&mut *conn)
    .await?;

    let Some((id, seq, txid_raw, created_at)) = inserted else {
        let existing = load_existing_event(conn, workspace_key, &input.idempotency_key)
            .await?
            .ok_or_else(|| {
                AppError::validation("Запись идемпотентности указывает на удалённое событие")
            })?;
        let payload_mismatch =
            existing.event_type != input.event_type || existing.payload != safe_payload;
        tracing::info!(
            event_type = %input.event_type,
            event_id = %existing.id,
            idempotency_key = %input.idempotency_key,
            payload_mismatch,
            "event.duplicate"
        );
        return Ok(PublishResult {
            event: existing,
            duplicate: true,
            payload_mismatch,
        });
    };

    let txid = Xid8::from_i64(txid_raw).0;
    let event = EventRecord {
        id,
        seq,
        txid,
        occurred_at: occurred,
        workspace_id: input.workspace_id,
        project_id: resolved_project,
        task_id: resolved_task,
        actor_type: actor.actor_type.as_str().to_string(),
        actor_id: actor_id_opt,
        event_type: input.event_type.clone(),
        schema_version: definition.schema_version,
        correlation_id,
        idempotency_key: input.idempotency_key.clone(),
        retention_class: definition.retention_class,
        payload: safe_payload,
        created_at,
    };

    tracing::info!(
        event_type = %event.event_type,
        event_id = %event.id,
        txid = event.txid,
        seq = event.seq,
        schema_version = event.schema_version,
        retention_class = %event.retention_class,
        "event.published"
    );

    Ok(PublishResult {
        event,
        duplicate: false,
        payload_mismatch: false,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn extract_scope_ids_from_payload_covers_direct_and_entity_fields() {
        let proj = Uuid::new_v4();
        let task = Uuid::new_v4();
        let explicit_proj = Uuid::new_v4();

        // Извлечение из полей project_id / task_id.
        let (p, t) = extract_scope_ids_from_payload(
            &json!({"project_id": proj.to_string(), "task_id": task.to_string()}),
            None,
            None,
        );
        assert_eq!(p, Some(proj));
        assert_eq!(t, Some(task));

        // Явные аргументы имеют приоритет над payload.
        let (p2, _) = extract_scope_ids_from_payload(
            &json!({"project_id": proj.to_string()}),
            Some(explicit_proj),
            None,
        );
        assert_eq!(p2, Some(explicit_proj));

        // Извлечение из entity_type/entity_id для project и task.
        let (p3, t3) = extract_scope_ids_from_payload(
            &json!({"entity_type": "project", "entity_id": proj.to_string()}),
            None,
            None,
        );
        assert_eq!(p3, Some(proj));
        assert_eq!(t3, None);

        let (p4, t4) = extract_scope_ids_from_payload(
            &json!({"entity_type": "task", "entity_id": task.to_string()}),
            None,
            None,
        );
        assert_eq!(p4, None);
        assert_eq!(t4, Some(task));

        // Невалидный UUID в payload безопасно игнорируется.
        let (p5, t5) = extract_scope_ids_from_payload(
            &json!({"project_id": "not-a-uuid", "task_id": ""}),
            None,
            None,
        );
        assert_eq!(p5, None);
        assert_eq!(t5, None);
    }
}
