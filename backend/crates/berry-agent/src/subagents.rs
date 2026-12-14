//! Порождение и исполнение изолированного саб-агента (`kind = "subagent"`).
//!
//! Гарантии:
//! - Дочерняя сессия (`kind = "subagent"`) наследует `role_key` и цепочку моделей родителя.
//! - Вложенность запрещена: саб-агент не может вызывать `subagent_spawn`.
//! - Интерактивные подтверждения запрещены: тулзы с `ToolMode::ApprovalRequired` скрываются,
//!   а `allow_durable_suspend = false`.
//! - Исполнение ограничено `agent_subagent_max_iterations` (10) и `agent_subagent_timeout_seconds` (180с).
//! - Весь расход (`agent_usage`) биллится в родительскую сессию и родительский ход с
//!   `purpose = "subagent"` и `subagent_session_id`.
//! - Итоговый вывод саб-агента ограничивается 16 000 символами.

use std::collections::HashSet;
use std::sync::Arc;
use std::time::{Duration, Instant};

use async_trait::async_trait;
use berry_core::Result;
use berry_events::{PublishInput, publish_event};
use berry_observability::metrics;
use chrono::{DateTime, Utc};
use serde_json::json;
use tokio_util::sync::CancellationToken;
use uuid::Uuid;

use crate::assignments::resolve_chain;
use crate::context::{build_system_prompt, load_conversation};
use crate::errors::{COMPACTION_FAILED_CODE, MODEL_NOT_CONFIGURED_CODE, SUBAGENT_TIMEOUT_CODE};
use crate::models::{
    AgentToolCall, EVENT_SUBAGENT_COMPLETED, EVENT_SUBAGENT_STARTED, FINAL_TURN_STATUSES,
    MESSAGE_ROLE_ASSISTANT, SESSION_KIND_SUBAGENT, STREAM_SUBAGENT_COMPLETED,
    STREAM_SUBAGENT_STARTED, TURN_CANCELLED, TURN_FAILED, TURN_SUCCEEDED, USAGE_PURPOSE_SUBAGENT,
};
use crate::runtime::{LoopFailure, TurnExecutionConfig, TurnState, UsageTarget, run_turn_loop};
use crate::sessions::{create_subagent_session, get_session_by_id};
use crate::stream::{append_stream_event, subagent_completed_data, subagent_started_data};
use crate::tool_contract::{
    RoleContext, ToolBatchOutcome, ToolCallInput, ToolDefinition, ToolMode,
    TurnExecutorBuildRequest, TurnToolExecutor,
};
use crate::turns::{fail_turn, get_turn_opt, mark_running, start_child_turn};

/// Имя встроенного тулза порождения саб-агента (всегда исключается из реестра саб-агента).
pub const SUBAGENT_TOOL_NAME: &str = "subagent_spawn";
/// Заголовок дочерней сессии саб-агента по умолчанию.
pub const SUBAGENT_TITLE: &str = "Саб-агент";
/// Ответ по умолчанию, если саб-агент завершился успешно без текста.
pub const SUBAGENT_EMPTY_ANSWER: &str = "Саб-агент не ответил";
/// Максимальное число тулзов в явном белом списке `allowed_tools`.
pub const MAX_ALLOWED_TOOLS: usize = 32;
/// Максимальная длина итогового ответа саб-агента в символах.
pub const MAX_SUBAGENT_SUMMARY_CHARS: usize = 16_000;

/// Запрос на запуск дочернего саб-агента из родительского хода.
#[derive(Debug, Clone)]
pub struct SubagentRequest {
    pub workspace_id: Uuid,
    pub project_id: Uuid,
    pub parent_session_id: Uuid,
    pub parent_turn_id: Uuid,
    pub parent_tool_call_id: Uuid,
    pub task: String,
    pub allowed_tools: Option<Vec<String>>,
    pub deadline: Option<DateTime<Utc>>,
    pub parent_cancel: CancellationToken,
}

/// Результат выполнения саб-агента, возвращаемый родительскому тулзу `subagent_spawn`.
#[derive(Debug, Clone)]
pub struct SubagentOutcome {
    pub subagent_session_id: Option<Uuid>,
    pub child_turn_id: Option<Uuid>,
    pub status: String,
    pub content: String,
    pub is_error: bool,
    pub error_code: Option<String>,
    pub duration_ms: i64,
}

/// Фильтрует описания тулзов родителя для саб-агента: исключает `subagent_spawn`,
/// `ApprovalRequired` и `Disabled` тулзы, а при наличии `allowed_tools` сужает список.
pub fn filter_subagent_tool_definitions<F>(
    parent_defs: &[ToolDefinition],
    mode_of: F,
    allowed_tools: Option<&[String]>,
) -> Vec<ToolDefinition>
where
    F: Fn(&str) -> Option<ToolMode>,
{
    let allowed_set: Option<HashSet<&str>> = allowed_tools.map(|list| {
        list.iter()
            .take(MAX_ALLOWED_TOOLS)
            .map(String::as_str)
            .collect()
    });

    parent_defs
        .iter()
        .filter(|def| {
            if def.name == SUBAGENT_TOOL_NAME {
                return false;
            }
            if let Some(ref set) = allowed_set
                && !set.contains(def.name.as_str())
            {
                return false;
            }
            !matches!(
                mode_of(&def.name),
                Some(ToolMode::ApprovalRequired | ToolMode::Disabled)
            )
        })
        .cloned()
        .collect()
}

/// Усекает итоговый текст саб-агента до `MAX_SUBAGENT_SUMMARY_CHARS` символов (UTF-8 безопасно).
pub fn truncate_subagent_output(text: &str) -> String {
    let char_count = text.chars().count();
    if char_count <= MAX_SUBAGENT_SUMMARY_CHARS {
        return text.to_string();
    }
    let prefix: String = text.chars().take(MAX_SUBAGENT_SUMMARY_CHARS).collect();
    format!("{prefix}\n[... truncated ...]")
}

/// Обёртка над `TurnToolExecutor` саб-агента: гарантирует скрытие `subagent_spawn` и
/// `approval_required` на уровне `berry-agent` независимо от реализации в `berry-tools`.
struct SubagentGuardedExecutor {
    inner: Arc<dyn TurnToolExecutor>,
    allowed_tools: Option<Vec<String>>,
}

#[async_trait]
impl TurnToolExecutor for SubagentGuardedExecutor {
    fn definitions(&self) -> Vec<ToolDefinition> {
        let defs = self.inner.definitions();
        filter_subagent_tool_definitions(
            &defs,
            |name| self.inner.tool_mode(name),
            self.allowed_tools.as_deref(),
        )
    }

    fn tool_mode(&self, name: &str) -> Option<ToolMode> {
        if name == SUBAGENT_TOOL_NAME {
            return Some(ToolMode::Disabled);
        }
        self.inner.tool_mode(name)
    }

    async fn execute_batch(
        &self,
        calls: Vec<ToolCallInput>,
        iteration: i32,
        _allow_durable_suspend: bool,
        cancel: CancellationToken,
    ) -> Result<ToolBatchOutcome> {
        self.inner
            .execute_batch(calls, iteration, false, cancel)
            .await
    }

    async fn resume_batch(
        &self,
        existing_calls: Vec<AgentToolCall>,
        iteration: i32,
        _allow_durable_suspend: bool,
        cancel: CancellationToken,
    ) -> Result<ToolBatchOutcome> {
        self.inner
            .resume_batch(existing_calls, iteration, false, cancel)
            .await
    }

    async fn close(&self) -> Result<()> {
        self.inner.close().await
    }
}

/// Запускает изолированного саб-агента и возвращает его итоговый результат родительскому ходу.
pub async fn run_subagent(
    config: &TurnExecutionConfig,
    req: SubagentRequest,
) -> Result<SubagentOutcome> {
    let task = req.task.trim().to_string();
    if task.is_empty() {
        return Ok(SubagentOutcome {
            subagent_session_id: None,
            child_turn_id: None,
            status: TURN_FAILED.to_string(),
            content: "Задание саб-агента не задано".to_string(),
            is_error: true,
            error_code: Some("invalid_arguments".to_string()),
            duration_ms: 0,
        });
    }

    let started = Instant::now();

    // Создаём дочернюю сессию и запрещаем вложенный запуск саб-агента из другого саб-агента.
    let (child_session_id, child_turn_id, parent_role_key) = {
        let mut tx = config.db.pool().begin().await?;
        let parent_session = get_session_by_id(&mut tx, req.parent_session_id).await?;
        if parent_session
            .as_ref()
            .is_some_and(|s| s.kind == SESSION_KIND_SUBAGENT)
        {
            tx.commit().await?;
            return Ok(SubagentOutcome {
                subagent_session_id: None,
                child_turn_id: None,
                status: TURN_FAILED.to_string(),
                content: "Вложенный запуск саб-агента запрещён".to_string(),
                is_error: true,
                error_code: Some("subagent_nesting_forbidden".to_string()),
                duration_ms: 0,
            });
        }
        let parent_role = parent_session.and_then(|s| s.role_key);
        let child = create_subagent_session(
            &mut tx,
            req.workspace_id,
            req.project_id,
            req.parent_session_id,
            req.parent_turn_id,
            parent_role.as_deref(),
            Some(SUBAGENT_TITLE),
        )
        .await?;
        let turn = start_child_turn(&mut tx, &child, &task).await?;
        let _ = mark_running(&mut tx, &turn, req.workspace_id, None).await?;
        sqlx::query("UPDATE agent_tool_calls SET subagent_session_id = $2 WHERE id = $1")
            .bind(req.parent_tool_call_id)
            .bind(child.id)
            .execute(&mut *tx)
            .await?;

        let ev = PublishInput::new(
            EVENT_SUBAGENT_STARTED,
            format!("subagent:{}:started", child.id),
            json!({
                "entity_type": "agent_session",
                "entity_id": child.id.to_string(),
                "session_id": req.parent_session_id.to_string(),
                "turn_id": req.parent_turn_id.to_string(),
                "task_length": task.chars().count(),
            }),
        )
        .with_workspace_id(req.workspace_id)
        .with_project_id(req.project_id);
        let _ = publish_event(&mut tx, &ev).await?;

        let _ = append_stream_event(
            &mut tx,
            req.parent_session_id,
            req.parent_turn_id,
            STREAM_SUBAGENT_STARTED,
            subagent_started_data(
                child.id,
                req.parent_tool_call_id,
                req.parent_turn_id,
                SUBAGENT_TITLE,
                None,
                None,
            ),
        )
        .await?;
        tx.commit().await?;

        (child.id, turn.id, parent_role)
    };

    let (status, answer, error_code) = execute_child_turn(
        config,
        &req,
        child_session_id,
        child_turn_id,
        parent_role_key.as_deref(),
    )
    .await?;

    let duration_ms = started.elapsed().as_millis() as i64;
    let result_length = answer.chars().count();

    {
        let mut tx = config.db.pool().begin().await?;
        let ev = PublishInput::new(
            EVENT_SUBAGENT_COMPLETED,
            format!("subagent:{child_session_id}:completed"),
            json!({
                "entity_type": "agent_session",
                "entity_id": child_session_id.to_string(),
                "session_id": req.parent_session_id.to_string(),
                "turn_id": req.parent_turn_id.to_string(),
                "status": status,
                "duration_ms": duration_ms,
                "result_length": result_length,
                "error_code": error_code,
            }),
        )
        .with_workspace_id(req.workspace_id)
        .with_project_id(req.project_id);
        let _ = publish_event(&mut tx, &ev).await?;

        let _ = append_stream_event(
            &mut tx,
            req.parent_session_id,
            req.parent_turn_id,
            STREAM_SUBAGENT_COMPLETED,
            subagent_completed_data(
                child_session_id,
                req.parent_tool_call_id,
                req.parent_turn_id,
                SUBAGENT_TITLE,
                &status,
                None,
                Some(result_length),
                Some(duration_ms),
            ),
        )
        .await?;
        tx.commit().await?;
    }

    metrics().inc_counter("agent_subagents_total", &[("result", status.as_str())]);

    if status == TURN_SUCCEEDED {
        return Ok(SubagentOutcome {
            subagent_session_id: Some(child_session_id),
            child_turn_id: Some(child_turn_id),
            status,
            content: if answer.is_empty() {
                SUBAGENT_EMPTY_ANSWER.to_string()
            } else {
                answer
            },
            is_error: false,
            error_code: None,
            duration_ms,
        });
    }

    if status == TURN_CANCELLED {
        return Ok(SubagentOutcome {
            subagent_session_id: Some(child_session_id),
            child_turn_id: Some(child_turn_id),
            status,
            content: "Родительский ход отменён во время работы саб-агента".to_string(),
            is_error: true,
            error_code: Some("tool_cancelled".to_string()),
            duration_ms,
        });
    }

    let code = error_code.unwrap_or_else(|| "subagent_failed".to_string());
    Ok(SubagentOutcome {
        subagent_session_id: Some(child_session_id),
        child_turn_id: Some(child_turn_id),
        status,
        content: format!("Саб-агент завершился отказом ({code})"),
        is_error: true,
        error_code: Some(code),
        duration_ms,
    })
}

async fn execute_child_turn(
    config: &TurnExecutionConfig,
    req: &SubagentRequest,
    child_session_id: Uuid,
    child_turn_id: Uuid,
    parent_role_key: Option<&str>,
) -> Result<(String, String, Option<String>)> {
    let (chain, conversation, system_prompt) = {
        let mut conn = config.db.pool().acquire().await?;
        let (canonical_role, fallback_roles) = config.hooks.role_aliases(parent_role_key);
        let chain = resolve_chain(
            &mut conn,
            req.workspace_id,
            Some(req.project_id),
            canonical_role.as_deref(),
            &fallback_roles,
        )
        .await?;
        let project_name: Option<String> =
            sqlx::query_scalar("SELECT name FROM projects WHERE id = $1")
                .bind(req.project_id)
                .fetch_optional(&mut *conn)
                .await?;
        let prompt = build_system_prompt(project_name.as_deref().unwrap_or("проект"));
        let conv = load_conversation(&mut conn, child_session_id, &prompt).await?;
        (chain, conv, prompt)
    };

    if chain.is_empty() {
        fail_child_turn(
            config,
            child_turn_id,
            req.workspace_id,
            MODEL_NOT_CONFIGURED_CODE,
        )
        .await?;
        return Ok((
            TURN_FAILED.to_string(),
            String::new(),
            Some(MODEL_NOT_CONFIGURED_CODE.to_string()),
        ));
    }

    let cleaned_allowed: Option<Vec<String>> = req.allowed_tools.as_ref().map(|items| {
        items
            .iter()
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty() && s != SUBAGENT_TOOL_NAME)
            .take(MAX_ALLOWED_TOOLS)
            .collect()
    });

    let raw_executor = config
        .hooks
        .build_tool_executor(TurnExecutorBuildRequest {
            workspace_id: req.workspace_id,
            project_id: req.project_id,
            session_id: child_session_id,
            turn_id: child_turn_id,
            role_context: RoleContext {
                role_key: parent_role_key.map(str::to_string),
                ..RoleContext::default()
            },
            deadline: req.deadline,
            is_subagent: true,
            allowed_tools: cleaned_allowed.clone(),
        })
        .await?;

    let guarded_executor: Option<Arc<dyn TurnToolExecutor>> = raw_executor.map(|inner| {
        Arc::new(SubagentGuardedExecutor {
            inner,
            allowed_tools: cleaned_allowed,
        }) as Arc<dyn TurnToolExecutor>
    });

    let mut state = TurnState::new(child_turn_id);
    state.session_id = Some(child_session_id);
    state.workspace_id = Some(req.workspace_id);
    state.project_id = Some(req.project_id);
    state.deadline = req.deadline;

    // Весь расход саб-агента биллится в родительскую сессию и родительский ход!
    let usage_target = UsageTarget {
        session_id: req.parent_session_id,
        turn_id: Some(req.parent_turn_id),
        purpose: USAGE_PURPOSE_SUBAGENT.to_string(),
        subagent_session_id: Some(child_session_id),
    };

    let timeout_secs = config.settings.agent_subagent_timeout_seconds.max(1.0);
    let timeout_dur = Duration::from_secs_f64(timeout_secs);

    let loop_result = tokio::time::timeout(
        timeout_dur,
        run_turn_loop(
            config,
            &mut state,
            &chain,
            conversation,
            &system_prompt,
            guarded_executor.as_deref(),
            &usage_target,
            config.settings.agent_subagent_max_iterations,
            false,
            req.parent_cancel.clone(),
        ),
    )
    .await;

    if let Some(exec) = guarded_executor.as_deref()
        && let Err(err) = exec.close().await
    {
        tracing::warn!(
            child_turn_id = %child_turn_id,
            error = %err.code,
            "subagent.executor_close_failed"
        );
    }

    let status = match loop_result {
        Ok(Ok(st)) => st,
        Ok(Err(LoopFailure::Provider(err))) => {
            let code = err.code.as_str().to_string();
            fail_child_turn(config, child_turn_id, req.workspace_id, &code).await?;
            return Ok((TURN_FAILED.to_string(), String::new(), Some(code)));
        }
        Ok(Err(LoopFailure::Compaction(_))) => {
            fail_child_turn(
                config,
                child_turn_id,
                req.workspace_id,
                COMPACTION_FAILED_CODE,
            )
            .await?;
            return Ok((
                TURN_FAILED.to_string(),
                String::new(),
                Some(COMPACTION_FAILED_CODE.to_string()),
            ));
        }
        Ok(Err(LoopFailure::Internal(err))) => return Err(err),
        Err(_) => {
            fail_child_turn(
                config,
                child_turn_id,
                req.workspace_id,
                SUBAGENT_TIMEOUT_CODE,
            )
            .await?;
            return Ok((
                TURN_FAILED.to_string(),
                String::new(),
                Some(SUBAGENT_TIMEOUT_CODE.to_string()),
            ));
        }
    };

    let answer = collect_child_summary(config.db.pool(), child_session_id).await?;
    let error_code = if status == TURN_SUCCEEDED {
        None
    } else {
        let mut conn = config.db.pool().acquire().await?;
        get_turn_opt(&mut conn, child_turn_id)
            .await?
            .and_then(|t| t.error_code)
    };
    Ok((status, answer, error_code))
}

async fn fail_child_turn(
    config: &TurnExecutionConfig,
    child_turn_id: Uuid,
    workspace_id: Uuid,
    error_code: &str,
) -> Result<()> {
    let mut tx = config.db.pool().begin().await?;
    if let Some(turn) = get_turn_opt(&mut tx, child_turn_id).await?
        && !FINAL_TURN_STATUSES.contains(&turn.status.as_str())
    {
        let _ = fail_turn(&mut tx, &turn, workspace_id, error_code, None, 0, None).await?;
    }
    tx.commit().await?;
    Ok(())
}

async fn collect_child_summary(pool: &sqlx::PgPool, child_session_id: Uuid) -> Result<String> {
    let rows: Vec<(String,)> = sqlx::query_as(
        "SELECT content FROM agent_messages \
         WHERE session_id = $1 AND role = $2 \
         ORDER BY seq ASC",
    )
    .bind(child_session_id)
    .bind(MESSAGE_ROLE_ASSISTANT)
    .fetch_all(pool)
    .await?;

    let parts: Vec<&str> = rows
        .iter()
        .map(|(c,)| c.trim())
        .filter(|c| !c.is_empty())
        .collect();
    if parts.is_empty() {
        return Ok(String::new());
    }
    let combined = parts.join("\n\n");
    Ok(truncate_subagent_output(&combined))
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    #[test]
    fn subagent_filters_nested_spawn_and_approval_required_tools() {
        let defs = vec![
            ToolDefinition {
                name: "read_file".to_string(),
                description: "read".to_string(),
                parameters: json!({}),
            },
            ToolDefinition {
                name: "shell_exec".to_string(),
                description: "shell".to_string(),
                parameters: json!({}),
            },
            ToolDefinition {
                name: SUBAGENT_TOOL_NAME.to_string(),
                description: "spawn".to_string(),
                parameters: json!({}),
            },
        ];

        let filtered = filter_subagent_tool_definitions(
            &defs,
            |name| match name {
                "shell_exec" => Some(ToolMode::ApprovalRequired),
                _ => Some(ToolMode::Allowed),
            },
            None,
        );
        assert_eq!(filtered.len(), 1);
        assert_eq!(filtered[0].name, "read_file");
    }

    #[test]
    fn subagent_output_truncates_utf8_safely_at_16000_chars() {
        let short = "Привет мир";
        assert_eq!(truncate_subagent_output(short), short);

        let long = "Ж".repeat(MAX_SUBAGENT_SUMMARY_CHARS + 50);
        let truncated = truncate_subagent_output(&long);
        assert!(truncated.ends_with("\n[... truncated ...]"));
        assert!(truncated.starts_with(&"Ж".repeat(MAX_SUBAGENT_SUMMARY_CHARS)));
    }
}
