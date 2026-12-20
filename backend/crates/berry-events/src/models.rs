//! Модели журнала событий: `EventRecord`, `PublishInput`, `PublishResult`, `EventScope`, `EventFilter`.

use std::collections::HashSet;

use berry_core::{Actor, Xid8};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sqlx::{FromRow, Row, postgres::PgRow};
use uuid::Uuid;

use crate::cursor::EventCursor;
use crate::registry::RetentionClass;

/// Ключ глобального workspace в read-модели `workspace_activity` и в `pg_notify`.
pub const GLOBAL_WORKSPACE_KEY: &str = "global";

/// Sentinel UUID для глобальных событий (`workspace_id IS NULL`) в таблице `event_idempotency`.
pub const GLOBAL_WORKSPACE_SENTINEL: Uuid = Uuid::nil();

/// Канонический тип события персонального уведомления.
pub const NOTIFICATION_CREATED: &str = "notification.created";

/// Запись append-only журнала `events`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct EventRecord {
    pub id: Uuid,
    pub seq: i64,
    pub txid: u64,
    pub occurred_at: DateTime<Utc>,
    pub workspace_id: Option<Uuid>,
    pub project_id: Option<Uuid>,
    pub task_id: Option<Uuid>,
    pub actor_type: String,
    pub actor_id: Option<String>,
    #[serde(rename = "type")]
    pub event_type: String,
    pub schema_version: i32,
    pub correlation_id: String,
    pub idempotency_key: String,
    pub retention_class: RetentionClass,
    pub payload: Value,
    pub created_at: DateTime<Utc>,
}

impl EventRecord {
    /// Возвращает составной курсор `(txid, seq)` события.
    pub const fn cursor(&self) -> EventCursor {
        EventCursor::new(self.txid, self.seq)
    }
}

impl<'r> FromRow<'r, PgRow> for EventRecord {
    fn from_row(row: &'r PgRow) -> std::result::Result<Self, sqlx::Error> {
        let txid_raw: i64 = row.try_get("txid")?;
        let retention_raw: String = row.try_get("retention_class")?;
        let retention_class = RetentionClass::parse(&retention_raw).ok_or_else(|| {
            sqlx::Error::Decode(Box::new(std::io::Error::new(
                std::io::ErrorKind::InvalidData,
                format!("неизвестный retention_class: {retention_raw}"),
            )))
        })?;

        Ok(Self {
            id: row.try_get("id")?,
            seq: row.try_get("seq")?,
            txid: Xid8::from_i64(txid_raw).0,
            occurred_at: row.try_get("occurred_at")?,
            workspace_id: row.try_get("workspace_id")?,
            project_id: row.try_get("project_id")?,
            task_id: row.try_get("task_id")?,
            actor_type: row.try_get("actor_type")?,
            actor_id: row.try_get("actor_id")?,
            event_type: row.try_get("type")?,
            schema_version: row.try_get("schema_version")?,
            correlation_id: row.try_get("correlation_id")?,
            idempotency_key: row.try_get("idempotency_key")?,
            retention_class,
            payload: row.try_get("payload")?,
            created_at: row.try_get("created_at")?,
        })
    }
}

/// Входные параметры публикации события в журнал `events`.
#[derive(Debug, Clone)]
pub struct PublishInput {
    pub event_type: String,
    pub payload: Value,
    pub idempotency_key: String,
    pub workspace_id: Option<Uuid>,
    pub project_id: Option<Uuid>,
    pub task_id: Option<Uuid>,
    pub actor: Option<Actor>,
    pub correlation_id: Option<String>,
    pub schema_version: Option<i32>,
    pub occurred_at: Option<DateTime<Utc>>,
}

impl PublishInput {
    /// Создаёт минимальный запрос публикации события.
    pub fn new(
        event_type: impl Into<String>,
        idempotency_key: impl Into<String>,
        payload: Value,
    ) -> Self {
        Self {
            event_type: event_type.into(),
            payload,
            idempotency_key: idempotency_key.into(),
            workspace_id: None,
            project_id: None,
            task_id: None,
            actor: None,
            correlation_id: None,
            schema_version: None,
            occurred_at: None,
        }
    }

    /// Устанавливает `workspace_id`.
    pub fn with_workspace_id(mut self, workspace_id: Uuid) -> Self {
        self.workspace_id = Some(workspace_id);
        self
    }

    /// Устанавливает опциональный `workspace_id`.
    pub fn with_workspace_id_opt(mut self, workspace_id: Option<Uuid>) -> Self {
        self.workspace_id = workspace_id;
        self
    }

    /// Устанавливает `project_id`.
    pub fn with_project_id(mut self, project_id: Uuid) -> Self {
        self.project_id = Some(project_id);
        self
    }

    /// Устанавливает опциональный `project_id`.
    pub fn with_project_id_opt(mut self, project_id: Option<Uuid>) -> Self {
        self.project_id = project_id;
        self
    }

    /// Устанавливает `task_id`.
    pub fn with_task_id(mut self, task_id: Uuid) -> Self {
        self.task_id = Some(task_id);
        self
    }

    /// Устанавливает опциональный `task_id`.
    pub fn with_task_id_opt(mut self, task_id: Option<Uuid>) -> Self {
        self.task_id = task_id;
        self
    }

    /// Устанавливает явного инициатора (`Actor`).
    pub fn with_actor(mut self, actor: Actor) -> Self {
        self.actor = Some(actor);
        self
    }

    /// Устанавливает явный `correlation_id`.
    pub fn with_correlation_id(mut self, correlation_id: impl Into<String>) -> Self {
        self.correlation_id = Some(correlation_id.into());
        self
    }

    /// Устанавливает явную версию схемы payload.
    pub fn with_schema_version(mut self, schema_version: i32) -> Self {
        self.schema_version = Some(schema_version);
        self
    }

    /// Устанавливает явную метку времени события (UTC).
    pub fn with_occurred_at(mut self, occurred_at: DateTime<Utc>) -> Self {
        self.occurred_at = Some(occurred_at);
        self
    }
}

/// Результат идемпотентной публикации события.
#[derive(Debug, Clone, PartialEq)]
pub struct PublishResult {
    /// Созданная или ранее сохранённая запись журнала.
    pub event: EventRecord,
    /// `true`, если ключ `(workspace_key, idempotency_key)` уже присутствовал в `event_idempotency`.
    pub duplicate: bool,
    /// `true`, если дубликат имеет отличный тип события или отличающийся отредактированный payload.
    pub payload_mismatch: bool,
}

/// Область видимости чтения журнала событий (tenancy + `restricted`-проекты + персональные уведомления).
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct EventScope {
    /// Доступные участнику workspace.
    pub workspace_ids: HashSet<Uuid>,
    /// Workspace, где участник имеет роль `owner`/`admin` (видит все проекты, включая `restricted`).
    pub manager_workspace_ids: HashSet<Uuid>,
    /// Если `Some`, для workspace вне `manager_workspace_ids` возвращаются только события
    /// с `project_id IS NULL` или `project_id IN visible_project_ids`.
    pub visible_project_ids: Option<HashSet<Uuid>>,
    /// Видимость всех глобальных событий (`workspace_id IS NULL`), например для суперадмина.
    pub include_all_global: bool,
    /// Идентификаторы акторов, чьи глобальные события видны пользователю.
    pub global_actor_ids: HashSet<String>,
    /// Идентификатор текущего пользователя: если задан, события `notification.created`
    /// фильтруются строго по `payload->>'user_id' == actor_user_id`.
    pub actor_user_id: Option<Uuid>,
}

impl EventScope {
    /// Возвращает `true`, если область не допускает ни одного события.
    pub fn is_empty(&self) -> bool {
        self.workspace_ids.is_empty()
            && !self.include_all_global
            && self.global_actor_ids.is_empty()
    }

    /// Проверяет, имеет ли область доступ хотя бы к части глобальных событий.
    pub fn includes_any_global(&self) -> bool {
        self.include_all_global || !self.global_actor_ids.is_empty()
    }

    /// Быстрая in-memory проверка видимости события (для SSE fanout и тестов).
    pub fn allows_event(&self, event: &EventRecord) -> bool {
        if let Some(ws_id) = event.workspace_id {
            if !self.workspace_ids.contains(&ws_id) {
                return false;
            }
            if let Some(ref visible_projects) = self.visible_project_ids
                && !self.manager_workspace_ids.contains(&ws_id)
                && let Some(proj_id) = event.project_id
                && !visible_projects.contains(&proj_id)
            {
                return false;
            }
        } else if !self.include_all_global {
            let allowed_actor = event.actor_id.as_deref().is_some_and(|actor_id| {
                !actor_id.is_empty() && self.global_actor_ids.contains(actor_id)
            });
            if !allowed_actor {
                return false;
            }
        }

        // Персональные уведомления видны только их получателю.
        if event.event_type == NOTIFICATION_CREATED
            && let Some(actor_uid) = self.actor_user_id
        {
            let recipient = event.payload.get("user_id").and_then(Value::as_str);
            if recipient != Some(actor_uid.to_string().as_str()) {
                return false;
            }
        }

        true
    }
}

/// Параметры фильтрации при чтении диапазона журнала событий.
#[derive(Debug, Clone, Default)]
pub struct EventFilter {
    /// Список разрешённых типов событий (`None` или пустой — все типы).
    pub types: Option<Vec<String>>,
    /// Нижняя граница времени (`occurred_at >= since`).
    pub since: Option<DateTime<Utc>>,
    /// Верхняя граница времени (`occurred_at < until`).
    pub until: Option<DateTime<Utc>>,
    /// Композитный курсор `(txid, seq) > after_cursor`.
    pub after_cursor: Option<EventCursor>,
    /// Устаревший скалярный курсор `seq > after_seq` (применяется, если `after_cursor` не задан).
    pub after_seq: Option<i64>,
    /// Явный фильтр по проекту (колонка `project_id` + fallback по `payload` и `tasks`).
    pub project_id: Option<Uuid>,
    /// Максимальное число возвращаемых событий (ограничивается диапазоном `1..=1000`).
    pub limit: Option<i64>,
    /// Возвращать только стабилизированные транзакции ниже MVCC watermark (`txid < xmin`).
    pub only_below_xmin: bool,
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn sample_event(
        event_type: &str,
        workspace_id: Option<Uuid>,
        project_id: Option<Uuid>,
        actor_id: Option<&str>,
        payload: Value,
    ) -> EventRecord {
        let now = Utc::now();
        EventRecord {
            id: Uuid::new_v4(),
            seq: 10,
            txid: 100,
            occurred_at: now,
            workspace_id,
            project_id,
            task_id: None,
            actor_type: "user".to_string(),
            actor_id: actor_id.map(str::to_string),
            event_type: event_type.to_string(),
            schema_version: 1,
            correlation_id: "corr-1".to_string(),
            idempotency_key: "idem-1".to_string(),
            retention_class: RetentionClass::Default,
            payload,
            created_at: now,
        }
    }

    #[test]
    fn scope_filters_workspaces_restricted_projects_global_and_notifications() {
        let ws_manager = Uuid::new_v4();
        let ws_member = Uuid::new_v4();
        let ws_other = Uuid::new_v4();
        let proj_visible = Uuid::new_v4();
        let proj_secret = Uuid::new_v4();
        let me = Uuid::new_v4();
        let other_user = Uuid::new_v4();

        let scope = EventScope {
            workspace_ids: HashSet::from([ws_manager, ws_member]),
            manager_workspace_ids: HashSet::from([ws_manager]),
            visible_project_ids: Some(HashSet::from([proj_visible])),
            include_all_global: false,
            global_actor_ids: HashSet::from([me.to_string()]),
            actor_user_id: Some(me),
        };

        assert!(!scope.is_empty());
        assert!(EventScope::default().is_empty());

        // Менеджер видит даже закрытый проект в своём manager-workspace.
        assert!(scope.allows_event(&sample_event(
            "task.created",
            Some(ws_manager),
            Some(proj_secret),
            Some(&me.to_string()),
            json!({}),
        )));

        // Обычный участник видит открытый проект и события уровня workspace (project_id = None),
        // но не видит закрытый проект.
        assert!(scope.allows_event(&sample_event(
            "task.created",
            Some(ws_member),
            Some(proj_visible),
            None,
            json!({}),
        )));
        assert!(scope.allows_event(&sample_event(
            "workspace.updated",
            Some(ws_member),
            None,
            None,
            json!({}),
        )));
        assert!(!scope.allows_event(&sample_event(
            "task.created",
            Some(ws_member),
            Some(proj_secret),
            None,
            json!({}),
        )));

        // Чужой workspace всегда скрыт.
        assert!(!scope.allows_event(&sample_event(
            "task.created",
            Some(ws_other),
            Some(proj_visible),
            None,
            json!({}),
        )));

        // Глобальные события: свои видны, чужие скрыты.
        assert!(scope.allows_event(&sample_event(
            "identity.login_succeeded",
            None,
            None,
            Some(&me.to_string()),
            json!({}),
        )));
        assert!(!scope.allows_event(&sample_event(
            "identity.login_succeeded",
            None,
            None,
            Some(&other_user.to_string()),
            json!({}),
        )));

        // Персональные уведомления видны только адресату.
        assert!(scope.allows_event(&sample_event(
            NOTIFICATION_CREATED,
            Some(ws_member),
            Some(proj_visible),
            None,
            json!({"user_id": me.to_string()}),
        )));
        assert!(!scope.allows_event(&sample_event(
            NOTIFICATION_CREATED,
            Some(ws_member),
            Some(proj_visible),
            None,
            json!({"user_id": other_user.to_string()}),
        )));
        assert!(!scope.allows_event(&sample_event(
            NOTIFICATION_CREATED,
            Some(ws_manager),
            None,
            None,
            json!({"user_id": other_user.to_string()}),
        )));

        // Суперадмин видит все глобальные события.
        let superadmin_scope = EventScope {
            include_all_global: true,
            actor_user_id: Some(me),
            ..EventScope::default()
        };
        assert!(superadmin_scope.allows_event(&sample_event(
            "identity.login_succeeded",
            None,
            None,
            Some(&other_user.to_string()),
            json!({}),
        )));
    }
}
