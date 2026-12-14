//! Сессии агента и сообщения: CRUD, архивирование, пагинация и монотонная нумерация `seq`.

use berry_core::{AppError, Result};
use berry_events::{PublishInput, publish_event};
use chrono::Utc;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::PgConnection;
use uuid::Uuid;

use crate::errors::{session_archived_error, turn_active_error};
use crate::models::{
    ACTIVE_TURN_STATUSES, ASSISTANT_MODE_COORDINATOR, ASSISTANT_MODES, AgentMessage, AgentSession,
    AgentToolCall, EVENT_AGENT_MESSAGE_ADDED, EVENT_AGENT_SESSION_ARCHIVED,
    EVENT_AGENT_SESSION_CREATED, MESSAGE_ROLE_ASSISTANT, MESSAGE_ROLE_TOOL, MESSAGE_ROLE_USER,
    MESSAGE_ROLES, SESSION_ACTIVE, SESSION_ARCHIVED, SESSION_KIND_MAIN, SESSION_KIND_ROLE,
    SESSION_KIND_SUBAGENT,
};

/// Название новой пользовательской сессии по умолчанию.
pub const DEFAULT_SESSION_TITLE: &str = "Новая сессия";
/// Название сессии роли офиса по умолчанию.
pub const DEFAULT_ROLE_SESSION_TITLE: &str = "Шаг задачи";
/// Максимальная длина названия сессии.
pub const MAX_SESSION_TITLE_LENGTH: usize = 200;
/// Размер страницы списка сессий по умолчанию.
pub const DEFAULT_SESSION_PAGE_SIZE: i64 = 50;
/// Максимальный размер страницы списка сессий.
pub const MAX_SESSION_PAGE_SIZE: i64 = 200;
/// Размер страницы истории сообщений по умолчанию.
pub const DEFAULT_MESSAGE_PAGE_SIZE: i64 = 50;
/// Максимальный размер страницы истории сообщений.
pub const MAX_MESSAGE_PAGE_SIZE: i64 = 200;
/// Максимальная длина `client_message_id`.
pub const MAX_CLIENT_MESSAGE_ID_LENGTH: usize = 128;
/// Максимальный размер страницы вызовов тулзов.
pub const MAX_TOOL_CALL_PAGE_SIZE: i64 = 200;

const SESSION_COLUMNS: &str = "id, workspace_id, project_id, title, status, kind, assistant_mode, \
    parent_session_id, parent_turn_id, role_key, task_id, step_id, node_execution_id, \
    created_by, last_stream_seq, created_at, updated_at";

const MESSAGE_COLUMNS: &str = "id, session_id, role, content, blocks, seq, client_message_id, \
    covers_through_seq, turn_id, created_at";

const TOOL_CALL_COLUMNS: &str = "id, session_id, turn_id, seq, iteration, \"position\", \
    provider_call_id, name, kind, arguments, arguments_redacted, status, result, is_error, \
    error_code, duration_ms, approval_id, sandbox_run_id, subagent_session_id, mcp_server_id, \
    started_at, finished_at, created_at";

/// Параметры обновления сессии агента (`PATCH`).
#[derive(Debug, Clone, Default)]
pub struct PatchSessionInput {
    pub title: Option<String>,
    pub assistant_mode: Option<String>,
}

/// Результат добавления сообщения в сессию.
#[derive(Debug, Clone)]
pub struct AddedMessage {
    pub message: AgentMessage,
    pub created: bool,
}

/// Страница истории сообщений сессии с курсором `next_before_seq`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MessagePage {
    pub messages: Vec<AgentMessage>,
    pub has_more: bool,
    pub next_before_seq: Option<i64>,
}

/// Результат одного вызова тулза для сохранения в сообщении роли `tool`.
#[derive(Debug, Clone)]
pub struct ToolResultRecord {
    pub tool_call_id: Uuid,
    pub provider_call_id: Option<String>,
    pub name: String,
    pub content: String,
    pub is_error: bool,
    pub error_code: Option<String>,
}

/// Проверяет допустимость режима ассистента (`coordinator` или `pair`).
pub fn validate_assistant_mode(mode: &str) -> Result<String> {
    let cleaned = mode.trim();
    if ASSISTANT_MODES.contains(&cleaned) {
        Ok(cleaned.to_string())
    } else {
        Err(AppError::validation(format!(
            "Недопустимый режим ассистента: {mode}"
        )))
    }
}

/// Проверяет и нормализует название сессии.
pub fn validate_session_title(title: Option<&str>, default_title: &str) -> Result<String> {
    let Some(raw) = title else {
        return Ok(default_title.to_string());
    };
    let cleaned = raw.trim();
    if cleaned.is_empty() {
        return Err(AppError::validation("Название сессии не может быть пустым"));
    }
    if cleaned.chars().count() > MAX_SESSION_TITLE_LENGTH {
        return Err(AppError::validation(format!(
            "Название сессии длиннее {MAX_SESSION_TITLE_LENGTH} символов"
        )));
    }
    Ok(cleaned.to_string())
}

/// Создаёт основную пользовательскую сессию агента и публикует `agent.session_created`.
pub async fn create_session(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    created_by: Option<Uuid>,
    title: Option<&str>,
    assistant_mode: Option<&str>,
) -> Result<AgentSession> {
    let mode = validate_assistant_mode(assistant_mode.unwrap_or(ASSISTANT_MODE_COORDINATOR))?;
    let clean_title = validate_session_title(title, DEFAULT_SESSION_TITLE)?;
    let id = Uuid::new_v4();
    let now = Utc::now();

    let sql = format!(
        "INSERT INTO agent_sessions ( \
            id, workspace_id, project_id, title, status, kind, assistant_mode, \
            created_by, last_stream_seq, created_at, updated_at \
         ) \
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, 0, $9, $9) \
         RETURNING {SESSION_COLUMNS}"
    );
    let session: AgentSession = sqlx::query_as(&sql)
        .bind(id)
        .bind(workspace_id)
        .bind(project_id)
        .bind(&clean_title)
        .bind(SESSION_ACTIVE)
        .bind(SESSION_KIND_MAIN)
        .bind(&mode)
        .bind(created_by)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    let ev = PublishInput::new(
        EVENT_AGENT_SESSION_CREATED,
        format!("agent_session:{}:created", session.id),
        json!({
            "entity_type": "agent_session",
            "entity_id": session.id.to_string(),
            "project_id": project_id.to_string(),
            "title_length": session.title.chars().count(),
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id(project_id);
    let _ = publish_event(conn, &ev).await?;

    Ok(session)
}

/// Создаёт сессию роли офиса (`kind = "role"`) для шага задачи или узла DAG.
#[allow(clippy::too_many_arguments)]
pub async fn create_role_session(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    role_key: &str,
    task_id: Uuid,
    step_id: Option<Uuid>,
    node_execution_id: Option<Uuid>,
    title: Option<&str>,
) -> Result<AgentSession> {
    let clean_title = validate_session_title(title, DEFAULT_ROLE_SESSION_TITLE)?;
    let id = Uuid::new_v4();
    let now = Utc::now();

    let sql = format!(
        "INSERT INTO agent_sessions ( \
            id, workspace_id, project_id, title, status, kind, assistant_mode, \
            role_key, task_id, step_id, node_execution_id, last_stream_seq, created_at, updated_at \
         ) \
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, 0, $12, $12) \
         RETURNING {SESSION_COLUMNS}"
    );
    let session: AgentSession = sqlx::query_as(&sql)
        .bind(id)
        .bind(workspace_id)
        .bind(project_id)
        .bind(&clean_title)
        .bind(SESSION_ACTIVE)
        .bind(SESSION_KIND_ROLE)
        .bind(ASSISTANT_MODE_COORDINATOR)
        .bind(role_key)
        .bind(task_id)
        .bind(step_id)
        .bind(node_execution_id)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    let ev = PublishInput::new(
        EVENT_AGENT_SESSION_CREATED,
        format!("agent_session:{}:created", session.id),
        json!({
            "entity_type": "agent_session",
            "entity_id": session.id.to_string(),
            "project_id": project_id.to_string(),
            "title_length": session.title.chars().count(),
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id(project_id)
    .with_task_id(task_id);
    let _ = publish_event(conn, &ev).await?;

    Ok(session)
}

/// Создаёт дочернюю сессию саб-агента (`kind = "subagent"`), наследующую `role_key` родителя.
#[allow(clippy::too_many_arguments)]
pub async fn create_subagent_session(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    parent_session_id: Uuid,
    parent_turn_id: Uuid,
    role_key: Option<&str>,
    title: Option<&str>,
) -> Result<AgentSession> {
    let clean_title = validate_session_title(title, "Саб-агент")?;
    let id = Uuid::new_v4();
    let now = Utc::now();

    let sql = format!(
        "INSERT INTO agent_sessions ( \
            id, workspace_id, project_id, title, status, kind, assistant_mode, \
            parent_session_id, parent_turn_id, role_key, last_stream_seq, created_at, updated_at \
         ) \
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, 0, $11, $11) \
         RETURNING {SESSION_COLUMNS}"
    );
    let session: AgentSession = sqlx::query_as(&sql)
        .bind(id)
        .bind(workspace_id)
        .bind(project_id)
        .bind(&clean_title)
        .bind(SESSION_ACTIVE)
        .bind(SESSION_KIND_SUBAGENT)
        .bind(ASSISTANT_MODE_COORDINATOR)
        .bind(parent_session_id)
        .bind(parent_turn_id)
        .bind(role_key)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    Ok(session)
}

/// Загружает сессию по `id` (без фильтрации по workspace — для внутреннего воркера).
pub async fn get_session_by_id(
    conn: &mut PgConnection,
    session_id: Uuid,
) -> Result<Option<AgentSession>> {
    let sql = format!("SELECT {SESSION_COLUMNS} FROM agent_sessions WHERE id = $1");
    let row: Option<AgentSession> = sqlx::query_as(&sql)
        .bind(session_id)
        .fetch_optional(&mut *conn)
        .await?;
    Ok(row)
}

/// Загружает сессию внутри `workspace_id` (и опционального `project_id`); чужой доступ скрывается (`404`).
pub async fn get_session(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    session_id: Uuid,
    project_id: Option<Uuid>,
) -> Result<AgentSession> {
    let row = get_session_by_id(conn, session_id).await?;
    match row {
        Some(session)
            if session.workspace_id == workspace_id
                && project_id.is_none_or(|pid| session.project_id == pid) =>
        {
            Ok(session)
        }
        _ => Err(AppError::not_found("Сессия агента не найдена")),
    }
}

/// Список основных (`kind = 'main'`) сессий проекта в порядке последнего обновления.
pub async fn list_sessions(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    include_archived: bool,
    limit: i64,
) -> Result<Vec<AgentSession>> {
    if !(1..=MAX_SESSION_PAGE_SIZE).contains(&limit) {
        return Err(AppError::validation(format!(
            "Размер страницы должен быть от 1 до {MAX_SESSION_PAGE_SIZE}"
        )));
    }
    let rows: Vec<AgentSession> = if include_archived {
        let sql = format!(
            "SELECT {SESSION_COLUMNS} FROM agent_sessions \
             WHERE workspace_id = $1 AND project_id = $2 AND kind = $3 \
             ORDER BY updated_at DESC, created_at DESC \
             LIMIT $4"
        );
        sqlx::query_as(&sql)
            .bind(workspace_id)
            .bind(project_id)
            .bind(SESSION_KIND_MAIN)
            .bind(limit)
            .fetch_all(&mut *conn)
            .await?
    } else {
        let sql = format!(
            "SELECT {SESSION_COLUMNS} FROM agent_sessions \
             WHERE workspace_id = $1 AND project_id = $2 AND kind = $3 AND status = $4 \
             ORDER BY updated_at DESC, created_at DESC \
             LIMIT $5"
        );
        sqlx::query_as(&sql)
            .bind(workspace_id)
            .bind(project_id)
            .bind(SESSION_KIND_MAIN)
            .bind(SESSION_ACTIVE)
            .bind(limit)
            .fetch_all(&mut *conn)
            .await?
    };
    Ok(rows)
}

/// Частично обновляет название и/или режим ассистента (`coordinator` / `pair`) сессии.
pub async fn patch_session(
    conn: &mut PgConnection,
    agent_session: &AgentSession,
    input: PatchSessionInput,
) -> Result<AgentSession> {
    let next_title = match input.title.as_deref() {
        Some(t) => validate_session_title(Some(t), DEFAULT_SESSION_TITLE)?,
        None => agent_session.title.clone(),
    };
    let next_mode = match input.assistant_mode.as_deref() {
        Some(m) => validate_assistant_mode(m)?,
        None => agent_session.assistant_mode.clone(),
    };
    let now = Utc::now();
    let sql = format!(
        "UPDATE agent_sessions \
         SET title = $2, assistant_mode = $3, updated_at = $4 \
         WHERE id = $1 \
         RETURNING {SESSION_COLUMNS}"
    );
    let updated: AgentSession = sqlx::query_as(&sql)
        .bind(agent_session.id)
        .bind(&next_title)
        .bind(&next_mode)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;
    Ok(updated)
}

/// Архивирует сессию (если нет активного хода) и публикует `agent.session_archived`.
/// Возвращает `false`, если сессия уже была архивирована.
pub async fn archive_session(
    conn: &mut PgConnection,
    agent_session: &AgentSession,
) -> Result<bool> {
    if agent_session.status == SESSION_ARCHIVED {
        return Ok(false);
    }

    let active_turn: Option<(Uuid,)> = sqlx::query_as(
        "SELECT id FROM agent_turns WHERE session_id = $1 AND status = ANY($2) LIMIT 1",
    )
    .bind(agent_session.id)
    .bind(ACTIVE_TURN_STATUSES)
    .fetch_optional(&mut *conn)
    .await?;

    if active_turn.is_some() {
        return Err(turn_active_error(
            "Сессию нельзя архивировать, пока в ней выполняется ход",
        ));
    }

    let now = Utc::now();
    sqlx::query("UPDATE agent_sessions SET status = $2, updated_at = $3 WHERE id = $1")
        .bind(agent_session.id)
        .bind(SESSION_ARCHIVED)
        .bind(now)
        .execute(&mut *conn)
        .await?;

    let ev = PublishInput::new(
        EVENT_AGENT_SESSION_ARCHIVED,
        format!("agent_session:{}:archived", agent_session.id),
        json!({
            "entity_type": "agent_session",
            "entity_id": agent_session.id.to_string(),
            "project_id": agent_session.project_id.to_string(),
        }),
    )
    .with_workspace_id(agent_session.workspace_id)
    .with_project_id(agent_session.project_id);
    let _ = publish_event(conn, &ev).await?;

    Ok(true)
}

/// Выделяет следующий монотонный `seq` сессии (общий для `agent_messages` и `agent_tool_calls`)
/// под строчной блокировкой `FOR UPDATE` на `agent_sessions`.
pub async fn next_session_seq(conn: &mut PgConnection, session_id: Uuid) -> Result<i64> {
    let locked: Option<(Uuid,)> =
        sqlx::query_as("SELECT id FROM agent_sessions WHERE id = $1 FOR UPDATE")
            .bind(session_id)
            .fetch_optional(&mut *conn)
            .await?;
    if locked.is_none() {
        return Err(AppError::not_found("Сессия агента не найдена"));
    }

    let max_msg: i64 = sqlx::query_scalar(
        "SELECT COALESCE(MAX(seq), 0)::bigint FROM agent_messages WHERE session_id = $1",
    )
    .bind(session_id)
    .fetch_one(&mut *conn)
    .await?;

    let max_call: i64 = sqlx::query_scalar(
        "SELECT COALESCE(MAX(seq), 0)::bigint FROM agent_tool_calls WHERE session_id = $1",
    )
    .bind(session_id)
    .fetch_one(&mut *conn)
    .await?;

    Ok(max_msg.max(max_call) + 1)
}

/// Ищет ранее сохранённое сообщение по `(session_id, client_message_id)`.
pub async fn find_message_by_client_id(
    conn: &mut PgConnection,
    session_id: Uuid,
    client_message_id: &str,
) -> Result<Option<AgentMessage>> {
    let sql = format!(
        "SELECT {MESSAGE_COLUMNS} FROM agent_messages \
         WHERE session_id = $1 AND client_message_id = $2"
    );
    let row: Option<AgentMessage> = sqlx::query_as(&sql)
        .bind(session_id)
        .bind(client_message_id)
        .fetch_optional(&mut *conn)
        .await?;
    Ok(row)
}

/// Добавляет сообщение в сессию с идемпотентностью по `client_message_id` и публикацией
/// `agent.message_added` (без текста — только `content_length`).
#[allow(clippy::too_many_arguments)]
pub async fn add_message(
    conn: &mut PgConnection,
    agent_session: &AgentSession,
    role: &str,
    content: &str,
    blocks: Option<Vec<Value>>,
    client_message_id: Option<&str>,
    turn_id: Option<Uuid>,
    covers_through_seq: Option<i64>,
) -> Result<AddedMessage> {
    validate_message_input(role, content, blocks.as_deref(), client_message_id)?;

    if let Some(cid) = client_message_id
        && let Some(existing) = find_message_by_client_id(conn, agent_session.id, cid).await?
    {
        return Ok(AddedMessage {
            message: existing,
            created: false,
        });
    }

    if agent_session.status != SESSION_ACTIVE {
        return Err(session_archived_error(
            "Сессия архивирована: новые сообщения не принимаются",
        ));
    }

    let normalized_blocks = match blocks {
        Some(b) => Some(b),
        None if role == MESSAGE_ROLE_USER || role == MESSAGE_ROLE_ASSISTANT => {
            Some(vec![json!({ "type": "text", "text": content })])
        }
        None => None,
    };

    let seq = next_session_seq(conn, agent_session.id).await?;
    let id = Uuid::new_v4();
    let now = Utc::now();

    let sql = format!(
        "INSERT INTO agent_messages ( \
            id, session_id, role, content, blocks, seq, client_message_id, \
            covers_through_seq, turn_id, created_at \
         ) \
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10) \
         RETURNING {MESSAGE_COLUMNS}"
    );
    let message: AgentMessage = sqlx::query_as(&sql)
        .bind(id)
        .bind(agent_session.id)
        .bind(role)
        .bind(content)
        .bind(normalized_blocks.as_ref().map(sqlx::types::Json))
        .bind(seq)
        .bind(client_message_id)
        .bind(covers_through_seq)
        .bind(turn_id)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;

    let ev = PublishInput::new(
        EVENT_AGENT_MESSAGE_ADDED,
        format!("agent_message:{}:added", message.id),
        json!({
            "entity_type": "agent_message",
            "entity_id": message.id.to_string(),
            "session_id": agent_session.id.to_string(),
            "turn_id": turn_id.map(|t| t.to_string()),
            "role": role,
            "seq": message.seq,
            "content_length": content.chars().count(),
        }),
    )
    .with_workspace_id(agent_session.workspace_id)
    .with_project_id(agent_session.project_id)
    .with_task_id_opt(agent_session.task_id);
    let _ = publish_event(conn, &ev).await?;

    Ok(AddedMessage {
        message,
        created: true,
    })
}

/// Сохраняет результаты группы вызовов тулзов как структурированное сообщение роли `tool`.
pub async fn add_tool_result_message(
    conn: &mut PgConnection,
    agent_session: &AgentSession,
    results: &[ToolResultRecord],
    turn_id: Option<Uuid>,
) -> Result<AddedMessage> {
    let payload: Vec<Value> = results
        .iter()
        .map(|item| {
            let call_id = item
                .provider_call_id
                .clone()
                .unwrap_or_else(|| item.tool_call_id.to_string());
            json!({
                "tool_call_id": item.tool_call_id.to_string(),
                "provider_call_id": call_id,
                "name": item.name,
                "content": item.content,
                "is_error": item.is_error,
                "error_code": item.error_code,
            })
        })
        .collect();

    let blocks: Vec<Value> = results
        .iter()
        .map(|item| {
            let call_id = item
                .provider_call_id
                .clone()
                .unwrap_or_else(|| item.tool_call_id.to_string());
            json!({
                "type": "tool_result",
                "provider_call_id": call_id,
                "tool_call_id": call_id,
                "execution_id": item.tool_call_id.to_string(),
                "name": item.name,
                "content": item.content,
                "is_error": item.is_error,
                "error_code": item.error_code,
            })
        })
        .collect();

    let content = serde_json::to_string(&payload)?;
    add_message(
        conn,
        agent_session,
        MESSAGE_ROLE_TOOL,
        &content,
        Some(blocks),
        None,
        turn_id,
        None,
    )
    .await
}

/// Возвращает страницу истории сообщений сессии (`before_seq`, `limit`) в порядке возрастания `seq`.
pub async fn list_messages(
    conn: &mut PgConnection,
    session_id: Uuid,
    before_seq: Option<i64>,
    limit: i64,
) -> Result<MessagePage> {
    if !(1..=MAX_MESSAGE_PAGE_SIZE).contains(&limit) {
        return Err(AppError::validation(format!(
            "Размер страницы должен быть от 1 до {MAX_MESSAGE_PAGE_SIZE}"
        )));
    }
    if let Some(cursor) = before_seq
        && cursor < 1
    {
        return Err(AppError::validation(
            "Курсор before_seq должен быть положительным",
        ));
    }

    let mut rows: Vec<AgentMessage> = match before_seq {
        Some(cursor) => {
            let sql = format!(
                "SELECT {MESSAGE_COLUMNS} FROM agent_messages \
                 WHERE session_id = $1 AND seq < $2 \
                 ORDER BY seq DESC LIMIT $3"
            );
            sqlx::query_as(&sql)
                .bind(session_id)
                .bind(cursor)
                .bind(limit + 1)
                .fetch_all(&mut *conn)
                .await?
        }
        None => {
            let sql = format!(
                "SELECT {MESSAGE_COLUMNS} FROM agent_messages \
                 WHERE session_id = $1 \
                 ORDER BY seq DESC LIMIT $2"
            );
            sqlx::query_as(&sql)
                .bind(session_id)
                .bind(limit + 1)
                .fetch_all(&mut *conn)
                .await?
        }
    };

    let has_more = rows.len() as i64 > limit;
    rows.truncate(limit as usize);
    rows.reverse();
    let next_before_seq = if has_more {
        rows.first().map(|m| m.seq)
    } else {
        None
    };

    Ok(MessagePage {
        messages: rows,
        has_more,
        next_before_seq,
    })
}

/// Возвращает вызовы тулзов сессии в обратном хронологическом порядке (`seq DESC`).
pub async fn list_session_tool_calls(
    conn: &mut PgConnection,
    session_id: Uuid,
    limit: i64,
) -> Result<Vec<AgentToolCall>> {
    if !(1..=MAX_TOOL_CALL_PAGE_SIZE).contains(&limit) {
        return Err(AppError::validation(format!(
            "Размер страницы должен быть от 1 до {MAX_TOOL_CALL_PAGE_SIZE}"
        )));
    }
    let sql = format!(
        "SELECT {TOOL_CALL_COLUMNS} FROM agent_tool_calls \
         WHERE session_id = $1 ORDER BY seq DESC LIMIT $2"
    );
    let rows: Vec<AgentToolCall> = sqlx::query_as(&sql)
        .bind(session_id)
        .bind(limit)
        .fetch_all(&mut *conn)
        .await?;
    Ok(rows)
}

fn validate_message_input(
    role: &str,
    content: &str,
    blocks: Option<&[Value]>,
    client_message_id: Option<&str>,
) -> Result<()> {
    if !MESSAGE_ROLES.contains(&role) {
        return Err(AppError::validation(format!(
            "Недопустимая роль сообщения: {role}"
        )));
    }
    let has_blocks = blocks.is_some_and(|b| !b.is_empty());
    if content.trim().is_empty() && !has_blocks {
        return Err(AppError::validation("Текст сообщения не может быть пустым"));
    }
    if let Some(cid) = client_message_id {
        if cid.trim().is_empty() {
            return Err(AppError::validation(
                "Клиентский идентификатор сообщения не может быть пустым",
            ));
        }
        if cid.chars().count() > MAX_CLIENT_MESSAGE_ID_LENGTH {
            return Err(AppError::validation(format!(
                "Клиентский идентификатор сообщения длиннее {MAX_CLIENT_MESSAGE_ID_LENGTH} символов"
            )));
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validates_title_assistant_mode_and_message_constraints() {
        assert_eq!(
            validate_session_title(None, DEFAULT_SESSION_TITLE).unwrap(),
            DEFAULT_SESSION_TITLE
        );
        assert!(validate_session_title(Some("   "), DEFAULT_SESSION_TITLE).is_err());
        assert!(validate_session_title(Some(&"a".repeat(201)), DEFAULT_SESSION_TITLE).is_err());

        assert_eq!(
            validate_assistant_mode("coordinator").unwrap(),
            "coordinator"
        );
        assert_eq!(validate_assistant_mode("pair").unwrap(), "pair");
        assert!(validate_assistant_mode("unknown").is_err());

        assert!(validate_message_input("user", "hi", None, None).is_ok());
        assert!(validate_message_input("user", "   ", None, None).is_err());
        assert!(validate_message_input("bad", "hi", None, None).is_err());
        assert!(validate_message_input("user", "hi", None, Some("   ")).is_err());
        assert!(validate_message_input("user", "hi", None, Some(&"x".repeat(129))).is_err());
    }
}
