//! Чтение журнала событий в детерминированном порядке `(txid, seq)` с MVCC watermark и фильтрацией области (v2, D10).

use berry_core::{Result, Xid8};
use sqlx::{PgConnection, PgPool, Postgres, QueryBuilder};
use uuid::Uuid;

use crate::cursor::{EventCursor, ZERO_CURSOR};
use crate::models::{EventFilter, EventRecord, EventScope, NOTIFICATION_CREATED};

/// Лимит выборки событий по умолчанию.
pub const DEFAULT_LIMIT: i64 = 100;

/// Максимально допустимый лимит одной выборки событий.
pub const MAX_LIMIT: i64 = 1000;

/// Список колонок `events` с явным приведением `xid8 -> bigint`.
pub(crate) const EVENT_SELECT_COLUMNS: &str = "\
    id, seq, txid::text::bigint AS txid, occurred_at, \
    workspace_id, project_id, task_id, actor_type, actor_id, \
    type, schema_version, correlation_id, idempotency_key, \
    retention_class, payload, created_at";

/// SQL-условие MVCC safe watermark: видимы только полностью стабилизированные транзакции (`txid < xmin`),
/// а также собственные записи текущей транзакции при отсутствии более старых активных писателей.
pub const SAFE_MVCC_TXID_SQL: &str = "\
    (txid < pg_snapshot_xmin(pg_current_snapshot()) \
     OR (pg_current_xact_id_if_assigned() IS NOT NULL \
         AND txid = pg_current_xact_id_if_assigned() \
         AND pg_current_xact_id_if_assigned() <= pg_snapshot_xmin(pg_current_snapshot())))";

fn push_uuid_match(qb: &mut QueryBuilder<'_, Postgres>, column: &str, values: &[Uuid]) {
    if values.len() == 1 {
        qb.push(column);
        qb.push(" = ");
        qb.push_bind(values[0]);
    } else {
        qb.push(column);
        qb.push(" = ANY(");
        qb.push_bind(values.to_vec());
        qb.push(")");
    }
}

fn push_string_match(qb: &mut QueryBuilder<'_, Postgres>, column: &str, values: &[String]) {
    if values.len() == 1 {
        qb.push(column);
        qb.push(" = ");
        qb.push_bind(values[0].clone());
    } else {
        qb.push(column);
        qb.push(" = ANY(");
        qb.push_bind(values.to_vec());
        qb.push(")");
    }
}

/// Добавляет SQL-условие области видимости (`workspace_ids`, `restricted`-проекты, глобальные события
/// и фильтрацию `notification.created` по `actor_user_id`) в `QueryBuilder`.
pub(crate) fn push_scope_condition(qb: &mut QueryBuilder<'_, Postgres>, scope: &EventScope) {
    if scope.is_empty() {
        qb.push("FALSE");
        return;
    }

    qb.push("(");
    let mut has_clause = false;

    if !scope.workspace_ids.is_empty() {
        match &scope.visible_project_ids {
            None => {
                let mut all_ws: Vec<Uuid> = scope.workspace_ids.iter().copied().collect();
                all_ws.sort();
                push_uuid_match(qb, "workspace_id", &all_ws);
                has_clause = true;
            }
            Some(visible_projects) => {
                let mut manager_ws: Vec<Uuid> = scope
                    .workspace_ids
                    .intersection(&scope.manager_workspace_ids)
                    .copied()
                    .collect();
                manager_ws.sort();
                let mut restricted_ws: Vec<Uuid> = scope
                    .workspace_ids
                    .difference(&scope.manager_workspace_ids)
                    .copied()
                    .collect();
                restricted_ws.sort();

                if !manager_ws.is_empty() {
                    push_uuid_match(qb, "workspace_id", &manager_ws);
                    has_clause = true;
                }
                if !restricted_ws.is_empty() {
                    if has_clause {
                        qb.push(" OR ");
                    }
                    qb.push("(");
                    push_uuid_match(qb, "workspace_id", &restricted_ws);
                    if visible_projects.is_empty() {
                        qb.push(" AND project_id IS NULL");
                    } else {
                        let mut projects: Vec<Uuid> = visible_projects.iter().copied().collect();
                        projects.sort();
                        qb.push(" AND (project_id IS NULL OR ");
                        push_uuid_match(qb, "project_id", &projects);
                        qb.push(")");
                    }
                    qb.push(")");
                    has_clause = true;
                }
            }
        }
    }

    if scope.include_all_global {
        if has_clause {
            qb.push(" OR ");
        }
        qb.push("workspace_id IS NULL");
        has_clause = true;
    } else if !scope.global_actor_ids.is_empty() {
        if has_clause {
            qb.push(" OR ");
        }
        let mut actors: Vec<String> = scope.global_actor_ids.iter().cloned().collect();
        actors.sort();
        qb.push("(workspace_id IS NULL AND ");
        push_string_match(qb, "actor_id", &actors);
        qb.push(")");
        has_clause = true;
    }

    if !has_clause {
        qb.push("FALSE");
    }
    qb.push(")");

    // Персональные уведомления `notification.created` доставляются строго своему получателю.
    if let Some(actor_uid) = scope.actor_user_id {
        qb.push(" AND (type <> ");
        qb.push_bind(NOTIFICATION_CREATED);
        qb.push(" OR jsonb_extract_path_text(payload, 'user_id') = ");
        qb.push_bind(actor_uid.to_string());
        qb.push(")");
    }
}

/// Добавляет SQL-условие принадлежности события указанному проекту (индексированная колонка + fallback).
fn push_project_filter(qb: &mut QueryBuilder<'_, Postgres>, project_id: Uuid) {
    let project_str = project_id.to_string();
    qb.push(" AND (project_id = ");
    qb.push_bind(project_id);
    qb.push(" OR jsonb_extract_path_text(payload, 'project_id') = ");
    qb.push_bind(project_str.clone());
    qb.push(
        " OR jsonb_extract_path_text(payload, 'task_id') IN \
         (SELECT id::text FROM tasks WHERE project_id = ",
    );
    qb.push_bind(project_id);
    qb.push(
        ") OR (jsonb_extract_path_text(payload, 'entity_type') = 'project' AND \
             jsonb_extract_path_text(payload, 'entity_id') = ",
    );
    qb.push_bind(project_str);
    qb.push("))");
}

/// Возвращает актуальный композитный курсор головы журнала в пределах видимости `scope`.
pub async fn head_cursor(pool: &PgPool, scope: &EventScope) -> Result<EventCursor> {
    if scope.is_empty() {
        return Ok(ZERO_CURSOR);
    }

    let mut qb =
        QueryBuilder::<Postgres>::new("SELECT txid::text::bigint AS txid, seq FROM events WHERE ");
    push_scope_condition(&mut qb, scope);
    qb.push(" ORDER BY txid DESC, seq DESC LIMIT 1");

    let row: Option<(i64, i64)> = qb.build_query_as().fetch_optional(pool).await?;
    Ok(match row {
        Some((txid_raw, seq)) => EventCursor::new(Xid8::from_i64(txid_raw).0, seq),
        None => ZERO_CURSOR,
    })
}

/// Возвращает глобальный композитный курсор головы всего журнала событий (без фильтрации по scope).
pub async fn global_head_cursor(pool: &PgPool) -> Result<EventCursor> {
    let mut conn = pool.acquire().await?;
    global_head_cursor_conn(&mut conn).await
}

/// Возвращает глобальный композитный курсор головы журнала через открытое соединение.
pub async fn global_head_cursor_conn(conn: &mut PgConnection) -> Result<EventCursor> {
    let row: Option<(i64, i64)> = sqlx::query_as(
        "SELECT txid::text::bigint AS txid, seq \
         FROM events \
         ORDER BY txid DESC, seq DESC \
         LIMIT 1",
    )
    .fetch_optional(&mut *conn)
    .await?;

    Ok(match row {
        Some((txid_raw, seq)) => EventCursor::new(Xid8::from_i64(txid_raw).0, seq),
        None => ZERO_CURSOR,
    })
}

/// Возвращает самый ранний сохранённый курсор `(txid, seq)` в журнале или `None`, если журнал пуст.
pub async fn oldest_cursor(pool: &PgPool) -> Result<Option<EventCursor>> {
    let row: Option<(i64, i64)> = sqlx::query_as(
        "SELECT txid::text::bigint AS txid, seq \
         FROM events \
         ORDER BY txid ASC, seq ASC \
         LIMIT 1",
    )
    .fetch_optional(pool)
    .await?;

    Ok(row.map(|(txid_raw, seq)| EventCursor::new(Xid8::from_i64(txid_raw).0, seq)))
}

/// Чистая проверка истечения композитного курсора относительно самой старой записи журнала.
pub fn is_cursor_expired(cursor: EventCursor, oldest: Option<EventCursor>) -> bool {
    if cursor <= ZERO_CURSOR {
        return false;
    }
    matches!(oldest, Some(earliest) if earliest.seq > 1 && cursor < earliest)
}

/// Чистая проверка истечения устаревшего скалярного `seq` относительно самой старой записи журнала.
pub fn is_seq_expired(seq: i64, oldest: Option<EventCursor>) -> bool {
    if seq <= 0 {
        return false;
    }
    matches!(oldest, Some(earliest) if earliest.seq > 1 && seq < earliest.seq)
}

/// Проверяет, вышел ли курсор за нижнюю границу окна хранения журнала (после удаления старых партиций).
pub async fn cursor_expired(pool: &PgPool, cursor: EventCursor) -> Result<bool> {
    if cursor <= ZERO_CURSOR {
        return Ok(false);
    }
    let oldest = oldest_cursor(pool).await?;
    Ok(is_cursor_expired(cursor, oldest))
}

/// Читает события в области `scope` с фильтрами `EventFilter` в детерминированном порядке `(txid, seq)`.
pub async fn read_events(
    pool: &PgPool,
    scope: &EventScope,
    filter: &EventFilter,
) -> Result<Vec<EventRecord>> {
    if scope.is_empty() {
        return Ok(Vec::new());
    }

    let limit = filter.limit.unwrap_or(DEFAULT_LIMIT).clamp(1, MAX_LIMIT);
    let mut qb = QueryBuilder::<Postgres>::new("SELECT ");
    qb.push(EVENT_SELECT_COLUMNS);
    qb.push(" FROM events WHERE ");
    push_scope_condition(&mut qb, scope);

    if let Some(project_id) = filter.project_id {
        push_project_filter(&mut qb, project_id);
    }

    if let Some(ref types) = filter.types
        && !types.is_empty()
    {
        qb.push(" AND type = ANY(");
        qb.push_bind(types.clone());
        qb.push(")");
    }

    if let Some(since) = filter.since {
        qb.push(" AND occurred_at >= ");
        qb.push_bind(since);
    }

    if let Some(until) = filter.until {
        qb.push(" AND occurred_at < ");
        qb.push_bind(until);
    }

    if let Some(after_cursor) = filter.after_cursor {
        qb.push(" AND (txid, seq) > (CAST(");
        qb.push_bind(after_cursor.txid.to_string());
        qb.push(" AS text)::xid8, ");
        qb.push_bind(after_cursor.seq);
        qb.push(")");
    } else if let Some(after_seq) = filter.after_seq {
        qb.push(" AND seq > ");
        qb.push_bind(after_seq);
    }

    if filter.only_below_xmin {
        qb.push(" AND ");
        qb.push(SAFE_MVCC_TXID_SQL);
    }

    qb.push(" ORDER BY txid ASC, seq ASC LIMIT ");
    qb.push_bind(limit);

    let rows: Vec<EventRecord> = qb.build_query_as().fetch_all(pool).await?;
    Ok(rows)
}

/// Читает нефильтрованный журнал в порядке `(txid, seq)` для проекций и фоновых процессов.
pub async fn read_journal(
    conn: &mut PgConnection,
    after_cursor: Option<EventCursor>,
    types: Option<&[String]>,
    limit: i64,
    only_below_xmin: bool,
) -> Result<Vec<EventRecord>> {
    let cursor = after_cursor.unwrap_or(ZERO_CURSOR);
    let clamped_limit = limit.clamp(1, MAX_LIMIT);

    let mut qb = QueryBuilder::<Postgres>::new("SELECT ");
    qb.push(EVENT_SELECT_COLUMNS);
    qb.push(" FROM events WHERE (txid, seq) > (CAST(");
    qb.push_bind(cursor.txid.to_string());
    qb.push(" AS text)::xid8, ");
    qb.push_bind(cursor.seq);
    qb.push(")");

    if only_below_xmin {
        qb.push(" AND ");
        qb.push(SAFE_MVCC_TXID_SQL);
    }

    if let Some(type_list) = types
        && !type_list.is_empty()
    {
        qb.push(" AND type = ANY(");
        qb.push_bind(type_list.to_vec());
        qb.push(")");
    }

    qb.push(" ORDER BY txid ASC, seq ASC LIMIT ");
    qb.push_bind(clamped_limit);

    let rows: Vec<EventRecord> = qb.build_query_as().fetch_all(&mut *conn).await?;
    Ok(rows)
}

/// Читает историю изменений сущности по функциональному индексу `ix_events_entity` в порядке `(txid, seq)`.
pub async fn read_entity_events(
    pool: &PgPool,
    scope: &EventScope,
    entity_type: &str,
    entity_id: &str,
    limit: Option<i64>,
) -> Result<Vec<EventRecord>> {
    if scope.is_empty() {
        return Ok(Vec::new());
    }

    let clamped_limit = limit.unwrap_or(MAX_LIMIT).clamp(1, MAX_LIMIT);
    let mut qb = QueryBuilder::<Postgres>::new("SELECT ");
    qb.push(EVENT_SELECT_COLUMNS);
    qb.push(" FROM events WHERE ");
    push_scope_condition(&mut qb, scope);
    qb.push(" AND jsonb_extract_path_text(payload, 'entity_type') = ");
    qb.push_bind(entity_type.to_string());
    qb.push(" AND jsonb_extract_path_text(payload, 'entity_id') = ");
    qb.push_bind(entity_id.to_string());
    qb.push(" ORDER BY txid ASC, seq ASC LIMIT ");
    qb.push_bind(clamped_limit);

    let rows: Vec<EventRecord> = qb.build_query_as().fetch_all(pool).await?;
    Ok(rows)
}

/// Возвращает все события запроса по `correlation_id` в пределах `scope` в порядке `(txid, seq)`.
pub async fn find_by_correlation_id(
    pool: &PgPool,
    scope: &EventScope,
    correlation_id: &str,
    limit: Option<i64>,
) -> Result<Vec<EventRecord>> {
    if scope.is_empty() {
        return Ok(Vec::new());
    }

    let clamped_limit = limit.unwrap_or(MAX_LIMIT).clamp(1, MAX_LIMIT);
    let mut qb = QueryBuilder::<Postgres>::new("SELECT ");
    qb.push(EVENT_SELECT_COLUMNS);
    qb.push(" FROM events WHERE ");
    push_scope_condition(&mut qb, scope);
    qb.push(" AND correlation_id = ");
    qb.push_bind(correlation_id.to_string());
    qb.push(" ORDER BY txid ASC, seq ASC LIMIT ");
    qb.push_bind(clamped_limit);

    let rows: Vec<EventRecord> = qb.build_query_as().fetch_all(pool).await?;
    Ok(rows)
}

/// Переводит идентификатор события `id` в составной курсор `(txid, seq)`.
pub async fn resolve_cursor(pool: &PgPool, event_id: Uuid) -> Result<Option<EventCursor>> {
    let row: Option<(i64, i64)> =
        sqlx::query_as("SELECT txid::text::bigint AS txid, seq FROM events WHERE id = $1 LIMIT 1")
            .bind(event_id)
            .fetch_optional(pool)
            .await?;

    Ok(row.map(|(txid_raw, seq)| EventCursor::new(Xid8::from_i64(txid_raw).0, seq)))
}

/// Переводит скалярный `seq` в составной курсор `(txid, seq)`.
pub async fn resolve_cursor_by_seq(pool: &PgPool, seq: i64) -> Result<Option<EventCursor>> {
    if seq <= 0 {
        return Ok(Some(ZERO_CURSOR));
    }
    let row: Option<(i64, i64)> =
        sqlx::query_as("SELECT txid::text::bigint AS txid, seq FROM events WHERE seq = $1 LIMIT 1")
            .bind(seq)
            .fetch_optional(pool)
            .await?;

    Ok(row.map(|(txid_raw, ev_seq)| EventCursor::new(Xid8::from_i64(txid_raw).0, ev_seq)))
}

/// Находит ближайший курсор с `seq <= target_seq` (fallback для legacy `after_seq`).
pub async fn resolve_cursor_at_or_before_seq(pool: &PgPool, seq: i64) -> Result<EventCursor> {
    if seq <= 0 {
        return Ok(ZERO_CURSOR);
    }
    let row: Option<(i64, i64)> = sqlx::query_as(
        "SELECT txid::text::bigint AS txid, seq \
         FROM events \
         WHERE seq <= $1 \
         ORDER BY txid DESC, seq DESC \
         LIMIT 1",
    )
    .bind(seq)
    .fetch_optional(pool)
    .await?;

    Ok(match row {
        Some((txid_raw, ev_seq)) => EventCursor::new(Xid8::from_i64(txid_raw).0, ev_seq),
        None => ZERO_CURSOR,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cursor_expiration_logic_matches_retention_semantics() {
        // ZERO_CURSOR никогда не считается истёкшим.
        assert!(!is_cursor_expired(
            ZERO_CURSOR,
            Some(EventCursor::new(50, 100))
        ));
        // Пустой журнал не считается истёкшим.
        assert!(!is_cursor_expired(EventCursor::new(10, 5), None));
        // Если самая старая запись имеет seq == 1, удержание ещё ничего не удаляло.
        assert!(!is_cursor_expired(
            EventCursor::new(5, 1),
            Some(EventCursor::new(10, 1)),
        ));
        // Если oldest.seq > 1 и cursor < oldest — курсор истёк.
        assert!(is_cursor_expired(
            EventCursor::new(10, 99),
            Some(EventCursor::new(10, 100)),
        ));
        // Курсор равный или выше oldest — валиден.
        assert!(!is_cursor_expired(
            EventCursor::new(10, 100),
            Some(EventCursor::new(10, 100)),
        ));
        assert!(!is_cursor_expired(
            EventCursor::new(11, 101),
            Some(EventCursor::new(10, 100)),
        ));

        // Проверка legacy seq.
        assert!(!is_seq_expired(0, Some(EventCursor::new(10, 100))));
        assert!(is_seq_expired(50, Some(EventCursor::new(10, 100))));
        assert!(!is_seq_expired(100, Some(EventCursor::new(10, 100))));
    }

    #[test]
    fn scope_sql_includes_restricted_projects_globals_and_notification_recipient() {
        use std::collections::HashSet;

        let ws_mgr = Uuid::new_v4();
        let ws_mem = Uuid::new_v4();
        let proj = Uuid::new_v4();
        let actor = Uuid::new_v4();

        let scope = EventScope {
            workspace_ids: HashSet::from([ws_mgr, ws_mem]),
            manager_workspace_ids: HashSet::from([ws_mgr]),
            visible_project_ids: Some(HashSet::from([proj])),
            include_all_global: false,
            global_actor_ids: HashSet::from([actor.to_string()]),
            actor_user_id: Some(actor),
        };

        let mut qb = QueryBuilder::<Postgres>::new("SELECT 1 FROM events WHERE ");
        push_scope_condition(&mut qb, &scope);
        let sql = qb.sql();

        assert!(sql.contains("workspace_id = $1"));
        assert!(sql.contains("(workspace_id = $2 AND (project_id IS NULL OR project_id = $3))"));
        assert!(sql.contains("(workspace_id IS NULL AND actor_id = $4)"));
        assert!(
            sql.contains("AND (type <> $5 OR jsonb_extract_path_text(payload, 'user_id') = $6)")
        );

        // Пустой scope генерирует строго FALSE.
        let mut empty_qb = QueryBuilder::<Postgres>::new("SELECT 1 FROM events WHERE ");
        push_scope_condition(&mut empty_qb, &EventScope::default());
        assert_eq!(empty_qb.sql(), "SELECT 1 FROM events WHERE FALSE");
    }
}
