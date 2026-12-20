//! Сборка контекста хода, скрипто-осознанная оценка токенов и двухуровневая компактизация.
//!
//! - Оценка токенов: `len / 4` для ASCII, `ceil(len / 1.5)` для не-ASCII (кириллица/CJK),
//!   +4 токена на каждое сообщение + оценка JSON-схем тулзов.
//! - Слой 1 ($0 in-memory): `collapse_old_tool_results` сворачивает крупные `tool_result`
//!   (>= 600 символов) за пределами последних 2 атомарных групп.
//! - Слой 2 (LLM rolling summary): `split_atomic_groups`, чанкинг при `0.65 * context_window`,
//!   `summarize_with_fallback`, сохранение `role = "summary"` с `covers_through_seq`, запись
//!   `agent_usage(purpose="compaction")` и публикация `agent.context_compacted`.

use std::collections::HashSet;

use berry_core::{CryptoKeyring, Result, Settings};
use berry_events::{PublishInput, publish_event};
use futures::stream::StreamExt;
use serde_json::{Value, json};
use sqlx::PgConnection;
use uuid::Uuid;

use crate::adapters::{
    AdapterFactory, ModelAdapter, ModelRequest, ModelStreamEvent, TokenUsage,
    build_adapter_for_resolved, record_fallback_metric,
};
use crate::errors::CompactionError;
use crate::models::{
    AgentMessage, AgentSession, AgentToolCall, AgentTurn, EVENT_AGENT_CONTEXT_COMPACTED,
    MESSAGE_ROLE_ASSISTANT, MESSAGE_ROLE_SUMMARY, MESSAGE_ROLE_TOOL, MESSAGE_ROLE_USER,
    ProviderModel, ResolvedModel, USAGE_PURPOSE_COMPACTION,
};
use crate::sessions::add_message;
use crate::tool_contract::{ToolDefinition, TurnRuntimeHooks};
use crate::transcript::{
    ContentBlock, TranscriptDialect, TranscriptMessage, TranscriptRole, deserialize_blocks,
    sanitize_transcript,
};
use crate::usage::{RecordUsageInput, record_usage};

/// Среднее число ASCII-символов на один токен.
pub const CHARS_PER_TOKEN: usize = 4;
/// Накладные расходы на служебное оформление одного сообщения/тулза.
pub const MESSAGE_OVERHEAD_TOKENS: usize = 4;
/// Минимальный размер `tool_result` (в символах), подлежащий сворачиванию в Слое 1.
pub const COLLAPSE_TOOL_RESULT_MIN_CHARS: usize = 600;
/// Длина превью сохранённого текста при сворачивании `tool_result` в Слое 1.
pub const COLLAPSE_TOOL_RESULT_PREVIEW_CHARS: usize = 200;
/// Сколько последних атомарных групп не затрагивает Слой 1.
pub const COLLAPSE_KEEP_RECENT_GROUPS: usize = 2;
/// Доля окна контекста модели на один чанк входа LLM-сводки.
pub const CHUNK_CONTEXT_RATIO: f64 = 0.65;

/// Префикс сообщения со сводкой сжатой истории диалога.
pub const SUMMARY_PREFIX: &str = "Сводка предыдущих сообщений диалога:\n";
/// Системный промпт LLM-сводки при компактизации истории.
pub const COMPACTION_SYSTEM_PROMPT: &str = "Сожми историю диалога в краткую сводку. Сохрани факты, \
    решения, договорённости, изменённые файлы, ошибки, имена и числа, без которых дальнейший \
    разговор потеряет смысл. Если передана предыдущая сводка — обнови и объедини её с новыми \
    событиями, не теряя критических фактов. Ничего не добавляй от себя и не обращайся к \
    собеседнику: сводка — память ассистента, а не сообщение.";

/// Собранный контекст хода: транскрипт для модели, сообщения и вызовы после границы summary.
#[derive(Debug, Clone)]
pub struct Conversation {
    pub messages: Vec<TranscriptMessage>,
    pub history: Vec<AgentMessage>,
    pub summary: Option<AgentMessage>,
    pub tool_calls: Vec<AgentToolCall>,
}

/// План LLM-компактизации: какие старые сообщения и вызовы тулзов сворачиваются в summary.
#[derive(Debug, Clone)]
pub struct CompactionPlan {
    pub messages: Vec<AgentMessage>,
    pub tool_calls: Vec<AgentToolCall>,
    pub covers_through_seq: i64,
    pub kept_messages: usize,
}

/// Строит системный промпт проекта по умолчанию.
pub fn build_system_prompt(project_name: &str) -> String {
    format!(
        "Ты помощник команды в проекте «{project_name}». Отвечай по существу и на языке \
         собеседника. Если данных не хватает, скажи об этом, а не выдумывай."
    )
}

/// Скрипто-осознанная оценка токенов текста: `ascii / 4` + `ceil(non_ascii / 1.5)`.
pub fn estimate_text_tokens(text: &str) -> usize {
    if text.is_empty() {
        return 0;
    }
    let mut ascii_chars = 0usize;
    let mut non_ascii_chars = 0usize;
    for ch in text.chars() {
        if ch.is_ascii() {
            ascii_chars += 1;
        } else {
            non_ascii_chars += 1;
        }
    }
    let ascii_tokens = ascii_chars / CHARS_PER_TOKEN;
    let non_ascii_tokens = if non_ascii_chars > 0 {
        (non_ascii_chars as f64 / 1.5).ceil() as usize
    } else {
        0
    };
    ascii_tokens + non_ascii_tokens
}

/// Оценка токенов JSON-схем передаваемых модели тулзов.
pub fn estimate_tools_tokens(tools: &[ToolDefinition]) -> usize {
    let mut total = 0usize;
    for tool in tools {
        let schema = serde_json::to_string(&tool.parameters).unwrap_or_default();
        let combined = format!("{} {} {}", tool.name, tool.description, schema);
        total += MESSAGE_OVERHEAD_TOKENS + estimate_text_tokens(&combined);
    }
    total
}

/// Оценка размера транскрипта в токенах (`+4` на каждое сообщение и оценка всех блоков).
pub fn estimate_tokens(messages: &[TranscriptMessage]) -> usize {
    let mut total = 0usize;
    for msg in messages {
        total += MESSAGE_OVERHEAD_TOKENS;
        for block in &msg.content {
            match block {
                ContentBlock::Text { text } => total += estimate_text_tokens(text),
                ContentBlock::Thinking { thinking, .. } => total += estimate_text_tokens(thinking),
                ContentBlock::ToolUse {
                    name, arguments, ..
                } => {
                    let args = serde_json::to_string(arguments).unwrap_or_default();
                    total += estimate_text_tokens(name) + estimate_text_tokens(&args);
                }
                ContentBlock::ToolResult { content, .. } => {
                    total += estimate_text_tokens(content);
                }
            }
        }
    }
    total
}

/// Преобразует JSON-содержимое сообщения роли `tool` в читаемый текст для сводки.
pub fn tool_results_text(content: &str) -> String {
    let Ok(Value::Array(items)) = serde_json::from_str::<Value>(content) else {
        return content.to_string();
    };
    let mut parts = Vec::new();
    for item in items {
        let Some(obj) = item.as_object() else {
            continue;
        };
        let name = obj
            .get("name")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .unwrap_or("тулз");
        let text = obj.get("content").and_then(Value::as_str).unwrap_or("");
        let is_err = obj
            .get("is_error")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        let label = if is_err {
            "ошибка"
        } else {
            "результат"
        };
        let code_suffix = match obj.get("error_code").and_then(Value::as_str) {
            Some(c) if !c.is_empty() => format!(" ({c})"),
            _ => String::new(),
        };
        parts.push(format!("[{name}] {label}{code_suffix}: {text}"));
    }
    if parts.is_empty() {
        content.to_string()
    } else {
        parts.join("\n")
    }
}

/// Собирает сообщения и вызовы тулзов после границы summary в единый упорядоченный транскрипт.
pub fn merge_context(
    history: &[AgentMessage],
    tool_calls: &[AgentToolCall],
) -> Vec<TranscriptMessage> {
    let mut embedded_call_ids: HashSet<String> = HashSet::new();
    for msg in history {
        if msg.role == MESSAGE_ROLE_ASSISTANT
            && let Some(raw_blocks) = msg.blocks.as_deref()
        {
            for blk in deserialize_blocks(raw_blocks) {
                if let ContentBlock::ToolUse {
                    id, execution_id, ..
                } = blk
                {
                    embedded_call_ids.insert(id);
                    if let Some(eid) = execution_id {
                        embedded_call_ids.insert(eid);
                    }
                }
            }
        }
    }

    enum TimelineItem<'a> {
        Message(&'a AgentMessage),
        Call(&'a AgentToolCall),
    }

    let mut items: Vec<(i64, u8, TimelineItem<'_>)> =
        Vec::with_capacity(history.len() + tool_calls.len());
    for msg in history {
        items.push((msg.seq, 0, TimelineItem::Message(msg)));
    }
    for call in tool_calls {
        let id_str = call.id.to_string();
        let already_embedded = embedded_call_ids.contains(&id_str)
            || call
                .provider_call_id
                .as_deref()
                .is_some_and(|pid| embedded_call_ids.contains(pid));
        if !already_embedded {
            items.push((call.seq, 1, TimelineItem::Call(call)));
        }
    }
    items.sort_by_key(|(seq, kind, _)| (*seq, *kind));

    let mut result: Vec<TranscriptMessage> = Vec::new();
    let mut current_role: Option<TranscriptRole> = None;
    let mut current_blocks: Vec<ContentBlock> = Vec::new();
    let mut pending_calls: Vec<&AgentToolCall> = Vec::new();

    let flush = |role: &mut Option<TranscriptRole>,
                 blocks: &mut Vec<ContentBlock>,
                 out: &mut Vec<TranscriptMessage>| {
        if let Some(r) = role.take()
            && !blocks.is_empty()
        {
            out.push(TranscriptMessage {
                role: r,
                content: std::mem::take(blocks),
            });
        } else {
            blocks.clear();
        }
    };

    for (_seq, _kind, item) in items {
        match item {
            TimelineItem::Call(call) => {
                pending_calls.push(call);
                let block = ContentBlock::ToolUse {
                    id: call
                        .provider_call_id
                        .clone()
                        .unwrap_or_else(|| call.id.to_string()),
                    name: call.name.clone(),
                    arguments: call.arguments.clone(),
                    execution_id: Some(call.id.to_string()),
                };
                if current_role == Some(TranscriptRole::Assistant) {
                    current_blocks.push(block);
                } else {
                    flush(&mut current_role, &mut current_blocks, &mut result);
                    current_role = Some(TranscriptRole::Assistant);
                    current_blocks.push(block);
                }
            }
            TimelineItem::Message(msg) => {
                if msg.role == MESSAGE_ROLE_TOOL {
                    flush(&mut current_role, &mut current_blocks, &mut result);
                    let mut result_blocks: Vec<ContentBlock> = msg
                        .blocks
                        .as_deref()
                        .map(|raw| {
                            deserialize_blocks(raw)
                                .into_iter()
                                .filter(|b| matches!(b, ContentBlock::ToolResult { .. }))
                                .collect()
                        })
                        .unwrap_or_default();
                    if result_blocks.is_empty() && !pending_calls.is_empty() {
                        result_blocks = result_blocks_from_calls(&pending_calls);
                    }
                    if result_blocks.is_empty() {
                        result_blocks = result_blocks_from_message_content(&msg.content);
                    }
                    if !result_blocks.is_empty() {
                        result.push(TranscriptMessage {
                            role: TranscriptRole::Tool,
                            content: result_blocks,
                        });
                    }
                    pending_calls.clear();
                    continue;
                }

                flush(&mut current_role, &mut current_blocks, &mut result);
                current_role = match msg.role.as_str() {
                    MESSAGE_ROLE_USER => Some(TranscriptRole::User),
                    MESSAGE_ROLE_ASSISTANT => Some(TranscriptRole::Assistant),
                    _ => Some(TranscriptRole::Assistant),
                };
                let parsed = msg
                    .blocks
                    .as_deref()
                    .map(deserialize_blocks)
                    .unwrap_or_default();
                if !parsed.is_empty() {
                    current_blocks = parsed;
                } else if !msg.content.is_empty() {
                    current_blocks = vec![ContentBlock::Text {
                        text: msg.content.clone(),
                    }];
                }
            }
        }
    }

    flush(&mut current_role, &mut current_blocks, &mut result);
    if !pending_calls.is_empty() {
        result.push(TranscriptMessage {
            role: TranscriptRole::Tool,
            content: result_blocks_from_calls(&pending_calls),
        });
    }
    result
}

/// Строит системный промпт + summary + санитизированный транскрипт хода.
pub fn build_request_messages(
    system_prompt: &str,
    summary: Option<&AgentMessage>,
    history: &[AgentMessage],
    tool_calls: &[AgentToolCall],
) -> Vec<TranscriptMessage> {
    let mut messages = vec![TranscriptMessage::text(
        TranscriptRole::System,
        system_prompt,
    )];
    if let Some(sum) = summary {
        messages.push(TranscriptMessage::text(
            TranscriptRole::System,
            format!("{SUMMARY_PREFIX}{}", sum.content),
        ));
    }
    messages.extend(merge_context(history, tool_calls));
    sanitize_transcript(&messages, TranscriptDialect::Neutral)
}

/// Загружает из БД последний summary и все сообщения/вызовы строго после `covers_through_seq`.
pub async fn load_conversation(
    conn: &mut PgConnection,
    session_id: Uuid,
    system_prompt: &str,
) -> Result<Conversation> {
    let summary: Option<AgentMessage> = sqlx::query_as(
        "SELECT id, session_id, role, content, blocks, seq, client_message_id, \
                covers_through_seq, turn_id, created_at \
         FROM agent_messages \
         WHERE session_id = $1 AND role = $2 \
         ORDER BY seq DESC LIMIT 1",
    )
    .bind(session_id)
    .bind(MESSAGE_ROLE_SUMMARY)
    .fetch_optional(&mut *conn)
    .await?;

    let boundary = summary
        .as_ref()
        .and_then(|s| s.covers_through_seq)
        .unwrap_or(0);

    let history: Vec<AgentMessage> = sqlx::query_as(
        "SELECT id, session_id, role, content, blocks, seq, client_message_id, \
                covers_through_seq, turn_id, created_at \
         FROM agent_messages \
         WHERE session_id = $1 \
           AND seq > $2 \
           AND role IN ($3, $4, $5) \
         ORDER BY seq ASC",
    )
    .bind(session_id)
    .bind(boundary)
    .bind(MESSAGE_ROLE_USER)
    .bind(MESSAGE_ROLE_ASSISTANT)
    .bind(MESSAGE_ROLE_TOOL)
    .fetch_all(&mut *conn)
    .await?;

    let tool_calls: Vec<AgentToolCall> = sqlx::query_as(
        "SELECT id, session_id, turn_id, seq, iteration, \"position\", provider_call_id, \
                name, kind, arguments, arguments_redacted, status, result, is_error, \
                error_code, duration_ms, approval_id, sandbox_run_id, subagent_session_id, \
                mcp_server_id, started_at, finished_at, created_at \
         FROM agent_tool_calls \
         WHERE session_id = $1 AND seq > $2 \
         ORDER BY seq ASC",
    )
    .bind(session_id)
    .bind(boundary)
    .fetch_all(&mut *conn)
    .await?;

    let messages = build_request_messages(system_prompt, summary.as_ref(), &history, &tool_calls);
    Ok(Conversation {
        messages,
        history,
        summary,
        tool_calls,
    })
}

/// Пересобирает `Conversation` после записи нового summary.
pub fn rebuild_conversation(
    system_prompt: &str,
    summary: AgentMessage,
    history: Vec<AgentMessage>,
    tool_calls: Vec<AgentToolCall>,
) -> Conversation {
    let messages = build_request_messages(system_prompt, Some(&summary), &history, &tool_calls);
    Conversation {
        messages,
        history,
        summary: Some(summary),
        tool_calls,
    }
}

/// Проверяет, превышает ли оценка контекста (+ схемы тулзов + резерв выхода + фактический usage)
/// порог окна контекста модели.
pub fn needs_compaction(
    conversation: &Conversation,
    context_window: i32,
    threshold: f64,
    tools: &[ToolDefinition],
    max_output_tokens: i32,
    last_input_tokens: Option<i32>,
) -> bool {
    let reserved_output = max_output_tokens.max(0).min((context_window / 2).max(0));
    let usable_window = (context_window - reserved_output).max(1);
    let limit = f64::from(usable_window) * threshold;
    let mut estimated = estimate_tokens(&conversation.messages) + estimate_tools_tokens(tools);
    if let Some(actual) = last_input_tokens
        && actual > 0
        && (actual as usize) > estimated
    {
        estimated = actual as usize;
    }
    (estimated as f64) > limit
}

/// Разбивает историю на атомарные группы: пара `assistant` + следующие `tool` никогда не разрывается.
pub fn split_atomic_groups(history: &[AgentMessage]) -> Vec<Vec<AgentMessage>> {
    let mut groups: Vec<Vec<AgentMessage>> = Vec::new();
    for item in history {
        if item.role == MESSAGE_ROLE_TOOL && !groups.is_empty() {
            if let Some(last) = groups.last_mut() {
                last.push(item.clone());
            }
        } else {
            groups.push(vec![item.clone()]);
        }
    }
    groups
}

/// Слой 1 ($0 in-memory): сворачивает крупные `tool_result` (>= `min_chars`) старше последних
/// `keep_recent_groups` атомарных групп, не изменяя БД.
pub fn collapse_old_tool_results(
    conversation: &Conversation,
    keep_recent_groups: usize,
    min_chars: usize,
    preview_chars: usize,
) -> (Conversation, bool) {
    let non_system_indices: Vec<usize> = conversation
        .messages
        .iter()
        .enumerate()
        .filter_map(|(i, m)| (m.role != TranscriptRole::System).then_some(i))
        .collect();

    let mut units: Vec<Vec<usize>> = Vec::new();
    for idx in non_system_indices {
        let msg = &conversation.messages[idx];
        let attach_to_prev = msg.role == TranscriptRole::Tool
            && units.last().is_some_and(|u| {
                u.last().is_some_and(|&prev_i| {
                    conversation.messages[prev_i].role == TranscriptRole::Assistant
                })
            });
        if attach_to_prev {
            if let Some(last) = units.last_mut() {
                last.push(idx);
            }
        } else {
            units.push(vec![idx]);
        }
    }

    if units.len() <= keep_recent_groups {
        return (conversation.clone(), false);
    }

    let cutoff = units.len() - keep_recent_groups;
    let collapsible_indices: HashSet<usize> = units[..cutoff]
        .iter()
        .flat_map(|u| u.iter().copied())
        .collect();

    let mut changed = false;
    let mut new_messages = Vec::with_capacity(conversation.messages.len());

    for (idx, msg) in conversation.messages.iter().enumerate() {
        if !collapsible_indices.contains(&idx) || msg.role != TranscriptRole::Tool {
            new_messages.push(msg.clone());
            continue;
        }
        let mut updated_blocks = Vec::with_capacity(msg.content.len());
        for blk in &msg.content {
            match blk {
                ContentBlock::ToolResult {
                    tool_call_id,
                    content,
                    is_error,
                    error_code,
                    execution_id,
                    name,
                    ..
                } if content.chars().count() >= min_chars => {
                    changed = true;
                    let char_len = content.chars().count();
                    let tool_label = name.as_deref().unwrap_or("tool");
                    let preview: String = content
                        .chars()
                        .take(preview_chars)
                        .map(|c| if c == '\n' { ' ' } else { c })
                        .collect();
                    let stub = format!(
                        "[tool_result collapsed: {tool_label}, {char_len} chars, is_error={is_error}] {preview}..."
                    );
                    updated_blocks.push(ContentBlock::ToolResult {
                        tool_call_id: tool_call_id.clone(),
                        content: stub,
                        is_error: *is_error,
                        error_code: error_code.clone(),
                        execution_id: execution_id.clone(),
                        name: name.clone(),
                        truncated: false,
                        artifact_id: None,
                    });
                }
                other => updated_blocks.push(other.clone()),
            }
        }
        new_messages.push(TranscriptMessage {
            role: msg.role,
            content: updated_blocks,
        });
    }

    if !changed {
        return (conversation.clone(), false);
    }

    (
        Conversation {
            messages: new_messages,
            history: conversation.history.clone(),
            summary: conversation.summary.clone(),
            tool_calls: conversation.tool_calls.clone(),
        },
        true,
    )
}

/// Строит атомарный план компактизации, оставляя минимум `keep_count` последних сообщений
/// без разрыва пар `assistant + tool`.
pub fn compaction_plan(conversation: &Conversation, keep_count: usize) -> CompactionPlan {
    let history = &conversation.history;
    if history.len() <= keep_count {
        return CompactionPlan {
            messages: Vec::new(),
            tool_calls: Vec::new(),
            covers_through_seq: 0,
            kept_messages: history.len(),
        };
    }

    let groups = split_atomic_groups(history);
    if groups.len() <= 1 {
        return CompactionPlan {
            messages: Vec::new(),
            tool_calls: Vec::new(),
            covers_through_seq: 0,
            kept_messages: history.len(),
        };
    }

    let mut kept_groups: Vec<Vec<AgentMessage>> = Vec::new();
    let mut kept_total = 0usize;
    for group in groups.iter().rev() {
        if kept_total >= keep_count && !kept_groups.is_empty() {
            break;
        }
        kept_total += group.len();
        kept_groups.push(group.clone());
    }
    kept_groups.reverse();

    let old_group_count = groups.len().saturating_sub(kept_groups.len());
    if old_group_count == 0 {
        return CompactionPlan {
            messages: Vec::new(),
            tool_calls: Vec::new(),
            covers_through_seq: 0,
            kept_messages: history.len(),
        };
    }

    let old: Vec<AgentMessage> = groups[..old_group_count]
        .iter()
        .flat_map(|g| g.iter().cloned())
        .collect();
    let kept_first_seq = kept_groups
        .first()
        .and_then(|g| g.first())
        .map_or(i64::MAX, |m| m.seq);

    let calls: Vec<AgentToolCall> = conversation
        .tool_calls
        .iter()
        .filter(|c| c.seq < kept_first_seq)
        .cloned()
        .collect();

    let max_msg_seq = old.last().map_or(0, |m| m.seq);
    let max_call_seq = calls.iter().map(|c| c.seq).max().unwrap_or(0);
    let covers_through_seq = max_msg_seq.max(max_call_seq);

    CompactionPlan {
        kept_messages: history.len().saturating_sub(old.len()),
        messages: old,
        tool_calls: calls,
        covers_through_seq,
    }
}

/// Формирует вход rolling-сводки: `[previous_summary] + old_messages + old_tool_calls` по `seq`.
pub fn build_summary_input(
    messages: &[AgentMessage],
    tool_calls: &[AgentToolCall],
    previous_summary: Option<&AgentMessage>,
) -> Vec<TranscriptMessage> {
    let mut out = Vec::new();
    if let Some(prev) = previous_summary {
        let trimmed = prev.content.trim();
        if !trimmed.is_empty() {
            out.push(TranscriptMessage::text(
                TranscriptRole::User,
                format!("Предыдущая сводка диалога:\n{trimmed}"),
            ));
        }
    }

    let mut items: Vec<(i64, TranscriptMessage)> =
        Vec::with_capacity(messages.len() + tool_calls.len());
    for msg in messages {
        items.push((msg.seq, agent_message_to_summary_msg(msg)));
    }
    for call in tool_calls {
        let args = serde_json::to_string(&call.arguments).unwrap_or_else(|_| "{}".to_string());
        items.push((
            call.seq,
            TranscriptMessage::text(
                TranscriptRole::User,
                format!("Вызов тулза {}: {args}", call.name),
            ),
        ));
    }
    items.sort_by_key(|(seq, _)| *seq);
    out.extend(items.into_iter().map(|(_, m)| m));
    out
}

/// Разбивает вход сводки на чанки, каждый из которых укладывается в `max_tokens`.
pub fn chunk_messages_for_window(
    messages: &[TranscriptMessage],
    max_tokens: usize,
) -> Vec<Vec<TranscriptMessage>> {
    if messages.is_empty() {
        return vec![Vec::new()];
    }
    let budget = max_tokens.max(64);
    let mut chunks = Vec::new();
    let mut current: Vec<TranscriptMessage> = Vec::new();
    let mut current_tokens = 0usize;

    for msg in messages {
        let msg_tokens = estimate_tokens(std::slice::from_ref(msg));
        if !current.is_empty() && current_tokens + msg_tokens > budget {
            chunks.push(std::mem::take(&mut current));
            current.push(msg.clone());
            current_tokens = msg_tokens;
        } else {
            current.push(msg.clone());
            current_tokens += msg_tokens;
        }
    }
    if !current.is_empty() {
        chunks.push(current);
    }
    chunks
}

/// Выполняет LLM-сводку с чанкингом при `0.65 * context_window` через один адаптер.
pub async fn summarize_history(
    adapter: &dyn ModelAdapter,
    model: &ProviderModel,
    messages: &[TranscriptMessage],
    session_id: Option<String>,
) -> std::result::Result<(String, Option<TokenUsage>, Option<String>), CompactionError> {
    let chunk_budget = ((f64::from(model.context_window) * CHUNK_CONTEXT_RATIO) as usize).max(256);
    let chunks = chunk_messages_for_window(messages, chunk_budget);

    let mut rolling_summary: Option<String> = None;
    let mut total_usage: Option<TokenUsage> = None;
    let mut last_served_model: Option<String> = None;

    for chunk in chunks {
        let mut req_msgs = Vec::with_capacity(chunk.len() + 2);
        req_msgs.push(TranscriptMessage::text(
            TranscriptRole::System,
            COMPACTION_SYSTEM_PROMPT,
        ));
        if let Some(ref prev) = rolling_summary {
            req_msgs.push(TranscriptMessage::text(
                TranscriptRole::User,
                format!("Промежуточная сводка:\n{prev}"),
            ));
        }
        req_msgs.extend(chunk);

        let request = ModelRequest {
            model: model.model_id.clone(),
            messages: req_msgs,
            max_output_tokens: model.max_output_tokens,
            temperature: None,
            stream: model.supports_streaming,
            tools: Vec::new(),
            prompt_caching: false,
            session_id: session_id.clone(),
            max_tokens_param: model.max_tokens_param.clone(),
            supports_temperature: model.supports_temperature,
            supports_stream_options: model.supports_stream_options,
            extended_thinking: false,
        };

        let mut stream = adapter
            .stream(request)
            .await
            .map_err(|e| CompactionError::new(e.message))?;

        let mut text_parts = String::new();
        let mut chunk_usage: Option<TokenUsage> = None;
        let mut served: Option<String> = None;

        while let Some(item) = stream.next().await {
            match item {
                Ok(ModelStreamEvent::TextDelta { text }) => text_parts.push_str(&text),
                Ok(ModelStreamEvent::Usage(u)) => chunk_usage = Some(u),
                Ok(ModelStreamEvent::Done { served_model, .. }) => {
                    if served_model.is_some() {
                        served = served_model;
                    }
                }
                Ok(_) => {}
                Err(err) => return Err(CompactionError::new(err.message)),
            }
        }

        let trimmed = text_parts.trim().to_string();
        if trimmed.is_empty() {
            return Err(CompactionError::new("Модель вернула пустую сводку"));
        }
        rolling_summary = Some(trimmed);
        if served.is_some() {
            last_served_model = served;
        }
        if let Some(u) = chunk_usage {
            total_usage = Some(match total_usage {
                Some(prev) => prev.add(&u),
                None => u,
            });
        }
    }

    let summary_text = rolling_summary.ok_or_else(CompactionError::default)?;
    Ok((summary_text, total_usage, last_served_model))
}

/// Выполняет LLM-сводку через всю fallback-цепочку моделей.
pub async fn summarize_with_fallback(
    chain: &[ResolvedModel],
    messages: &[TranscriptMessage],
    settings: &Settings,
    keyring: &CryptoKeyring,
    adapter_factory: &dyn AdapterFactory,
    session_id: Option<String>,
) -> std::result::Result<(ResolvedModel, String, Option<TokenUsage>, Option<String>), CompactionError>
{
    if chain.is_empty() {
        return Err(CompactionError::new(
            "Цепочка моделей для компактизации пуста",
        ));
    }

    let mut last_err: Option<CompactionError> = None;
    for (idx, resolved) in chain.iter().enumerate() {
        let adapter = match build_adapter_for_resolved(resolved, settings, keyring, adapter_factory)
        {
            Ok(a) => a,
            Err(err) => {
                last_err = Some(CompactionError::new(err.message));
                if idx + 1 < chain.len() {
                    record_fallback_metric(
                        &resolved.provider.provider_type,
                        &resolved.model.model_id,
                    );
                }
                continue;
            }
        };

        match summarize_history(
            adapter.as_ref(),
            &resolved.model,
            messages,
            session_id.clone(),
        )
        .await
        {
            Ok((text, usage, served_model)) => {
                return Ok((resolved.clone(), text, usage, served_model));
            }
            Err(err) => {
                last_err = Some(err);
                if idx + 1 < chain.len() {
                    record_fallback_metric(
                        &resolved.provider.provider_type,
                        &resolved.model.model_id,
                    );
                }
            }
        }
    }

    Err(last_err.unwrap_or_else(|| {
        CompactionError::new("Все модели цепочки не смогли выполнить компактизацию")
    }))
}

/// Сохраняет `role = "summary"` с `covers_through_seq`, публикует `agent.context_compacted`
/// и записывает `agent_usage(purpose = "compaction")`.
#[allow(clippy::too_many_arguments)]
pub async fn store_summary(
    conn: &mut PgConnection,
    agent_session: &AgentSession,
    turn: &AgentTurn,
    model: &ProviderModel,
    provider_type: &str,
    text: &str,
    covers_through_seq: i64,
    kept_messages: usize,
    usage: Option<TokenUsage>,
    served_model: Option<&str>,
    hooks: Option<&dyn TurnRuntimeHooks>,
) -> Result<AgentMessage> {
    let added = add_message(
        conn,
        agent_session,
        MESSAGE_ROLE_SUMMARY,
        text,
        None,
        None,
        Some(turn.id),
        Some(covers_through_seq),
    )
    .await?;
    let summary = added.message;

    let ev = PublishInput::new(
        EVENT_AGENT_CONTEXT_COMPACTED,
        format!("agent_message:{}:compacted", summary.id),
        json!({
            "entity_type": "agent_message",
            "entity_id": summary.id.to_string(),
            "session_id": agent_session.id.to_string(),
            "turn_id": turn.id.to_string(),
            "model_id": model.id.to_string(),
            "covers_through_seq": covers_through_seq,
            "kept_messages": kept_messages,
            "summary_length": text.chars().count(),
        }),
    )
    .with_workspace_id(agent_session.workspace_id)
    .with_project_id(agent_session.project_id)
    .with_task_id_opt(agent_session.task_id);
    let _ = publish_event(conn, &ev).await?;

    if let Some(u) = usage {
        let usage_input = RecordUsageInput {
            agent_session,
            turn: Some(turn),
            model,
            provider_type,
            usage: u,
            purpose: USAGE_PURPOSE_COMPACTION,
            served_model,
            subagent_session_id: None,
        };
        let _ = record_usage(conn, &usage_input, hooks).await?;
    }

    Ok(summary)
}

fn agent_message_to_summary_msg(msg: &AgentMessage) -> TranscriptMessage {
    match msg.role.as_str() {
        MESSAGE_ROLE_USER => TranscriptMessage::text(TranscriptRole::User, &msg.content),
        MESSAGE_ROLE_TOOL => {
            TranscriptMessage::text(TranscriptRole::User, tool_results_text(&msg.content))
        }
        _ => TranscriptMessage::text(TranscriptRole::Assistant, &msg.content),
    }
}

fn result_blocks_from_calls(calls: &[&AgentToolCall]) -> Vec<ContentBlock> {
    calls
        .iter()
        .map(|call| ContentBlock::ToolResult {
            tool_call_id: call
                .provider_call_id
                .clone()
                .unwrap_or_else(|| call.id.to_string()),
            content: call.result.clone().unwrap_or_default(),
            is_error: call.is_error,
            error_code: call.error_code.clone(),
            execution_id: Some(call.id.to_string()),
            name: Some(call.name.clone()),
            truncated: false,
            artifact_id: None,
        })
        .collect()
}

fn result_blocks_from_message_content(content: &str) -> Vec<ContentBlock> {
    let Ok(Value::Array(items)) = serde_json::from_str::<Value>(content) else {
        return Vec::new();
    };
    let mut blocks = Vec::new();
    for item in items {
        let Some(obj) = item.as_object() else {
            continue;
        };
        let tool_call_id = obj
            .get("provider_call_id")
            .or_else(|| obj.get("tool_call_id"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let text = obj
            .get("content")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let is_error = obj
            .get("is_error")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        let error_code = obj
            .get("error_code")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .map(str::to_string);
        let execution_id = obj
            .get("tool_call_id")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .map(str::to_string);
        let name = obj
            .get("name")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .map(str::to_string);
        blocks.push(ContentBlock::ToolResult {
            tool_call_id,
            content: text,
            is_error,
            error_code,
            execution_id,
            name,
            truncated: false,
            artifact_id: None,
        });
    }
    blocks
}

#[cfg(test)]
mod tests {
    use chrono::Utc;

    use super::*;

    fn msg(seq: i64, role: &str, content: &str) -> AgentMessage {
        AgentMessage {
            id: Uuid::new_v4(),
            session_id: Uuid::new_v4(),
            role: role.to_string(),
            content: content.to_string(),
            blocks: None,
            seq,
            client_message_id: None,
            covers_through_seq: None,
            turn_id: None,
            created_at: Utc::now(),
        }
    }

    #[test]
    fn estimates_ascii_cyrillic_and_tools_tokens() {
        // 8 ASCII chars -> 8 / 4 = 2 tokens.
        assert_eq!(estimate_text_tokens("abcdefgh"), 2);
        // 6 Cyrillic chars -> ceil(6 / 1.5) = 4 tokens.
        assert_eq!(estimate_text_tokens("Привет"), 4);
        // 5 Cyrillic chars -> ceil(5 / 1.5) = ceil(3.333) = 4 tokens.
        assert_eq!(estimate_text_tokens("Приве"), 4);
        // Mixed: 4 ASCII (1) + 3 Cyrillic (2) = 3 tokens.
        assert_eq!(estimate_text_tokens("testмир"), 3);

        let messages = vec![TranscriptMessage::text(TranscriptRole::User, "abcdefgh")];
        // +4 overhead + 2 text = 6
        assert_eq!(estimate_tokens(&messages), 6);

        let tools = vec![ToolDefinition {
            name: "read".to_string(),
            description: "desc".to_string(),
            parameters: json!({"type": "object"}),
        }];
        assert!(estimate_tools_tokens(&tools) > MESSAGE_OVERHEAD_TOKENS);
    }

    #[test]
    fn layer1_collapses_old_large_tool_results_and_keeps_recent_two_groups() {
        let large = "x".repeat(800);
        let conv = Conversation {
            messages: vec![
                TranscriptMessage::text(TranscriptRole::System, "sys"),
                // Group 1 (old -> should collapse)
                TranscriptMessage {
                    role: TranscriptRole::Assistant,
                    content: vec![ContentBlock::ToolUse {
                        id: "c1".to_string(),
                        name: "shell".to_string(),
                        arguments: json!({}),
                        execution_id: None,
                    }],
                },
                TranscriptMessage {
                    role: TranscriptRole::Tool,
                    content: vec![ContentBlock::ToolResult {
                        tool_call_id: "c1".to_string(),
                        content: large.clone(),
                        is_error: false,
                        error_code: None,
                        execution_id: None,
                        name: Some("shell".to_string()),
                        truncated: false,
                        artifact_id: None,
                    }],
                },
                // Group 2 (recent 1 -> keep intact)
                TranscriptMessage::text(TranscriptRole::User, "next step"),
                // Group 3 (recent 2 -> keep intact)
                TranscriptMessage {
                    role: TranscriptRole::Assistant,
                    content: vec![ContentBlock::ToolUse {
                        id: "c2".to_string(),
                        name: "shell".to_string(),
                        arguments: json!({}),
                        execution_id: None,
                    }],
                },
                TranscriptMessage {
                    role: TranscriptRole::Tool,
                    content: vec![ContentBlock::ToolResult {
                        tool_call_id: "c2".to_string(),
                        content: large.clone(),
                        is_error: false,
                        error_code: None,
                        execution_id: None,
                        name: Some("shell".to_string()),
                        truncated: false,
                        artifact_id: None,
                    }],
                },
            ],
            history: vec![],
            summary: None,
            tool_calls: vec![],
        };

        let (collapsed, did_change) = collapse_old_tool_results(
            &conv,
            COLLAPSE_KEEP_RECENT_GROUPS,
            COLLAPSE_TOOL_RESULT_MIN_CHARS,
            COLLAPSE_TOOL_RESULT_PREVIEW_CHARS,
        );
        assert!(did_change);

        // Первый tool_result свёрнут.
        match &collapsed.messages[2].content[0] {
            ContentBlock::ToolResult { content, .. } => {
                assert!(
                    content
                        .starts_with("[tool_result collapsed: shell, 800 chars, is_error=false]")
                );
                assert!(content.len() < 400);
            }
            other => panic!("unexpected block: {other:?}"),
        }
        // Последний tool_result остался нетронутым.
        match &collapsed.messages[5].content[0] {
            ContentBlock::ToolResult { content, .. } => assert_eq!(content.len(), 800),
            other => panic!("unexpected block: {other:?}"),
        }
    }

    #[test]
    fn atomic_groups_and_compaction_plan_never_split_assistant_tool_pairs() {
        let history = vec![
            msg(1, MESSAGE_ROLE_USER, "q1"),
            msg(2, MESSAGE_ROLE_ASSISTANT, "a1"),
            msg(3, MESSAGE_ROLE_TOOL, "r1"),
            msg(4, MESSAGE_ROLE_USER, "q2"),
            msg(5, MESSAGE_ROLE_ASSISTANT, "a2"),
            msg(6, MESSAGE_ROLE_TOOL, "r2"),
        ];
        let groups = split_atomic_groups(&history);
        assert_eq!(groups.len(), 4);
        assert_eq!(groups[1].len(), 2); // assistant(2) + tool(3)
        assert_eq!(groups[3].len(), 2); // assistant(5) + tool(6)

        let conv = Conversation {
            messages: vec![],
            history,
            summary: None,
            tool_calls: vec![],
        };
        // keep=1 не может разорвать последнюю пару (5, 6), поэтому сохраняет оба (kept=2),
        // а в old уходят seq 1..=4.
        let plan = compaction_plan(&conv, 1);
        assert_eq!(plan.kept_messages, 2);
        assert_eq!(plan.messages.len(), 4);
        assert_eq!(plan.covers_through_seq, 4);
    }

    #[test]
    fn chunking_splits_large_summary_inputs_within_budget() {
        let msgs = vec![
            TranscriptMessage::text(TranscriptRole::User, "a".repeat(400)), // 104 tokens
            TranscriptMessage::text(TranscriptRole::User, "b".repeat(400)), // 104 tokens
            TranscriptMessage::text(TranscriptRole::User, "c".repeat(400)), // 104 tokens
        ];
        let chunks = chunk_messages_for_window(&msgs, 150);
        assert_eq!(chunks.len(), 3);
        let merged = chunk_messages_for_window(&msgs, 250);
        assert_eq!(merged.len(), 2);
        assert_eq!(merged[0].len(), 2);
        assert_eq!(merged[1].len(), 1);
    }
}
