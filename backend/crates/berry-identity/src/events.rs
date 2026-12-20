//! Константы типов событий идентификации/доступа и публикация независимого аудита.

use berry_core::{Actor, Result, current_context};
use berry_events::{PublishInput, publish_event};
use serde_json::Value;
use sqlx::{PgConnection, PgPool};
use uuid::Uuid;

/// Успешный вход пользователя (`audit`, глобальное).
pub const IDENTITY_LOGIN_SUCCEEDED: &str = "identity.login_succeeded";
/// Неудачная попытка входа (`audit`, глобальное).
pub const IDENTITY_LOGIN_FAILED: &str = "identity.login_failed";
/// Временная блокировка входа по rate limit (`audit`, глобальное).
pub const IDENTITY_LOGIN_BLOCKED: &str = "identity.login_blocked";
/// Выход пользователя (`audit`, глобальное).
pub const IDENTITY_LOGOUT: &str = "identity.logout";
/// Отзыв сессии (`audit`, глобальное).
pub const IDENTITY_SESSION_REVOKED: &str = "identity.session_revoked";
/// Выпуск PAT (`audit`, глобальное).
pub const IDENTITY_TOKEN_ISSUED: &str = "identity.token_issued";
/// Отзыв PAT (`audit`, глобальное).
pub const IDENTITY_TOKEN_REVOKED: &str = "identity.token_revoked";
/// Отказ в доступе RBAC / PAT / суперадмин (`audit`, глобальное или workspace).
pub const IDENTITY_ACCESS_DENIED: &str = "identity.access_denied";
/// Завершение первичной инициализации установки (`audit`, workspace).
pub const IDENTITY_BOOTSTRAP_COMPLETED: &str = "identity.bootstrap_completed";
/// Выпуск приглашения (`audit`, workspace).
pub const IDENTITY_INVITE_ISSUED: &str = "identity.invite_issued";
/// Отзыв приглашения (`audit`, workspace).
pub const IDENTITY_INVITE_REVOKED: &str = "identity.invite_revoked";
/// Принятие приглашения (`audit`, workspace).
pub const IDENTITY_INVITE_ACCEPTED: &str = "identity.invite_accepted";
/// Изменение роли участника (`audit`, workspace).
pub const IDENTITY_ROLE_CHANGED: &str = "identity.role_changed";
/// Удаление участника из workspace (`audit`, workspace).
pub const IDENTITY_MEMBERSHIP_REMOVED: &str = "identity.membership_removed";
/// Создание workspace (`default`, workspace).
pub const WORKSPACE_CREATED: &str = "workspace.created";
/// Обновление workspace (`default`, workspace).
pub const WORKSPACE_UPDATED: &str = "workspace.updated";
/// Удаление workspace (`default`, workspace).
pub const WORKSPACE_DELETED: &str = "workspace.deleted";
/// Создание проекта (`default`, workspace).
pub const PROJECT_CREATED: &str = "project.created";
/// Обновление проекта (`default`, workspace).
pub const PROJECT_UPDATED: &str = "project.updated";
/// Удаление проекта (`default`, workspace).
pub const PROJECT_DELETED: &str = "project.deleted";
/// Добавление участника в закрытый проект (`audit`, workspace).
pub const PROJECT_MEMBER_ADDED: &str = "project.member_added";
/// Удаление участника из закрытого проекта (`audit`, workspace).
pub const PROJECT_MEMBER_REMOVED: &str = "project.member_removed";
/// Деактивация пользователя суперадминистратором (`audit`, глобальное).
pub const ACCESS_USER_DEACTIVATED: &str = "access.user_deactivated";
/// Смена пароля пользователя (`audit`, глобальное).
pub const ACCESS_PASSWORD_CHANGED: &str = "access.password_changed";

/// Генерирует уникальный ключ идемпотентности для разового события аудита.
pub fn audit_key(event_type: &str) -> String {
    format!("{event_type}:{}", Uuid::new_v4())
}

/// Строит [`PublishInput`], автоматически подставляя `correlation_id` при вызове вне `RequestContext`.
pub(crate) fn build_publish_input(
    event_type: &str,
    idempotency_key: String,
    payload: Value,
    workspace_id: Option<Uuid>,
    project_id: Option<Uuid>,
    actor: Actor,
) -> PublishInput {
    let mut input = PublishInput::new(event_type, idempotency_key, payload)
        .with_workspace_id_opt(workspace_id)
        .with_project_id_opt(project_id)
        .with_actor(actor);

    if current_context().is_none() {
        input = input.with_correlation_id(Uuid::new_v4().to_string());
    }
    input
}

/// Публикует доменное событие в текущей транзакции PostgreSQL.
pub(crate) async fn publish_in_tx(
    conn: &mut PgConnection,
    event_type: &str,
    idempotency_key: String,
    payload: Value,
    workspace_id: Option<Uuid>,
    project_id: Option<Uuid>,
    actor: Actor,
) -> Result<()> {
    let input = build_publish_input(
        event_type,
        idempotency_key,
        payload,
        workspace_id,
        project_id,
        actor,
    );
    let _ = publish_event(conn, &input).await?;
    Ok(())
}

/// Публикует событие аудита в независимой транзакции пула `PgPool`.
///
/// Используется для отказов в доступе и блокировок входа, когда основная транзакция
/// запроса будет откачена. Ошибка публикации логируется и не маскирует исходный отказ.
pub async fn publish_audit(
    pool: &PgPool,
    event_type: &str,
    payload: Value,
    workspace_id: Option<Uuid>,
    actor: Actor,
) {
    publish_audit_for_project(pool, event_type, payload, workspace_id, None, actor).await;
}

/// Публикует событие аудита с опциональной привязкой к `project_id` в независимой транзакции пула.
///
/// Привязка к `project_id` гарантирует, что события отказа доступа к `restricted`-проекту
/// остаются видимы менеджерам workspace (`owner`/`admin`), но полностью скрыты от обычных
/// участников workspace без доступа к этому проекту.
pub async fn publish_audit_for_project(
    pool: &PgPool,
    event_type: &str,
    payload: Value,
    workspace_id: Option<Uuid>,
    project_id: Option<Uuid>,
    actor: Actor,
) {
    let input = build_publish_input(
        event_type,
        audit_key(event_type),
        payload,
        workspace_id,
        project_id,
        actor,
    );

    let outcome: Result<()> = async {
        let mut tx = pool.begin().await?;
        let _ = publish_event(&mut tx, &input).await?;
        tx.commit().await?;
        Ok(())
    }
    .await;

    if let Err(err) = outcome {
        tracing::error!(
            event_type,
            error = %err,
            "audit.publish_failed"
        );
    }
}
