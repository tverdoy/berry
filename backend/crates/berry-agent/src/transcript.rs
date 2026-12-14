//! Структурированный транскрипт `agent_messages.blocks` и инварианты `sanitize_transcript()`.
//!
//! Гарантирует перед каждым вызовом модели:
//! 1. Удаление пустых блоков `Text`/`Thinking` и пустых сообщений.
//! 2. Строгое спаривание `ToolUse` <-> `ToolResult`: синтез `tool_interrupted` для прерванных
//!    вызовов и удаление осиротевших `tool`-сообщений.
//! 3. Первое не-системное сообщение всегда имеет роль `user`.
//! 4. Для Anthropic — строгое чередование ролей со слиянием смежных `user`/`tool` и `assistant`.

use std::collections::{HashMap, HashSet};

use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};

/// Код синтетической ошибки для прерванного вызова тулза без результата.
pub const INTERRUPTED_TOOL_ERROR_CODE: &str = "tool_interrupted";
/// Сообщение синтетического `ToolResult` при прерванном вызове тулза.
pub const INTERRUPTED_TOOL_MESSAGE: &str =
    "Вызов тулза был прерван до завершения; при необходимости повторите шаг.";
/// Синтетическое стартовое сообщение пользователя, если история начинается не с `user`.
pub const SYNTHETIC_CONTINUE_USER_MESSAGE: &str =
    "Продолжи выполнение задачи на основе предыдущего контекста.";

/// Роль сообщения в нейтральном транскрипте для адаптера LLM.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TranscriptRole {
    System,
    User,
    Assistant,
    Tool,
}

impl TranscriptRole {
    /// Строковое представление роли для API провайдеров.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::System => "system",
            Self::User => "user",
            Self::Assistant => "assistant",
            Self::Tool => "tool",
        }
    }
}

/// Диалект нормализации транскрипта под конкретный провайдер.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TranscriptDialect {
    /// Нейтральный внутренний формат (без слияния `tool` -> `user`).
    Neutral,
    /// OpenAI-compatible (`/chat/completions`).
    OpenAiCompatible,
    /// Anthropic (`/v1/messages`: `tool` мапится в `user`, смежные роли сливаются).
    Anthropic,
}

/// Типизированный блок содержимого сообщения в транскрипте LLM и `agent_messages.blocks`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum ContentBlock {
    /// Текстовый фрагмент сообщения.
    Text { text: String },
    /// Блок рассуждений (`thinking`/`reasoning_content` + опциональная подпись Anthropic).
    Thinking {
        thinking: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        signature: Option<String>,
    },
    /// Вызов тулза ассистентом с оригинальным `id` провайдера.
    ToolUse {
        #[serde(rename = "provider_call_id", alias = "id")]
        id: String,
        name: String,
        #[serde(rename = "args", alias = "arguments", default)]
        arguments: Value,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        execution_id: Option<String>,
    },
    /// Результат выполнения тулза с флагом ошибки и кодом причины.
    ToolResult {
        #[serde(rename = "provider_call_id", alias = "tool_call_id")]
        tool_call_id: String,
        content: String,
        #[serde(default)]
        is_error: bool,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        error_code: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        execution_id: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        name: Option<String>,
        #[serde(default)]
        truncated: bool,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        artifact_id: Option<String>,
    },
}

/// Сообщение в нейтральном транскрипте: роль и список типизированных блоков.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TranscriptMessage {
    pub role: TranscriptRole,
    pub content: Vec<ContentBlock>,
}

impl TranscriptMessage {
    /// Создаёт сообщение с одним текстовым блоком.
    pub fn text(role: TranscriptRole, text: impl Into<String>) -> Self {
        Self {
            role,
            content: vec![ContentBlock::Text { text: text.into() }],
        }
    }
}

/// Сериализует блоки в канонический JSONB-формат `agent_messages.blocks` (совместим с Python).
pub fn serialize_blocks(blocks: &[ContentBlock]) -> Vec<Value> {
    let mut out = Vec::with_capacity(blocks.len());
    for block in blocks {
        match block {
            ContentBlock::Text { text } => {
                out.push(json!({ "type": "text", "text": text }));
            }
            ContentBlock::Thinking {
                thinking,
                signature,
            } => {
                let mut map = Map::new();
                map.insert("type".to_string(), Value::String("thinking".to_string()));
                map.insert("thinking".to_string(), Value::String(thinking.clone()));
                if let Some(sig) = signature {
                    map.insert("signature".to_string(), Value::String(sig.clone()));
                }
                out.push(Value::Object(map));
            }
            ContentBlock::ToolUse {
                id,
                name,
                arguments,
                execution_id,
            } => {
                let mut map = Map::new();
                map.insert("type".to_string(), Value::String("tool_use".to_string()));
                map.insert("provider_call_id".to_string(), Value::String(id.clone()));
                map.insert("name".to_string(), Value::String(name.clone()));
                let args = if arguments.is_object() {
                    arguments.clone()
                } else {
                    Value::Object(Map::new())
                };
                map.insert("args".to_string(), args);
                if let Some(exec_id) = execution_id {
                    map.insert("execution_id".to_string(), Value::String(exec_id.clone()));
                }
                out.push(Value::Object(map));
            }
            ContentBlock::ToolResult {
                tool_call_id,
                content,
                is_error,
                error_code,
                execution_id,
                name,
                truncated,
                artifact_id,
            } => {
                let mut map = Map::new();
                map.insert("type".to_string(), Value::String("tool_result".to_string()));
                map.insert(
                    "provider_call_id".to_string(),
                    Value::String(tool_call_id.clone()),
                );
                map.insert("content".to_string(), Value::String(content.clone()));
                map.insert("is_error".to_string(), Value::Bool(*is_error));
                if let Some(code) = error_code {
                    map.insert("error_code".to_string(), Value::String(code.clone()));
                }
                if let Some(exec_id) = execution_id {
                    map.insert("execution_id".to_string(), Value::String(exec_id.clone()));
                }
                if let Some(tool_name) = name {
                    map.insert("name".to_string(), Value::String(tool_name.clone()));
                }
                if *truncated {
                    map.insert("truncated".to_string(), Value::Bool(true));
                }
                if let Some(art_id) = artifact_id {
                    map.insert("artifact_id".to_string(), Value::String(art_id.clone()));
                }
                out.push(Value::Object(map));
            }
        }
    }
    out
}

/// Десериализует блоки из JSONB `agent_messages.blocks` с обратной совместимостью полей.
pub fn deserialize_blocks(raw_blocks: &[Value]) -> Vec<ContentBlock> {
    let mut out = Vec::with_capacity(raw_blocks.len());
    for item in raw_blocks {
        let Some(obj) = item.as_object() else {
            continue;
        };
        let Some(kind) = obj.get("type").and_then(Value::as_str) else {
            continue;
        };
        match kind {
            "text" => {
                let text = value_as_string(obj.get("text"));
                out.push(ContentBlock::Text { text });
            }
            "thinking" => {
                let thinking = value_as_string(obj.get("thinking"));
                let signature = opt_value_as_string(obj.get("signature"));
                out.push(ContentBlock::Thinking {
                    thinking,
                    signature,
                });
            }
            "tool_use" => {
                let id = opt_value_as_string(obj.get("provider_call_id"))
                    .or_else(|| opt_value_as_string(obj.get("id")))
                    .unwrap_or_default();
                let name = value_as_string(obj.get("name"));
                let arguments = obj
                    .get("args")
                    .or_else(|| obj.get("arguments"))
                    .filter(|v| v.is_object())
                    .cloned()
                    .unwrap_or_else(|| Value::Object(Map::new()));
                let execution_id = opt_value_as_string(obj.get("execution_id"));
                out.push(ContentBlock::ToolUse {
                    id,
                    name,
                    arguments,
                    execution_id,
                });
            }
            "tool_result" => {
                let tool_call_id = opt_value_as_string(obj.get("provider_call_id"))
                    .or_else(|| opt_value_as_string(obj.get("tool_call_id")))
                    .unwrap_or_default();
                let content = value_as_string(obj.get("content"));
                let is_error = obj
                    .get("is_error")
                    .and_then(Value::as_bool)
                    .unwrap_or(false);
                let error_code = opt_value_as_string(obj.get("error_code"));
                let execution_id = opt_value_as_string(obj.get("execution_id"));
                let name = opt_value_as_string(obj.get("name"));
                let truncated = obj
                    .get("truncated")
                    .and_then(Value::as_bool)
                    .unwrap_or(false);
                let artifact_id = opt_value_as_string(obj.get("artifact_id"));
                out.push(ContentBlock::ToolResult {
                    tool_call_id,
                    content,
                    is_error,
                    error_code,
                    execution_id,
                    name,
                    truncated,
                    artifact_id,
                });
            }
            _ => {}
        }
    }
    out
}

/// Гарантирует валидность транскрипта перед отправкой провайдеру.
pub fn sanitize_transcript(
    messages: &[TranscriptMessage],
    dialect: TranscriptDialect,
) -> Vec<TranscriptMessage> {
    let mut system_msgs = Vec::new();
    let mut dialog = Vec::new();

    for msg in messages {
        let cleaned = clean_blocks(&msg.content);
        if cleaned.is_empty() {
            continue;
        }
        let next = TranscriptMessage {
            role: msg.role,
            content: cleaned,
        };
        if next.role == TranscriptRole::System {
            system_msgs.push(next);
        } else {
            dialog.push(next);
        }
    }

    let mut repaired = repair_tool_pairs(&dialog);

    // Первое не-системное сообщение обязано иметь роль `user`.
    if let Some(first) = repaired.first()
        && first.role != TranscriptRole::User
    {
        repaired.insert(
            0,
            TranscriptMessage::text(TranscriptRole::User, SYNTHETIC_CONTINUE_USER_MESSAGE),
        );
    }

    if dialect == TranscriptDialect::Anthropic {
        repaired = merge_anthropic_roles(repaired);
    }

    system_msgs.extend(repaired);
    system_msgs
}

fn clean_blocks(blocks: &[ContentBlock]) -> Vec<ContentBlock> {
    let mut cleaned = Vec::with_capacity(blocks.len());
    for block in blocks {
        match block {
            ContentBlock::Text { text } => {
                if !text.is_empty() {
                    cleaned.push(block.clone());
                }
            }
            ContentBlock::Thinking {
                thinking,
                signature,
            } => {
                if !thinking.is_empty() || signature.is_some() {
                    cleaned.push(block.clone());
                }
            }
            ContentBlock::ToolUse { .. } | ContentBlock::ToolResult { .. } => {
                cleaned.push(block.clone());
            }
        }
    }
    cleaned
}

fn repair_tool_pairs(messages: &[TranscriptMessage]) -> Vec<TranscriptMessage> {
    let mut output = Vec::with_capacity(messages.len());
    let mut idx = 0;
    let total = messages.len();

    while idx < total {
        let msg = &messages[idx];
        if msg.role == TranscriptRole::Tool {
            // Осиротевший `tool` без предшествующего `assistant(tool_use)` отбрасывается.
            idx += 1;
            continue;
        }

        if msg.role != TranscriptRole::Assistant {
            output.push(msg.clone());
            idx += 1;
            continue;
        }

        let expected_ids: Vec<String> = msg
            .content
            .iter()
            .filter_map(|b| match b {
                ContentBlock::ToolUse { id, .. } => Some(id.clone()),
                _ => None,
            })
            .collect();

        if expected_ids.is_empty() {
            output.push(msg.clone());
            idx += 1;
            continue;
        }

        let expected_set: HashSet<&str> = expected_ids.iter().map(String::as_str).collect();
        output.push(msg.clone());
        idx += 1;

        // Собираем все непосредственно следующие `tool`-сообщения для этого assistant-шага.
        let mut found_by_id: HashMap<String, ContentBlock> = HashMap::new();
        while idx < total && messages[idx].role == TranscriptRole::Tool {
            for block in &messages[idx].content {
                if let ContentBlock::ToolResult { tool_call_id, .. } = block
                    && expected_set.contains(tool_call_id.as_str())
                {
                    found_by_id
                        .entry(tool_call_id.clone())
                        .or_insert_with(|| block.clone());
                }
            }
            idx += 1;
        }

        // Выстраиваем результаты в точном порядке `tool_calls`, синтезируя недостающие.
        let mut paired_results = Vec::with_capacity(expected_ids.len());
        for call_id in expected_ids {
            if let Some(existing) = found_by_id.remove(&call_id) {
                paired_results.push(existing);
            } else {
                paired_results.push(ContentBlock::ToolResult {
                    tool_call_id: call_id,
                    content: INTERRUPTED_TOOL_MESSAGE.to_string(),
                    is_error: true,
                    error_code: Some(INTERRUPTED_TOOL_ERROR_CODE.to_string()),
                    execution_id: None,
                    name: None,
                    truncated: false,
                    artifact_id: None,
                });
            }
        }
        output.push(TranscriptMessage {
            role: TranscriptRole::Tool,
            content: paired_results,
        });
    }

    output
}

fn merge_anthropic_roles(messages: Vec<TranscriptMessage>) -> Vec<TranscriptMessage> {
    let mut merged: Vec<TranscriptMessage> = Vec::with_capacity(messages.len());
    for msg in messages {
        let effective_role = if msg.role == TranscriptRole::Tool {
            TranscriptRole::User
        } else {
            msg.role
        };
        if let Some(prev) = merged.last_mut()
            && prev.role == effective_role
        {
            prev.content.extend(msg.content);
            continue;
        }
        merged.push(TranscriptMessage {
            role: effective_role,
            content: msg.content,
        });
    }
    merged
}

fn value_as_string(val: Option<&Value>) -> String {
    match val {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Null) | None => String::new(),
        Some(other) => other.to_string(),
    }
}

fn opt_value_as_string(val: Option<&Value>) -> Option<String> {
    match val {
        Some(Value::String(s)) => Some(s.clone()),
        Some(Value::Null) | None => None,
        Some(other) => Some(other.to_string()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sanitize_drops_empty_orphans_pairs_interrupted_and_prepends_user() {
        let input = vec![
            TranscriptMessage::text(TranscriptRole::System, "sys"),
            // Пустое сообщение — должно отброситься.
            TranscriptMessage::text(TranscriptRole::User, ""),
            // Осиротевший tool_result в начале — должен отброситься.
            TranscriptMessage {
                role: TranscriptRole::Tool,
                content: vec![ContentBlock::ToolResult {
                    tool_call_id: "orphan_1".to_string(),
                    content: "stale".to_string(),
                    is_error: false,
                    error_code: None,
                    execution_id: None,
                    name: None,
                    truncated: false,
                    artifact_id: None,
                }],
            },
            // Ассистент с двумя tool_use, но ответил только второй.
            TranscriptMessage {
                role: TranscriptRole::Assistant,
                content: vec![
                    ContentBlock::Thinking {
                        thinking: String::new(),
                        signature: None,
                    },
                    ContentBlock::ToolUse {
                        id: "c1".to_string(),
                        name: "read_file".to_string(),
                        arguments: json!({"path": "a.rs"}),
                        execution_id: None,
                    },
                    ContentBlock::ToolUse {
                        id: "c2".to_string(),
                        name: "read_file".to_string(),
                        arguments: json!({"path": "b.rs"}),
                        execution_id: None,
                    },
                ],
            },
            TranscriptMessage {
                role: TranscriptRole::Tool,
                content: vec![
                    ContentBlock::ToolResult {
                        tool_call_id: "c2".to_string(),
                        content: "ok-b".to_string(),
                        is_error: false,
                        error_code: None,
                        execution_id: None,
                        name: None,
                        truncated: false,
                        artifact_id: None,
                    },
                    ContentBlock::ToolResult {
                        tool_call_id: "stray".to_string(),
                        content: "ignored".to_string(),
                        is_error: false,
                        error_code: None,
                        execution_id: None,
                        name: None,
                        truncated: false,
                        artifact_id: None,
                    },
                ],
            },
        ];

        let sanitized = sanitize_transcript(&input, TranscriptDialect::OpenAiCompatible);
        assert_eq!(sanitized.len(), 4);
        assert_eq!(sanitized[0].role, TranscriptRole::System);
        // Первое не-системное сообщение — синтетический user.
        assert_eq!(sanitized[1].role, TranscriptRole::User);
        // Assistant без пустого thinking, только 2 tool_use.
        assert_eq!(sanitized[2].role, TranscriptRole::Assistant);
        assert_eq!(sanitized[2].content.len(), 2);
        // Tool с 2 результатами в порядке [c1 (synthetic interrupted), c2 (ok-b)].
        assert_eq!(sanitized[3].role, TranscriptRole::Tool);
        assert_eq!(sanitized[3].content.len(), 2);
        match &sanitized[3].content[0] {
            ContentBlock::ToolResult {
                tool_call_id,
                is_error,
                error_code,
                ..
            } => {
                assert_eq!(tool_call_id, "c1");
                assert!(*is_error);
                assert_eq!(error_code.as_deref(), Some(INTERRUPTED_TOOL_ERROR_CODE));
            }
            other => panic!("unexpected block: {other:?}"),
        }
        match &sanitized[3].content[1] {
            ContentBlock::ToolResult {
                tool_call_id,
                content,
                ..
            } => {
                assert_eq!(tool_call_id, "c2");
                assert_eq!(content, "ok-b");
            }
            other => panic!("unexpected block: {other:?}"),
        }
    }

    #[test]
    fn sanitize_anthropic_merges_consecutive_user_and_tool_roles() {
        let input = vec![
            TranscriptMessage::text(TranscriptRole::User, "first"),
            TranscriptMessage::text(TranscriptRole::User, "second"),
            TranscriptMessage {
                role: TranscriptRole::Assistant,
                content: vec![ContentBlock::ToolUse {
                    id: "t1".to_string(),
                    name: "ls".to_string(),
                    arguments: json!({}),
                    execution_id: None,
                }],
            },
            TranscriptMessage {
                role: TranscriptRole::Tool,
                content: vec![ContentBlock::ToolResult {
                    tool_call_id: "t1".to_string(),
                    content: "done".to_string(),
                    is_error: false,
                    error_code: None,
                    execution_id: None,
                    name: None,
                    truncated: false,
                    artifact_id: None,
                }],
            },
            TranscriptMessage::text(TranscriptRole::User, "steering note"),
        ];

        let sanitized = sanitize_transcript(&input, TranscriptDialect::Anthropic);
        assert_eq!(sanitized.len(), 3);
        assert_eq!(sanitized[0].role, TranscriptRole::User);
        assert_eq!(sanitized[0].content.len(), 2);
        assert_eq!(sanitized[1].role, TranscriptRole::Assistant);
        // `tool` + `user` слились в один `user` с двумя блоками.
        assert_eq!(sanitized[2].role, TranscriptRole::User);
        assert_eq!(sanitized[2].content.len(), 2);
    }

    #[test]
    fn serialize_and_deserialize_blocks_roundtrip() {
        let blocks = vec![
            ContentBlock::Thinking {
                thinking: "plan".to_string(),
                signature: Some("sig-1".to_string()),
            },
            ContentBlock::Text {
                text: "hello".to_string(),
            },
            ContentBlock::ToolUse {
                id: "call_1".to_string(),
                name: "read_file".to_string(),
                arguments: json!({"path": "README.md"}),
                execution_id: Some("exec-1".to_string()),
            },
            ContentBlock::ToolResult {
                tool_call_id: "call_1".to_string(),
                content: "ok".to_string(),
                is_error: false,
                error_code: None,
                execution_id: Some("exec-1".to_string()),
                name: Some("read_file".to_string()),
                truncated: true,
                artifact_id: Some("art-1".to_string()),
            },
        ];

        let serialized = serialize_blocks(&blocks);
        let restored = deserialize_blocks(&serialized);
        assert_eq!(restored, blocks);
    }
}
