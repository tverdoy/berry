//! Реестр типов доменных событий: классы удержания, правила workspace и версионирование схем.

use std::collections::{BTreeMap, HashSet};
use std::fmt;
use std::str::FromStr;
use std::sync::{OnceLock, RwLock};

use berry_core::{AppError, Result};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use uuid::Uuid;

/// Класс удержания события в 2-уровневом партиционированном журнале `events`.
#[derive(
    Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Default, Serialize, Deserialize,
)]
#[serde(rename_all = "snake_case")]
pub enum RetentionClass {
    /// Обычные операционные события (по умолчанию >= 90 дней).
    #[default]
    Default,
    /// События безопасности и аудита (по умолчанию >= 365 дней).
    Audit,
    /// События метрик и контура COO (по умолчанию >= 365 дней).
    Metrics,
}

impl RetentionClass {
    /// Все поддерживаемые классы удержания в каноническом порядке.
    pub const ALL: [Self; 3] = [Self::Default, Self::Audit, Self::Metrics];

    /// Строковое представление для PostgreSQL и имён партиций.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Default => "default",
            Self::Audit => "audit",
            Self::Metrics => "metrics",
        }
    }

    /// Имя родительской партиции первого уровня (`events_<class>`).
    pub const fn parent_table(self) -> &'static str {
        match self {
            Self::Default => "events_default",
            Self::Audit => "events_audit",
            Self::Metrics => "events_metrics",
        }
    }

    /// Разбирает строковый код класса удержания.
    pub fn parse(raw: &str) -> Option<Self> {
        match raw {
            "default" => Some(Self::Default),
            "audit" => Some(Self::Audit),
            "metrics" => Some(Self::Metrics),
            _ => None,
        }
    }
}

impl fmt::Display for RetentionClass {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for RetentionClass {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        Self::parse(s)
            .ok_or_else(|| AppError::validation(format!("Недопустимый класс удержания: {s}")))
    }
}

/// Правило привязки события к workspace.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WorkspaceScope {
    /// Событие обязано содержать `workspace_id`.
    #[default]
    Required,
    /// Событие может публиковаться глобально (`workspace_id = None`).
    Optional,
}

impl WorkspaceScope {
    /// Строковое представление правила workspace.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Required => "required",
            Self::Optional => "optional",
        }
    }
}

/// Определение типа события и версии его схемы в реестре.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct EventDefinition {
    /// Имя типа события в формате `<domain>.<action>`.
    pub event_type: String,
    /// Версия схемы payload (начиная с 1).
    pub schema_version: i32,
    /// Обязательность `workspace_id`.
    pub workspace_scope: WorkspaceScope,
    /// Класс удержания в партиционированной таблице `events`.
    pub retention_class: RetentionClass,
}

impl EventDefinition {
    /// Создаёт новое определение события.
    pub fn new(
        event_type: impl Into<String>,
        schema_version: i32,
        workspace_scope: WorkspaceScope,
        retention_class: RetentionClass,
    ) -> Self {
        Self {
            event_type: event_type.into(),
            schema_version,
            workspace_scope,
            retention_class,
        }
    }
}

/// Потокобезопасный расширяемый реестр типов событий `berry`.
#[derive(Debug, Default)]
pub struct EventRegistry {
    definitions: RwLock<BTreeMap<String, BTreeMap<i32, EventDefinition>>>,
}

impl EventRegistry {
    /// Создаёт пустой реестр (удобно для изолированных модульных тестов).
    pub fn new() -> Self {
        Self {
            definitions: RwLock::new(BTreeMap::new()),
        }
    }

    /// Создаёт реестр со всеми встроенными типами событий `berry`
    /// (`identity`, `agent`, `tools`, `office`, `workflow`, `coo`).
    pub fn with_builtin_events() -> Self {
        let registry = Self::new();
        for def in builtin_event_definitions() {
            registry.register_if_absent(def);
        }
        registry
    }

    /// Регистрирует тип и версию события; возвращает ошибку, если пара `(event_type, schema_version)` уже занята.
    pub fn register(&self, definition: EventDefinition) -> Result<()> {
        if definition.event_type.trim().is_empty() {
            return Err(AppError::validation(
                "Имя типа события не может быть пустым",
            ));
        }
        if definition.schema_version < 1 {
            return Err(AppError::validation(format!(
                "Версия схемы события {} должна быть >= 1",
                definition.event_type
            )));
        }
        let mut guard = self
            .definitions
            .write()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let versions = guard.entry(definition.event_type.clone()).or_default();
        if versions.contains_key(&definition.schema_version) {
            return Err(AppError::validation(format!(
                "Тип события уже зарегистрирован: {} v{}",
                definition.event_type, definition.schema_version
            )));
        }
        versions.insert(definition.schema_version, definition);
        Ok(())
    }

    /// Идемпотентно регистрирует определение события (пропускает, если эта версия уже зарегистрирована).
    pub fn register_if_absent(&self, definition: EventDefinition) {
        let mut guard = self
            .definitions
            .write()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let versions = guard.entry(definition.event_type.clone()).or_default();
        versions
            .entry(definition.schema_version)
            .or_insert(definition);
    }

    /// Удаляет тип события (или одну его версию) из реестра.
    pub fn unregister(&self, event_type: &str, schema_version: Option<i32>) {
        let mut guard = self
            .definitions
            .write()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        match schema_version {
            None => {
                guard.remove(event_type);
            }
            Some(ver) => {
                if let Some(versions) = guard.get_mut(event_type) {
                    versions.remove(&ver);
                    if versions.is_empty() {
                        guard.remove(event_type);
                    }
                }
            }
        }
    }

    /// Возвращает определение для конкретной версии схемы.
    pub fn get(&self, event_type: &str, schema_version: i32) -> Option<EventDefinition> {
        let guard = self
            .definitions
            .read()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        guard
            .get(event_type)
            .and_then(|versions| versions.get(&schema_version))
            .cloned()
    }

    /// Возвращает определение самой свежей зарегистрированной версии схемы.
    pub fn get_latest(&self, event_type: &str) -> Option<EventDefinition> {
        let guard = self
            .definitions
            .read()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        guard
            .get(event_type)
            .and_then(|versions| versions.iter().next_back().map(|(_, def)| def.clone()))
    }

    /// Разрешает определение по имени типа и опциональной версии (при `None` — последняя версия).
    pub fn resolve(
        &self,
        event_type: &str,
        schema_version: Option<i32>,
    ) -> Result<EventDefinition> {
        let guard = self
            .definitions
            .read()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let Some(versions) = guard.get(event_type) else {
            return Err(AppError::validation(format!(
                "Неизвестный тип события: {event_type}"
            )));
        };
        let target_version = match schema_version {
            Some(v) => v,
            None => versions.keys().next_back().copied().ok_or_else(|| {
                AppError::validation(format!("Неизвестный тип события: {event_type}"))
            })?,
        };
        versions.get(&target_version).cloned().ok_or_else(|| {
            AppError::validation(format!(
                "Неизвестная версия схемы {target_version} для типа {event_type}"
            ))
        })
    }

    /// Проверяет тип события, версию схемы, правило `workspace_id` и структуру `payload`.
    pub fn validate(
        &self,
        event_type: &str,
        schema_version: Option<i32>,
        workspace_id: Option<Uuid>,
        payload: &Value,
    ) -> Result<EventDefinition> {
        let definition = self.resolve(event_type, schema_version)?;
        if definition.workspace_scope == WorkspaceScope::Required && workspace_id.is_none() {
            return Err(AppError::validation(format!(
                "Для типа {event_type} обязателен workspace_id"
            )));
        }
        if !payload.is_object() {
            return Err(AppError::validation(format!(
                "Payload события {event_type} должен быть JSON-объектом"
            )));
        }
        Ok(definition)
    }

    /// Возвращает отсортированный список всех зарегистрированных типов событий.
    pub fn registered_types(&self) -> Vec<String> {
        let guard = self
            .definitions
            .read()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        guard.keys().cloned().collect()
    }

    /// Возвращает множество глобальных типов событий (`WorkspaceScope::Optional`).
    pub fn global_types(&self) -> HashSet<String> {
        let guard = self
            .definitions
            .read()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        guard
            .iter()
            .filter_map(|(event_type, versions)| {
                if versions
                    .values()
                    .any(|def| def.workspace_scope == WorkspaceScope::Optional)
                {
                    Some(event_type.clone())
                } else {
                    None
                }
            })
            .collect()
    }

    /// Проверяет, допускает ли тип события публикацию без `workspace_id`.
    pub fn is_global_type(&self, event_type: &str) -> bool {
        let guard = self
            .definitions
            .read()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        guard.get(event_type).is_some_and(|versions| {
            versions
                .values()
                .any(|def| def.workspace_scope == WorkspaceScope::Optional)
        })
    }

    /// Количество уникальных зарегистрированных типов событий.
    pub fn len(&self) -> usize {
        let guard = self
            .definitions
            .read()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        guard.len()
    }

    /// Возвращает `true`, если реестр пуст.
    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }
}

static GLOBAL_REGISTRY: OnceLock<EventRegistry> = OnceLock::new();

/// Возвращает глобальный реестр событий со всеми встроенными типами `berry`.
pub fn global_registry() -> &'static EventRegistry {
    GLOBAL_REGISTRY.get_or_init(EventRegistry::with_builtin_events)
}

/// Полный каталог встроенных типов событий всех доменов (`identity`, `agent`, `tools`, `office`, `workflow`, `coo`).
pub fn builtin_event_definitions() -> Vec<EventDefinition> {
    use RetentionClass::{Audit, Default as Def, Metrics};
    use WorkspaceScope::{Optional, Required};

    let mut defs = Vec::with_capacity(110);
    let mut add = |event_type: &str,
                   schema_version: i32,
                   workspace_scope: WorkspaceScope,
                   retention_class: RetentionClass| {
        defs.push(EventDefinition::new(
            event_type,
            schema_version,
            workspace_scope,
            retention_class,
        ));
    };

    // --- Identity & Tenancy (24 типа) ---
    add("identity.login_succeeded", 1, Optional, Audit);
    add("identity.login_failed", 1, Optional, Audit);
    add("identity.login_blocked", 1, Optional, Audit);
    add("identity.logout", 1, Optional, Audit);
    add("identity.session_revoked", 1, Optional, Audit);
    add("identity.token_issued", 1, Optional, Audit);
    add("identity.token_revoked", 1, Optional, Audit);
    add("identity.access_denied", 1, Optional, Audit);
    add("identity.bootstrap_completed", 1, Required, Audit);
    add("identity.invite_issued", 1, Required, Audit);
    add("identity.invite_revoked", 1, Required, Audit);
    add("identity.invite_accepted", 1, Required, Audit);
    add("identity.role_changed", 1, Required, Audit);
    add("identity.membership_removed", 1, Required, Audit);
    add("workspace.created", 1, Required, Def);
    add("workspace.updated", 1, Required, Def);
    add("workspace.deleted", 1, Required, Def);
    add("project.created", 1, Required, Def);
    add("project.updated", 1, Required, Def);
    add("project.deleted", 1, Required, Def);
    add("project.member_added", 1, Required, Audit);
    add("project.member_removed", 1, Required, Audit);
    add("access.user_deactivated", 1, Optional, Audit);
    add("access.password_changed", 1, Optional, Audit);

    // --- Agent Providers & Runtime (17 типов) ---
    add("provider.created", 1, Required, Audit);
    add("provider.updated", 1, Required, Audit);
    add("provider.deleted", 1, Required, Audit);
    add("provider.model_created", 1, Required, Audit);
    add("provider.model_updated", 1, Required, Audit);
    add("provider.model_deleted", 1, Required, Audit);
    add("model.assignment_updated", 1, Required, Audit);
    add("agent.session_created", 1, Required, Def);
    add("agent.session_archived", 1, Required, Def);
    add("agent.message_added", 1, Required, Def);
    add("agent.turn_started", 1, Required, Def);
    add("agent.turn_waiting_human", 1, Required, Def);
    add("agent.turn_completed", 1, Required, Def);
    add("agent.turn_failed", 1, Required, Def);
    add("agent.turn_cancelled", 1, Required, Def);
    add("agent.context_compacted", 1, Required, Def);
    add("agent.usage_recorded", 1, Required, Metrics);

    // --- Tools, Sandbox, Git, Environment, MCP & Subagents (18 типов, 19 определений) ---
    add("tool.call_started", 1, Required, Def);
    add("tool.call_completed", 1, Required, Def);
    add("tool.policy_updated", 1, Required, Audit);
    add("sandbox.run_started", 1, Required, Def);
    add("sandbox.run_started", 2, Required, Def);
    add("sandbox.run_stopped", 1, Required, Def);
    add("sandbox.run_failed", 1, Required, Def);
    add("repository.configured", 1, Required, Audit);
    add("repository.updated", 1, Required, Audit);
    add("repository.removed", 1, Required, Audit);
    add("git.pull_request_opened", 1, Required, Audit);
    add("git.pull_request_updated", 1, Required, Audit);
    add("environment.configured", 1, Required, Audit);
    add("environment.built", 1, Required, Audit);
    add("mcp.server_created", 1, Required, Audit);
    add("mcp.server_updated", 1, Required, Audit);
    add("mcp.server_deleted", 1, Required, Audit);
    add("subagent.started", 1, Required, Def);
    add("subagent.completed", 1, Required, Def);

    // --- Office: Tasks, Steps, Handoffs, Questions, Approvals, Artifacts, Notifications (21 тип) ---
    add("task.created", 1, Required, Def);
    add("task.status_changed", 1, Required, Def);
    add("task.comment_added", 1, Required, Def);
    add("task.cancelled", 1, Required, Def);
    add("task.step_started", 1, Required, Def);
    add("task.step_finished", 1, Required, Def);
    add("task.step_resumed", 1, Required, Def);
    add("task.step_status_changed", 1, Required, Def);
    add("handoff.created", 1, Required, Def);
    add("question.asked", 1, Required, Metrics);
    add("question.answered", 1, Required, Metrics);
    add("question.expired", 1, Required, Metrics);
    add("question.cancelled", 1, Required, Metrics);
    add("approval.requested", 1, Required, Audit);
    add("approval.approved", 1, Required, Audit);
    add("approval.denied", 1, Required, Audit);
    add("approval.expired", 1, Required, Audit);
    add("approval.cancelled", 1, Required, Audit);
    add("artifact.created", 1, Required, Def);
    add("artifact.updated", 1, Required, Def);
    add("notification.created", 1, Required, Def);

    // --- Workflow DAG Engine (17 типов) ---
    add("workflow.plan_created", 1, Required, Def);
    add("workflow.version_created", 1, Required, Def);
    add("workflow.version_approved", 1, Required, Audit);
    add("workflow.version_rejected", 1, Required, Audit);
    add("workflow.version_expired", 1, Required, Audit);
    add("workflow.plan_version_activated", 1, Required, Audit);
    add("workflow.run_started", 1, Required, Def);
    add("workflow.run_finished", 1, Required, Metrics);
    add("workflow.run_cancelled", 1, Required, Metrics);
    add("workflow.attempt_started", 1, Required, Def);
    add("workflow.attempt_finished", 1, Required, Metrics);
    add("workflow.node_started", 1, Required, Def);
    add("workflow.node_finished", 1, Required, Metrics);
    add("workflow.steering_sent", 1, Required, Def);
    add("workflow.budget_changed", 1, Required, Audit);
    add("workflow.budget_exhausted", 1, Required, Def);
    add("workflow.limits_reached", 1, Required, Def);

    // --- COO & Improvements (6 типов) ---
    add("coo.analysis_started", 1, Required, Metrics);
    add("coo.analysis_finished", 1, Required, Metrics);
    add("coo.finding_detected", 1, Required, Metrics);
    add("imp.created", 1, Required, Def);
    add("imp.decided", 1, Required, Audit);
    add("imp.converted", 1, Required, Audit);

    defs
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn global_registry_contains_all_domains_and_versions() {
        let reg = global_registry();
        // 24 identity + 17 agent + 18 tools + 21 office + 17 workflow + 6 coo = 103 уникальных типа.
        assert_eq!(reg.len(), 103);

        // Проверяем все домены и классы удержания.
        let login = reg.get_latest("identity.login_succeeded").expect("login");
        assert_eq!(login.workspace_scope, WorkspaceScope::Optional);
        assert_eq!(login.retention_class, RetentionClass::Audit);

        let usage = reg.get_latest("agent.usage_recorded").expect("usage");
        assert_eq!(usage.workspace_scope, WorkspaceScope::Required);
        assert_eq!(usage.retention_class, RetentionClass::Metrics);

        // Версионирование sandbox.run_started (v1 и v2).
        let sb_v1 = reg.get("sandbox.run_started", 1).expect("sandbox v1");
        let sb_v2 = reg.get("sandbox.run_started", 2).expect("sandbox v2");
        let sb_latest = reg
            .get_latest("sandbox.run_started")
            .expect("sandbox latest");
        assert_eq!(sb_v1.schema_version, 1);
        assert_eq!(sb_v2.schema_version, 2);
        assert_eq!(sb_latest.schema_version, 2);

        let notif = reg
            .get_latest("notification.created")
            .expect("notification");
        assert_eq!(notif.retention_class, RetentionClass::Default);

        let node_fin = reg
            .get_latest("workflow.node_finished")
            .expect("node_finished");
        assert_eq!(node_fin.retention_class, RetentionClass::Metrics);

        let imp_dec = reg.get_latest("imp.decided").expect("imp.decided");
        assert_eq!(imp_dec.retention_class, RetentionClass::Audit);

        // Все 10 глобальных (WorkspaceScope::Optional) типов из identity.
        let globals = reg.global_types();
        assert_eq!(globals.len(), 10);
        assert!(reg.is_global_type("identity.login_succeeded"));
        assert!(reg.is_global_type("access.user_deactivated"));
        assert!(reg.is_global_type("access.password_changed"));
        assert!(!reg.is_global_type("task.created"));
    }

    #[test]
    fn custom_registration_validation_and_unregister() {
        let reg = EventRegistry::new();
        assert!(reg.is_empty());

        let def_v1 = EventDefinition {
            event_type: "custom.ping".to_string(),
            schema_version: 1,
            workspace_scope: WorkspaceScope::Required,
            retention_class: RetentionClass::Default,
        };
        reg.register(def_v1.clone()).expect("register v1");
        // Дубликат той же версии отклоняется.
        assert!(reg.register(def_v1).is_err());

        // Новая версия того же типа регистрируется успешно.
        let def_v2 = EventDefinition::new(
            "custom.ping",
            2,
            WorkspaceScope::Optional,
            RetentionClass::Audit,
        );
        reg.register(def_v2).expect("register v2");
        assert_eq!(
            reg.get_latest("custom.ping")
                .expect("latest")
                .schema_version,
            2
        );

        // Валидация обязательного workspace для v1 и опционального для v2.
        assert!(
            reg.validate("custom.ping", Some(1), None, &json!({}))
                .is_err()
        );
        assert!(
            reg.validate(
                "custom.ping",
                Some(1),
                Some(Uuid::new_v4()),
                &json!({"ok": true})
            )
            .is_ok()
        );
        assert!(reg.validate("custom.ping", None, None, &json!({})).is_ok());
        // Не-объектный payload отклоняется.
        assert!(
            reg.validate("custom.ping", None, None, &json!(["bad"]))
                .is_err()
        );
        // Неизвестная версия и неизвестный тип отклоняются.
        assert!(
            reg.validate("custom.ping", Some(99), None, &json!({}))
                .is_err()
        );
        assert!(
            reg.validate("unknown.type", None, None, &json!({}))
                .is_err()
        );

        reg.unregister("custom.ping", Some(2));
        assert_eq!(
            reg.get_latest("custom.ping")
                .expect("v1 left")
                .schema_version,
            1
        );
        reg.unregister("custom.ping", None);
        assert!(reg.is_empty());
    }
}
