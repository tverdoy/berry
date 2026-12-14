//! Фиктивный OpenAI-совместимый LLM-провайдер для тестов, eval и локальной разработки.
//!
//! Поддерживает `GET /health`, `GET /v1/models` и `POST /v1/chat/completions`
//! (обычный JSON и потоковый SSE с завершающим кадром `data: [DONE]`).
//! Управляется именами моделей и встроенными директивами в последнем сообщении
//! пользователя: `[fail:...]`, `[delay:s]`, `[chunks:n]`, `[cached:n]`, `[tool-call]`,
//! `[fault:500|malformed_json|truncation]`, `<tool>name {json}</tool>` и
//! `[office:<scenario> {override}]`.

use std::collections::HashMap;
use std::convert::Infallible;
use std::sync::{Arc, LazyLock};
use std::time::Duration;

use axum::Router;
use axum::body::Body;
use axum::extract::State;
use axum::response::{IntoResponse, Json, Response};
use axum::routing::{get, post};
use berry_core::{AppError, Result};
use chrono::Utc;
use http::header::{self, HeaderName};
use http::{HeaderMap, HeaderValue, StatusCode};
use regex::Regex;
use serde_json::{Map, Value, json};
use tokio::sync::mpsc;
use tokio::time::sleep;
use tokio_stream::wrappers::ReceiverStream;
use uuid::Uuid;

/// Ключ авторизации по умолчанию (`Authorization: Bearer fake-key`).
pub const DEFAULT_API_KEY: &str = "fake-key";
/// Хост по умолчанию.
pub const DEFAULT_HOST: &str = "127.0.0.1";
/// Порт по умолчанию.
pub const DEFAULT_PORT: u16 = 8001;
/// Задержка между SSE-фрагментами по умолчанию (50 мс).
pub const DEFAULT_CHUNK_DELAY: Duration = Duration::from_millis(50);
/// Размер одного текстового фрагмента потока по умолчанию (в символах).
pub const DEFAULT_CHUNK_SIZE: usize = 24;
/// Модель по умолчанию при отсутствии `model` в запросе.
pub const DEFAULT_MODEL: &str = "fake-gpt";
/// Префикс детерминированного текстового ответа.
pub const ANSWER_PREFIX: &str = "Ответ фиктивного провайдера: ";

/// Имя тулза сценария COO для создания предложения улучшения.
pub const COO_IMP_TOOL: &str = "imp_create";
/// Имя офисного сценария COO.
pub const COO_SCENARIO: &str = "coo_imp_create";
/// Имя модели сценария COO.
pub const COO_MODEL_SCENARIO: &str = "fake-office-coo-imp";

const SCENARIO_CALL_PREFIX: &str = "call_fake_tool_";
const HANDOFF_OUTCOMES: [&str; 3] = ["success", "rework", "failure"];
const COO_HEADERS: [&str; 2] = [
    "Анализ COO по проекту",
    "Анализ Engineering Ops (COO) по проекту",
];
const COO_AGGREGATES_HEADER: &str = "Агрегаты метрик окна";
const COO_FINDINGS_HEADER: &str = "Находки (";

/// Список моделей, возвращаемый маршрутом `GET /v1/models`.
pub const MODEL_IDS: &[&str] = &[
    "fake-gpt",
    "fake-served-gpt",
    "fake-fail-auth",
    "fake-fail-rate-limited",
    "fake-fail-unavailable",
    "fake-fail-bad-request",
    "fake-fail-context",
    "fake-fail-protocol",
    "fake-fail-after-first-chunk",
    "fake-tool-call",
    // Модели сценариев прогона: план роли team_lead и handoff с исходом.
    "fake-office-workflow-plan",
    "fake-office-handoff-developer-success",
    "fake-office-handoff-tester-success",
    "fake-office-handoff-developer-rework",
    "fake-office-handoff-team-lead-success",
];

static RE_MARKER: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"\[(fail|delay|chunks|cached|tool-call)(?::([^\]]+))?\]")
        .expect("корректный статический regex маркера")
});

static RE_TOOL_BLOCK: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?s)<tool>(?P<body>.*?)</tool>").expect("корректный статический regex блока tool")
});

static RE_TOOL_BODY: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?s)^(?P<name>[^\s{}]+)\s*(?P<arguments>\{.*\})$")
        .expect("корректный статический regex тела tool")
});

static RE_TOOL_BLOCK_WITH_SPACE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?s)[ \t]*<tool>.*?</tool>[ \t]*")
        .expect("корректный статический regex удаления блока tool")
});

static RE_OFFICE_MARKER: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"\[office:(?P<name>[a-z_]+)[ \t]*")
        .expect("корректный статический regex офисного маркера")
});

static RE_OFFICE_MARKER_WITH_SPACE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?s)[ \t]*\[office:[a-z_]+[ \t]*(?:\{.*?\})?[ \t]*\][ \t]*")
        .expect("корректный статический regex удаления офисного маркера")
});

static RE_COO_PROJECT: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"Анализ (?:Engineering Ops \(COO\)|COO) по проекту (?P<project_id>[^\s.]+)")
        .expect("корректный статический regex проекта COO")
});

static RE_COO_PROJECTION: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"consistency=(?P<consistency>[a-z_]+),\s*base_seq=(?P<base_seq>-?\d+),\s*lag_events=(?P<lag_events>\d+)",
    )
    .expect("корректный статический regex проекции COO")
});

/// Конфигурация фиктивного LLM-провайдера.
#[derive(Debug, Clone)]
pub struct FakeProviderConfig {
    /// Ожидаемый ключ Bearer-авторизации.
    pub api_key: String,
    /// Пауза между текстовыми SSE-фрагментами.
    pub chunk_delay: Duration,
    /// Размер текстового фрагмента потока в символах.
    pub chunk_size: usize,
    /// Строгая валидация аргументов вызовов тулзов по JSON Schema из `tools` запроса.
    pub strict_schema: bool,
}

impl Default for FakeProviderConfig {
    fn default() -> Self {
        Self {
            api_key: DEFAULT_API_KEY.to_string(),
            chunk_delay: DEFAULT_CHUNK_DELAY,
            chunk_size: DEFAULT_CHUNK_SIZE,
            strict_schema: false,
        }
    }
}

/// Вызов тулза из сценария: имя и JSON-объект аргументов.
#[derive(Debug, Clone, PartialEq)]
pub struct ToolSpec {
    /// Имя вызываемого тулза.
    pub name: String,
    /// Аргументы вызова (JSON-объект).
    pub arguments: Map<String, Value>,
}

impl ToolSpec {
    fn from_value(name: &str, value: Value) -> Self {
        let arguments = match value {
            Value::Object(map) => map,
            _ => Map::new(),
        };
        Self {
            name: name.to_string(),
            arguments,
        }
    }
}

/// Агрегат метрики окна в контексте хода COO.
#[derive(Debug, Clone, PartialEq)]
pub struct CooAggregate {
    pub metric_key: String,
    pub dimension: String,
    pub count: i64,
    pub sum_value: f64,
    pub mean: Option<f64>,
    pub p50: Option<f64>,
    pub p90: Option<f64>,
}

/// Находка анализа в контексте хода COO.
#[derive(Debug, Clone, PartialEq)]
pub struct CooFinding {
    pub kind: String,
    pub severity: String,
    pub subject_type: String,
    pub subject_id: String,
    pub metric_key: Option<String>,
    pub observed_value: Option<f64>,
    pub baseline_value: Option<f64>,
    pub threshold: Option<f64>,
    pub tentative: bool,
    pub finding_id: Option<String>,
}

/// Разобранный контекст хода COO.
#[derive(Debug, Clone, PartialEq)]
pub struct CooContext {
    pub project_id: Option<String>,
    pub consistency: Option<String>,
    pub base_seq: Option<i64>,
    pub lag_events: Option<i64>,
    pub aggregates: Vec<CooAggregate>,
    pub findings: Vec<CooFinding>,
}

/// Поведение ответа: отказ, задержка, разбиение на фрагменты и вызов тулза.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Behavior {
    /// Код отказа HTTP (`auth`, `rate_limited`, `unavailable`, `bad_request`, `context`).
    pub failure: Option<&'static str>,
    /// Отправка сломанного SSE-кадра без валидного JSON.
    pub protocol_break: bool,
    /// Отправка ошибки после первого фрагмента потока.
    pub after_first_chunk: bool,
    /// Вызов фиктивного тулза `search` вместо текста.
    pub tool_call: bool,
    /// Задержка перед началом ответа в секундах.
    pub delay: f64,
    /// Явное число фрагментов потока.
    pub chunks: Option<usize>,
    /// Кэшированные токены в `usage.prompt_tokens_details.cached_tokens`.
    pub cached_tokens: u64,
}

#[derive(Debug, Clone)]
struct ProviderState {
    config: FakeProviderConfig,
}

static OFFICE_SCENARIOS: LazyLock<HashMap<String, Vec<ToolSpec>>> =
    LazyLock::new(build_office_scenarios);

fn build_office_scenarios() -> HashMap<String, Vec<ToolSpec>> {
    let mut map: HashMap<String, Vec<ToolSpec>> = HashMap::new();

    map.insert(
        "task_create".to_string(),
        vec![ToolSpec::from_value(
            "task_create",
            json!({
                "title": "Проверить сценарий офиса",
                "description": "Задача создана фиктивным провайдером."
            }),
        )],
    );
    map.insert(
        "handoff".to_string(),
        vec![ToolSpec::from_value(
            "handoff",
            json!({
                "to_role": "team_lead",
                "summary": "Передача задачи руководителю команды.",
                "payload": {
                    "goal": "Проверить сценарий офиса",
                    "context": "Задача создана фиктивным провайдером.",
                    "constraints": [],
                    "acceptance_criteria": ["Сценарий отработал без ошибок."]
                }
            }),
        )],
    );
    map.insert(
        "handoff_analyst".to_string(),
        vec![ToolSpec::from_value(
            "handoff",
            json!({
                "to_role": "analyst",
                "summary": "Передача задачи аналитику.",
                "payload": {
                    "goal": "Проверить сценарий офиса",
                    "questions": ["Какой срок сдачи задачи?"],
                    "constraints": [],
                    "references": []
                }
            }),
        )],
    );
    map.insert(
        "handoff_developer".to_string(),
        vec![ToolSpec::from_value(
            "handoff",
            json!({
                "to_role": "developer",
                "summary": "Передача задачи разработчику.",
                "payload": {
                    "goal": "Проверить сценарий офиса",
                    "scope": "Внести изменение в рабочую копию.",
                    "constraints": [],
                    "acceptance_criteria": ["Сценарий отработал без ошибок."]
                }
            }),
        )],
    );
    map.insert(
        "handoff_tester".to_string(),
        vec![ToolSpec::from_value(
            "handoff",
            json!({
                "to_role": "tester",
                "summary": "Передача задачи тестировщику.",
                "payload": {
                    "goal": "Проверить сценарий офиса",
                    "scope": "Проверить результат задачи.",
                    "check_points": ["Сценарий отработал без ошибок."],
                    "acceptance_criteria": ["Сценарий отработал без ошибок."]
                }
            }),
        )],
    );
    map.insert(
        "handoff_analyst_developer".to_string(),
        vec![ToolSpec::from_value(
            "handoff",
            json!({
                "to_role": "developer",
                "summary": "Передача задачи разработчику.",
                "payload": {
                    "goal": "Внести изменение в рабочую копию.",
                    "spec": "Спецификация из анализа задачи.",
                    "constraints": [],
                    "references": []
                }
            }),
        )],
    );
    map.insert(
        "handoff_developer_tester".to_string(),
        vec![ToolSpec::from_value(
            "handoff",
            json!({
                "to_role": "tester",
                "summary": "Передача результата тестировщику.",
                "payload": {
                    "summary": "Изменение внесено и зафиксировано коммитом.",
                    "changes": ["Добавлен файл сценария офиса."],
                    "how_to_check": "Проверить файл и pull request.",
                    "references": []
                }
            }),
        )],
    );
    map.insert(
        "developer_work".to_string(),
        vec![
            ToolSpec::from_value(
                "fs_write",
                json!({
                    "path": "office-scenario.md",
                    "content": "Сценарий офиса: разработчик внёс изменение."
                }),
            ),
            ToolSpec::from_value(
                "git_commit",
                json!({
                    "message": "e2e: изменение разработчика"
                }),
            ),
            ToolSpec::from_value(
                "git_open_pr",
                json!({
                    "title": "e2e: сценарий офиса",
                    "body": "Изменение разработчика в сценарии офиса."
                }),
            ),
        ],
    );
    map.insert(
        "ask_human".to_string(),
        vec![ToolSpec::from_value(
            "ask_human",
            json!({
                "question": "Какой срок сдачи задачи?",
                "context": "Сценарий фиктивного провайдера."
            }),
        )],
    );
    map.insert(
        "request_acceptance".to_string(),
        vec![ToolSpec::from_value(
            "request_acceptance",
            json!({
                "summary": "Работа по задаче выполнена, прошу принять."
            }),
        )],
    );
    map.insert(
        "artifact_create".to_string(),
        vec![ToolSpec::from_value(
            "artifact_create",
            json!({
                "kind": "report",
                "title": "Отчёт по задаче",
                "content": "Сценарий фиктивного провайдера: отчёт создан."
            }),
        )],
    );
    map.insert(
        "open_surface".to_string(),
        vec![ToolSpec::from_value(
            "open_surface",
            json!({"surface": "board"}),
        )],
    );
    map.insert(
        "open_surface_workflow".to_string(),
        vec![ToolSpec::from_value(
            "open_surface",
            json!({"surface": "workflow", "params": {"task_id": ""}}),
        )],
    );
    map.insert(
        "open_surface_artifact".to_string(),
        vec![ToolSpec::from_value(
            "open_surface",
            json!({"surface": "artifact", "params": {"task_id": "", "artifact_id": ""}}),
        )],
    );
    map.insert(
        "open_surface_questions".to_string(),
        vec![ToolSpec::from_value(
            "open_surface",
            json!({"surface": "questions"}),
        )],
    );
    map.insert(
        "open_surface_approvals".to_string(),
        vec![ToolSpec::from_value(
            "open_surface",
            json!({"surface": "approvals"}),
        )],
    );
    map.insert(
        COO_SCENARIO.to_string(),
        vec![ToolSpec::from_value(
            COO_IMP_TOOL,
            json!({
                "title": "Улучшение процесса по находкам анализа",
                "summary": "Анализ COO: предложение улучшения по находкам проекта.",
                "problem": "Находки анализа указывают на отклонение процесса от базового окна.",
                "finding_ids": []
            }),
        )],
    );
    map.insert(
        "workflow_plan".to_string(),
        vec![ToolSpec::from_value(
            "workflow_plan",
            json!({
                "plan": {
                    "start": "dev",
                    "nodes": [
                        {"key": "dev", "type": "agent", "title": "Реализация", "role": "developer"},
                        {"key": "review", "type": "agent", "title": "Проверка", "role": "tester"},
                        {"key": "fix", "type": "agent", "title": "Доработка", "role": "developer"},
                        {"key": "approve", "type": "human_approval", "title": "Приёмка"}
                    ],
                    "edges": [
                        {"from_key": "dev", "to_key": "review", "condition": "success"},
                        {"from_key": "review", "to_key": "fix", "condition": "rework"},
                        {"from_key": "review", "to_key": "approve", "condition": "success"},
                        {"from_key": "fix", "to_key": "approve", "condition": "success"}
                    ],
                    "limits": {
                        "cost_usd": 1,
                        "tokens": 200000,
                        "max_iterations": 10,
                        "max_rework": 3
                    }
                },
                "summary": "План для e2e: разработка, проверка, доработка, приёмка."
            }),
        )],
    );
    map.insert(
        "handoff_success".to_string(),
        vec![ToolSpec::from_value(
            "handoff",
            json!({
                "outcome": "success",
                "summary": "Работа узла выполнена успешно."
            }),
        )],
    );

    let handoff_pairs: [(&str, &str, &str, Value); 4] = [
        (
            "analyst_developer",
            "developer",
            "Передача спецификации разработчику.",
            json!({
                "goal": "Реализовать задачу по спецификации аналитика.",
                "spec": "Спецификация: внести изменение в рабочую копию песочницы.",
                "constraints": [],
                "references": []
            }),
        ),
        (
            "developer_tester",
            "tester",
            "Передача результата тестировщику.",
            json!({
                "summary": "Изменения внесены в рабочую копию.",
                "changes": ["Изменён файл рабочей копии песочницы."],
                "how_to_check": "Запустить проверки задачи и сравнить с критериями приёмки.",
                "references": []
            }),
        ),
        (
            "tester_developer",
            "developer",
            "Возврат задачи разработчику с найденными дефектами.",
            json!({
                "summary": "Проверка выявила дефекты, задача возвращена разработчику.",
                "defects": ["Дефект из сценария фиктивного провайдера."],
                "reproduction_steps": "Повторить проверку из шага задачи."
            }),
        ),
        (
            "tester_team_lead",
            "team_lead",
            "Передача итога проверки руководителю команды.",
            json!({
                "summary": "Проверка пройдена, результат готов к приёмке.",
                "verdict": "passed",
                "defects": []
            }),
        ),
    ];

    for (pair, to_role, summary, payload) in handoff_pairs {
        for outcome in HANDOFF_OUTCOMES {
            map.insert(
                format!("handoff_{pair}_{outcome}"),
                vec![ToolSpec::from_value(
                    "handoff",
                    json!({
                        "to_role": to_role,
                        "outcome": outcome,
                        "summary": summary,
                        "payload": payload.clone()
                    }),
                )],
            );
        }
    }

    map
}

fn model_office_scenario_names(model: &str) -> Option<&'static [&'static str]> {
    match model.trim().to_ascii_lowercase().as_str() {
        "fake-office-handoff-analyst" => Some(&["handoff_analyst"]),
        "fake-office-handoff-developer" => Some(&["handoff_developer"]),
        "fake-office-handoff-tester" => Some(&["handoff_tester"]),
        "fake-office-ask-human" => Some(&["ask_human"]),
        "fake-office-request-acceptance" => Some(&["request_acceptance"]),
        "fake-office-ask-then-accept" => Some(&["ask_human", "request_acceptance"]),
        "fake-office-analyst-developer" => Some(&["handoff_analyst_developer"]),
        "fake-office-developer-pr" => Some(&["developer_work", "handoff_developer_tester"]),
        "fake-office-handoff-success" => Some(&["handoff_success"]),
        "fake-office-developer-pr-success" => Some(&["developer_work", "handoff_success"]),
        "fake-office-ask-then-handoff-success" => Some(&["ask_human", "handoff_success"]),
        "fake-office-coo-imp" => Some(&[COO_SCENARIO]),
        "fake-office-workflow-plan" => Some(&["workflow_plan"]),
        "fake-office-handoff-developer-success" => Some(&["handoff_analyst_developer_success"]),
        "fake-office-handoff-tester-success" => Some(&["handoff_developer_tester_success"]),
        "fake-office-handoff-developer-rework" => Some(&["handoff_tester_developer_rework"]),
        "fake-office-handoff-team-lead-success" => Some(&["handoff_tester_team_lead_success"]),
        _ => None,
    }
}

fn failure_spec(code: &str) -> Option<(StatusCode, &'static str, &'static str)> {
    match code {
        "auth" => Some((
            StatusCode::UNAUTHORIZED,
            "invalid_api_key",
            "Неверный ключ авторизации",
        )),
        "rate_limited" => Some((
            StatusCode::TOO_MANY_REQUESTS,
            "rate_limit_exceeded",
            "Превышен лимит запросов",
        )),
        "unavailable" => Some((
            StatusCode::SERVICE_UNAVAILABLE,
            "server_error",
            "Сервис модели недоступен",
        )),
        "bad_request" => Some((
            StatusCode::BAD_REQUEST,
            "invalid_request_error",
            "Некорректный запрос",
        )),
        "context" => Some((
            StatusCode::BAD_REQUEST,
            "context_length_exceeded",
            "context_length_exceeded: maximum context length is 128000 tokens",
        )),
        _ => None,
    }
}

fn base_model_behavior(model: &str) -> Behavior {
    match model.trim().to_ascii_lowercase().as_str() {
        "fake-slow" => Behavior {
            delay: 30.0,
            ..Behavior::default()
        },
        "fake-fail-auth" => Behavior {
            failure: Some("auth"),
            ..Behavior::default()
        },
        "fake-fail-rate-limited" => Behavior {
            failure: Some("rate_limited"),
            ..Behavior::default()
        },
        "fake-fail-unavailable" => Behavior {
            failure: Some("unavailable"),
            ..Behavior::default()
        },
        "fake-fail-bad-request" => Behavior {
            failure: Some("bad_request"),
            ..Behavior::default()
        },
        "fake-fail-context" => Behavior {
            failure: Some("context"),
            ..Behavior::default()
        },
        "fake-fail-protocol" => Behavior {
            protocol_break: true,
            ..Behavior::default()
        },
        "fake-fail-after-first-chunk" => Behavior {
            after_first_chunk: true,
            ..Behavior::default()
        },
        "fake-tool-call" => Behavior {
            tool_call: true,
            ..Behavior::default()
        },
        _ => Behavior::default(),
    }
}

fn parse_number(value: Option<&str>, default: f64) -> f64 {
    value
        .and_then(|v| v.parse::<f64>().ok())
        .filter(|v| v.is_finite())
        .unwrap_or(default)
}

fn apply_failure(behavior: &mut Behavior, value: Option<&str>) {
    match value {
        Some("protocol") => behavior.protocol_break = true,
        Some("after_first_chunk") => behavior.after_first_chunk = true,
        Some("auth") => behavior.failure = Some("auth"),
        Some("rate_limited") => behavior.failure = Some("rate_limited"),
        Some("unavailable") => behavior.failure = Some("unavailable"),
        Some("bad_request") => behavior.failure = Some("bad_request"),
        Some("context") => behavior.failure = Some("context"),
        _ => {}
    }
}

/// Вычисляет поведение ответа по имени модели и встроенным маркерам в тексте.
pub fn resolve_behavior(model: &str, text: &str) -> Behavior {
    let mut behavior = base_model_behavior(model);
    for caps in RE_MARKER.captures_iter(text) {
        let kind = caps.get(1).map(|m| m.as_str()).unwrap_or_default();
        let value = caps.get(2).map(|m| m.as_str());
        match kind {
            "fail" => apply_failure(&mut behavior, value),
            "delay" => behavior.delay = parse_number(value, behavior.delay),
            "chunks" => {
                let parsed = parse_number(value, 1.0);
                let count = if parsed >= 1.0 { parsed as usize } else { 1 };
                behavior.chunks = Some(count.max(1));
            }
            "cached" => {
                let parsed = parse_number(value, 0.0);
                let count = if parsed >= 0.0 { parsed as u64 } else { 0 };
                behavior.cached_tokens = count;
            }
            "tool-call" => behavior.tool_call = true,
            _ => {}
        }
    }
    behavior
}

/// Возвращает идентификатор модели, который провайдер сообщает в ответе (с учётом алиасов).
pub fn served_model(model: &str) -> String {
    match model.trim().to_ascii_lowercase().as_str() {
        "fake-served-gpt" => "served-gpt-1".to_string(),
        _ => model.to_string(),
    }
}

/// Удаляет из текста управляющие маркеры, блоки `<tool>...</tool>` и метки `[office:...]`.
pub fn clean_text(text: &str) -> String {
    let without_tools = RE_TOOL_BLOCK_WITH_SPACE.replace_all(text, "");
    let without_office = RE_OFFICE_MARKER_WITH_SPACE.replace_all(&without_tools, "");
    RE_MARKER
        .replace_all(&without_office, "")
        .trim()
        .to_string()
}

/// Разбирает блоки `<tool>name {json}</tool>` в порядке следования.
pub fn parse_tool_scenario(text: &str) -> Vec<ToolSpec> {
    let mut calls = Vec::new();
    for caps in RE_TOOL_BLOCK.captures_iter(text) {
        let Some(body_match) = caps.name("body") else {
            continue;
        };
        let trimmed = body_match.as_str().trim();
        let Some(body) = RE_TOOL_BODY.captures(trimmed) else {
            continue;
        };
        let (Some(name), Some(raw_args)) = (body.name("name"), body.name("arguments")) else {
            continue;
        };
        if let Ok(Value::Object(arguments)) = serde_json::from_str::<Value>(raw_args.as_str()) {
            calls.push(ToolSpec {
                name: name.as_str().to_string(),
                arguments,
            });
        }
    }
    calls
}

/// Разбирает готовые сценарии офисных тулзов по меткам `[office:<имя>]` и `[office:<имя> {json}]`.
pub fn parse_office_scenario(text: &str) -> Vec<ToolSpec> {
    let mut calls = Vec::new();
    for caps in RE_OFFICE_MARKER.captures_iter(text) {
        let Some(full_match) = caps.get(0) else {
            continue;
        };
        let Some(name_match) = caps.name("name") else {
            continue;
        };
        let key = name_match.as_str().trim().to_ascii_lowercase();
        let Some(preset) = OFFICE_SCENARIOS.get(&key) else {
            continue;
        };
        let rest = &text[full_match.end()..];
        let overrides = parse_marker_overrides(rest);
        for spec in preset {
            let mut arguments = spec.arguments.clone();
            if let Some(ref map) = overrides {
                for (k, v) in map {
                    arguments.insert(k.clone(), v.clone());
                }
            }
            calls.push(ToolSpec {
                name: spec.name.clone(),
                arguments,
            });
        }
    }
    calls
}

fn parse_marker_overrides(rest: &str) -> Option<Map<String, Value>> {
    if !rest.starts_with('{') {
        return None;
    }
    let mut stream = serde_json::Deserializer::from_str(rest).into_iter::<Value>();
    let value = stream.next()?.ok()?;
    let end = stream.byte_offset();
    if rest.as_bytes().get(end) != Some(&b']') {
        return None;
    }
    match value {
        Value::Object(map) => Some(map),
        _ => None,
    }
}

/// Сценарий вызовов сообщения: явные блоки `<tool>`, затем офисные метки `[office:...]`.
pub fn resolve_scenario(text: &str) -> Vec<ToolSpec> {
    let mut calls = parse_tool_scenario(text);
    calls.extend(parse_office_scenario(text));
    calls
}

/// Сценарий вызовов по имени модели (для шагов задач без меток в сообщении).
pub fn resolve_model_scenario(model: &str) -> Vec<ToolSpec> {
    let Some(names) = model_office_scenario_names(model) else {
        return Vec::new();
    };
    let mut calls = Vec::new();
    for name in names {
        if let Some(specs) = OFFICE_SCENARIOS.get(*name) {
            calls.extend(specs.iter().cloned());
        }
    }
    calls
}

/// Выбирает следующий вызов сценария по числу уже полученных результатов тулзов.
pub fn select_tool_call(scenario: &[ToolSpec], received: usize) -> Option<&ToolSpec> {
    scenario.get(received)
}

/// Подсчитывает число сообщений роли `tool` после индекса `after` (или с начала, если `None`).
pub fn count_tool_results(messages: &[Value], after: Option<usize>) -> usize {
    let start = after.map_or(0, |idx| idx.saturating_add(1));
    messages
        .get(start..)
        .unwrap_or_default()
        .iter()
        .filter(|item| item.get("role").and_then(Value::as_str) == Some("tool"))
        .count()
}

/// Формирует объект `tool_call` в формате OpenAI с детерминированным счётным идентификатором.
pub fn build_tool_call(spec: &ToolSpec, position: usize) -> Value {
    let arguments = serde_json::to_string(&spec.arguments).unwrap_or_else(|_| "{}".to_string());
    json!({
        "id": format!("{SCENARIO_CALL_PREFIX}{}", position + 1),
        "type": "function",
        "function": {
            "name": spec.name,
            "arguments": arguments,
        }
    })
}

fn default_tool_call() -> Value {
    json!({
        "id": "call_fake_1",
        "type": "function",
        "function": {
            "name": "search",
            "arguments": r#"{"q":"berry"}"#,
        }
    })
}

/// Разбирает контекст хода COO из текста сообщения пользователя.
pub fn parse_coo_context(text: &str) -> Option<CooContext> {
    if !COO_HEADERS.iter().any(|header| text.contains(header)) {
        return None;
    }
    let mut aggregates = Vec::new();
    let mut findings = Vec::new();
    let mut section = "";
    for line in text.lines() {
        let stripped = line.trim();
        if stripped.starts_with(COO_AGGREGATES_HEADER) {
            section = "aggregates";
            continue;
        }
        if stripped.starts_with(COO_FINDINGS_HEADER) {
            section = "findings";
            continue;
        }
        if !stripped.starts_with("- ") {
            continue;
        }
        match section {
            "aggregates" => {
                if let Some(aggregate) = parse_aggregate(stripped) {
                    aggregates.push(aggregate);
                }
            }
            "findings" => {
                if let Some(finding) = parse_finding(stripped) {
                    findings.push(finding);
                }
            }
            _ => {}
        }
    }
    let project_id = RE_COO_PROJECT
        .captures(text)
        .and_then(|c| c.name("project_id"))
        .map(|m| m.as_str().to_string());
    let projection = RE_COO_PROJECTION.captures(text);
    let consistency = projection
        .as_ref()
        .and_then(|c| c.name("consistency"))
        .map(|m| m.as_str().to_string());
    let base_seq = projection
        .as_ref()
        .and_then(|c| c.name("base_seq"))
        .and_then(|m| m.as_str().parse::<i64>().ok());
    let lag_events = projection
        .as_ref()
        .and_then(|c| c.name("lag_events"))
        .and_then(|m| m.as_str().parse::<i64>().ok());
    Some(CooContext {
        project_id,
        consistency,
        base_seq,
        lag_events,
        aggregates,
        findings,
    })
}

fn optional_number(value: Option<&str>) -> Option<f64> {
    value
        .and_then(|v| v.parse::<f64>().ok())
        .filter(|v| v.is_finite())
}

fn parse_key_values<'a>(parts: impl IntoIterator<Item = &'a str>) -> HashMap<&'a str, &'a str> {
    let mut values = HashMap::new();
    for part in parts {
        if let Some((key, val)) = part.trim().split_once('=') {
            values.insert(key, val);
        }
    }
    values
}

fn parse_aggregate(line: &str) -> Option<CooAggregate> {
    let cleaned = line.trim_start_matches(['-', ' ']);
    let parts: Vec<&str> = cleaned.split('|').map(str::trim).collect();
    if parts.len() < 2 || parts[0].is_empty() {
        return None;
    }
    let values = parse_key_values(parts[2..].iter().copied());
    let count = optional_number(values.get("count").copied()).unwrap_or(0.0) as i64;
    let dimension = if parts[1] == "-" {
        String::new()
    } else {
        parts[1].to_string()
    };
    Some(CooAggregate {
        metric_key: parts[0].to_string(),
        dimension,
        count,
        sum_value: optional_number(values.get("sum").copied()).unwrap_or(0.0),
        mean: optional_number(values.get("mean").copied()),
        p50: optional_number(values.get("p50").copied()),
        p90: optional_number(values.get("p90").copied()),
    })
}

fn parse_finding(line: &str) -> Option<CooFinding> {
    let cleaned = line.trim_start_matches(['-', ' ']);
    let values = parse_key_values(cleaned.split('|'));
    let kind = values.get("kind").copied()?;
    if kind.is_empty() {
        return None;
    }
    let metric_key = match values.get("metric_key").copied() {
        None | Some("-") => None,
        Some(v) => Some(v.to_string()),
    };
    Some(CooFinding {
        kind: kind.to_string(),
        severity: values
            .get("severity")
            .copied()
            .unwrap_or_default()
            .to_string(),
        subject_type: values
            .get("subject_type")
            .copied()
            .unwrap_or_default()
            .to_string(),
        subject_id: values
            .get("subject_id")
            .copied()
            .unwrap_or_default()
            .to_string(),
        metric_key,
        observed_value: optional_number(values.get("observed").copied()),
        baseline_value: optional_number(values.get("baseline").copied()),
        threshold: optional_number(values.get("threshold").copied()),
        tentative: values
            .get("tentative")
            .is_some_and(|v| v.eq_ignore_ascii_case("true")),
        finding_id: values.get("finding_id").map(|v| (*v).to_string()),
    })
}

fn find_coo_context(messages: &[Value]) -> Option<CooContext> {
    for item in messages.iter().rev() {
        if item.get("role").and_then(Value::as_str) != Some("user") {
            continue;
        }
        if let Some(ctx) = parse_coo_context(&message_content(item)) {
            return Some(ctx);
        }
    }
    None
}

fn format_g6(value: f64) -> String {
    if !value.is_finite() {
        return value.to_string();
    }
    if value == 0.0 {
        return "0".to_string();
    }
    let abs = value.abs();
    let sci = format!("{abs:.5e}");
    let Some((mantissa, exp_str)) = sci.split_once('e') else {
        return value.to_string();
    };
    let Ok(exp) = exp_str.parse::<i32>() else {
        return value.to_string();
    };
    let sign = if value.is_sign_negative() { "-" } else { "" };
    if (-4..6).contains(&exp) {
        let frac_digits = (5 - exp).max(0) as usize;
        let mut s = format!("{abs:.frac_digits$}");
        if s.contains('.') {
            while s.ends_with('0') {
                s.pop();
            }
            if s.ends_with('.') {
                s.pop();
            }
        }
        format!("{sign}{s}")
    } else {
        let mut m = mantissa.to_string();
        if m.contains('.') {
            while m.ends_with('0') {
                m.pop();
            }
            if m.ends_with('.') {
                m.pop();
            }
        }
        let exp_sign = if exp >= 0 { "+" } else { "-" };
        let exp_abs = exp.unsigned_abs();
        format!("{sign}{m}e{exp_sign}{exp_abs:02}")
    }
}

fn number_text(value: Option<f64>) -> String {
    match value {
        Some(v) => format_g6(v),
        None => "-".to_string(),
    }
}

fn coo_wording(context: Option<&CooContext>) -> [(&'static str, String); 3] {
    let Some(finding) = context.and_then(|c| c.findings.first()) else {
        return [
            (
                "title",
                "Улучшение процесса по находкам анализа".to_string(),
            ),
            (
                "summary",
                "Анализ COO: предложение улучшения по находкам проекта.".to_string(),
            ),
            (
                "problem",
                "Находки анализа указывают на отклонение процесса от базового окна.".to_string(),
            ),
        ];
    };
    let metric = finding.metric_key.as_deref().unwrap_or("-");
    let observed = number_text(finding.observed_value);
    let baseline = number_text(finding.baseline_value);
    let threshold = number_text(finding.threshold);
    [
        ("title", format!("Улучшение: {}", finding.kind)),
        (
            "summary",
            format!(
                "Находка {} ({}): метрика {metric}, наблюдаемое {observed}, базовое {baseline}, порог {threshold}.",
                finding.kind, finding.severity
            ),
        ),
        (
            "problem",
            format!(
                "Метрика {metric} отклонилась от базового окна: {observed} при базовом {baseline} и пороге {threshold}. Предложение улучшает процесс, который даёт находку {}.",
                finding.kind
            ),
        ),
    ]
}

/// Дополняет вызов `imp_create` формулировкой и идентификаторами находок из контекста хода COO.
pub fn coo_spec_with_context(spec: &ToolSpec, context: Option<&CooContext>) -> ToolSpec {
    if spec.name != COO_IMP_TOOL {
        return spec.clone();
    }
    let preset_args = OFFICE_SCENARIOS
        .get(COO_SCENARIO)
        .and_then(|v| v.first())
        .map(|s| &s.arguments);
    let mut arguments = spec.arguments.clone();
    if let Some(ctx) = context {
        for (key, value) in coo_wording(Some(ctx)) {
            let matches_default = preset_args
                .and_then(|p| p.get(key))
                .is_some_and(|default_val| arguments.get(key) == Some(default_val));
            if matches_default {
                arguments.insert(key.to_string(), Value::String(value));
            }
        }
    }
    let mut identifiers: Vec<Value> = arguments
        .get("finding_ids")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .map(|item| match item {
                    Value::String(s) => Value::String(s.clone()),
                    other => Value::String(other.to_string()),
                })
                .collect()
        })
        .unwrap_or_default();
    if identifiers.is_empty()
        && let Some(ctx) = context
    {
        identifiers = ctx
            .findings
            .iter()
            .filter_map(|item| item.finding_id.as_ref())
            .map(|id| Value::String(id.clone()))
            .collect();
    }
    arguments.insert("finding_ids".to_string(), Value::Array(identifiers));
    ToolSpec {
        name: spec.name.clone(),
        arguments,
    }
}

/// Строит детерминированный текстовый ответ по последнему сообщению пользователя.
pub fn build_text(text: &str) -> String {
    format!("{ANSWER_PREFIX}{}", clean_text(text))
}

/// Разбивает текст на фрагменты потока по символам (безопасно для UTF-8 / кириллицы).
pub fn split_text(text: &str, chunks: Option<usize>, chunk_size: usize) -> Vec<String> {
    let chars: Vec<char> = text.chars().collect();
    if chars.is_empty() {
        return vec![String::new()];
    }
    let size = match chunks {
        Some(c) if c > 0 => chars.len().div_ceil(c).max(1),
        _ => chunk_size.max(1),
    };
    chars
        .chunks(size)
        .map(|part| part.iter().collect())
        .collect()
}

/// Распознаёт детерминированные маркеры fault-инъекции в сообщении пользователя.
pub fn detect_fault_injection(text: &str) -> Option<&'static str> {
    for marker in ["500", "malformed_json", "truncation"] {
        if text.contains(&format!("[fault:{marker}]")) {
            return Some(marker);
        }
    }
    None
}

/// Валидирует аргументы вызова тулза по JSON Schema из поля `tools` запроса.
pub fn validate_tool_call_against_request_tools(
    tool_name: &str,
    arguments: &Value,
    request_tools: Option<&[Value]>,
) -> Vec<String> {
    let Some(tools) = request_tools.filter(|t| !t.is_empty()) else {
        return vec![format!("тулз '{tool_name}' не объявлен в tools запроса")];
    };
    let mut found_schema: Option<Value> = None;
    for entry in tools {
        let Some(fn_obj) = entry.get("function").and_then(Value::as_object) else {
            continue;
        };
        if fn_obj.get("name").and_then(Value::as_str) == Some(tool_name) {
            let schema = fn_obj
                .get("parameters")
                .filter(|v| v.is_object())
                .cloned()
                .unwrap_or_else(|| json!({}));
            found_schema = Some(schema);
            break;
        }
    }
    let Some(schema) = found_schema else {
        return vec![format!(
            "тулз '{tool_name}' отсутствует в объявленных tools"
        )];
    };
    let validator = match jsonschema::draft202012::new(&schema) {
        Ok(v) => v,
        Err(err) => return vec![err.to_string()],
    };
    let mut errors: Vec<(String, String)> = validator
        .iter_errors(arguments)
        .map(|err| {
            let path = err
                .instance_path
                .into_iter()
                .map(|segment| segment.to_string())
                .collect::<Vec<_>>()
                .join(".");
            let path_label = if path.is_empty() {
                "<root>".to_string()
            } else {
                path
            };
            (
                path_label.clone(),
                format!("{tool_name}.{path_label}: {err}"),
            )
        })
        .collect();
    errors.sort_by(|a, b| a.0.cmp(&b.0));
    errors.into_iter().map(|(_, msg)| msg).collect()
}

fn validate_call_if_strict(
    call: Option<&Value>,
    request_tools: Option<&[Value]>,
    strict_schema: bool,
) -> Vec<String> {
    if !strict_schema {
        return Vec::new();
    }
    let (Some(call_val), Some(tools)) = (call, request_tools.filter(|t| !t.is_empty())) else {
        return Vec::new();
    };
    let Some(fn_obj) = call_val.get("function").and_then(Value::as_object) else {
        return Vec::new();
    };
    let name = fn_obj
        .get("name")
        .and_then(Value::as_str)
        .unwrap_or_default();
    let parsed = match fn_obj.get("arguments").and_then(Value::as_str) {
        Some(raw) => match serde_json::from_str::<Value>(raw) {
            Ok(v) => v,
            Err(err) => return vec![format!("{name}: невалидный JSON аргументов ({err})")],
        },
        None => json!({}),
    };
    if !parsed.is_object() {
        return vec![format!("{name}: аргументы должны быть JSON-объектом")];
    }
    validate_tool_call_against_request_tools(name, &parsed, Some(tools))
}

fn message_content(item: &Value) -> String {
    match item.get("content") {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Null) | None => String::new(),
        Some(other) => other.to_string(),
    }
}

fn last_user_text(messages: &[Value]) -> String {
    for item in messages.iter().rev() {
        if item.get("role").and_then(Value::as_str) == Some("user") {
            return message_content(item);
        }
    }
    String::new()
}

fn scenario_source(messages: &[Value]) -> (Option<usize>, String) {
    for (idx, item) in messages.iter().enumerate().rev() {
        if item.get("role").and_then(Value::as_str) != Some("user") {
            continue;
        }
        let text = message_content(item);
        if RE_TOOL_BLOCK.is_match(&text) || RE_OFFICE_MARKER.is_match(&text) {
            return (Some(idx), text);
        }
    }
    (None, String::new())
}

fn build_usage(messages: &[Value], text: &str, cached_tokens: u64) -> Value {
    let prompt_chars: usize = messages
        .iter()
        .map(|item| message_content(item).chars().count())
        .sum();
    let prompt_tokens = (prompt_chars / 4).max(1) as u64;
    let completion_tokens = (text.chars().count() / 4).max(1) as u64;
    json!({
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "prompt_tokens_details": {
            "cached_tokens": cached_tokens
        }
    })
}

fn sse_frame(payload: &Value) -> String {
    let encoded = serde_json::to_string(payload).unwrap_or_else(|_| "{}".to_string());
    format!("data: {encoded}\n\n")
}

fn stream_chunk(
    completion_id: &str,
    created: i64,
    model: &str,
    delta: Value,
    finish_reason: Option<&str>,
) -> Value {
    json!({
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{
            "index": 0,
            "delta": delta,
            "finish_reason": finish_reason,
        }]
    })
}

fn usage_chunk(completion_id: &str, created: i64, model: &str, usage: &Value) -> Value {
    json!({
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [],
        "usage": usage,
    })
}

fn with_index_zero(call: &Value) -> Value {
    let mut indexed = call.clone();
    if let Some(obj) = indexed.as_object_mut() {
        obj.insert("index".to_string(), json!(0));
    }
    indexed
}

fn build_completion(model: &str, text: &str, usage: Value, tool_call: Option<&Value>) -> Value {
    let (message, finish_reason) = if let Some(call) = tool_call {
        (
            json!({
                "role": "assistant",
                "content": Value::Null,
                "tool_calls": [with_index_zero(call)],
            }),
            "tool_calls",
        )
    } else {
        let content = if text.is_empty() {
            Value::Null
        } else {
            Value::String(text.to_string())
        };
        (
            json!({
                "role": "assistant",
                "content": content,
            }),
            "stop",
        )
    };
    json!({
        "id": format!("chatcmpl-{}", Uuid::new_v4().simple()),
        "object": "chat.completion",
        "created": Utc::now().timestamp(),
        "model": model,
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": finish_reason,
        }],
        "usage": usage,
    })
}

fn openai_error(status: StatusCode, code: &str, message: &str) -> Response {
    (
        status,
        Json(json!({
            "error": {
                "message": message,
                "type": "invalid_request_error",
                "code": code,
            }
        })),
    )
        .into_response()
}

fn is_authorized(headers: &HeaderMap, expected_key: &str) -> bool {
    headers
        .get(header::AUTHORIZATION)
        .and_then(|v| v.to_str().ok())
        .is_some_and(|raw| raw == format!("Bearer {expected_key}"))
}

struct StreamParams {
    model: String,
    text: String,
    usage: Value,
    behavior: Behavior,
    call: Option<Value>,
    chunk_delay: Duration,
    chunk_size: usize,
    truncate: bool,
}

fn sse_response(params: StreamParams) -> Response {
    let StreamParams {
        model,
        text,
        usage,
        behavior,
        call,
        chunk_delay,
        chunk_size,
        truncate,
    } = params;
    let (tx, rx) = mpsc::channel::<std::result::Result<String, Infallible>>(16);
    tokio::spawn(async move {
        let completion_id = format!("chatcmpl-{}", Uuid::new_v4().simple());
        let created = Utc::now().timestamp();

        if behavior.protocol_break {
            let _ = tx.send(Ok("data: {это не JSON}\n\n".to_string())).await;
            return;
        }

        if let Some(tool_call) = call {
            let delta = json!({"tool_calls": [with_index_zero(&tool_call)]});
            let first = sse_frame(&stream_chunk(&completion_id, created, &model, delta, None));
            if tx.send(Ok(first)).await.is_err() || truncate {
                return;
            }
            let done_chunk = sse_frame(&stream_chunk(
                &completion_id,
                created,
                &model,
                json!({}),
                Some("tool_calls"),
            ));
            if tx.send(Ok(done_chunk)).await.is_err() {
                return;
            }
            let usage_frame = sse_frame(&usage_chunk(&completion_id, created, &model, &usage));
            if tx.send(Ok(usage_frame)).await.is_err() {
                return;
            }
            let _ = tx.send(Ok("data: [DONE]\n\n".to_string())).await;
            return;
        }

        for (index, chunk) in split_text(&text, behavior.chunks, chunk_size)
            .into_iter()
            .enumerate()
        {
            if index > 0 && !chunk_delay.is_zero() {
                sleep(chunk_delay).await;
            }
            let frame = sse_frame(&stream_chunk(
                &completion_id,
                created,
                &model,
                json!({"content": chunk}),
                None,
            ));
            if tx.send(Ok(frame)).await.is_err() || truncate {
                return;
            }
            if index == 0 && behavior.after_first_chunk {
                let err_frame = sse_frame(&json!({
                    "error": {
                        "message": "отказ после первого фрагмента",
                        "type": "server_error",
                    }
                }));
                let _ = tx.send(Ok(err_frame)).await;
                return;
            }
        }

        let stop_frame = sse_frame(&stream_chunk(
            &completion_id,
            created,
            &model,
            json!({}),
            Some("stop"),
        ));
        if tx.send(Ok(stop_frame)).await.is_err() {
            return;
        }
        let usage_frame = sse_frame(&usage_chunk(&completion_id, created, &model, &usage));
        if tx.send(Ok(usage_frame)).await.is_err() {
            return;
        }
        let _ = tx.send(Ok("data: [DONE]\n\n".to_string())).await;
    });

    let mut headers = HeaderMap::new();
    headers.insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("text/event-stream"),
    );
    headers.insert(header::CACHE_CONTROL, HeaderValue::from_static("no-cache"));
    headers.insert(
        HeaderName::from_static("x-accel-buffering"),
        HeaderValue::from_static("no"),
    );
    (
        StatusCode::OK,
        headers,
        Body::from_stream(ReceiverStream::new(rx)),
    )
        .into_response()
}

async fn health_handler() -> Json<Value> {
    Json(json!({"status": "ok"}))
}

async fn models_handler(State(state): State<Arc<ProviderState>>, headers: HeaderMap) -> Response {
    if !is_authorized(&headers, &state.config.api_key) {
        return openai_error(
            StatusCode::UNAUTHORIZED,
            "invalid_api_key",
            "Неверный ключ авторизации",
        );
    }
    let data: Vec<Value> = MODEL_IDS
        .iter()
        .map(|model| {
            json!({
                "id": model,
                "object": "model",
                "owned_by": "berry-fake",
            })
        })
        .collect();
    Json(json!({"object": "list", "data": data})).into_response()
}

async fn chat_completions_handler(
    State(state): State<Arc<ProviderState>>,
    headers: HeaderMap,
    raw_body: axum::body::Bytes,
) -> Response {
    if !is_authorized(&headers, &state.config.api_key) {
        return openai_error(
            StatusCode::UNAUTHORIZED,
            "invalid_api_key",
            "Неверный ключ авторизации",
        );
    }

    let body: Value = match serde_json::from_slice(&raw_body) {
        Ok(v) => v,
        Err(_) => {
            return openai_error(
                StatusCode::BAD_REQUEST,
                "invalid_request_error",
                "Тело запроса не содержит JSON",
            );
        }
    };
    let Some(obj) = body.as_object() else {
        return openai_error(
            StatusCode::BAD_REQUEST,
            "invalid_request_error",
            "Тело запроса должно быть объектом",
        );
    };

    let model = obj
        .get("model")
        .and_then(|v| match v {
            Value::String(s) if !s.is_empty() => Some(s.clone()),
            _ => None,
        })
        .unwrap_or_else(|| DEFAULT_MODEL.to_string());
    let reported = served_model(&model);
    let items: &[Value] = obj
        .get("messages")
        .and_then(Value::as_array)
        .map(Vec::as_slice)
        .unwrap_or(&[]);
    let stream = obj.get("stream").and_then(Value::as_bool).unwrap_or(false);
    let last_user = last_user_text(items);
    let behavior = resolve_behavior(&model, &last_user);

    if behavior.delay > 0.0 && behavior.delay.is_finite() {
        sleep(Duration::from_secs_f64(behavior.delay)).await;
    }
    if let Some(fail_key) = behavior.failure
        && let Some((status, code, message)) = failure_spec(fail_key)
    {
        return openai_error(status, code, message);
    }

    let fault = detect_fault_injection(&last_user);
    if fault == Some("500") {
        return (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({
                "error": {
                    "message": "injected 500 fault",
                    "type": "server_error",
                }
            })),
        )
            .into_response();
    }
    if fault == Some("malformed_json") {
        let short_id = Uuid::new_v4().simple().to_string();
        let malformed_call = json!({
            "id": format!("call_bad_{}", &short_id[..8]),
            "type": "function",
            "function": {
                "name": "read_file",
                "arguments": "{\"path\": \"broken",
            }
        });
        let usage_bad = build_usage(items, "", behavior.cached_tokens);
        if !stream {
            return Json(build_completion(
                &reported,
                "",
                usage_bad,
                Some(&malformed_call),
            ))
            .into_response();
        }
        return sse_response(StreamParams {
            model: reported,
            text: String::new(),
            usage: usage_bad,
            behavior,
            call: Some(malformed_call),
            chunk_delay: state.config.chunk_delay,
            chunk_size: state.config.chunk_size,
            truncate: false,
        });
    }

    let (scenario_index, scenario_text) = scenario_source(items);
    let mut scenario = resolve_scenario(&scenario_text);
    if scenario.is_empty() {
        scenario = resolve_model_scenario(&model);
    }

    let mut call: Option<Value> = None;
    if !scenario.is_empty() {
        let received = count_tool_results(items, scenario_index);
        if let Some(spec) = select_tool_call(&scenario, received) {
            let coo_ctx = find_coo_context(items);
            let enriched = coo_spec_with_context(spec, coo_ctx.as_ref());
            call = Some(build_tool_call(&enriched, received));
        }
    } else if behavior.tool_call {
        call = Some(default_tool_call());
    }

    let raw_tools = obj
        .get("tools")
        .and_then(Value::as_array)
        .map(Vec::as_slice);
    let schema_errors =
        validate_call_if_strict(call.as_ref(), raw_tools, state.config.strict_schema);
    if !schema_errors.is_empty() {
        return (
            StatusCode::UNPROCESSABLE_ENTITY,
            Json(json!({
                "error": {
                    "message": schema_errors.join("; "),
                    "type": "schema_error",
                }
            })),
        )
            .into_response();
    }

    let text = if call.is_some() {
        String::new()
    } else {
        build_text(&last_user)
    };
    let usage = build_usage(items, &text, behavior.cached_tokens);
    if !stream {
        return Json(build_completion(&reported, &text, usage, call.as_ref())).into_response();
    }
    sse_response(StreamParams {
        model: reported,
        text,
        usage,
        behavior,
        call,
        chunk_delay: state.config.chunk_delay,
        chunk_size: state.config.chunk_size,
        truncate: fault == Some("truncation"),
    })
}

/// Создаёт `axum::Router` фиктивного OpenAI-совместимого провайдера.
///
/// Если `api_key` не задан (`None`), используется ключ по умолчанию `fake-key`.
pub fn fake_provider_router(api_key: Option<String>) -> Router {
    let config = FakeProviderConfig {
        api_key: api_key
            .filter(|k| !k.is_empty())
            .unwrap_or_else(|| DEFAULT_API_KEY.to_string()),
        ..FakeProviderConfig::default()
    };
    fake_provider_router_with_config(config)
}

/// Создаёт `axum::Router` фиктивного провайдера с расширенной конфигурацией.
pub fn fake_provider_router_with_config(config: FakeProviderConfig) -> Router {
    let state = Arc::new(ProviderState { config });
    Router::new()
        .route("/health", get(health_handler))
        .route("/v1/models", get(models_handler))
        .route("/v1/chat/completions", post(chat_completions_handler))
        .with_state(state)
}

/// Запускает HTTP-сервер фиктивного OpenAI-совместимого провайдера.
pub async fn serve_fake_provider(host: &str, port: u16, api_key: Option<String>) -> Result<()> {
    let config = FakeProviderConfig {
        api_key: api_key
            .filter(|k| !k.is_empty())
            .unwrap_or_else(|| DEFAULT_API_KEY.to_string()),
        ..FakeProviderConfig::default()
    };
    serve_fake_provider_with_config(host, port, config).await
}

/// Запускает HTTP-сервер фиктивного провайдера с заданной конфигурацией.
pub async fn serve_fake_provider_with_config(
    host: &str,
    port: u16,
    config: FakeProviderConfig,
) -> Result<()> {
    let addr = format!("{host}:{port}");
    let listener = tokio::net::TcpListener::bind(&addr)
        .await
        .map_err(|err| AppError::internal(format!("Не удалось открыть сокет {addr}: {err}")))?;
    tracing::info!(address = %addr, "Запуск фиктивного LLM-провайдера");
    axum::serve(listener, fake_provider_router_with_config(config))
        .await
        .map_err(|err| AppError::internal(format!("Ошибка сервера fake_provider на {addr}: {err}")))
}

#[cfg(test)]
mod tests {
    use super::*;
    use http::Request;
    use http_body_util::BodyExt;
    use tower::ServiceExt;

    async fn send(
        router: &Router,
        method: &str,
        uri: &str,
        auth: Option<&str>,
        body: Option<Value>,
    ) -> (StatusCode, HeaderMap, String) {
        let mut builder = Request::builder().method(method).uri(uri);
        if let Some(auth_val) = auth {
            builder = builder.header(header::AUTHORIZATION, auth_val);
        }
        let req_body = match body {
            Some(v) => {
                builder = builder.header(header::CONTENT_TYPE, "application/json");
                Body::from(serde_json::to_vec(&v).unwrap())
            }
            None => Body::empty(),
        };
        let req = builder.body(req_body).unwrap();
        let resp = router.clone().oneshot(req).await.unwrap();
        let status = resp.status();
        let headers = resp.headers().clone();
        let bytes = resp.into_body().collect().await.unwrap().to_bytes();
        (status, headers, String::from_utf8(bytes.to_vec()).unwrap())
    }

    fn fast_router(strict_schema: bool) -> Router {
        fake_provider_router_with_config(FakeProviderConfig {
            api_key: DEFAULT_API_KEY.to_string(),
            chunk_delay: Duration::ZERO,
            chunk_size: DEFAULT_CHUNK_SIZE,
            strict_schema,
        })
    }

    #[tokio::test]
    async fn health_and_models_auth() {
        let app = fake_provider_router(None);

        let (status, _, body) = send(&app, "GET", "/health", None, None).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(
            serde_json::from_str::<Value>(&body).unwrap(),
            json!({"status": "ok"})
        );

        let (status, _, _) = send(&app, "GET", "/v1/models", None, None).await;
        assert_eq!(status, StatusCode::UNAUTHORIZED);

        let (status, _, body) =
            send(&app, "GET", "/v1/models", Some("Bearer fake-key"), None).await;
        assert_eq!(status, StatusCode::OK);
        let parsed: Value = serde_json::from_str(&body).unwrap();
        let ids: Vec<&str> = parsed["data"]
            .as_array()
            .unwrap()
            .iter()
            .map(|m| m["id"].as_str().unwrap())
            .collect();
        assert!(ids.contains(&"fake-gpt"));
        assert!(ids.contains(&"fake-served-gpt"));
        assert!(ids.contains(&"fake-office-workflow-plan"));
        assert!(ids.contains(&"fake-office-handoff-developer-rework"));
    }

    #[tokio::test]
    async fn streaming_sse_chunks_cached_and_alias() {
        let app = fast_router(false);
        let (status, headers, body) = send(
            &app,
            "POST",
            "/v1/chat/completions",
            Some("Bearer fake-key"),
            Some(json!({
                "model": "fake-served-gpt",
                "stream": true,
                "messages": [{"role": "user", "content": "[chunks:3][cached:12]Привет, мир"}]
            })),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(
            headers.get(header::CONTENT_TYPE).unwrap(),
            "text/event-stream"
        );
        assert!(body.ends_with("data: [DONE]\n\n"));

        let mut assembled = String::new();
        let mut model_seen = String::new();
        let mut cached_seen = 0u64;
        let mut content_chunks = 0usize;

        for line in body.lines() {
            if let Some(payload) = line.strip_prefix("data: ") {
                if payload == "[DONE]" {
                    continue;
                }
                let frame: Value = serde_json::from_str(payload).unwrap();
                model_seen = frame["model"].as_str().unwrap().to_string();
                if let Some(content) = frame["choices"][0]["delta"]["content"].as_str() {
                    assembled.push_str(content);
                    content_chunks += 1;
                }
                if let Some(c) = frame["usage"]["prompt_tokens_details"]["cached_tokens"].as_u64() {
                    cached_seen = c;
                }
            }
        }
        assert_eq!(model_seen, "served-gpt-1");
        assert_eq!(assembled, format!("{ANSWER_PREFIX}Привет, мир"));
        assert_eq!(content_chunks, 3);
        assert_eq!(cached_seen, 12);
    }

    #[tokio::test]
    async fn inline_failure_and_protocol_markers() {
        let app = fast_router(false);

        let (status, _, body) = send(
            &app,
            "POST",
            "/v1/chat/completions",
            Some("Bearer fake-key"),
            Some(json!({
                "model": "fake-gpt",
                "messages": [{"role": "user", "content": "[fail:context] тест"}]
            })),
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
        let parsed: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(parsed["error"]["code"], "context_length_exceeded");

        let (status, _, body) = send(
            &app,
            "POST",
            "/v1/chat/completions",
            Some("Bearer fake-key"),
            Some(json!({
                "model": "fake-fail-protocol",
                "stream": true,
                "messages": [{"role": "user", "content": "тест"}]
            })),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body, "data: {это не JSON}\n\n");

        let (status, _, body) = send(
            &app,
            "POST",
            "/v1/chat/completions",
            Some("Bearer fake-key"),
            Some(json!({
                "model": "fake-gpt",
                "stream": true,
                "messages": [{"role": "user", "content": "[fail:after_first_chunk] длинный текст для проверки"}]
            })),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert!(body.contains("отказ после первого фрагмента"));
        assert!(!body.contains("[DONE]"));
    }

    #[tokio::test]
    async fn inline_tool_blocks_and_progression() {
        let app = fast_router(false);
        let prompt = r#"Сделай работу: <tool>fs_write {"path": "a.txt"}</tool> <tool>shell_exec {"command": "ls"}</tool>"#;

        let (status, _, body) = send(
            &app,
            "POST",
            "/v1/chat/completions",
            Some("Bearer fake-key"),
            Some(json!({
                "model": "fake-gpt",
                "messages": [{"role": "user", "content": prompt}]
            })),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let v: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(v["choices"][0]["finish_reason"], "tool_calls");
        assert_eq!(
            v["choices"][0]["message"]["tool_calls"][0]["id"],
            "call_fake_tool_1"
        );
        assert_eq!(
            v["choices"][0]["message"]["tool_calls"][0]["function"]["name"],
            "fs_write"
        );

        let (status, _, body) = send(
            &app,
            "POST",
            "/v1/chat/completions",
            Some("Bearer fake-key"),
            Some(json!({
                "model": "fake-gpt",
                "messages": [
                    {"role": "user", "content": prompt},
                    {"role": "assistant", "content": null, "tool_calls": [{"id": "call_fake_tool_1"}]},
                    {"role": "tool", "tool_call_id": "call_fake_tool_1", "content": "ok"}
                ]
            })),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let v: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(
            v["choices"][0]["message"]["tool_calls"][0]["id"],
            "call_fake_tool_2"
        );
        assert_eq!(
            v["choices"][0]["message"]["tool_calls"][0]["function"]["name"],
            "shell_exec"
        );

        let (status, _, body) = send(
            &app,
            "POST",
            "/v1/chat/completions",
            Some("Bearer fake-key"),
            Some(json!({
                "model": "fake-gpt",
                "messages": [
                    {"role": "user", "content": prompt},
                    {"role": "assistant", "content": null},
                    {"role": "tool", "content": "ok"},
                    {"role": "assistant", "content": null},
                    {"role": "tool", "content": "ok2"}
                ]
            })),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let v: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(v["choices"][0]["finish_reason"], "stop");
        assert_eq!(
            v["choices"][0]["message"]["content"],
            format!("{ANSWER_PREFIX}Сделай работу:")
        );
    }

    #[tokio::test]
    async fn office_marker_overrides_and_model_scenarios() {
        let app = fast_router(false);
        let (status, _, body) = send(
            &app,
            "POST",
            "/v1/chat/completions",
            Some("Bearer fake-key"),
            Some(json!({
                "model": "fake-gpt",
                "messages": [{
                    "role": "user",
                    "content": r#"Открой граф: [office:open_surface_workflow {"params": {"task_id": "task-42"}}]"#
                }]
            })),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let v: Value = serde_json::from_str(&body).unwrap();
        let args: Value = serde_json::from_str(
            v["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]
                .as_str()
                .unwrap(),
        )
        .unwrap();
        assert_eq!(
            args,
            json!({"surface": "workflow", "params": {"task_id": "task-42"}})
        );

        // Модель-сценарий workflow_plan
        let (status, _, body) = send(
            &app,
            "POST",
            "/v1/chat/completions",
            Some("Bearer fake-key"),
            Some(json!({
                "model": "fake-office-workflow-plan",
                "messages": [{"role": "user", "content": "Составь план"}]
            })),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let v: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(
            v["choices"][0]["message"]["tool_calls"][0]["function"]["name"],
            "workflow_plan"
        );

        // Модель-сценарий handoff rework
        let (status, _, body) = send(
            &app,
            "POST",
            "/v1/chat/completions",
            Some("Bearer fake-key"),
            Some(json!({
                "model": "fake-office-handoff-developer-rework",
                "messages": [{"role": "user", "content": "Шаг задачи"}]
            })),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let v: Value = serde_json::from_str(&body).unwrap();
        let args: Value = serde_json::from_str(
            v["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]
                .as_str()
                .unwrap(),
        )
        .unwrap();
        assert_eq!(args["to_role"], "developer");
        assert_eq!(args["outcome"], "rework");

        // Многошаговый сценарий developer-pr (fs_write -> git_commit -> git_open_pr -> handoff)
        let dev_calls = resolve_model_scenario("fake-office-developer-pr");
        let dev_names: Vec<&str> = dev_calls.iter().map(|s| s.name.as_str()).collect();
        assert_eq!(
            dev_names,
            vec!["fs_write", "git_commit", "git_open_pr", "handoff"]
        );
    }

    #[tokio::test]
    async fn coo_context_enriches_imp_create() {
        let app = fast_router(false);
        let coo_prompt = "\
Анализ COO по проекту 11111111-1111-1111-1111-111111111111.
Проекция метрик: consistency=current, base_seq=42, lag_events=0.

Агрегаты метрик окна (metric_key, dimension, count, sum, mean, p50, p90):
- rework_rate |  | count=20 | sum=10 | mean=0.5 | p50=- | p90=-

Находки (1):
- kind=rework_spike | finding_id=44444444-4444-4444-4444-444444444444 | severity=warning | subject_type=project | subject_id=22222222-2222-2222-2222-222222222222 | metric_key=rework_rate | observed=0.5 | baseline=0.1 | threshold=0.25 | tentative=False
";
        let (status, _, body) = send(
            &app,
            "POST",
            "/v1/chat/completions",
            Some("Bearer fake-key"),
            Some(json!({
                "model": "fake-office-coo-imp",
                "messages": [{"role": "user", "content": coo_prompt}]
            })),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let v: Value = serde_json::from_str(&body).unwrap();
        let call = &v["choices"][0]["message"]["tool_calls"][0];
        assert_eq!(call["function"]["name"], "imp_create");
        let args: Value =
            serde_json::from_str(call["function"]["arguments"].as_str().unwrap()).unwrap();
        assert_eq!(args["title"], "Улучшение: rework_spike");
        assert_eq!(
            args["finding_ids"],
            json!(["44444444-4444-4444-4444-444444444444"])
        );
        assert!(args["summary"].as_str().unwrap().contains("0.5"));
        assert!(args["problem"].as_str().unwrap().contains("0.25"));
    }

    #[tokio::test]
    async fn strict_schema_and_fault_injection() {
        let app = fast_router(true);
        let (status, _, body) = send(
            &app,
            "POST",
            "/v1/chat/completions",
            Some("Bearer fake-key"),
            Some(json!({
                "model": "fake-gpt",
                "messages": [{"role": "user", "content": r#"<tool>fs_write {"bad": 1}</tool>"#}],
                "tools": [{
                    "type": "function",
                    "function": {
                        "name": "fs_write",
                        "parameters": {
                            "type": "object",
                            "properties": {"path": {"type": "string"}},
                            "required": ["path"]
                        }
                    }
                }]
            })),
        )
        .await;
        assert_eq!(status, StatusCode::UNPROCESSABLE_ENTITY);
        assert!(body.contains("schema_error"));

        let (status, _, _) = send(
            &app,
            "POST",
            "/v1/chat/completions",
            Some("Bearer fake-key"),
            Some(json!({
                "model": "fake-gpt",
                "messages": [{"role": "user", "content": "[fault:500] boom"}]
            })),
        )
        .await;
        assert_eq!(status, StatusCode::INTERNAL_SERVER_ERROR);

        let (status, _, body) = send(
            &app,
            "POST",
            "/v1/chat/completions",
            Some("Bearer fake-key"),
            Some(json!({
                "model": "fake-gpt",
                "stream": true,
                "messages": [{"role": "user", "content": "[fault:truncation] обрыв"}]
            })),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert!(body.contains("data: "));
        assert!(!body.contains("[DONE]"));
    }

    #[test]
    fn clean_text_strips_nested_office_markers_and_tools() {
        let text = r#"Открой граф: [office:open_surface_workflow {"params": {"task_id": "abc"}}]"#;
        assert_eq!(clean_text(text), "Открой граф:");
        assert_eq!(format_g6(0.5), "0.5");
        assert_eq!(format_g6(10.0), "10");
        assert_eq!(format_g6(0.25), "0.25");
        assert_eq!(format_g6(0.0), "0");
    }

    #[tokio::test]
    async fn streaming_tool_call_delay_marker_and_fallback_behavior() {
        let app = fast_router(false);

        // Потоковый tool_call завершается finish_reason=tool_calls и [DONE]
        let (status, _, body) = send(
            &app,
            "POST",
            "/v1/chat/completions",
            Some("Bearer fake-key"),
            Some(json!({
                "model": "fake-office-workflow-plan",
                "stream": true,
                "messages": [{"role": "user", "content": "Сделай план"}]
            })),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert!(body.contains("workflow_plan"));
        assert!(body.contains(r#""finish_reason":"tool_calls""#));
        assert!(body.ends_with("data: [DONE]\n\n"));

        // Маркер в сообщении имеет приоритет над модельным сценарием
        let (status, _, body) = send(
            &app,
            "POST",
            "/v1/chat/completions",
            Some("Bearer fake-key"),
            Some(json!({
                "model": "fake-office-ask-human",
                "messages": [{"role": "user", "content": "[delay:0.005][office:task_create]"}]
            })),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let v: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(
            v["choices"][0]["message"]["tool_calls"][0]["function"]["name"],
            "task_create"
        );

        // Модель fake-tool-call и [fault:malformed_json]
        let (status, _, body) = send(
            &app,
            "POST",
            "/v1/chat/completions",
            Some("Bearer fake-key"),
            Some(json!({
                "model": "fake-tool-call",
                "messages": [{"role": "user", "content": "поиск"}]
            })),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let v: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(
            v["choices"][0]["message"]["tool_calls"][0]["id"],
            "call_fake_1"
        );
        assert_eq!(
            v["choices"][0]["message"]["tool_calls"][0]["function"]["name"],
            "search"
        );

        let (status, _, body) = send(
            &app,
            "POST",
            "/v1/chat/completions",
            Some("Bearer fake-key"),
            Some(json!({
                "model": "fake-gpt",
                "messages": [{"role": "user", "content": "[fault:malformed_json] тест"}]
            })),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let v: Value = serde_json::from_str(&body).unwrap();
        let raw_args = v["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]
            .as_str()
            .unwrap();
        assert!(serde_json::from_str::<Value>(raw_args).is_err());
    }

    #[test]
    fn malformed_blocks_and_all_handoff_outcomes() {
        let calls = parse_tool_scenario(r#"<tool>broken {bad}</tool><tool>ok {"a": 1}</tool>"#);
        assert_eq!(calls.len(), 1);
        assert_eq!(calls[0].name, "ok");

        let office = parse_office_scenario("[office:unknown] [office:task_create {не json}]");
        assert_eq!(office.len(), 1);
        assert_eq!(office[0].name, "task_create");
        assert_eq!(
            office[0].arguments.get("title").and_then(Value::as_str),
            Some("Проверить сценарий офиса")
        );

        for pair in [
            "analyst_developer",
            "developer_tester",
            "tester_developer",
            "tester_team_lead",
        ] {
            for outcome in HANDOFF_OUTCOMES {
                let key = format!("handoff_{pair}_{outcome}");
                assert!(OFFICE_SCENARIOS.contains_key(&key), "missing {key}");
            }
        }
        assert_eq!(
            resolve_model_scenario("fake-office-ask-then-accept")
                .iter()
                .map(|s| s.name.as_str())
                .collect::<Vec<_>>(),
            vec!["ask_human", "request_acceptance"]
        );
    }
}
